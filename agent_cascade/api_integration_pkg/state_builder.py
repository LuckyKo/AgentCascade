"""Pool → UI state serialization (moved verbatim from api_integration.py).

Phase 3b pure-move refactor. Imports the SAME ``_cache_mgr`` singleton from cache.py.
"""

from typing import Any, Dict, List, Optional

from agent_cascade import settings
from agent_cascade.agent_identity import display_label, get_display_name
from agent_cascade.agent_instance import AgentInstance, AgentState, ACTIVE_STATES
from agent_cascade.agent_pool import AgentPool
from agent_cascade.api_integration_pkg.cache import (_PREFIX_CACHE_MAXSIZE, _TOKEN_STATS_CACHE_MAXSIZE, _cache_mgr,
                                                     _get_ui_cache, _store_ui_cache)
from agent_cascade.api_integration_pkg.tokens import _get_max_tokens_for_instance
from agent_cascade.constants import POOL_SETTINGS_TO_BROADCAST
from agent_cascade.llm.schema import ASSISTANT, CONTENT, NAME, REASONING_CONTENT, ROLE, Message
from agent_cascade.log import logger
from agent_cascade.settings_registry import SETTINGS_REGISTRY
from agent_cascade.utils.atomic_json import _json_safe


def _msg_fingerprint(msg: Any) -> Optional[tuple]:
    """Stable fingerprint of a message object for version tracking (immune to id() memory recycling)."""
    if msg is None:
        return None
    role = (msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '') or '').lower()
    ts = msg.get('ts') if isinstance(msg, dict) else getattr(msg, 'ts', None)
    # ts is unique per committed message (set in append_message); role+ts alone is collision-free.
    # Fallback to a short content slice only for msgs missing ts (e.g., streaming partials).
    if ts is not None:
        return (role, ts)
    content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '') or ''
    c = len(content) if isinstance(content, list) else str(content)[:64]
    return (role, c)


from agent_cascade.settings import (STREAM_DELTA_ENABLED, STREAM_DELTA_TAIL_COMMITTED,
                                    EFFORT_TURN_CAPS, EFFORT_NESTED_CAPS,
                                    DEFAULT_AFK_ENABLED, DEFAULT_AFK_MESSAGE, AFK_MODE_DEFAULT,
                                    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
                                    DEFAULT_ENABLE_APPROVAL_TIMEOUT,
                                    DEFAULT_ENABLE_ASYNC_SHELL_CONSOLE_WINDOW,
                                    DEFAULT_ENABLE_ASYNC_SHELL_DURABLE_REGISTRY)

# Delta-streaming flags live in agent_cascade.settings (default ON, overridable via
# AGENT_CASCADE_STREAM_DELTA). TAIL_COMMITTED is kept as the internal name used below.
TAIL_COMMITTED = STREAM_DELTA_TAIL_COMMITTED


def _get_instance_messages(pool: AgentPool,
                           instance_name: str,
                           responses: Optional[List[Message]] = None) -> List[Message]:
    """Get messages list from pool instance, extending with optional responses."""
    instance = pool.get_instance(instance_name)
    if instance is None:
        return []
    with instance._compression_lock:
        msgs = list(instance.conversation)
    if responses:
        msgs.extend(responses)
    return msgs


def _calc_token_stats(pool: AgentPool,
                      full_conversation: List[Message],
                      partial_responses: Optional[List[Message]] = None) -> tuple:
    """Calculate h_stats and r_stats for a message list with error handling.

    Args:
        pool: The AgentPool (used for slice_history_for_llm).
        full_conversation: Complete conversation messages (used for h_stats via slicing).
        partial_responses: Current partial response messages from engine (for r_stats).

    Returns:
        (h_stats, r_stats) tuple of dicts with 'tokens' and 'words' keys.
    """
    active_h = pool.slice_history_for_llm(full_conversation) if full_conversation else full_conversation

    try:
        from agent_cascade.utils.utils import get_history_stats
        h_stats = get_history_stats(active_h)
        r_stats = get_history_stats(partial_responses) if partial_responses else {'tokens': 0, 'words': 0}
    except Exception as e:
        logger.debug(f"Token stats calculation failed (using estimate): {e}")
        h_stats = {'tokens': len(active_h) * 4, 'words': 0}
        r_stats = {'tokens': 0, 'words': 0}
    return h_stats, r_stats


def _instance_tool_schema_tokens(pool, instance) -> int:
    """Tokens of the tool schemas sent for *instance* (0 on any failure).

    ``get_history_stats()`` counts the conversation only; the API prompt also carries
    the serialized ``tools=`` payload. State/display totals must include it or the UI
    context bar under-reports (BUG_0136). Fail-soft by contract.
    """
    if instance is None:
        return 0
    try:
        from agent_cascade.engine.helpers import estimate_instance_tool_schema_tokens
        return int(estimate_instance_tool_schema_tokens(instance, pool))
    except Exception as e:
        logger.debug(f"Tool-schema token estimate failed for "
                     f"{getattr(instance, 'instance_name', 'UNKNOWN')}: {e}")
        return 0


def _calc_stream_r_stats(partial_responses: Optional[List[Message]]) -> dict:
    """Compute token stats for ONLY the streaming partial (r_stats).

    Fix B helper: during a turn's streaming the committed conversation is unchanged, so
    the expensive history stats (h_stats) are cached and reused across ticks. Only this
    small in-flight partial changes each tick — computing it fresh keeps total_tokens
    live at O(tail) cost without touching the full conversation.

    Returns:
        dict with 'tokens' and 'words' keys ({0, 0} when there is no partial).
    """
    if not partial_responses:
        return {'tokens': 0, 'words': 0}
    try:
        from agent_cascade.utils.utils import get_history_stats
        return get_history_stats(partial_responses)
    except Exception as e:
        logger.debug(f"Token stats calculation failed for streaming partial (using estimate): {e}")
        return {'tokens': len(partial_responses) * 4, 'words': 0}


def _serialize_all_instances(pool: AgentPool,
                             instance_snapshot: Dict[str, Any],
                             streaming: bool = False) -> Dict[str, dict]:
    """Serialize all instances in a pool snapshot.

    Args:
        pool: The AgentPool managing all instances.
        instance_snapshot: Snapshot of pool.instances for safe iteration.
        streaming: If True, uses tail optimization within each instance's
            _serialize_instance call (partial messages only).
    """
    all_instances = {}
    for name, inst in instance_snapshot.items():
        with inst._compression_lock:
            inst_streaming = list(inst._streaming_responses) if len(inst._streaming_responses) > 0 else None
        all_instances[name] = _serialize_instance(
            inst,
            pool,
            include_messages=True,
            streaming=streaming,
            streaming_responses=inst_streaming,
            all_instances=instance_snapshot,
        )
    return all_instances


def _get_session_name(instance_snapshot: Dict[str, Any], fallback: str) -> str:
    """Derive the UI session name from root instances (first parentless instance).

    When stack-swap is enabled this is the clean display name; the root's birth-
    stamped identity remains available as ``instance_name`` in the state payload.
    """
    root_instances = [(name, inst) for name, inst in instance_snapshot.items()
                      if inst.parent_instance is None]
    if not root_instances:
        return fallback
    if settings.ENABLE_STACK_SWAP:
        return get_display_name(root_instances[0][1])
    return root_instances[0][0]


def _get_current_model(pool: AgentPool, instance: AgentInstance) -> str:
    """Return the top (chain-head) endpoint's live model for this instance, fresh at call time.

    Mirrors _resolve_max_tokens(): live router state beats the template's creation-time
    snapshot. A runtime reorder/swap of the top endpoint is reflected on the next call.
    Never blocks: one in-memory router lookup (self-locking). No HTTP, no disk.
    """
    agent_class = getattr(instance, 'agent_class', '') or ''
    inst_name = getattr(instance, 'instance_name', '') or ''

    router = getattr(pool, 'api_router', None)
    if router is not None:
        try:
            # get_endpoint_chain acquires router._lock internally; do NOT re-wrap it.
            chain = router.get_endpoint_chain(agent_class, instance_name=inst_name or None)
            if chain and chain[0].get('model'):
                return chain[0]['model']
        except Exception as e:
            logger.debug(f"current_model: live lookup failed for {inst_name} (falling back to template): {e}")

    # Template static value — fallback (also the no-router / test-double path).
    template = pool.get_template(instance.agent_class)
    if template and hasattr(template, 'llm') and template.llm:
        return getattr(template.llm, 'model', 'Unknown')
    return 'Unknown'


def _safe_get_telemetry(pool: AgentPool, instance_name: str) -> Optional[dict]:
    """Get telemetry summary for an instance (never blocks state building)."""
    if hasattr(pool, 'telemetry') and pool.telemetry:
        try:
            return pool.telemetry.get_session_summary()
        except Exception as e:
            logger.debug(f"Telemetry summary fetch failed for {instance_name} (non-critical): {e}")
    return None


def _safe_get_api_router_state(pool: AgentPool) -> dict:
    """Get API router state dict (never blocks state building)."""
    if hasattr(pool, 'api_router') and pool.api_router:
        try:
            return pool.api_router.to_dict()
        except Exception as e:
            logger.debug(f"API router state serialization failed (using empty): {e}")
    return {'endpoints': [], 'agent_priorities': {}}


def _get_default_workspace(pool: AgentPool) -> str:
    """Get default workspace path from pool or settings."""
    from agent_cascade.settings import DEFAULT_WORKSPACE
    default_workspace = str(DEFAULT_WORKSPACE)
    if pool and hasattr(pool, 'operation_manager') and pool.operation_manager:
        default_workspace = str(pool.operation_manager.base_dir)
    return default_workspace


def _build_active_stack(pool: AgentPool) -> list:
    """Get the active execution stack from the pool.

    Thread-safe: uses the locked pool.active_stack property (which reads under
    _execution._state_lock and returns a defensive copy). This may run in a
    worker thread (build_state offloaded via run_in_executor) while execution
    threads mutate active_stack concurrently.
    """
    if hasattr(pool, 'active_stack'):
        return list(pool.active_stack)
    if hasattr(pool, '_execution'):
        lock = getattr(pool._execution, '_state_lock', None)
        if lock is not None:
            with lock:
                return list(pool._execution.active_stack)
        return list(pool._execution.active_stack)
    return []


def _get_msg_content(m):
    """Get content from a Message object or dict."""
    if isinstance(m, dict):
        return m.get(CONTENT, '') or ''
    return getattr(m, CONTENT, '') or ''


def _get_msg_reasoning(m):
    """Get reasoning_content from a Message object or dict."""
    if isinstance(m, dict):
        return m.get(REASONING_CONTENT, '') or ''
    return getattr(m, REASONING_CONTENT, '') or ''


