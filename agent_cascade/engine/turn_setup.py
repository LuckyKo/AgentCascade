"""Turn setup helpers for the execution engine (Phase 4 split).

``TurnSetupMixin`` owns turn-state restore, system-prompt refresh, working-set
cache management, and the setup-turn entry point. Method bodies are moved from
:mod:`agent_cascade.engine.core`; ``_setup_turn`` was split into the four
internal helpers below before the move.
"""

from __future__ import annotations

import os
import re
import hashlib
from typing import List, Optional

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.engine.helpers import (_build_resources_block, _build_session_metadata,
                                          _collect_enabled_mcp_lines)
from agent_cascade.engine.system_prompt import (SECTION_ACTIVE_SKILLS, SECTION_AVAILABLE_AGENTS,
                                                SECTION_SESSION_METADATA,
                                                SECTION_TRUST_BOUNDARY as _TRUST_BOUNDARY_HEADING,
                                                build_trust_boundary_line as _build_trust_boundary_line,  # noqa: F401
                                                build_trust_boundary_section, has_section,
                                                insert_after_identity, insert_before_section,
                                                upsert_section)
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.log import logger
from agent_cascade import settings
from agent_cascade.utils.utils import extract_text_from_message

# Section heading is owned by engine.system_prompt (single source of truth); the
# module-level alias above keeps the historical import surface stable.


def _resolve_untrusted_wrapper_flag(pool) -> bool:
    """Resolve the trust-boundary wrapper state for the current turn (BUG_0450).

    Precedence (documented for operators): an explicitly-set
    ``AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT`` env var wins (deployment-level override,
    e.g. a headless deployment that never opens the WebUI); otherwise the per-pool
    ``untrusted_tool_output_wrapper`` setting (the UI-editable, persisted source of
    truth); otherwise OFF.

    A pool whose ``.settings`` is absent, or whose flag is not a real ``bool`` (e.g. a
    MagicMock auto-attribute in a unit test), is treated as OFF so a test double can
    never silently enable the wrapper.
    """
    env_val = os.environ.get('AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT')
    if env_val is not None:
        return env_val == '1'
    pool_settings = getattr(pool, 'settings', None)
    if pool_settings is None:
        return False
    val = getattr(pool_settings, 'untrusted_tool_output_wrapper', False)
    return val if isinstance(val, bool) else False


def _mcp_lines_fingerprint(lines: List[str]) -> str:
    """Short stable fingerprint of the rendered enabled-MCP lines.

    The lines from ``_collect_enabled_mcp_lines()`` already end in ``'\\n'``, so
    ``''.join`` is exact and drops any delimiter concern. Empty list → a stable
    hash of the empty string, so "no servers → no servers" is correctly a no-op.
    """
    return hashlib.sha256(''.join(lines).encode('utf-8')).hexdigest()[:16]


