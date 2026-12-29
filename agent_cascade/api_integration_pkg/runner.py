"""Agent execution entry points (moved verbatim from api_integration.py).

Phase 3b pure-move refactor. Top of the dependency DAG — imports state_builder + tokens.
"""

import random
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from agent_cascade.agent_identity import get_display_name
from agent_cascade.agent_instance import AgentInstance, is_quick_job_instance
from agent_cascade.agent_pool import AgentPool
from agent_cascade.api_integration_pkg.state_builder import _apply_ui_config
from agent_cascade.exceptions import AgentTerminatedError
from agent_cascade.execution_engine import ExecutionEngine
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.log import logger
from agent_cascade.prompts.dna import LOOP_FEEDBACK_MESSAGES
from agent_cascade.steering_provenance import SENDER_KIND_USER, enqueue_steering_message


def _resolve_class_soul_prompt(pool, agent_class: str) -> str:
    """Return the assigned agent class's soul-file system prompt, or '' if none.

    BUG_0497: a quick/stacked job minted with a non-default agent class and no
    explicit system prompt must run with that class's soul, not the default
    orchestrator prompt. Returns '' when the class has no soul file so the
    mint path is never broken by a missing/malformed soul (the existing
    empty-prompt -> turn_setup default behavior is preserved).
    """
    if not agent_class:
        return ''
    agents_dir = getattr(pool, 'agents_dir', None)
    if agents_dir is None:
        return ''
    try:
        soul_path = Path(agents_dir) / f'{agent_class}_soul.md'
        if not soul_path.exists():
            return ''
        from agent_cascade.soul_loader import load_soul, build_system_prompt
        return build_system_prompt(load_soul(str(soul_path)))
    except Exception as e:
        logger.warning('[SOUL] failed to load soul for agent class %r: %s', agent_class, e)
        return ''