def _serialize_instances_incremental(
    pool: AgentPool,
    instance_name: str,
    force_full: bool,
) -> Dict[str, dict]:
    """Serialize all instances with incremental version-based deduplication.

    Only re-serializes instances whose conversation has changed since the last
    stream_update. Version is derived from (msg_count, id_of_last_msg,
    streaming_response_len). During LLM streaming, the conversation
    doesn't change so most instances are skipped.

    Every ~100 ticks (force_full=True) all instances are fully re-serialized to
    recover from sync gaps where individual stream_update messages may have been
    dropped due to queue-full conditions.
    """
    instance_snapshot_data = dict(pool.instances)
    all_instances = {}

    for name, inst in instance_snapshot_data.items():
        try:
            with inst._compression_lock:
                current_msgs = list(inst.conversation)
                inst_streaming_responses = (list(inst._streaming_responses) if len(inst._streaming_responses) > 0 else None)

            # Calculate content length for this instance's streaming responses (used for version tracking).
            # Include total character count so that growing streaming content invalidates the cache
            # even when message count stays at 1 (single partial response being accumulated).
            stream_content_len = sum(
                len(_get_msg_content(m)) + len(_get_msg_reasoning(m))
                for m in inst_streaming_responses) if inst_streaming_responses else 0

            current_version = (
                len(current_msgs),
                _msg_fingerprint(current_msgs[-1]) if current_msgs else None,
                len(inst_streaming_responses) if inst_streaming_responses else 0,
                stream_content_len,
            )

            # C4: Atomic read-compare-write under lock to prevent TOCTOU race.
            # Lock is acquired per-instance inside the loop — this allows concurrent
            # instance dismissal (evict_instance) between iterations, which is correct
            # but may cause re-serialization of dismissed instances. Acceptable trade-off
            # since RLock prevents deadlocks and worst case is a slightly stale snapshot.
            with _cache_mgr._lock:
                prev_version = _cache_mgr.stream_versions.get(name)

                # Serialize if: active instance OR version changed OR forced full refresh
                if name == instance_name or current_version != prev_version or force_full:
                    # Prefix-shrink detection (replaces a per-instance _conv_version counter):
                    # compression/rollback SHRINK the conversation, so if the message count dropped
                    # since the last frame we must emit a FULL frame (no tail cut) — the client no
                    # longer holds a valid prefix. Same-length rewrites are an accepted gap: the
                    # 100-tick force_full self-heals within ~10s.
                    prefix_shrank = (
                        prev_version is not None and current_version[0] < prev_version[0]  # message count decreased
                    )
                    full_this_frame = force_full or prefix_shrank
                    all_instances[name] = _serialize_instance(
                        inst,
                        pool,
                        include_messages=True,
                        streaming=(not full_this_frame),  # False => no tail cut + is_partial from responses
                        streaming_responses=inst_streaming_responses,
                        all_instances=instance_snapshot_data,
                        # Only an actual shrink forces non-partial (client wholesale replace).
                        # Periodic force_full heartbeats keep is_partial=True so the client's
                        # in-place partial merge handles their startIdx=0 full snapshot without
                        # replacing the agent object every 30s.
                        force_non_partial=prefix_shrank,
                    )
                    _cache_mgr.stream_versions[name] = current_version
                    _cache_mgr.cached_instances[name] = all_instances[name]
                else:
                    # Reuse the previously serialized data for unchanged instances
                    all_instances[name] = _cache_mgr.cached_instances.get(name)
                    if all_instances[name] is None:
                        all_instances[name] = _serialize_instance(
                            inst,
                            pool,
                            include_messages=True,
                            streaming=(not force_full),
                            streaming_responses=inst_streaming_responses,
                            all_instances=instance_snapshot_data,
                        )
                        _cache_mgr.stream_versions[name] = current_version
                        _cache_mgr.cached_instances[name] = all_instances[name]
        except Exception as e:  # noqa: BLE001 — one malformed instance must not abort the frame for every agent
            logger.warning(
                f"[STREAM_SERIALIZE] Skipping instance '{name}' after serialization error "
                f"(non-critical, other instances continue): {e}"
            )
            continue

    return all_instances


def _add_pool_runtime_settings(pool: Any, pool_settings: dict) -> None:
    """Add runtime pool settings (approval timeout, async shell console window) to pool_settings dict.

    Shared by build_state_from_pool and build_stream_update_from_pool to avoid duplication.
    """
    # Approval timeout settings from operation_manager if available
    if hasattr(pool, 'operation_manager') and pool.operation_manager:
        om = pool.operation_manager
        pool_settings['approval_timeout_seconds'] = getattr(
            om, 'approval_timeout_seconds', DEFAULT_APPROVAL_TIMEOUT_SECONDS)
        pool_settings['enable_approval_timeout'] = getattr(
            om, 'enable_timeout', DEFAULT_ENABLE_APPROVAL_TIMEOUT)
        # AFK flag (server-backed, shared by WebUI + Telegram bridge)
        pool_settings['afk_enabled'] = bool(getattr(om, 'afk_enabled', DEFAULT_AFK_ENABLED))
        pool_settings['afk_message'] = getattr(om, 'afk_message', DEFAULT_AFK_MESSAGE) or ''
        from agent_cascade.settings import normalize_afk_mode
        pool_settings['afk_mode'] = normalize_afk_mode(getattr(om, 'afk_mode', AFK_MODE_DEFAULT))

    # Async shell console window toggle from pool if available
    pool_settings['enable_async_shell_console_window'] = getattr(
        pool, '_enable_async_shell_console_window', DEFAULT_ENABLE_ASYNC_SHELL_CONSOLE_WINDOW)
    pool_settings['enable_async_shell_durable_registry'] = getattr(
        pool, '_enable_async_shell_durable_registry', DEFAULT_ENABLE_ASYNC_SHELL_DURABLE_REGISTRY)

    # Auto-Ask Security toggle + compression fraction live on the runtime-state singleton,
    # NOT on PoolSettings — the registry-driven loop in build_pool_settings_snapshot can
    # only source them as their spec default. Emit the live values here (runs after that
    # loop) so the snapshot carries the real state instead of a default.
    from agent_cascade.runtime_state import state as _runtime_state
    pool_settings['auto_security'] = bool(_runtime_state.auto_security)
    # Canonical settings unit is PERCENT (UI control, pool_settings.json and the config
    # handler all use percent); runtime_state holds the 0-1 fraction the compression code
    # consumes.
    pool_settings['compression_fraction'] = round(_runtime_state.compression_fraction * 100, 1)

    from agent_cascade import settings as _ac_settings
    pool_settings['enable_stack_swap'] = bool(_ac_settings.ENABLE_STACK_SWAP)
    pool_settings['stack_restore_on_boot'] = bool(_ac_settings.STACK_RESTORE_ON_BOOT)

    # General-tab LLM config — persisted in
    # config/api_endpoints.json::default_llm_cfg. Broadcast it so syncPoolSettings()
    # can rehydrate the matching controls after a restart: api_base/model fall back to
    # '' (so a cleared endpoint is rehydrated as blank); every other non-sensitive
    # registry LLM key is emitted only when present in the stored config. The key set is
    # derived from the registry (LLM_CFG_KEYS) so a future LLM key cannot silently fall
    # out of the snapshot again — a missing key makes the UI keep its HTML default and
    # the next save re-sends that default over the persisted value. api_key is sensitive
    # and never broadcast.
    from agent_cascade.settings_registry import LLM_CFG_KEYS, SENSITIVE_KEYS
    _default_cfg = getattr(getattr(pool, 'api_router', None), 'default_llm_cfg', None) or {}
    pool_settings['api_base'] = _default_cfg.get('api_base', settings.DEFAULT_LLM_CONFIG_API_BASE) or ''
    pool_settings['model'] = _default_cfg.get('model', settings.DEFAULT_LLM_CONFIG_MODEL) or ''
    for _key in LLM_CFG_KEYS - SENSITIVE_KEYS:
        if _key in ('api_base', 'model'):
            continue
        if _key in _default_cfg:
            pool_settings[_key] = _default_cfg[_key]


def build_pool_settings_snapshot(pool: Any) -> Dict[str, Any]:
    """Build the ``pool_settings`` dict for the state snapshot (single source).

    Shared by :func:`build_state_from_pool` and :func:`build_stream_update_from_pool`
    so the two blocks cannot drift. Emits every broadcast registry key:

      * the PoolSettings core keys — byte-compatible with the historical payload;
      * the never-broadcast persist keys that gain broadcast in Phase 1
        (``settings_registry.NEVER_BROADCAST_PERSIST_KEYS``);
      * the tool char limits / memory-hint / skill keys sourced from ``pool.llm_cfg``;
      * runtime settings (approval timeout, AFK, async shell console window);
      * ``disabled_tools`` and work folders when present.
    """
    pool_settings: Dict[str, Any] = {}

    llm_cfg = getattr(pool, 'llm_cfg', None)
    if not isinstance(llm_cfg, dict):
        llm_cfg = {}

    if hasattr(pool, 'settings'):
        ps = pool.settings
        # Registry-driven: every broadcast pool/extra key is emitted from its declared
        # source, falling back to the registry default. Runtime-sourced keys are
        # overwritten by _add_pool_runtime_settings (which runs after this loop).
        for key, sp in SETTINGS_REGISTRY.items():
            if not sp.broadcast or sp.kind not in ('pool', 'extra'):
                continue
            name = sp.broadcast_as or key
            if sp.value_source == 'settings':
                pool_settings[name] = getattr(ps, sp.alias_of or key, sp.default)
            elif sp.value_source == 'llm_cfg':
                pool_settings[name] = llm_cfg.get(key, sp.default)
            else:  # runtime: live state is added by _add_pool_runtime_settings below
                pool_settings[name] = sp.default

    # Runtime state (approval timeout, AFK, async shell console window, auto_security,
    # compression_fraction) — the registry's runtime-sourced specs only carry defaults.
    _add_pool_runtime_settings(pool, pool_settings)

    # Add disabled_tools from live cache if available
    if hasattr(pool, '_ui_disabled_tools') and pool._ui_disabled_tools:
        try:
            with pool._ui_disabled_tools_lock:
                if pool._ui_disabled_tools:
                    pool_settings['disabled_tools'] = dict(pool._ui_disabled_tools)
        except Exception:
            pass  # Don't let lock issues break state broadcast

    # Add auto_load_skills from live cache if available. Without this the registry's
    # save_trigger makes the key broadcast-EXPECTED but the value is never read into the
    # snapshot, so the UI renders blank even when the server has the value (silent
    # hydration gap) — mirrors the disabled_tools block above.
    if hasattr(pool, '_ui_auto_load_skills') and pool._ui_auto_load_skills:
        try:
            with pool._ui_auto_load_skills_lock:
                if pool._ui_auto_load_skills:
                    pool_settings['auto_load_skills'] = dict(pool._ui_auto_load_skills)
        except Exception:
            pass  # Don't let lock issues break state broadcast

    # Add delegator_workflow from live cache if available (mirrors auto_load_skills).
    if hasattr(pool, '_ui_delegator_workflow') and pool._ui_delegator_workflow:
        try:
            with pool._ui_delegator_workflow_lock:
                if pool._ui_delegator_workflow:
                    pool_settings['delegator_workflow'] = dict(pool._ui_delegator_workflow)
        except Exception:
            pass  # Don't let lock issues break state broadcast

    # Expose the server's DEFAULT always-load list as a read-side hint. The server resolves a
    # class ABSENT from auto_load_skills to DEFAULT_AUTO_LOAD_SKILLS, so an unset class is NOT
    # "nothing" — without this the UI shows every checkbox unchecked for a fresh class and its
    # first toggle silently turns the default off. UI-only: never persisted, never echoed back
    # in a save body (sibling to the auto_load_skills block above).
    pool_settings['auto_load_skills_default'] = list(settings.DEFAULT_AUTO_LOAD_SKILLS)

    # Add work folders and default workspace from operation_manager
    if hasattr(pool, 'operation_manager') and pool.operation_manager:
        om = pool.operation_manager
        pool_settings['work_access_folders_ro'] = [str(p) for p in getattr(om, 'extra_work_folders_ro', [])]
        pool_settings['work_access_folders_rw'] = [str(p) for p in getattr(om, 'extra_work_folders_rw', [])]
        pool_settings['default_workspace'] = str(om.base_dir)

    # Effort per-notch caps (module constants, the single source of truth) — surfaced so the
    # sidebar can render a visible per-mode description under the Effort select. Plain int/None
    # values, so _json_safe below passes them through unchanged.
    pool_settings['effort_turn_caps'] = dict(EFFORT_TURN_CAPS)
    pool_settings['effort_nested_caps'] = dict(EFFORT_NESTED_CAPS)

    # Normalize any non-JSON containers (e.g. a set-valued llm_cfg key) at the boundary
    # so the snapshot is always JSON-serializable for the settings endpoint / WS broadcast.
    return _json_safe(pool_settings)