class TurnSetupMixin:
    """Restore, refresh, and cache the per-turn working set."""

    def _restore_turn_state(self, instance: AgentInstance, inst_name: str) -> Optional[List[Message]]:
        """Restore held KV state when due, then snapshot the conversation.

        Returns the conversation copy, or None when the conversation is empty
        (the caller's documented early-exit path).
        """
        # Restore KV state ONLY when BOTH conditions hold:
        #   1. This instance currently HOLDS a concurrency slot (eviction safety - the
        #      FIFO guarantees single-holder for conc=0, so restoring while holding the
        #      slot can never evict another agent). We target the endpoint it actually
        #      holds, never the stale _last_endpoint_config (which may point at a shared
        #      conc=0 autoloader we no longer own; loading there would auto-evict a live
        #      sibling's resident model).
        #   2. A saved state label is pending (_state_label set) - i.e. an actual agent
        #      dispatch happened (sync or async) and a save ran, leaving a save file to
        #      consume. restore_instance_state() clears _state_label on success/failure,
        #      so it is set only between "save occurred" and "restore consumed it".
        #
        # The label gate is what stops us reloading on EVERY turn: without it, the slot
        # gate alone fires on every fresh user-message turn (run() re-acquires the slot
        # before _setup_turn), doing a 3.1GB disk read and - worse - a state/load that
        # destroys the warm KV cache, forcing an 85K-token full reprocess (~74s). On a
        # natural turn with no dispatch, _state_label is None -> we skip the restore and
        # the slot's KV cache stays warm. Any resolution failure also skips the restore
        # (a missed restore is far better than a wrongful eviction).
        with instance._state_lock:
            has_saved_state = instance._state_label is not None
        can_restore_kv = instance._slot_release is not None
        if not can_restore_kv:
            router = getattr(self.pool, 'api_router', None)
            if router is not None and hasattr(router, 'get_effective_slot_info'):
                try:
                    slot_info = router.get_effective_slot_info(
                        instance.agent_class, instance_name=inst_name) or {}
                    can_restore_kv = (
                        slot_info.get('needs_slot') is False
                        and bool(slot_info.get('api_base'))
                    )
                except Exception:
                    can_restore_kv = False
        if not can_restore_kv:
            logger.debug('[STATE_RESTORE_SKIP] %s holds no slot - skipping state restore', inst_name)
            # Defense-in-depth: a label set without a held slot cannot be restored this turn.
            # Clear it so it does not leak and re-trigger an expensive state/load next turn.
            self._clear_orphaned_state_label(instance, inst_name)
        elif not has_saved_state:
            # Lock-free read+clear of _boot_kv_restore_pending is safe: it is a single bool on a
            # per-instance field whose turns are serialized by slot acquisition (atomic in
            # CPython); the _state_lock-held termination clear is a disjoint path.
            if getattr(instance, '_boot_kv_restore_pending', False):
                # BUG_0354: consume-once boot restore by stable on-disk label. Runs ONLY here,
                # where _slot_release is set, so it targets an endpoint we actually hold.
                # label=kv_save_label(instance) keeps it independent of _state_label (separate
                # path) and targets the stable per-session key, not the bare name.
                from agent_cascade.state_ops import kv_save_label
                instance._boot_kv_restore_pending = False  # one-shot regardless of outcome
                logger.info('[BOOT_KV_RESTORE] %s - boot KV restore attempt by stable label', inst_name)
                self._restore_held_slot_state(instance, inst_name, label=kv_save_label(instance))
            else:
                logger.debug('[STATE_RESTORE_SKIP] %s has no saved state to restore (no dispatch this turn) - '
                             'keeping warm KV cache', inst_name)
        else:
            self._restore_held_slot_state(instance, inst_name)
            # BUG_0555: the fallback restore above already reloaded the held slot via the
            # pending _state_label, so any stale deferred-restore mailbox entry for this
            # instance is now inert-but-live: a later caption_media() would fire it and issue
            # a redundant multi-GB state/load. Clear it through the router's public mailbox
            # API (never reach into _deferred_vram_restores from the engine).
            router = getattr(self.pool, 'api_router', None)
            if router is not None and hasattr(router, 'clear_deferred_vram_restore'):
                router.clear_deferred_vram_restore(inst_name)

        with instance._compression_lock:
            conv = list(instance.conversation)

        if not conv:
            logger.warning('empty conversation for %s - early exit', inst_name)
            return None
        return conv

    def _get_or_extend_working_set(self, instance: AgentInstance, inst_name: str) -> Optional[tuple]:
        """Return the cached working set when valid, extending it for new messages."""
        can_use_cache = (instance._last_config_version == self.pool._config_version and instance._cached_messages and
                         instance._cached_llm_messages)

        if can_use_cache:
            # Extend cached lists with any new messages appended since last
            # turn
            with instance._compression_lock:
                cached_len = len(instance._cached_messages)
                current_len = len(instance.conversation)

                # Fix 2: Cache sanity check - detect mismatches that would
                # cause silent rebuilds
                if cached_len != current_len:
                    if current_len > cached_len:
                        # Normal case: new messages were appended - extend the
                        # cache
                        logger.debug(f"[CACHE_EXTEND] Extending cached working set for {inst_name} "
                                     f"by {current_len - cached_len} message(s)")
                        new_messages = list(instance.conversation[cached_len:])
                        instance._cached_messages.extend(new_messages)
                        # Re-slice to ensure marker correctness after extension
                        _render = getattr(self.pool, '_render_spine_toc', None)
                        spine_toc = _render(instance.instance_name, instance.agent_class) if _render else None
                        sliced = self.pool.slice_history_for_llm(instance._cached_messages, spine_toc) if isinstance(spine_toc, str) and spine_toc else self.pool.slice_history_for_llm(instance._cached_messages)
                        instance._cached_llm_messages = list(sliced) if sliced else list(instance._cached_messages)
                    else:
                        # cached_len > current_len indicates a regression in
                        # Fix 1 - atomic updates should prevent this.
                        # Force rebuild to resync, log at INFO level for
                        # visibility (Fix 2 + Fix 3).
                        logger.info(f"[CACHE_MISMATCH] {inst_name}: conv={current_len}, cached={cached_len} "
                                    f"- forcing rebuild to resync")
                        can_use_cache = False

                if can_use_cache:
                    logger.debug(
                        f"[CACHE_HIT] Reusing cached messages={len(instance._cached_messages)}, llm_messages={len(instance._cached_llm_messages)}"
                    )
                    return instance._cached_messages, instance._cached_llm_messages, []
        return None

    def _refresh_untrusted_wrapper_runtime(self) -> bool:
        """BUG_0450: SOLE writer of the runtime ``settings.UNTRUSTED_TOOL_OUTPUT_WRAPPER``
        module global (env var ``AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT`` overrides the
        per-pool setting). Read live by ``_wrap_untrusted`` (engine/tool_execution.py), so
        refreshing it every turn makes a UI toggle engage immediately — including on
        warm-cache turns. Returns the resolved value for the conv[0] trust-line gate. Pure
        helper: called both from the caller (above the working-set cache gate) and here.
        """
        _effective = _resolve_untrusted_wrapper_flag(self.pool)
        settings.UNTRUSTED_TOOL_OUTPUT_WRAPPER = _effective
        return _effective

    def _reconcile_mcp_resources_block(self, instance: AgentInstance, inst_name: str,
                                       conv: List[Message], template) -> None:
        """Targeted, freeze-bypassing re-injection of the ## AVAILABLE AGENTS block
        when the MCP enabled-set/tool-set changed.

        Runs ABOVE the working-set cache gate in ``_setup_turn`` (same reason as
        ``_refresh_untrusted_wrapper_runtime``), so warm-cache + frozen sessions
        see an MCP change without rebuilding for any other reason. No-op
        (byte-identical, no cache bust) when the MCP surface is unchanged. Not to
        be merged into ``_refresh_system_prompt``: that is only reached on a
        working-set miss and its block refresh is freeze-gated.
        """
        if not conv:
            return
        m0 = conv[0]
        if (m0.get('role') if isinstance(m0, dict) else getattr(m0, 'role', '')) != SYSTEM:
            return
        m0_content = m0.get('content', '') if isinstance(m0, dict) else getattr(m0, 'content', '')
        if not isinstance(m0_content, str):
            return

        fp = _mcp_lines_fingerprint(_collect_enabled_mcp_lines())  # pure, fail-soft
        if fp == instance._last_seen_mcp_fp:
            return                                                  # fast KV-safe path (incl. no-op push)

        # Only touch an EXISTING block. A missing block is owned by the first-injection
        # self-heal in _refresh_system_prompt (which places it before ## Active Skills via
        # insert_before_section); upsert without that insert= would mis-place it.
        if not has_section(m0_content, SECTION_AVAILABLE_AGENTS):
            instance._last_seen_mcp_fp = fp   # stamp so the upcoming first-injection turn is not re-churned
            return

        fresh_block = _build_resources_block(self.pool, template, instance)   # same pure builder
        # _build_resources_block returns '' when template/function_map is unavailable;
        # upsert_section would then leave content unchanged, so we must NOT stamp the
        # marker for content that was never rendered (a false "current"). Leave it stale
        # so we retry next turn when the template is healthy.
        if not fresh_block:
            return
        new_content = upsert_section(m0_content, SECTION_AVAILABLE_AGENTS, fresh_block)
        if new_content != m0_content:
            # Direct in-place write (NOT edit_message_in_place, which raises on frozen).
            # This intentionally bypasses the logger's in-memory history[0] refresh (that
            # only runs in _refresh_system_prompt on a detected change) — log-observability
            # only; conv[0] (what the LLM actually sees) is written correctly here.
            if isinstance(m0, dict):
                m0['content'] = new_content
            else:
                m0.content = new_content
            instance._last_config_version = -1   # house idiom: force ONE working-set rebuild so LLM sees it
            logger.info('[MCP_RECONCILE] re-injected AVAILABLE AGENTS block for %s (MCP surface changed)', inst_name)
        instance._last_seen_mcp_fp = fp

    def _refresh_system_prompt(self, instance: AgentInstance, inst_name: str,
                               conv: List[Message], template) -> None:
        """Refresh identity, session metadata, resources, and skills in conv[0]."""
        # BUG_0450: refresh the runtime wrapper flag (SOLE writer via the helper above) and
        # use the resolved value to gate the conv[0] trust-boundary line. The caller also
        # calls the helper above the working-set cache gate so warm-cache turns still update
        # the flag that _wrap_untrusted reads.
        _effective_untrusted = self._refresh_untrusted_wrapper_runtime()

        # P7: System prompt injection for ALL agents (not just root)
        # Inject identity, session metadata, available resources, and argument
        # reuse instructions
        if len(conv) > 0:
            m0 = conv[0]
            m0_role = m0.get('role') if isinstance(m0, dict) else getattr(m0, 'role', '')

            # If no system message at start, inject it from template
            if m0_role != SYSTEM and template and getattr(template, 'system_message', None):
                sys_msg = Message(role=SYSTEM, content=template.system_message)

                # Preserve old first message's timestamp so update_history()
                # can match it as an update
                # rather than appending a duplicate. The logger uses timestamps
                # as identity markers.
                if len(conv) > 0 and hasattr(conv[0], 'timestamp') and conv[0].timestamp:
                    try:
                        sys_msg.timestamp = conv[0].timestamp
                    except AttributeError:
                        pass

                instance.insert_message_at_head(sys_msg)  # PR2: centralized API handles cache sync and clear
                m0 = sys_msg
                m0_role = SYSTEM

                # Note: No update_history() call here -
                # _log_messages_to_jsonl() already handles first-time logging.
                # Calling update_history() with fresh timestamp causes dedup to
                # fail and create duplicates.

            # Frozen-prompt guard (todo 134 / BUG_0372): read the flag under
            # _compression_lock at the point of use. RLock reentrancy is safe -
            # freeze_system_prompt() acquires the same lock on this thread later in this
            # turn, and no other thread can flip the flag between this read and the
            # write below (only this thread's own freeze call at the end of _setup_turn
            # sets it).
            #
            # Semantics (BUG_0372 / BUG_0364 decouple): freeze gates the VOLATILE
            # sections only - session metadata, available resources, and the trust
            # boundary (steps 2-4). The identity rewrite (step 1) is the ONE mutation
            # that runs on a frozen prompt: it is idempotent ("You are X." -> "You are
            # X." is byte-identical), so re-running it on an already-correct identity is
            # a no-op and the KV-cache prefix is preserved. A genuine soul -> instance
            # heal (a session-loaded / swapped-in instance whose log retains the soul
            # name) is a one-time, correctness-required re-prefill - the identity line
            # sits at byte 0, so it invalidates the prefix wherever it is written, and
            # the agent must know its own name (BUG_0364). The identity line is NOT in
            # the BUG_0372 protected list ("timestamps, log paths, resources"), so it
            # must not be gated off.
            with instance._compression_lock:
                sys_prompt_frozen = instance._system_prompt_frozen
            if m0_role == SYSTEM:
                m0_content = m0.get('content', '') if isinstance(m0, dict) else getattr(m0, 'content', '')
                if isinstance(m0_content, str):
                    original_content = m0_content
                    # 1. Update identity "You are [instance]." — RUNS ALWAYS, even when
                    # frozen (BUG_0364 self-heal; idempotent => KV-safe, see the guard
                    # note above). Keep the re.search precondition, the regex, and
                    # count=1 verbatim: together they are the idempotency guarantee the
                    # freeze relies on. Do NOT route the write through
                    # edit_message_in_place(0) — that raises SystemPromptFrozenError.
                    pattern = rf"(?i)You are\s+\w+\."
                    if re.search(pattern, m0_content):
                        m0_content = re.sub(pattern, f"You are {inst_name}.", m0_content, count=1)

                    # 3. Inject/update available resources (the agent-class registry
                    # plus the cache-pool note). The "## AVAILABLE AGENTS" registry is
                    # a STABLE section (the class list rarely changes), not a volatile
                    # one, so its FIRST-injection runs unconditionally — the same
                    # idempotent self-heal as the identity rewrite above. A restored or
                    # swapped-in prompt that predates the block would otherwise never
                    # receive it, leaving the agent with no class registry from which to
                    # delegate. _build_resources_block is a pure function, so the block
                    # is computed once here regardless of freeze state, and presence is
                    # captured BEFORE any injection so the gated refresh below can tell a
                    # just-injected block from a pre-existing one.
                    resources_block = _build_resources_block(self.pool, template, instance)
                    had_resources_block = has_section(m0_content, SECTION_AVAILABLE_AGENTS)
                    if resources_block and not had_resources_block:
                        # Legacy migration: strip the old "--- CURRENT AVAILABLE
                        # RESOURCES" block from sessions that predate the
                        # "## AVAILABLE AGENTS" format.
                        if '--- CURRENT AVAILABLE RESOURCES' in m0_content:
                            escaped_old = re.escape('--- CURRENT AVAILABLE RESOURCES')
                            old_pattern = escaped_old + r'.*?(?=\n\n(?:#{1,6}|---)|\Z)'
                            m0_content = re.sub(old_pattern, '', m0_content, count=1, flags=re.DOTALL)

                        # First injection: resources precede ## Active Skills in the
                        # canonical order. insert_before_section falls back to appending
                        # when no skills block exists yet.
                        m0_content = upsert_section(
                            m0_content, SECTION_AVAILABLE_AGENTS, resources_block,
                            insert=lambda c, s: insert_before_section(c, s, SECTION_ACTIVE_SKILLS))

                    # 2, 4 + refresh. VOLATILE operations - gated by freeze for
                    # KV-prefix preservation. Skip entirely on a frozen prompt:
                    # regenerating session metadata / refreshing the resource block /
                    # the trust boundary would change the KV cache prefix and force a
                    # full re-prefill of the restored context.
                    if not sys_prompt_frozen:
                        # 2. Upsert Session Metadata. Upsert (not replace-only) so a prompt
                        # that lost the block (legacy soul refresh, restored prompt) heals;
                        # the byte-identical early-out preserves the KV-cache prefix.
                        meta_block = _build_session_metadata(self.pool, instance)
                        if meta_block:
                            m0_content = upsert_section(
                                m0_content, SECTION_SESSION_METADATA, meta_block,
                                insert=insert_after_identity)

                        # 3b. Refresh an EXISTING resource block with fresh data (handles
                        # dynamic tool changes). Only when the block was already present
                        # BEFORE the first-injection above; re-stamping a just-injected
                        # block would be a redundant no-op. The section boundary is the
                        # next KNOWN section, so the block's own "### Advanced Feature"
                        # sub-heading is preserved instead of duplicated.
                        if resources_block and had_resources_block:
                            m0_content = upsert_section(
                                m0_content, SECTION_AVAILABLE_AGENTS, resources_block)

                        # 4. Inject/update the standing trust-boundary instruction (OWASP
                        # LLM01). Present only when the resolved wrapper flag is ON
                        # (_effective_untrusted: env override else per-pool setting); absent
                        # otherwise. upsert is idempotent and byte-identical (KV-cache-safe).
                        if _effective_untrusted:
                            m0_content = upsert_section(
                                m0_content, _TRUST_BOUNDARY_HEADING, build_trust_boundary_section())

                    # Update the message ONLY if content actually changed
                    # (preserves LLM prefix caching)
                    if m0_content != original_content:
                        # DEBUG: Show exactly what changed (for KV cache troubleshooting)
                        diff_summary = []
                        if len(m0_content) != len(original_content):
                            diff_summary.append(f"len {len(original_content)}->{len(m0_content)}")
                        if m0_content[-5:] != original_content[-5:]:
                            diff_summary.append(f"tail_diff")
                        # Find first diff position
                        first_diff = None
                        for i, (a, b) in enumerate(zip(original_content, m0_content)):
                            if a != b:
                                first_diff = i
                                break
                        if first_diff is not None:
                            ctx_start = max(0, first_diff - 30)
                            ctx_end = min(first_diff + 30, len(original_content))
                            diff_summary.append(
                                f"first_diff@{first_diff}: orig='{original_content[ctx_start:ctx_end]}' new='{m0_content[ctx_start:ctx_end]}'"
                            )

                        if isinstance(m0, dict):
                            m0['content'] = m0_content
                        else:
                            m0.content = m0_content
                        logger.debug(
                            f"[CACHE_REBUILD] System prompt content CHANGED for {inst_name} ({', '.join(diff_summary)})"
                        )

                        try:
                            log_inst = self.pool.get_logger(inst_name, instance.agent_class)
                            if log_inst.data['history']:
                                # Update in-memory system message only - do NOT rewrite the JSONL file here.
                                # data["history"] is the trimmed working set; rewriting the full-history file
                                # from it would destroy retained history. New text persists on next append.
                                log_inst.data['history'][0] = log_inst._format_message(m0)
                        except Exception as e:
                            logger.warning(f"Failed to update in-memory system message for {inst_name}: {e}")
                    else:
                        logger.debug(
                            f"[CACHE_REBUILD] System prompt for {inst_name} textually identical - skipping pool update")

    def _sync_turn_cache(self, instance: AgentInstance, conv: List[Message],
                         llm_messages: List[Message]) -> None:
        """Store the working set and config version, then freeze the prompt."""
        # Sync caches - simple extend-or-rebuild model
        instance._cached_messages = conv
        instance._cached_llm_messages = llm_messages
        instance._last_config_version = self.pool._config_version

        # Freeze the system prompt at the end of the first successful rebuild.
        # The M1 block above produced the final prompt; from now on conversation[0]
        # is immutable for this instance's lifetime (reset_conversation unfreezes).
        # freeze_system_prompt() is idempotent (no-op if already frozen or conv[0]
        # is not SYSTEM), so calling it unconditionally is safe and avoids a
        # lock-free flag read.
        instance.freeze_system_prompt()

    def _setup_turn(self, instance: AgentInstance) -> tuple:
        """Phase 1: Prepare messages and LLM input for the turn loop.

        Builds the system message from template (for main agent), loads conversation history,
        applies slice_history_for_llm to get working set, and sets up the response accumulator.

        Simple caching model: if config unchanged and cache exists, extend with new messages;
        otherwise rebuild from pool. The LLM API handles prefix caching automatically.

        Returns:
            Tuple of (messages, llm_messages, response), or (None, None, None)
            on error or when the conversation is empty (the early-exit path).
        """
        inst_name = instance.instance_name

        # Load the agent template ONCE above the working-set cache gate. Hoisted here
        # (it used to be fetched only in the rebuild branch below) so the targeted MCP
        # reconcile and _refresh_system_prompt share a single lookup. Neither intervening
        # call below (_restore_turn_state, _refresh_untrusted_wrapper_runtime) rebuilds
        # pool.templates or mutates instance.agent_class, so this reference stays valid.
        # Caveat: get_template itself may do an mtime-based staleness reload
        # (config_persist.py:607-609), so warm turns now exercise a per-turn stat /
        # possible-reload path (harmless; the within-turn validity claim still holds).
        template = self.pool.get_template(instance.agent_class)

        conv = self._restore_turn_state(instance, inst_name)
        if conv is None:
            return None, None, None

        # BUG_0450: refresh the runtime trust-boundary flag BEFORE the working-set cache
        # gate below. That gate early-returns on a warm-cache hit, so the write must not
        # live only inside _refresh_system_prompt or a UI toggle would not engage until the
        # working set rebuilds. Idempotent with the call inside _refresh_system_prompt.
        self._refresh_untrusted_wrapper_runtime()

        # BUG_0535 follow-up: MCP config (config/mcp_servers.json) is NOT covered by
        # pool._config_version, so an MCP toggle/edit never rebuilds, and the frozen
        # gate in _refresh_system_prompt blocks the block refresh. Do a targeted
        # re-injection ABOVE the working-set cache gate so warm-cache + frozen turns see it.
        self._reconcile_mcp_resources_block(instance, inst_name, conv, template)

        cached = self._get_or_extend_working_set(instance, inst_name)
        if cached is not None:
            return cached

        # Cache miss or config change - rebuild from pool (Fix 3: promoted to
        # INFO for visibility)
        logger.info(f"[CACHE_REBUILD] Rebuilding working set for {inst_name} (conv_len={len(conv)})")

        self._refresh_system_prompt(instance, inst_name, conv, template)

        # messages = full working set; llm_messages = what actually goes to LLM
        # Apply slice to extract system + post-marker tail if markers exist
        _render = getattr(self.pool, '_render_spine_toc', None)
        spine_toc = _render(instance.instance_name, instance.agent_class) if _render else None
        sliced = self.pool.slice_history_for_llm(conv, spine_toc) if isinstance(spine_toc, str) and spine_toc else self.pool.slice_history_for_llm(conv)
        llm_messages = list(sliced) if sliced else list(conv)

        self._sync_turn_cache(instance, conv, llm_messages)

        response: List[Message] = []
        # logger.info(f"[SETUP_TURN] messages={len(conv)},
        # llm_messages={len(llm_messages)}, roles={[m.get('role') if
        # isinstance(m, dict) else getattr(m, 'role', '?') for m in
        # llm_messages]}")
        return conv, llm_messages, response

    def _clear_llm_preprocess_cache(self, instance: 'AgentInstance', inst_name: str) -> None:
        """Clear the LLM preprocessing cache for an instance's template.

        Extracted to eliminate duplicate cache-clearing blocks (M11 fix).
        Silently swallows errors — cache clearing is best-effort.
        """
        template = self.pool.get_template(instance.agent_class)
        if template and hasattr(template, 'llm') and template.llm:
            try:
                template.llm._clear_preprocess_cache()
            except Exception as e:
                logger.debug(f"Failed to clear LLM preprocess cache for {inst_name}: {e}")

    @staticmethod
    def _last_user_task_text(instance) -> Optional[str]:
        """Return the last USER-role message text in the instance conversation, or None.

        At run start this is the task the run is working on. It is the authoritative input
        for ``propose_skill``'s Tier-2 self-match gate (BUG_0123), because the proposal's own
        ``generated_from_task`` field is controlled by the model being screened.
        """
        conversation = getattr(instance, 'conversation', None)
        if not isinstance(conversation, (list, tuple)):
            return None
        # Engine-injected USER-role messages are not tasks: budget warnings, background/agent
        # results, shell result wrappers, compression markers and the reflection prompt.
        engine_prefixes = ('[SYSTEM WARNING:', '[SYSTEM]', '[BACKGROUND TOOL RESULT', '[Agent ',
                           '⟨shell_cmd', '--- CONTEXT COMPRESSED', '## Skill Reflection')
        for msg in reversed(conversation):
            role = msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '')
            if role != USER:
                continue
            try:
                text = extract_text_from_message(msg, add_upload_info=False)
            except Exception:  # pragma: no cover - defensive
                continue
            if not isinstance(text, str) or not text.strip():
                continue
            if text.lstrip().startswith(engine_prefixes):
                continue
            return text
        return None