def create_main_agent_instance(
    pool: AgentPool,
    instance_name: str,
    system_message_content: str,
    conversation: Optional[List[Message]] = None,
    max_turns: Optional[int] = None,
    agent_class: str = 'orchestrator',
) -> AgentInstance:
    """Create the main agent (orchestrator) as just another instance in the pool.

    In the unified model, there is no special "main agent" — it's simply the first
    instance created with parent_instance=None. The system message is prepended to
    the conversation so ExecutionEngine.run() can pick it up.

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Unique name for the main agent (typically the session name).
        system_message_content: The system prompt text. When empty/absent, the
            assigned ``agent_class``'s soul file is resolved and used (BUG_0497),
            so a non-default class runs with its own identity, not a generic prompt.
        conversation: Optional existing conversation history (for session restore).
            If provided, the system message is NOT prepended — it should already
            be present as the first message.
        max_turns: Per-instance turn limit (None = default 50).

    Returns:
        The newly created AgentInstance.

    Example:
        pool = AgentPool(llm_cfg=...)
        sys_msg = Message(role=SYSTEM, content="You are Maine...")
        create_main_agent_instance(
            pool, "Maine", system_message_content="You are Maine...",
            conversation=[sys_msg],
        )
    """
    # BUG_0568: capture the CALLER-authored base before the empty-prompt soul resolution
    # below replaces it. A non-empty caller base is a bespoke root/job whose head must stay
    # verbatim; it is stashed on the instance (directly, as `explicit_base`) so the single
    # builder and every later soul refresh preserve it rather than re-deriving it from the template.
    explicit_base = (system_message_content or '').strip() or None
    # True when we compose conv[0] ourselves below; False on restore (caller supplied
    # history), where the stored conv[0] must stay byte-identical.
    build_fresh_conv = not conversation

    if not system_message_content:
        # BUG_0497: an empty-prompt mint with an assigned (non-default) agent class
        # should run with that class's soul, not the default orchestrator prompt.
        # The root/WS/boot callers pass an explicit soul, so this only fires for the
        # empty-prompt job-mint path (and for an orchestrator session it loads the
        # orchestrator soul — a strict improvement over the turn_setup default).
        system_message_content = _resolve_class_soul_prompt(pool, agent_class)

    # BUG_0568: resolve the base that seeds conv[0]. Precedence: the caller's explicit prompt
    # (kept verbatim as the head) > the assigned class's soul (filled above when content was
    # empty) > empty (a class with no soul keeps turn_setup's default-prompt safety net). A
    # non-empty base is threaded onto the instance below so the single builder does not
    # re-derive it from the template; an empty base leaves conv[0] empty.
    resolved_base = explicit_base or (system_message_content or '').strip() or None

    if not conversation:  # Changed from "is None" to catch empty list edge case too
        # Fresh root/job: seed a single EMPTY system message so create_instance and the
        # self-augmentation seed have an existing conv[0]. The real system prompt is composed
        # after creation via build_instance_system_prompt (BUG_0568) — that single builder owns
        # identity, Session Metadata, available agents, active skills and the trust boundary,
        # replacing the earlier prepend-content + identity-stamp + metadata-inject trio. An
        # empty conv[0] is also what lets turn_setup._refresh_system_prompt fill the default
        # orchestrator resources/skills on the first turn if composition fails (BUG_0377).
        conversation = [Message(role=SYSTEM, content='')]

    instance = pool.create_instance(
        instance_name=instance_name,
        agent_class=agent_class or 'orchestrator',
        parent_instance=None,  # Root agent — no parent
        max_turns=max_turns,
        conversation=conversation,
    )
    # create_instance may append a numeric suffix (Maine_2) when the clean name is
    # already live; every downstream key/log must use the canonical identity, not
    # the proposed display name.
    instance_name = instance.instance_name

    # ── Mark the session root ──
    # The session main is the ONLY instance exempt from idle dismissal. Quick jobs are
    # minted through this same helper (also parentless) but must stay reappable, so they
    # keep is_root=False.
    instance.is_root = not is_quick_job_instance(instance_name)

    # ── BUG_0568: preserve a caller-authored base on a fresh root/job ──
    # A caller's explicit prompt is ALWAYS bespoke (kept verbatim as the head). A class soul is
    # stashed ONLY when the template has no soul to derive live: the common real-pool case has a
    # registered template (soul + user_approval_system_notice, with mtime invalidation), so the
    # builder derives it live and a soul-file edit propagates; stashing the raw soul here would
    # freeze it (dropping the approval notice and the reload). Restored sessions restore this
    # stash via session_io and keep their stored conv[0], so the stash is only written on the
    # fresh path.
    if build_fresh_conv:
        if explicit_base:
            instance._bespoke_base_override = explicit_base
        elif resolved_base:
            from agent_cascade.engine.system_prompt import soul_base_content
            _tmpl = pool.get_template(agent_class) if hasattr(pool, 'get_template') else None
            if not soul_base_content(_tmpl, instance_name):
                instance._bespoke_base_override = resolved_base

    # ── Skills System: seed the per-class always-load list so the single builder resolves it ──
    # _inject_self_augmentation_skill loads this agent class's always-load skills (default:
    # self-augmentation, the foundational root skill that teaches agents to discover and load
    # specialized skills at runtime) and seeds _loaded_skill_names so they are present in the
    # composed prompt on every path (the builder re-fetches their live bodies). Mirrors the
    # injection in load_session_from_log for consistency between new/restored sessions.
    try:
        from agent_cascade.execution_engine import _inject_self_augmentation_skill
        _inject_self_augmentation_skill(pool, instance)
    except Exception as e:
        logger.warning(f"[SKILLS] Skill injection failed for main agent instance '{instance_name}': {e}")

    # ── BUG_0568: compose conv[0] from live sources via the single builder ──
    # Identity stamping, Session Metadata, available agents, active skills and the trust
    # boundary are all re-derived live inside build_instance_system_prompt, so the earlier
    # manual _stamp_identity_to_instance_name + _inject_metadata_into_message blocks are
    # retired here (the builder owns them, including a bespoke base from _bespoke_base_override).
    # Fresh path only: a restored session's conv[0] must stay byte-identical. instance.conversation[0]
    # is the shared Message object the local `conversation` list also references (create_instance
    # does not copy message objects), so the composed content reaches the initial JSONL logging.
    # On build failure conv[0] stays empty and turn_setup._refresh_system_prompt fills the
    # default orchestrator prompt on the first turn (BUG_0377 safety net preserved).
    if build_fresh_conv and conversation and isinstance(conversation[0], Message):
        try:
            from agent_cascade.engine.system_prompt import build_instance_system_prompt
            built = build_instance_system_prompt(pool, instance)
            if built:
                with instance._compression_lock:
                    m0 = instance.conversation[0]
                    if isinstance(m0, dict):
                        m0['content'] = built
                    else:
                        m0.content = built
        except Exception as e:
            logger.warning(f"[PROMPT] system prompt build failed for main agent '{instance_name}': {e}")
    elif conversation and isinstance(conversation[0], Message):
        # BUG_0568 regression guard: a restored conv[0] is never rebuilt from the template
        # (byte-identity), but a legacy session predating the metadata fix carries no
        # '## Session Metadata' block, so without a heal the omission re-persists on every
        # reload. Inject ONLY the metadata section, and ONLY when the anchored section is
        # absent — checked with the same heading-anchored primitive the writer uses, so a
        # mid-line mention of the heading can't skip the heal. A valid restored prompt (which
        # already has it) is left byte-for-byte untouched. A non-str (multimodal) conv[0] is
        # left alone — the heal is a string operation.
        _c0 = conversation[0].content
        if isinstance(_c0, str):
            from agent_cascade.engine.system_prompt import (
                SECTION_SESSION_METADATA, has_section,
                insert_after_identity, upsert_section)
            if not has_section(_c0, SECTION_SESSION_METADATA):
                try:
                    from agent_cascade.engine.helpers import _build_session_metadata
                    section = _build_session_metadata(pool, instance)
                    if section:
                        with instance._compression_lock:
                            m0 = instance.conversation[0]
                            content_key = m0.get('content', '') if isinstance(m0, dict) else m0.content
                            healed = upsert_section(content_key, SECTION_SESSION_METADATA, section,
                                                    insert=insert_after_identity)
                            if isinstance(m0, dict):
                                m0['content'] = healed
                            else:
                                m0.content = healed
                except Exception as e:
                    logger.warning(f"[PROMPT] restore metadata self-heal failed for main agent '{instance_name}': {e}")
            else:
                # Restored conv[0] already carries the block, but its version token
                # is baked from a prior run and can be pre-upgrade. Re-stamp only that
                # token to the running version (per-session timestamp preserved) so the
                # restored header reflects the live version. Idempotent / KV-safe when
                # the version already matches. Same lock/write pattern as the absent-block heal.
                from agent_cascade.engine.helpers import refresh_system_version_line
                try:
                    with instance._compression_lock:
                        m0 = instance.conversation[0]
                        content_key = m0.get('content', '') if isinstance(m0, dict) else m0.content
                        healed = refresh_system_version_line(content_key)
                        if isinstance(m0, dict):
                            m0['content'] = healed
                        else:
                            m0.content = healed
                except Exception as e:
                    logger.warning(f"[PROMPT] restore version self-heal failed for main agent '{instance_name}': {e}")

    # FIX: Log initial messages to JSONL so index-based sync in _log_messages_to_jsonl() works correctly.
    # Load existing history from file first (for session restore) so we don't double-log.
    # Only log initial messages if the history was empty (new session).
    try:
        # FIX (todo.md:117): Root agent's supervisor is "User", not "System"
        # BUG_0568: carry a bespoke root's caller-authored base into line-1 metadata so it
        # round-trips through SessionFile.from_metadata and re-stashes on restore. None for a
        # template-derived root (the logger default already holds the key).
        log_inst = pool.get_logger(instance_name, agent_class or 'orchestrator', base_metadata={
            'supervisor': 'User',
            'parent_instance': None,
            'bespoke_base_override': getattr(instance, '_bespoke_base_override', None),
        })
        # Load existing history from file so in-memory count matches disk state
        log_inst.load_history_from_file()
        # Only log initial messages for new sessions (no existing history loaded)
        if not log_inst.data.get('history'):
            for msg in conversation:
                if isinstance(msg, Message) or (isinstance(msg, dict) and 'role' in msg):
                    try:
                        log_inst.log_message(msg)
                    except Exception as e:
                        logger.warning(f"Failed to log message for {instance_name}: {e}")

            # ── Tail sync check after initial session logging (design doc §5.2 — D1 fix) ──
            try:
                if getattr(pool.settings, 'tail_sync_check_enabled', True):
                    from agent_cascade.logger.tail_sync_check import check_and_log as _check_tail
                    with instance._compression_lock:
                        conv = list(instance.conversation)
                    _check_tail(instance_name, conv, log_inst.log_path, context='api_integration_init')
            except Exception:
                pass  # Non-critical diagnostic check
    except Exception as e:
        logger.warning(f"Logging initial messages for {instance_name} failed: {e}")

    # Populate instance_state for the main instance so get_session_history() can read it.
    # Register under the actual instance name — no legacy 'root' key needed post-unification.
    agent_label = f"{get_display_name(instance)} (Orchestrator)"
    with instance._compression_lock:
        conv_snapshot = list(instance.conversation)

    # FIX 4: Read state under _state_lock for thread safety
    with instance._state_lock:
        current_state = instance.state

    pool.instance_state[instance_name] = {
        'active': False,
        'agent_state': current_state.name,  # Send actual state name for activity indicator coloring
        'agent_name': agent_label,
        'messages': conv_snapshot,
    }

    logger.info(f"Created main agent instance: {instance_name}")
    return instance