def build_state_from_pool(
        pool: AgentPool,
        instance_name: str,
        responses: Optional[List[Message]] = None,
        generating: bool = False,
        streaming: bool = False,  # Controls tail optimization for large conversations
) -> Optional[Dict[str, Any]]:
    """Build a full state snapshot for the frontend directly from the pool.

    Replaces build_state() which read from session['history']. In the unified model,
    ALL state comes from pool.instances[name].conversation.

    Takes a snapshot of pool.instances to avoid RuntimeError during concurrent
    agent add/remove.

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Name of the primary instance (main agent) for this state.
        responses: Optional current partial response messages to include.
        generating: Whether the agent is currently generating.
        streaming: Deprecated — previously controlled tail optimization for large conversations.
            Now all messages are always included regardless of this parameter.

    Returns:
        Dictionary with full state snapshot, or None if instance not found.

    Example:
        # Full state for initial broadcast (includes all messages)
        state = build_state_from_pool(pool, "Maine", generating=True, streaming=False)
        await websocket.send(json.dumps(state))
    """
    instance = pool.get_instance(instance_name)
    if instance is None:
        return None

    # Build messages list and calculate token stats via helpers
    msgs = _get_instance_messages(pool, instance_name, responses)
    h_stats, r_stats = _calc_token_stats(pool, msgs, responses)
    schema_tokens = _instance_tool_schema_tokens(pool, instance)

    # Get max tokens via module-level helper (avoids creating ExecutionEngine instance)
    max_tokens = _get_max_tokens_for_instance(pool, instance)

    # Extract compression summary from conversation markers
    current_summary = instance.compression_summary or ''

    # Build sub-agent state snapshot (C3: take snapshot before iterating)
    instance_snapshot = dict(pool.instances)
    all_instances = _serialize_all_instances(pool, instance_snapshot, streaming=streaming)

    # Derive session name from root instance
    session_name = _get_session_name(instance_snapshot, instance_name)

    # Build active stack
    active_stack = _build_active_stack(pool)

    # Build agents list for UI (from templates — the canonical source of agent definitions)
    agents_list = _build_agents_list(pool)

    # Get current model, telemetry, workspace, API router state via helpers
    current_model = _get_current_model(pool, instance)
    telemetry_data = _safe_get_telemetry(pool, instance_name)
    default_workspace = _get_default_workspace(pool)
    api_router_state = _safe_get_api_router_state(pool)

    # Check if instance is waiting (endpoint slot blocked)
    is_waiting = _check_is_waiting(pool, instance_name)

    # Get pending approvals (only include if non-empty to prevent UI flickering)
    pending_approvals = _get_approvals(pool)

    # Extract pool settings for frontend sync (ALL non-cosmetic persistent settings)
    pool_settings = build_pool_settings_snapshot(pool)

    return {
        # Kept for backward compat — frontend fallback reads data.messages if root not in agent_instances
        'messages': [serialize_message(m, i) for i, m in enumerate(msgs)],
        'agent_instances': all_instances,
        'active_stack': active_stack,
        'approvals': pending_approvals,
        'generating': generating,
        'session_name': session_name,
        'instance_name': instance_name,
        'total_tokens': h_stats['tokens'] + r_stats['tokens'] + schema_tokens,
        'total_words': h_stats['words'] + r_stats['words'],
        'max_tokens': max_tokens,
        'summary': current_summary,
        'has_queued_messages': pool.has_messages(instance_name),
        'queued_messages': pool.get_queue_messages(instance_name) if pool else [],
        'stopped': pool.stopped,
        'paused': pool.is_paused(),  # Pause state for frontend "Paused" indicator
        # Extra fields for frontend display
        'agents': agents_list,
        'agent_classes': _safe_list_agent_classes(pool),
        'current_model': current_model,
        'telemetry': telemetry_data,
        'default_workspace': default_workspace,
        'is_waiting': is_waiting,
        'api_router': api_router_state,
        'pool_settings': pool_settings,
    }


def build_instance_status_from_pool(pool) -> Optional[Dict[str, Dict[str, Any]]]:
    """Cheap per-instance liveness snapshot — no messages, no history, no telemetry.

    Used by the WebSocket idle-status heartbeat (``api_server._idle_status_loop``,
    BUG_0142). The frontend's ``state.generating`` is a one-way latch: only a full
    ``state``/``done`` frame lowers it. When the closing ``done`` frame is lost the UI
    stayed on "Generating..." until a page refresh. This snapshot lets a tiny periodic
    frame re-state the authoritative ``generating`` flag *and* per-agent activity, so the
    client can recover without paying for a full state build (which serializes history).

    Field semantics mirror ``_serialize_instance`` exactly: ``active`` is
    ``state == AgentState.RUNNING`` AND the agent is not HELD — either a per-instance halt
    (``is_halted``) or a global pool pause means the agent is parked at a clean boundary and is
    NOT actively streaming (``is_halted`` is per-instance only; global pause is a separate signal,
    see ``is-instance-halted-is-per-instance-only``).

    Returns ``None`` when the snapshot is UNRELIABLE — the pool/instances can't be read,
    or any single instance's state read throws. The caller must then OMIT the ``instances``
    key entirely: the client only lowers ``generating`` when it can prove NO instance is
    active, so a partial map must never be mistaken for complete proof (a dropped-but-RUNNING
    instance would otherwise fake-idle a live run). A valid but empty pool returns ``{}``
    (genuinely nothing active).
    """
    status: Dict[str, Dict[str, Any]] = {}
    instances = getattr(pool, 'instances', None) if pool is not None else None
    if not isinstance(instances, dict):
        return None
    # Global pause is pool-wide; read it once (a paused agent is held at a boundary, not streaming).
    paused = bool(pool.is_paused())
    for name, inst in list(instances.items()):
        try:
            lock = getattr(inst, '_state_lock', None)
            if lock is not None:
                with lock:
                    current_state = inst.state
            else:
                current_state = inst.state
            halted = bool(pool.is_instance_halted(name))
            status[name] = {
                'active': (current_state == AgentState.RUNNING) and not (halted or paused),
                'agent_state': current_state.name,
                'is_halted': halted,
            }
        except Exception as e:
            logger.debug(f"Idle-status snapshot unreliable (instance {name!r}): {e}")
            return None
    return status


def _pool_has_active_instance(pool) -> bool:
    """Session-level "is anything generating?" signal for the global UI latch.

    This drives the client's single global ``state.generating`` flag (app.js), which is why
    it MUST be pool-wide and NEVER the named instance's state. A ``stream_update`` is also
    built for a brand-new/IDLE sub-agent at boot, or for an idle / cross-tab instance, while
    the root is still RUNNING — reporting that single instance's bit would unlatch the global
    UI mid-turn (spurious "New Session" / "Refresh Soul" enable). "Active" means
    ``state in ACTIVE_STATES`` (RUNNING/SLEEPING/COMPLETING); SLEEPING (waiting on async
    tools) and COMPLETING (cleanup) are still mid-turn, so the latch must stay up.

    Mirrors the thread-safe read in ``build_instance_status_from_pool``: iterate a snapshot
    of ``pool.instances`` and read each ``inst.state`` under ``inst._state_lock``.

    Fail-open (returns True) on any read error — lowering the latch on incomplete evidence
    would fake-idle a live run, the same reason that helper returns ``None`` rather than a
    partial map.
    """
    instances = getattr(pool, 'instances', None) if pool is not None else None
    if not isinstance(instances, dict):
        return False
    for _name, inst in list(instances.items()):
        try:
            lock = getattr(inst, '_state_lock', None)
            if lock is not None:
                with lock:
                    current_state = inst.state
            else:
                current_state = inst.state
        except Exception as e:
            logger.debug(f"generating signal unreliable (instance {_name!r}): {e}")
            return True
        if current_state in ACTIVE_STATES:
            return True
    return False


def build_stream_update_from_pool(
    pool: AgentPool,
    instance_name: str,
    responses: Optional[List[Message]] = None,
    force_full: bool = False,
) -> Optional[Dict[str, Any]]:
    """Build a lightweight streaming delta directly from the pool.

    Replaces build_stream_update() which read from session['history']. Only
    serializes the changing response messages - history is already on the client.

    Includes sub_agents, current_model, and telemetry fields to match the frontend expected output format.

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Name of the primary instance for this stream.
        responses: Current partial response messages from the engine.
        force_full: If True, serialize all instances with full state (streaming=False)
            to recover from sync gaps. Used periodically (~every 100 ticks) to ensure
            any missed partial messages are recovered.

    Returns:
        Dictionary with streaming delta, or None if instance not found.

    Example:
        for messages in run_agent_in_pool(pool, "Maine"):
            delta = build_stream_update_from_pool(pool, "Maine", messages)
            await websocket.send(json.dumps(delta))
    """
    instance = pool.get_instance(instance_name)
    if instance is None:
        return None

    # Get active working set for token stats (single snapshot)
    with instance._compression_lock:
        conv_snapshot = list(instance.conversation)
        stream_resp_snapshot = list(instance._streaming_responses) if instance._streaming_responses else None

    # Fix B: key token-stats caching on STABLE conversation identity only.
    # The version uses (msg_count, id_of_last_msg, streaming_response_COUNT) — deliberately
    # NOT the growing content length. During a turn's streaming the committed conversation
    # is unchanged, so h_stats (stats over the full stable history) can be cached and reused
    # across ticks instead of recomputing two full get_history_stats() passes per tick
    # (the O(N)-per-tick cost that made streaming latency grow with turn count).
    current_version = (
        len(conv_snapshot),
        _msg_fingerprint(conv_snapshot[-1]) if conv_snapshot else None,
        len(stream_resp_snapshot) if stream_resp_snapshot else 0,
    )

    # Thread-safe read of cached token stats and last version via CacheManager.
    # The version lives in the DEDICATED token-stats store: this reader builds a 3-tuple
    # key (no stream_content_len) while _serialize_instances_incremental stores 4-tuples
    # in stream_versions — comparing across the two arities was a permanent cache miss.
    with _cache_mgr._lock:
        cached_stats = _cache_mgr.stream_token_stats.get(instance_name)
        last_version = _cache_mgr.stream_token_stats_versions.get(instance_name)

    if cached_stats is not None and current_version == last_version:
        # Conversation unchanged — reuse the cached STABLE history stats (h_stats).
        h_stats = cached_stats[0]
        # Recompute ONLY the streaming partial (r_stats) fresh each tick so total_tokens
        # stays live as the partial grows. NOTE: the source is stream_resp_snapshot, NOT
        # the `responses` argument. `responses` is the RUN-SCOPED accumulator
        # (engine/core.py:1692, extended at :2412 every turn, cleared only on the
        # force-compression paths :2321 / compression_exec.py:324) — tokenizing it
        # re-counts the whole run on every tick and double-counts messages that are
        # already in conv_snapshot. stream_resp_snapshot is the true in-flight partial,
        # already snapshotted at :559 under the same lock.
        r_stats = _calc_stream_r_stats(stream_resp_snapshot)
    else:
        # Lazy import to avoid a module-level circular dependency: streaming.py
        # imports build_stream_update_from_pool from this module (state_builder).
        from agent_cascade.api_integration_pkg.streaming import _calc_stream_token_stats
        h_stats, r_stats = _calc_stream_token_stats(
            pool,
            instance_name,
            conv_snapshot,
            stream_resp_snapshot,
            responses,
            current_version,
        )

    schema_tokens = _instance_tool_schema_tokens(pool, instance)

    # Get max tokens via module-level helper (avoids creating ExecutionEngine instance)
    max_tokens = _get_max_tokens_for_instance(pool, instance)

    # Build active stack
    active_stack = _build_active_stack(pool)

    # Build ALL instances snapshot with incremental serialization (Fix #3)
    all_instances = _serialize_instances_incremental(
        pool,
        instance_name,
        force_full,
    )

    # Get current model and telemetry via shared helpers
    current_model = _get_current_model(pool, instance)
    telemetry_data = _safe_get_telemetry(pool, instance_name)

    # NOTE: pending approvals are intentionally NOT computed/included in stream updates.
    # See the return-dict comment below for why the 'approvals' field is omitted here.

    # Extract pool settings for frontend sync (ALL non-cosmetic persistent settings)
    pool_settings = build_pool_settings_snapshot(pool)

    return {
        'agent_instances': all_instances,
        'active_stack': active_stack,
        # Intentionally NO 'approvals' key here. Approvals are delivered exclusively via
        # the dedicated {'type':'approvals'} WS message broadcast by _approval_loop; a
        # stream tick built before an approval is registered would carry a stale [] and,
        # if included, clobber live approval state on the client (banner disappears).
        # Session-level "is anything generating?" signal for the GLOBAL client latch — must
        # NOT be the named instance's bit (see _pool_has_active_instance). The active
        # streaming loop runs while some instance is RUNNING (so this stays True and the
        # client latch stays latched). request_state (tab click) and the periodic force_full
        # can also build a frame for an IDLE cross-tab instance or a new sub-agent, or for a
        # SLEEPING root — under any of those, if NOTHING is active the old hardcoded True
        # (and a naive per-instance read) falsely locked New Session / Refresh Soul.
        'generating': _pool_has_active_instance(pool),
        'total_tokens': h_stats['tokens'] + r_stats['tokens'] + schema_tokens,
        'total_words': h_stats['words'] + r_stats['words'],
        'max_tokens': max_tokens,
        'current_model': current_model,
        'telemetry': telemetry_data,
        'stopped': pool.stopped,
        'paused': pool.is_paused(),  # Pause state for frontend "Paused" indicator
        'pool_settings': pool_settings,
    }


def _find_user_message_insertion_point(conversation: list) -> int:
    """Find the correct insertion point for a user message in the conversation.

    Scans backwards from the end of the conversation to find a safe insertion point
    that doesn't split tool call/response pairs. Supports both legacy function_call
    format (OpenAI <2023-07-06 API) and modern tool_calls array format.

    Args:
        conversation: List of message dicts or Message objects.

    Returns:
        Index where a new user message should be inserted (0 to len(conversation)).
        Returns len(conversation) if appending at the end is safe.
    """
    if not conversation:
        return 0

    # Scan backwards from the end
    i = len(conversation) - 1
    while i >= 0:
        msg = conversation[i]
        # Extract role safely (handle both dict and object types)
        if isinstance(msg, dict):
            role = msg.get('role', '').lower()
        else:
            role = getattr(msg, 'role', '').lower()

        if role == 'user':
            # Found a user message — safe to insert before it
            return i
        elif role == 'assistant':
            # Check if this assistant message has pending tool calls
            # Support both legacy function_call and modern tool_calls formats
            if isinstance(msg, dict):
                func_call = msg.get('function_call')
                tool_calls = msg.get('tool_calls', [])
            else:
                func_call = getattr(msg, 'function_call', None)
                tool_calls = getattr(msg, 'tool_calls', [])

            # Check for legacy function_call format
            if func_call is not None:
                # Assistant made a function call — need to find matching response
                # Don't insert before this message
                i -= 1
                continue

            # Check for modern tool_calls array format
            if tool_calls and isinstance(tool_calls, list) and len(tool_calls) > 0:
                # Assistant made tool calls — need to find matching responses
                # Don't insert before this message
                i -= 1
                continue

            # No pending tool calls — safe to insert before this assistant message
            return i
        elif role == 'function' or role == 'tool':
            # This is a function/tool response — continue scanning backwards
            # to find where the original tool call was made
            i -= 1
            continue
        else:
            # Unknown role type — safe to insert before it
            return i

    # If we get here, all messages are part of tool call chains
    # Insert at the beginning
    return 0


def _safe_tail_start_index(msgs: list) -> int:
    """Index of the first message to include in a delta tail (R6-safe).

    Walks backwards from the end over tool/function responses and assistant
    messages carrying tool_calls/function_call, stopping at the start of the
    last tool-call chain (`boundary`) or just after a plain user/assistant
    message. The desired cut `c = len(msgs) - TAIL_COMMITTED` is safe only if it
    does not fall strictly INSIDE the last tool chain, i.e. only when
    `c <= boundary`. Otherwise we must widen the tail to include the whole
    chain (`start_idx = boundary`) so no call/response pair is split.

    Returns 0 (full send) when the entire conversation is one unbroken chain,
    or when there is nothing to cut (len <= TAIL_COMMITTED).

    NOTE: this is intentionally NOT ``_find_user_message_insertion_point`` — that
    helper stops at the first *user* message, which can sit inside the last
    tool-call chain and would split a call/response pair.
    """
    if TAIL_COMMITTED <= 0:
        return 0  # misconfig: always send full
    if not msgs or len(msgs) <= TAIL_COMMITTED:
        return 0  # guard: never a negative start_idx
    i = len(msgs) - 1
    while i >= 0:
        msg = msgs[i]
        role = (msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '') or '').lower()
        if role in ('tool', 'function'):
            i -= 1  # tool response: walk to its call
            continue
        if role == 'assistant':
            fc = msg.get('function_call') if isinstance(msg, dict) else getattr(msg, 'function_call', None)
            tc = msg.get('tool_calls') if isinstance(msg, dict) else getattr(msg, 'tool_calls', None)
            if (fc is not None) or (isinstance(tc, list) and len(tc) > 0):
                i -= 1  # assistant with calls: part of the chain
                continue
        break  # user / plain assistant / unknown: safe stop
    boundary = i + 1  # first index of last tool chain (or after a safe msg)
    c = len(msgs) - TAIL_COMMITTED  # desired cut (tail of exactly T committed msgs)
    return c if c <= boundary else boundary  # never cut inside the chain