def run_agent_in_pool(
    pool: AgentPool,
    instance_name: str,
) -> Iterator[List[Message]]:
    """Run any agent through the unified ExecutionEngine.

    This is THE entry point for agent execution from the API server. It replaces
    both run_agent_thread() → agent_runner.run() for main agents and the old
    sub-agent execution path.

    The instance must already exist in the pool (created via create_main_agent_instance
    or via call_agent tool). The engine yields List[Message] on each phase transition,
    which the API server converts to WebSocket updates.

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Name of the instance to execute.

    Yields:
        List[Message]: Current conversation state after each execution phase.

    Raises:
        KeyError: If instance_name is not found in the pool.

    Example:
        engine = ExecutionEngine(pool)
        for messages in run_agent_in_pool(pool, "Maine"):
            # Build and send WebSocket update from 'messages'
            delta = build_stream_update_from_pool(pool, "Maine", messages)
            send_to_websocket(delta)
    """
    instance = pool.get_instance(instance_name)
    if instance is None:
        raise KeyError(f"Instance '{instance_name}' not found in pool")

    # Note: Pre-check guard removed (2026-06-16 simplification).
    # The session_lock protecting session['generating'] read in api_server.py (L1)
    # is sufficient to prevent race conditions. This pre-check held _state_lock for
    # minutes, blocking pause/resume/terminate operations.

    engine = ExecutionEngine(pool)
    # initialize() now called automatically in __init__ (Phase 4.5 cleanup)
    yield from engine.run(instance)