def serialize_message(
    msg: Any,
    index: Optional[int] = None,
    for_ui: bool = True,
    use_cache: bool = True,
) -> dict:
    """Serialize a Message object or dict to a JSON-serializable dict.

    Handles Message objects (Pydantic or dataclass), raw dicts, and any object
    with role/content attributes.

    Features:
      - UI cache via instance-attached _ui_cache attribute
      - Content list normalization for multimodal messages (text, image, audio, video, file)
      - Large content truncation at 100K characters when for_ui=True
      - function_call normalization (handles objects with .name/.arguments attributes)
      - None value stripping and internal cache key cleanup (_tokens/_words)
      - Extra field extraction (tool_success from extra dict)

    Args:
        msg: A Message object, dict, or any object with role/content attributes.
        index: Optional message index for UI ordering.
        for_ui: If True (default), truncate large content at 100K chars and use
            the serialization cache. Set to False when serializing for agent
            reasoning pipelines where full fidelity is needed.
        use_cache: If True (default), use the instance-attached UI serialization
            cache (_ui_cache attribute on the message object). Set to False for
            short-lived objects (e.g., streaming partials) that should not be cached.

    Returns:
        JSON-serializable dictionary.
    """
    # M1: Look up in CacheManager/instance (_get_ui_cache) instead of mutating input.
    # Cache stores truncated UI versions — only use when for_ui=True AND use_cache=True.
    # Instance-attached caching prevents id() recycling bugs when objects are GC'd.
    cached = None
    if use_cache and for_ui:
        cached = _get_ui_cache(msg)
    if cached is not None and for_ui:
        res = dict(cached)  # Copy to avoid mutating the cache entry
        # Strip internal keys that might leak from stale cache data
        res.pop('_tokens', None)
        res.pop('_words', None)
        res.pop('_ui_cache', None)
        # Also strip any None values (defensive against old code versions)
        for key in list(res.keys()):
            if res[key] is None:
                del res[key]
        if index is not None:
            res['index'] = index
        return res

    if hasattr(msg, 'model_dump'):
        d = msg.model_dump()
    elif isinstance(msg, dict):
        d = dict(msg)
    else:
        d = {}
        # reasoning_blocks: provider encrypted-reasoning blobs (opaque). Must be preserved here
        # for parity with the model_dump() path above — silently dropping it would break the
        # multi-turn echo. It is NOT char-counted by _get_msg_reasoning (opaque, billed by the
        # provider as reasoning tokens, not visible text) and NOT added to the streaming-dedup
        # fingerprint (it does not change mid-stream).
        # thought_signature: Gemini per-tool-call signature — same class as reasoning_blocks here
        # (opaque, not char-counted, not in the dedup fingerprint); preserve for parity (BUG_0543).
        for k in ['role', 'content', 'name', 'function_call', 'reasoning_content', 'reasoning_blocks', 'thought_signature']:
            val = getattr(msg, k, None)
            if val is not None:
                d[k] = val

    # Normalize content to string (handles multimodal message lists)
    content = d.get('content', '')
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                if 'text' in item:
                    parts.append(item['text'])
                elif 'image' in item:
                    cap = item.get('caption')
                    if cap:
                        parts.append(f"![image]({item['image']})\nCaption: {cap}")
                    else:
                        parts.append(f"![image]({item['image']})")
                elif 'audio' in item:
                    cap = item.get('caption')
                    if cap:
                        parts.append(f"![audio]({item['audio']})\nCaption: {cap}")
                    else:
                        parts.append(f"![audio]({item['audio']})")
                elif 'video' in item:
                    cap = item.get('caption')
                    if cap:
                        parts.append(f"![video]({item['video']})\nCaption: {cap}")
                    else:
                        parts.append(f"![video]({item['video']})")
                elif 'file' in item:
                    parts.append(f"[File: {item['file']}]")
            elif isinstance(item, str):
                parts.append(item)
            elif hasattr(item, 'text') and item.text:
                parts.append(item.text)
            elif hasattr(item, 'image') and item.image:
                cap = getattr(item, 'caption', None)
                if cap:
                    parts.append(f"![image]({item.image})\nCaption: {cap}")
                else:
                    parts.append(f"![image]({item.image})")
            elif hasattr(item, 'audio') and item.audio:
                cap = getattr(item, 'caption', None)
                if cap:
                    parts.append(f"![audio]({item.audio})\nCaption: {cap}")
                else:
                    parts.append(f"![audio]({item.audio})")
            elif hasattr(item, 'video') and item.video:
                cap = getattr(item, 'caption', None)
                if cap:
                    parts.append(f"![video]({item.video})\nCaption: {cap}")
                else:
                    parts.append(f"![video]({item.video})")
            elif hasattr(item, 'file') and item.file:
                parts.append(f"[File: {item.file}]")
        content = '\n'.join(parts)

    # Keep content intact — frontend handles truncation via renderToolResult()
    # Stringify non-str content so bare numbers (0,42,3.14,-7) render instead of blank (BUG_0204).
    d['content'] = '' if content is None else (content if isinstance(content, str) else str(content))

    # Normalize function_call (handles objects with .name/.arguments attributes)
    fc = d.get('function_call')
    if fc:
        if hasattr(fc, 'name'):
            d['function_call'] = {'name': fc.name, 'arguments': fc.arguments}
        # else: not an object with .name — keep as-is (should already be a dict)
    else:
        d.pop('function_call', None)

    # Strip None values and internal fields
    for key in list(d.keys()):
        if d[key] is None:
            del d[key]

    # FIX3 (internal cache keys leak): Remove _tokens/_words injected by get_history_stats
    # so they don't serialize to the frontend.
    d.pop('_tokens', None)
    d.pop('_words', None)

    # Surface the UI-only completion timestamp. It is a declared Message field excluded
    # from model_dump (never leaks to LLMs), so read it from the object/dict directly.
    ts_val = getattr(msg, 'ts', None) if not isinstance(msg, dict) else msg.get('ts')
    if ts_val is not None:
        d['ts'] = float(ts_val)

    # Extract tool_success from extra before stripping — frontend needs it for isToolFailure()
    if 'extra' in d and isinstance(d['extra'], dict):
        ts = d['extra'].get('tool_success')
        if ts is not None:
            d['tool_success'] = bool(ts)

    d.pop('extra', None)

    # M1: Store directly on message instance (_store_ui_cache), never mutate input dict.
    # Only cache for persistent history messages (skip index=0 latest turn messages).
    # Instance-attached caching eliminates memory-address recycling collisions.
    if use_cache and for_ui and index is not None and index > 0:
        _store_ui_cache(msg, d)

    if index is not None:
        d['index'] = index

    return d


def _check_is_waiting(pool: AgentPool, instance_name: str) -> bool:
    """Check if an agent is waiting for an API slot (with defensive error handling)."""
    try:
        api_router = getattr(pool, 'api_router', None)
        if api_router and callable(getattr(api_router, 'is_waiting', None)):
            return api_router.is_waiting(instance_name)
    except Exception as e:
        logger.debug(f"is_waiting check failed for {instance_name}: {e}")
    return False


def _streaming_fingerprint(msg, idx):
    """Return the 5-tuple dedup fingerprint for a (possibly partial) message.

    Uniform shape across committed and streaming messages so set membership is
    consistent: (content, reasoning, func_call, name, id_part). Access works for BOTH
    dict and object messages (mirrors the streaming loop's isinstance/getattr pattern).

    ``id_part`` disambiguates PARALLEL tool-call messages that would otherwise collide on
    (content='', reasoning='', str(function_call), name=None): it is extra.function_id when
    present, else the batch index ``idx`` — ANY falsy function_id (absent, empty string, or
    None) falls back to ``idx``, and index 0 must never be used as an id (hence the truthy
    ``or idx``), else None for non-tool messages. Because both the seed loop and the
    streaming append loop use this SAME shape, set membership stays correct and lengths
    never mix.
    """
    if isinstance(msg, dict):
        content = msg.get(CONTENT, '') or ''
        reasoning = msg.get(REASONING_CONTENT, '') or ''
        func_call = str(msg.get('function_call'))
        name = msg.get(NAME)
        extra = msg.get('extra')
    else:
        content = getattr(msg, CONTENT, '') or ''
        reasoning = getattr(msg, REASONING_CONTENT, '') or ''
        func_call = str(getattr(msg, 'function_call', None))
        name = getattr(msg, NAME, None)
        extra = getattr(msg, 'extra', None)

    if func_call != 'None':
        id_part = (extra or {}).get('function_id') or idx
    else:
        id_part = None
    return (content, reasoning, func_call, name, id_part)


def _is_stale_prefix_of_serialized(
    stream_content: str,
    stream_reasoning: str,
    serialized_msgs: List[dict],
    is_tool_call: bool = False,
) -> bool:
    """Return True if a streaming partial is a STALE version of the LAST serialized assistant.

    A stale partial is one whose (content, reasoning) are prefixes of (or equal to) the LAST
    serialized assistant message's (content, reasoning) — i.e. that committed message already
    CONTAINS everything the in-flight partial has. This happens during the commit-race window:
    core.py Phase 4 commits the final message to conversation, then clears _streaming_responses
    non-atomically, so a concurrent serialization can see BOTH the just-committed final AND a
    stale in-flight prefix partial captured a few tokens earlier. Exact-fingerprint dedup misses
    it (the stale partial is shorter), so without this guard it would be appended as a
    near-duplicate second assistant message -> "broken chunks" on the frontend.

    HARDENED to eliminate false positives (independent review):
      * LAST-ONLY: we compare ONLY against the last serialized assistant message — the current
        turn's just-committed final, which is the only message that can be a stale version of an
        in-flight partial. An OLDER committed answer can never be a "stale" version of a fresh
        turn's partial, so comparing against it would risk suppressing legitimate growth.
      * NO universal-prefix matching: for each field that is EMPTY on the partial side, the
        committed message must ALSO be empty in that field. Previously an empty stream_reasoning
        matched ANY committed reasoning (and vice-versa), so a new turn with empty reasoning
        could be wrongly "subsumed" by an old answer that HAS reasoning.

    SAFETY (must not break legitimate streaming growth): during NORMAL active streaming the
    current turn's in-flight message is NOT yet committed, so the last serialized assistant is
    from an OLDER turn (or absent) and does not contain the fresh partial -> it is never
    "subsumed" and still gets appended. Proven by test_normal_growth_not_suppressed and
    test_new_turn_partial_prefixing_older_answer_not_suppressed.

    TOOL-CALL EXEMPTION: this guard applies ONLY to text/reasoning partials. A tool-call message
    (``stream_func_call is not None``) is NEVER treated as a stale prefix — its content is '' and
    it is identified by function_call, so an empty-content "prefix" match against the last
    serialized assistant would wrongly drop every parallel tool bubble after the first (the
    reported UI freeze). Tool-call dedup is handled by the id-aware fingerprint instead.
    """
    sc = stream_content or ''
    sr = stream_reasoning or ''

    # This guard exists ONLY for TEXT/REASONING partials: it catches a stale text prefix that is
    # already contained in the last committed assistant message. It must NEVER apply to tool-call
    # messages — those have content=='' and are identified by function_call, so an empty-content
    # "prefix" match against a prior (tool or text) assistant would wrongly drop every parallel
    # tool bubble after the first (the reported UI freeze). If the in-flight partial carries a
    # function_call it is a tool-call message, not a stale text prefix -> not stale.
    if is_tool_call:
        return False

    # Find the LAST serialized assistant message with string content — the only candidate that
    # can be a stale version of the in-flight partial. Nothing (or no assistant) -> not stale.
    last_assistant: Optional[dict] = None
    for m in serialized_msgs:
        if not isinstance(m, dict):
            continue
        if (m.get(ROLE) or '').lower() != ASSISTANT:
            continue
        mc = m.get(CONTENT)
        # Only consider messages whose content is a plain string. serialize_message normally
        # normalizes multimodal list content to a string, but guard defensively so a non-string
        # (e.g. raw multimodal list) can never trigger an AttributeError in the prefix checks.
        if isinstance(mc, str):
            last_assistant = m
    if last_assistant is None:
        return False

    mc = last_assistant.get(CONTENT)
    mr = last_assistant.get(REASONING_CONTENT)
    # Content must be a plain string to prefix-compare; reasoning is treated as '' when not a
    # string (a non-string committed reasoning can never subsume the partial).
    if not isinstance(mc, str):
        return False
    mr = mr if isinstance(mr, str) else ''

    # A field that is EMPTY on the partial side requires the committed message to be empty in
    # that same field — no universal-prefix matching. This is what stops an empty-reasoning new
    # turn from being suppressed by an old answer that has reasoning.
    if sc == '':
        content_ok = (mc == '')
    else:
        content_ok = mc.startswith(sc)

    if sr == '':
        reasoning_ok = (mr == '')
    else:
        reasoning_ok = mr.startswith(sr)

    return content_ok and reasoning_ok