def run_agent_in_pool_with_recovery(
    pool: AgentPool,
    instance_name: str,
    max_auto_retries: int = 3,
    auto_rollback_enabled: bool = True,
) -> Iterator[List[Message]]:
    """DEPRECATED (2026-08): Inline loop detection in ExecutionEngine._pre_llm_checks
    handles rollback directly. LoopDetectedError is never raised; this retry wrapper
    is dead code. Kept only for backward compatibility.

    Run an agent with automatic loop detection recovery.

    On loop detection the wrapper performs a surgical rollback of the detected
    agent's conversation and injects a hint message before retrying. After
    exhausting retries (or on non-loop errors), it yields an error message.

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Name of the instance to execute.
        max_auto_retries: Max retry attempts (default 3). -1 for unlimited.
        auto_rollback_enabled: If True, perform surgical rollback on loop detection.

    Yields:
        List[Message]: Current conversation state after each execution phase.
    """
    from agent_cascade.loop_detection import LoopDetectedError

    retry_limit = sys.maxsize if max_auto_retries == -1 else max_auto_retries

    for attempt in range(retry_limit + 1):
        try:
            yield from run_agent_in_pool(pool, instance_name)
            return
        except LoopDetectedError as e:
            # NOTE: This branch is dead code in production — LoopDetectedError is
            # never raised by the main codebase (loop detection handled inline in
            # ExecutionEngine._pre_llm_checks). Kept only for backward compatibility
            # with tests that artificially raise it. Do not rely on this path.
            target = e.agent_name or instance_name

            if auto_rollback_enabled:
                inst = pool.get_instance(target) or pool.get_instance(instance_name)
                if inst is not None:
                    hint = Message(
                        role=USER,
                        content=random.choice(LOOP_FEEDBACK_MESSAGES),
                    )
                    inst.append_message(hint)

                pool.surgical_rollback(target, e.pop_count)

                if attempt < retry_limit:
                    # Re-check instance after rollback (it may have been evicted)
                    check = pool.get_instance(target) or pool.get_instance(instance_name)
                    if check is None:
                        last_msgs = [
                            Message(
                                role=USER,
                                content=
                                f"[SYSTEM]: Loop detected — rollback performed but loop recovery failed for {target}: {e.reason}"
                            )
                        ]
                        yield last_msgs
                        return

            if attempt < retry_limit:
                continue

            # Exhausted retries — yield error message (single list of Messages)
            last_msgs = [
                Message(
                    role=USER,
                    content=
                    f"[SYSTEM]: Loop detected — rollback performed but loop recovery failed for {target}: {e.reason}")
            ]
            yield last_msgs
            return
        except (KeyboardInterrupt, SystemExit):
            raise
        except AgentTerminatedError:
            # Clean abort from termination — propagate without logging or error message.
            raise
        except Exception as e:
            # Non-loop error — yield message and stop (single list of Messages)
            yield [Message(role=USER, content=f"[SYSTEM ERROR]: Rollback performed but loop recovery failed ({e})")]
            return

    # Fallback: should not reach here but guard against infinite loops
    yield [Message(role=USER, content='[SYSTEM]: Loop recovery exhausted')]