def _prefix_cache_lookup(name: str, prefix_key: tuple, cut_point: int):
    """Return the cached committed-prefix entry for *name*, or None on a miss.

    A HIT requires BOTH the prefix identity key (history_count, last_msg_fingerprint) AND the
    cut point to match — if either changed since the entry was built the prefix must be rebuilt.
    The caller MUST hold ``_cache_mgr._lock`` (RLock).
    """
    entry = _cache_mgr.prefix_cache.get(name)
    if entry is not None and entry['prefix_key'] == prefix_key and entry['cut_point'] == cut_point:
        return entry
    return None


def _prefix_cache_store(name: str, prefix_key: tuple, cut_point: int, committed_serialized: list,
                        committed_fps: set) -> None:
    """Store/replace the committed-range cache entry for *name* (FIFO-evict on overflow).

    Caches the SERIALIZED form of the stable committed range ``msgs[cut_point:]`` (the "committed
    tail" — which is the ENTIRE history when start_idx==0, i.e. an unbroken tool chain) PLUS its
    fingerprints. The committed conversation is unchanged within a turn, so on every subsequent
    frame of that turn (a HIT) we reuse ``committed_serialized`` verbatim and re-serialize ONLY the
    growing streaming partials — converting both per-frame O(n) terms (the serialize loop AND the
    fingerprint seed loop) to O(1) + O(streaming).

    The wire format is unchanged: a delta frame still sends exactly ``msgs[cut_point:]`` (same as
    before); we just compute it in O(1) on a HIT instead of O(n).

    The caller MUST hold ``_cache_mgr._lock``. Re-inserting an existing key moves it to the MRU
    position; a new key evicts the oldest when the cache is at capacity, bounding memory across many
    instances.
    """
    if name in _cache_mgr.prefix_cache:
        del _cache_mgr.prefix_cache[name]
    while len(_cache_mgr.prefix_cache) >= _PREFIX_CACHE_MAXSIZE:
        oldest_key = next(iter(_cache_mgr.prefix_cache))
        del _cache_mgr.prefix_cache[oldest_key]
    _cache_mgr.prefix_cache[name] = {
        'prefix_key': prefix_key,
        'cut_point': cut_point,
        'committed_serialized': committed_serialized,
        'committed_fps': committed_fps,
    }


def _kv_capable(inst) -> bool:
    """Per-instance KV capability for the manual Save/Load buttons.

    Thin, lock-safe, never-raises predicate: reflects the per-endpoint ``state_save_enabled``
    capability flag ONLY — deliberately NOT gated on the global ``state_kv_save_enabled``
    automatic-checkpoint toggle (which is off in the live deployment). An instance that
    has never allocated an endpoint (``_last_endpoint_config`` is None) is simply not capable.
    """
    try:
        from agent_cascade.state_ops import is_state_save_capable
        with inst._state_lock:
            cfg = inst._last_endpoint_config
        return is_state_save_capable(cfg)  # already isinstance-checks and returns bool
    except Exception:
        return False