def execute_agent_turn(
    pool: AgentPool,
    instance_name: str,
    user_message_content: Optional[str],
    ui_cfg: Optional[Dict[str, Any]] = None,
) -> Iterator[List[Message]]:
    """Add a user message and execute one agent turn through the unified engine.

    This is the core flow for WebSocket message handling:
      1. User sends message via WebSocket
      2. Message is appended to instance.conversation
      3. Engine runs, yielding state updates
      4. API server converts yields to WebSocket updates

    Replaces the old flow:
      WebSocket → session['history'].append() → run_agent_thread → agent_runner.run()

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Name of the agent instance to execute.
        user_message_content: The user's message text.
        ui_cfg: Optional UI configuration (temperature, max_tokens, etc.)
            Applied to the LLM config if present.

    Yields:
        List[Message]: Current conversation state after each execution phase.

    Example:
        # In WebSocket handler:
        for messages in execute_agent_turn(pool, "Maine", user_text):
            delta = build_stream_update_from_pool(pool, "Maine", messages)
            await websocket.send(json.dumps({'type': 'stream_update', **delta}))
    """
    instance = pool.get_instance(instance_name)
    if instance is None:
        raise KeyError(f"Instance '{instance_name}' not found in pool")

    # Enqueue the user message when provided; None means continue the existing
    # conversation as-is (e.g., resuming an interrupted stack after park/restore).
    if user_message_content is not None:
        enqueue_steering_message(
            pool, instance_name, user_message_content,
            sender='user', sender_kind=SENDER_KIND_USER)

    # Apply UI config if provided (sanitize and inject into LLM config)
    if ui_cfg:
        _apply_ui_config(pool, instance_name, ui_cfg)

    # Execute through unified engine — drain logic handles the queued message
    yield from run_agent_in_pool(pool, instance_name)