def _serialize_instance(
    inst: AgentInstance,
    pool: AgentPool,
    include_messages: bool = False,
    streaming: bool = False,
    streaming_responses: Optional[List[Message]] = None,
    all_instances: Optional[Dict[str, Any]] = None,
    force_non_partial: bool = False,
) -> dict:
    """Serialize an AgentInstance for UI state display.

    When *include_messages* is True, the full conversation (or just the tail
    during streaming) is appended to the result dict along with token stats
    and max_tokens — matching the legacy API server path.

    The CULLED LLM working set is sent (not the full raw log). The raw pre-marker log can be
    huge (slow to serialize to the browser) and is intentionally NOT shipped; it stays in
    memory for persistence and is recoverable from the L2 spine archive. No tail optimization
    is applied to the culled set — the client merges partials correctly so there is no risk of
    losing early context during streaming.

    Streaming UI Content Update Fix (Step 3): When streaming_responses is provided,
    append partial LLM content after persisted messages with fingerprint-based dedup.
    Fingerprint includes (content, reasoning_content, function_call, name) to prevent
    duplicates when messages committed in Phase 4 also appear in _streaming_responses.
    """
    # FIX 3: Thread-safe state read - snapshot state under lock before building result dict
    with inst._state_lock:
        current_state = inst.state  # Snapshot under lock

    # A HELD agent is not actively streaming: a per-instance halt (is_instance_halted) OR a
    # global pool pause both mean "parked at a clean boundary". `active` drives the frontend's
    # per-agent panel indicator, so both must drop it. `is_halted` itself stays strictly
    # per-instance — global pause is a separate signal (is-instance-halted-is-per-instance-only).
    is_halted = pool.is_instance_halted(inst.instance_name)
    is_paused = bool(pool.is_paused())

    result = {
        'instance_name': inst.instance_name,
        'agent_class': inst.agent_class,
        'active': (current_state == AgentState.RUNNING) and not (is_halted or is_paused),  # Maps to frontend's agentData.active (derived from state, halt/pause-aware)
        'agent_state':
            current_state.name,  # Send actual state name for activity indicator (RUNNING, SLEEPING, IDLE, etc.)
        'is_halted': is_halted,
        'parent_instance': inst.parent_instance,
        'has_queued_messages': pool.has_messages(inst.instance_name),
        'queued_messages': pool.get_queue_messages(inst.instance_name) if pool else [],
        # Include is_waiting so ActivityBar can show "Waiting for API slot..."
        'is_waiting': _check_is_waiting(pool, inst.instance_name),
        # KV manual-save capability for the Save/Load buttons (capability only —
        # deliberately NOT gated on the state_kv_save_enabled automatic-checkpoint toggle).
        'kv_state_capable': _kv_capable(inst),
    }
    if settings.ENABLE_STACK_SWAP:
        result['display_name'] = display_label(inst, all_instances or dict(pool.instances))

    if not include_messages:
        return result

    # ── Serialise messages ───────────────────────────────────────────────
    # Ship the culled LLM working set, not the raw log (raw log can be huge — slow UI load).
    # Downstream delta/tail/fingerprint/prefix-cache all operate on this culled set: its tail
    # IS the active region, and the cache key (original_history_count = culled length) stays
    # stable within a turn. Slicing without spine_toc matches _calc_token_stats.
    with inst._compression_lock:
        culled_snapshot = pool.slice_history_for_llm(list(inst.conversation))
        # Read streaming_responses under compression lock for thread safety
        # Use passed parameter if provided, otherwise read from instance (fallback for callers not passing it)
        stream_responses = list(inst._streaming_responses) if streaming and streaming_responses is None and len(
            inst._streaming_responses) > 0 else streaming_responses

    msgs = culled_snapshot
    original_history_count = len(msgs)

    # Delta streaming (AGENT_CASCADE_STREAM_DELTA=1): on partial frames send only a
    # safe tail instead of the full history. force_full / connect-time frames stay full.
    # CRITICAL: only apply when there ARE streaming responses — a frame with no active
    # stream is non-partial (is_partial=False), and the frontend would replace the entire
    # message list with just the tail, losing all prefix messages.
    use_delta = (
        STREAM_DELTA_ENABLED  # feature flag (env var, default OFF)
        and streaming  # not a force_full / connect-time frame
        and original_history_count > 0  # something to cut
        and len(stream_responses or []) > 0  # CRITICAL: only partial frames get a tail;
        # a non-partial frame with just a tail would
        # make the frontend replace ALL history
    )
    start_idx = _safe_tail_start_index(msgs) if use_delta else 0

    # ── Committed-prefix cache (delta-mode only) ───────────────────────────
    # The committed conversation is STABLE within a turn — it only changes when Phase 4
    # commits a new message (turn boundary) or compression shrinks it. During a turn's
    # streaming, only `_streaming_responses` grows. So the committed prefix
    # (`msgs[0:start_idx]`) can be serialized ONCE per turn and reused verbatim across all
    # frames of that turn; each frame then re-serializes ONLY the growing tail
    # (`msgs[start_idx:]`, bounded by TAIL_COMMITTED / the last tool chain) + appends the
    # streaming partials. This converts the per-frame O(n) full-history serialization (the
    # dominant cost for tool-chain conversations, where start_idx==0 forces a full send) into
    # O(tail), freeing the engine thread so the LLM generator no longer idles each frame.
    #
    # Invariants preserved (see plan "Critical invariants"):
    #   * DEDUP: `existing_fingerprints` is seeded from prefix_fps ∪ tail_fps — the SAME set
    #     the no-cache path builds by walking all of serialized_msgs. A streaming partial that
    #     matches a PREFIX message (not just the tail) is still deduped.
    #   * ABSOLUTE INDICES: the prefix is serialized with absolute indices [0:start_idx]; the
    #     tail continues from start_idx. Nothing is renumbered.
    #   * STALE-PREFIX GUARD: `_is_stale_prefix_of_serialized` receives the FULL
    #     `serialized_msgs` (prefix + tail) so its "last serialized assistant" scan is correct.
    # The cache is BYPASSED for force_full / connect-time frames (use_delta False → full send)
    # and on prefix_shrink (a forced full frame); a rebuild happens automatically on the next
    # partial frame because the identity key (history_count, last_msg_fingerprint) changes.
    # Committed-range cache (Phase 1 fix for todo.md #137): the committed conversation is STABLE
    # within a turn — only `_streaming_responses` grows. So the serialized form of the committed
    # range `msgs[start_idx:]` (the ENTIRE history when start_idx==0, i.e. an unbroken tool chain)
    # is computed ONCE per turn and reused verbatim across all frames; each frame re-serializes ONLY
    # the growing streaming partials. This converts BOTH per-frame O(n) terms — the serialize loop
    # AND the fingerprint seed loop — to O(1) + O(streaming). The wire format is unchanged (a delta
    # frame still sends exactly `msgs[start_idx:]`); we just compute it in O(1) on a HIT.
    committed_fps: set = set()
    if use_delta:
        prefix_key = (original_history_count, _msg_fingerprint(msgs[-1]) if msgs else None)
        with _cache_mgr._lock:
            cached_entry = _prefix_cache_lookup(inst.instance_name, prefix_key, start_idx)
        if cached_entry is not None:
            # HIT: reuse the committed range verbatim (O(1) list copy); do NOT re-serialize it.
            serialized_msgs = list(cached_entry['committed_serialized'])
            committed_fps = set(cached_entry['committed_fps'])
        else:
            # MISS: serialize the committed range once (same work as today's delta frame) and cache
            # it + its fingerprints. Amortized to once per turn instead of once per frame.
            serialized_msgs = [serialize_message(m, i) for i, m in enumerate(msgs[start_idx:], start=start_idx)]
            with _cache_mgr._lock:
                committed_fps = {
                    fp
                    for fp in (_streaming_fingerprint(sm, j) for j, sm in enumerate(serialized_msgs))
                    if fp != ('', '', 'None', None, None)
                }
                # Store a COPY: the streaming loop below appends partials to `serialized_msgs`, and
                # we must not bake frame N's partial into the cached entry reused by frames N+1..end.
                _prefix_cache_store(inst.instance_name, prefix_key, start_idx, list(serialized_msgs), committed_fps)
    else:
        # NOTE: absolute indices! The frontend's merge is purely positional via
        # `history_count - messages.length`, so a tail frame's first message must carry
        # `index == start_idx`. Passing relative indices would silently break the splice
        # AND change what serialize_message caches (it only caches index > 0).
        serialized_msgs = [serialize_message(m, i) for i, m in enumerate(msgs[start_idx:], start=start_idx)]

    # Set is_partial=True when there are active streaming responses so the frontend uses
    # the partial merge path (smart splice with history_count), which properly handles
    # growing content with same message count and avoids stale reference bugs.
    # EXCEPTION (compression shrink): when the frame was forced full because the
    # conversation SHRANK (prefix_shrank) or a force_full refresh fired, the client no
    # longer holds a valid prefix — it must wholesale-replace, not splice. Force
    # is_partial=False in that case so the trimmed history actually paints mid-turn
    # instead of being discarded by the client's count-delta stale guard.
    result['is_partial'] = (len(stream_responses or []) > 0) and not force_non_partial

    # ── Streaming UI Content Update Fix: Append partial LLM content ────────
    num_streaming = 0
    if stream_responses and len(stream_responses) > 0:
        # Dedup invariant (delta mode): `existing_fingerprints` is built from the TAIL only,
        # not the full history. A streaming partial whose fingerprint matches a message in the
        # PREFIX would therefore no longer be deduped and could be appended as a duplicate.
        # This cannot happen: `_streaming_responses` holds only the CURRENT turn's in-flight
        # messages, and that turn's assistant message is by definition the last committed
        # message — always inside the tail (TAIL_COMMITTED >= 1). Do NOT "optimize" the tail
        # to exclude the last committed message; doing so would break this dedup guarantee.
        #
        # Fingerprint shape: a UNIFORM 5-tuple (content, reasoning, func_call, name, id_part)
        # built by _streaming_fingerprint identically for BOTH the committed-tail seed loop
        # below AND the streaming append loop. The 5th element `id_part` disambiguates PARALLEL
        # tool-call messages that would otherwise collide on (content='', reasoning='',
        # str(function_call), name=None): two calls to the same tool with equal/partial args
        # previously collapsed into one and the second was silently dropped (num_streaming
        # undercount -> UI freeze). id_part is extra.function_id when present, else the batch
        # index `j` (stable within one serialization pass — exactly where collisions occur),
        # else None. Because both loops use the SAME shape, set membership stays correct and
        # lengths never mix.
        # Seed the dedup set from the cached committed-range fingerprints (computed ONCE per turn
        # on a MISS; empty on a non-delta / force_full frame, where we re-walk below). This skips
        # the O(n) fingerprint walk of serialized_msgs on every frame — the dominant per-frame cost.
        # Coverage is identical to the no-cache path: committed_fps is built from exactly the same
        # messages (serialized_msgs before streaming partials are appended), so a streaming partial
        # matching ANY committed message (including one in an unbroken tool chain) is still deduped.
        existing_fingerprints = set(committed_fps)
        if not committed_fps:
            # Non-delta / force_full frame: no cache entry, walk the full range to build the seed.
            for j, msg in enumerate(serialized_msgs):
                fingerprint = _streaming_fingerprint(msg, j)
                if fingerprint != ('', '', 'None', None, None):
                    existing_fingerprints.add(fingerprint)

        # Append streaming responses that aren't already in serialized_msgs
        for j, stream_msg in enumerate(stream_responses):
            # Use absolute index relative to full history for streaming messages
            abs_index = original_history_count + j

            stream_content = stream_msg.get(CONTENT, '') if isinstance(stream_msg,
                                                                       dict) else getattr(stream_msg, CONTENT, '') or ''
            stream_reasoning = stream_msg.get(REASONING_CONTENT, '') if isinstance(
                stream_msg, dict) else getattr(stream_msg, REASONING_CONTENT, '') or ''
            is_tool_call = str(
                stream_msg.get('function_call') if isinstance(stream_msg, dict
                                                              ) else getattr(stream_msg, 'function_call', None)) != 'None'
            # id-aware 5-tuple fingerprint (see _streaming_fingerprint): extra.function_id for
            # tool-call messages, falling back to the batch index j so two identical same-tool
            # parallel calls still differ; None for non-tool messages. Must match the seed
            # loop's shape for set membership.
            fingerprint = _streaming_fingerprint(stream_msg, j)

            # Only append if not duplicate and has meaningful content.
            # Guard 2 (stale-prefix dedup): also skip a partial that is a STALE version of the
            # LAST serialized assistant message — i.e. the just-committed final already CONTAINS
            # everything this in-flight partial has (each non-empty field is a prefix, and each
            # empty field must be empty on both sides). This catches the commit-race duplicate
            # that exact-fingerprint dedup misses. It can NEVER suppress legitimate streaming
            # growth: a genuinely growing partial is not yet committed, so the last serialized
            # assistant (an older turn's final, or none) does not contain it.
            # Pass a BOOLEAN "is tool call" (not the str(...) value, whose 'None' string is
            # not Python None) so the guard can exempt tool-call messages without false-exempting
            # text partials.
            if fingerprint not in existing_fingerprints and fingerprint != ('', '', 'None', None, None) \
                    and not _is_stale_prefix_of_serialized(stream_content, stream_reasoning, serialized_msgs,
                                                          is_tool_call):
                # use_cache=False: streaming partials are short-lived deep copies whose
                # memory addresses get recycled by GC. Caching them by id() causes stale
                # hits when the next turn's copy lands at the same address (id collision).
                serialized_msgs.append(serialize_message(stream_msg, abs_index, use_cache=False))
                existing_fingerprints.add(fingerprint)
                num_streaming += 1

    # ── Token stats (Fix B: split stable history from streaming partial) ────
    # Cache key uses STABLE conversation identity only — deliberately NOT the growing
    # streaming content length. During a turn's streaming the committed conversation is
    # unchanged, so the expensive full-history stats are cached and reused across ticks
    # instead of recomputing get_history_stats() over the whole conversation per tick
    # (the O(N)-per-tick cost that made streaming latency grow with turn count).
    stream_resp_len = len(stream_responses) if stream_responses else 0
    # Hardening: include instance identity so two distinct instances that happen to share
    # (history_count, last_msg_fingerprint, stream_resp_len) never collide in the global token_stats cache.
    cache_key = (inst.instance_name, original_history_count, _msg_fingerprint(msgs[-1]) if msgs else None,
                 stream_resp_len)

    # Thread-safe check and read of the cached HISTORY-ONLY stats via CacheManager.
    # We cache get_history_stats(culled_snapshot) — the stable committed working set — NOT
    # the combined history+partial, so the value is identical across all ticks of a turn.
    # culled_snapshot is already the output of slice_history_for_llm, so re-slicing it would be
    # a wasted O(n) idempotent pass; pass it straight through.
    with _cache_mgr._lock:
        if cache_key not in _cache_mgr.token_stats:
            try:
                from agent_cascade.utils.utils import get_history_stats
                h_stats = get_history_stats(culled_snapshot)
            except Exception as e:
                logger.debug(f"Token stats calculation failed for {inst.instance_name} (using estimate): {e}")
                h_stats = {'tokens': len(culled_snapshot) * 4, 'words': 0}
            # BUG31 Fix #1: Evict oldest entry if cache is full (increased from 100 to 5000)
            if len(_cache_mgr.token_stats) >= _TOKEN_STATS_CACHE_MAXSIZE:
                oldest_key = next(iter(_cache_mgr.token_stats))
                del _cache_mgr.token_stats[oldest_key]
            _cache_mgr.token_stats[cache_key] = h_stats
        else:
            h_stats = _cache_mgr.token_stats[cache_key]

    # Recompute ONLY the streaming partial (r_stats) fresh each tick so total_tokens stays
    # live as the partial grows. Cheap/O(tail): touches only the small in-flight response,
    # never the full conversation. Added on top of the cached history stats.
    r_stats = _calc_stream_r_stats(stream_responses)
    schema_tokens = _instance_tool_schema_tokens(pool, inst)

    # Get max tokens via direct call to avoid staleness when endpoints change at runtime
    max_tokens = _get_max_tokens_for_instance(pool, inst)

    # BUG FIX: history_count must reflect the TOTAL length including unique streaming responses
    # so that startIdx = history_count - messages.length lands exactly on the first message
    # of the tail (or 0 if not partial).
    result.update({
        'messages': serialized_msgs,
        'history_count': original_history_count + num_streaming,
        'total_tokens': h_stats['tokens'] + r_stats['tokens'] + schema_tokens,
        'total_words': h_stats['words'] + r_stats['words'],
        'max_tokens': max_tokens,
    })

    return result


def _get_approvals(pool: AgentPool) -> list:
    """Get pending approvals from the operation manager (if available)."""
    if hasattr(pool, 'operation_manager') and pool.operation_manager:
        try:
            return pool.operation_manager.list_pending_approvals()
        except Exception as e:
            logger.debug(f"Failed to get pending approvals (non-critical): {e}")
    return []


def _safe_list_agent_classes(pool: AgentPool) -> list:
    """Verbatim agent-class registry keys (sorted) for UI selectors that must match the
    case-sensitive soul lookup exactly.

    Distinct from the ``agents`` list: that one carries display metadata whose ``name`` is
    the soul-frontmatter display name, NOT a lookup key. This mirrors the REST job/schedule
    validator (api_server._known_agent_classes), which validates against
    ``pool.list_agents()``, so dropdown contents and server-side validation agree on the
    same verbatim strings. Returns ``[]`` for a pool without ``list_agents`` or on error
    (fail-closed: the UI falls back to the ``(default)`` sentinel rather than offering
    unmatchable values).
    """
    try:
        return sorted(pool.list_agents()) if pool else []
    except Exception:  # noqa: BLE001 — cosmetic field, never break the whole state frame
        return []


def _build_agents_list(pool: AgentPool) -> list:
    """Build the agents list for UI display.

    Returns a list of agent metadata dictionaries that the frontend uses to
    show available agents and their capabilities. Built from pool.templates,
    the canonical source of agent definitions.

    Orchestrator is always placed at index 0 to match the handler's agent
    lookup order (api_server.py and ws_handlers.py).
    """
    # Collect all templates, ensuring orchestrator is first.
    # Snapshot under the pool lock if available: this may run in a worker thread
    # (build_state offloaded via run_in_executor) while refresh_agents()/load_agent()
    # mutate pool.templates concurrently. NOTE: no dedicated lock guards templates
    # today (see report); _pool_lock is the closest existing pool-level lock.
    _tpl_lock = getattr(pool, '_pool_lock', None)
    if _tpl_lock is not None:
        with _tpl_lock:
            template_items = list(pool.templates.items())
    else:
        template_items = list(pool.templates.items())
    if template_items:
        # Find orchestrator and move it to front
        orch_item = None
        non_orch_items = []
        for agent_class, template in template_items:
            if template is None:
                continue
            if agent_class.lower() == 'orchestrator':
                orch_item = (agent_class, template)
            else:
                non_orch_items.append((agent_class, template))
        if orch_item:
            template_items = [orch_item] + non_orch_items

    agents_list = []
    for idx, (agent_class, template) in enumerate(template_items):
        if template is None:
            continue
        try:
            agent_type = getattr(template, 'agent_type', 'orchestrator').lower()
            # Deferral-aware: build the toggleable universe via the single-source-of-truth
            # assembler so individual deferred MCP tools do NOT leak as per-agent checkboxes
            # (MCP discovery is dynamic via tool_search, not a per-agent toggle). disabled=set()
            # keeps currently-disabled core tools in the list (still toggleable); instance=None
            # -> no discovered tail. See engine/helpers.order_offered_tool_names.
            from agent_cascade.engine.helpers import order_offered_tool_names
            tools_list = order_offered_tool_names(getattr(template, 'function_map', {}), set())
            default_tools = getattr(template, 'default_tools', tools_list)
            agents_list.append({
                'name': getattr(template, 'name', f'Agent-{idx}'),
                'index': idx,
                'agent_type': agent_type,
                'description': getattr(template, 'description', ''),
                'tools': tools_list,
                'default_tools': default_tools,
            })
        except Exception as e:
            logger.debug(f"Failed to build agent info for template (skipping): {e}")
    return agents_list


def _apply_ui_config(
    pool: AgentPool,
    instance_name: str,
    ui_cfg: Dict[str, Any],
) -> None:
    """Apply sanitized UI configuration to the LLM for an agent instance.

    Sanitizes config values (floats/ints) and filters out non-LLM keys before
    applying them as a per-instance LLM config override (instance._generate_cfg_override).

    Per-instance overrides are merged into generate_cfg at call time in _execute_llm_call,
    so the shared template is never mutated.

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Name of the agent whose LLM config should be updated.
        ui_cfg: Raw UI configuration dictionary.
    """
    instance = pool.get_instance(instance_name)
    if instance is None:
        return

    template = pool.get_template(instance.agent_class)
    if not template or not hasattr(template, 'llm') or not template.llm:
        return

    # Sanitize numeric values
    floats = [
        'temperature', 'top_p', 'presence_penalty', 'frequency_penalty', 'repetition_penalty', 'repeat_penalty', 'min_p'
    ]
    ints = ['max_tokens', 'max_completion_tokens', 'top_k', 'seed', 'max_input_tokens', 'max_turns']

    sanitized = {}
    for k, v in ui_cfg.items():
        if k in floats and v is not None:
            try:
                sanitized[k] = float(v)
            except (ValueError, TypeError) as e:
                logger.debug(f"UI config float conversion failed for key '{k}': {e}")
        elif k in ints and v is not None:
            try:
                sanitized[k] = int(float(v))
            except (ValueError, TypeError) as e:
                logger.debug(f"UI config int conversion failed for key '{k}': {e}")
        else:
            sanitized[k] = v

    # Normalize repeat_penalty key variants for backend compatibility
    from agent_cascade.api_router import _normalize_repeat_penalty
    if 'repeat_penalty' in sanitized:
        _normalize_repeat_penalty(sanitized, 'repeat_penalty', sanitized['repeat_penalty'])

    # Normalize token key
    if 'maxTokens' in sanitized:
        sanitized['max_tokens'] = sanitized.pop('maxTokens')

    # Filter out non-LLM keys (keys that are for execution control, not LLM API)
    # NOTE: max_turns appears in both the ints list above (for sanitization) AND
    # here in NON_LLM_KEYS (to prevent it leaking to the LLM). This is intentional —
    # we sanitize it as an int but then strip it from LLM config; it goes to instance.max_turns.
    from agent_cascade.constants import NON_LLM_KEYS
    llm_safe = {k: v for k, v in sanitized.items() if k not in NON_LLM_KEYS}

    # Apply to instance override using deepcopy of generate_cfg, then store on instance.
    # This prevents multi-session interference AND avoids mutating the shared template.
    import copy as _copy
    llm_cfg_copy = _copy.deepcopy(template.llm.generate_cfg)
    llm_cfg_copy.update(llm_safe)

    # Remove max_input_tokens from override if user didn't explicitly set it in the UI.
    # Otherwise apply_ui_config copies the template's value into the override, which then
    # short-circuits _resolve_max_tokens() and prevents the API Router from being consulted.
    if 'max_input_tokens' not in llm_safe:
        llm_cfg_copy.pop('max_input_tokens', None)

    # Validate and normalize disabled_tools from the UI before storing in the override.
    # If the UI sent a dict (per-agent format like {"coder": [...]}), preserve it —
    # the centralized resolver at resolve_disabled_tools_for_agent() handles dict lookups.
    # If it was a flat list, validate tool names and store as list.
    from agent_cascade.tools.base import TOOL_REGISTRY
    from agent_cascade.utils.disabled_tools import normalize_disabled_tools, validate_tool_names

    if 'disabled_tools' in sanitized and sanitized['disabled_tools'] is not None:
        raw_dt = sanitized['disabled_tools']
        if isinstance(raw_dt, dict):
            # Preserve per-agent structure — the resolver handles dict lookups.
            # Validate each agent's tool list individually.
            validated_dict = {}
            from agent_cascade.constants import RUNTIME_REGISTERED_TOOLS
            known_tools = set(TOOL_REGISTRY.keys()) | RUNTIME_REGISTERED_TOOLS
            for agent_key, agent_tools in raw_dt.items():
                normalized = normalize_disabled_tools(agent_tools)
                validate_tool_names(normalized, known_tools=known_tools)
                # Store as list if it was a list/tuple, otherwise keep original format
                if isinstance(agent_tools, (list, tuple)):
                    validated_dict[agent_key] = list(normalized)
                else:
                    validated_dict[agent_key] = normalized
            llm_cfg_copy['disabled_tools'] = validated_dict
        else:
            normalized = normalize_disabled_tools(raw_dt)
            validate_tool_names(normalized, known_tools=set(TOOL_REGISTRY.keys()) | RUNTIME_REGISTERED_TOOLS)
            llm_cfg_copy['disabled_tools'] = list(normalized)  # Convert back to list for storage

    instance._generate_cfg_override = llm_cfg_copy

    # Apply max_turns to instance (extracted from NON_LLM_KEYS, applied separately)
    if 'max_turns' in ui_cfg:
        instance.max_turns = ui_cfg['max_turns']

    # auto_continue and enable_agent_budgeting now handled via config_handlers.py centralized handlers

    # Update agent_pool.llm_cfg under thread-safe lock
    # (pool is passed as a parameter to this function — no need to look it up)
    if hasattr(pool, 'llm_cfg'):
        try:
            with pool._execution._state_lock:  # Thread-safe write to shared config

                for _key in POOL_SETTINGS_TO_BROADCAST:
                    if _key in sanitized:
                        pool.llm_cfg[_key] = sanitized[_key]

        except AttributeError:
            # pool._execution or _state_lock doesn't exist — skip safely
            logger.debug('Execution engine not available for pool config update')
        except Exception as e:
            # Lock access should always work, but don't let it break generation
            logger.exception('Unexpected error updating pool.llm_cfg: %s', e)


def get_agent_state_from_pool(
    pool: AgentPool,
    instance_name: str,
) -> Optional[Dict[str, Any]]:
    """Get current state for any agent instance directly from the pool.

    Replaces get_agent_state() which had dual-track logic (root → session['history'],
    agent instance → pool.instance_state). In unified mode, everything comes from
    pool.instances[name].conversation.

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Name of the agent instance to query.

    Returns:
        Dictionary with instance state, or None if not found.
    """
    instance = pool.get_instance(instance_name)
    if instance is None:
        return None

    # Ship the culled LLM working set, not the full raw log (raw log can be huge — slow UI).
    # Read under lock for thread safety (single snapshot).
    with instance._compression_lock:
        culled = pool.slice_history_for_llm(instance.conversation)
        msg_list = [serialize_message(m) for m in culled]
        msg_count = len(msg_list)  # matches what we actually ship, not len(conversation)

    return {
        'instance_name': instance.instance_name,
        'agent_class': instance.agent_class,
        'messages': msg_list,
        'is_active': instance.is_running,
        'is_halted': pool.is_instance_halted(instance_name),
        'parent_instance': instance.parent_instance,
        'has_queued_messages': pool.has_messages(instance_name),
        'queued_messages': pool.get_queue_messages(instance_name) if pool else [],
        'compression_summary': instance.compression_summary,
        'message_count': msg_count,
        # KV manual-save capability for the Save/Load buttons (same helper/semantics as
        # _serialize_instance — kept identical to prevent the two-blocks drift trap).
        'kv_state_capable': _kv_capable(instance),
    }
