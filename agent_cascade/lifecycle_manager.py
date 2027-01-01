"""
Agent Lifecycle Manager.

Manages agent instance lifecycle: creation, reuse logic, and settings propagation
across sub-agent spawn/reuse.
"""

import copy
import datetime
import re
import time
import uuid
from typing import TYPE_CHECKING, Optional, Sequence, Tuple

from agent_cascade.agent_instance import AgentInstance, AgentState, SystemPromptFrozenError
from agent_cascade.constants import DEFAULT_NEW_AGENT_DISABLED_TOOLS, NON_LLM_KEYS
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.exceptions import LogFileNotFoundError
from agent_cascade.log import logger
from agent_cascade import message_outbox, settings
from agent_cascade.settings import (DEFAULT_MAX_TURNS, DEFAULT_TOKEN_BUDGET,
                                    EFFORT_LEVEL_DEFAULT, effective_effort_level,
                                    effort_budgeting_forced_off)
from agent_cascade.budget_words import budget_allocation_notice
from agent_cascade.engine.system_prompt import (SECTION_SESSION_METADATA, insert_after_identity,
                                                soul_base_content, upsert_section)
from agent_cascade.shared_init import STABLE_SYSTEM_PROMPT_CLASSES

if TYPE_CHECKING:
    from agent_cascade.agent_pool import AgentPool
    from agent_cascade.execution_engine import ExecutionEngine


# ── L1 prefix-stability lint ──────────────────────────────────────
# llama.cpp's KV prefix cache only hits while the leading prompt prefix —
# conversation[0] — is byte-identical between runs. For "stable" system-agent
# classes (STABLE_SYSTEM_PROMPT_CLASSES) the RUNTIME gate in
# engine/helpers._build_session_metadata keeps the per-run identity fields
# (Supervisor name + log filename, own log path) out of conversation[0]. Nothing,
# however, asserted that a future edit cannot smuggle one back in.
#
# This is that guard. The patterns below are where the lint DEFINES the volatile
# fields; the producer that emits them (helpers._build_session_metadata) necessarily
# holds its own copies, so the two must stay in sync — the regression test asserts the
# literal labels, so a producer rename surfaces there rather than silently.
_VOLATILE_PREFIX_PATTERNS = (
    re.compile(r'Supervisor:'),           # caller identity + its timestamped log filename
    re.compile(r'Your log Path:'),        # per-run timestamped log path (…_%Y%m%d_%H%M%S.jsonl)
    re.compile(r'\d{4}-\d{2}-\d{2}'),     # wall-clock date (see _STABLE_PREFIX_CONSTANT_LINE)
)
# Line the runtime intentionally keeps in the stable block whose value is a PER-INSTANCE
# CONSTANT (captured once in AgentInstance.__post_init__, frozen with the prompt) — not
# per-run volatile: `- System: AgentCascade v… — YYYY-MM-DD HH:MM`. It matches the
# wall-clock pattern above but must not trip the guard. Stability is decided at the VALUE
# level (where the field is assigned), not the LINE level (it only looks like a timestamp).
_STABLE_PREFIX_CONSTANT_LINE = re.compile(r'^\s*-\s*System:\s*AgentCascade\b')


# ── Spawn brief size observability ─────────────────────────────────
# Worker sub-agents re-send their full ~13-15k system harness cold on every spawn
# (the STABLE_SYSTEM_PROMPT_CLASSES enrollment that would make it cacheable is the
# risky, user-pulled fix). Until that is decoupled, oversized
# call_agent briefs silently inflate that cold prefix. This constant is the
# pure-observability threshold: build_task_message warns when the context or task
# param exceeds it (~1.4k tokens). Warn only — no truncation, no rejection, no
# change to the spawned message.
_SPAWN_BRIEF_SIZE_WARN = 5400
# The 5400-char band is routine for Coder briefs (observed 6-7k in `task`), so it
# logs at DEBUG; only a genuinely pathological brief (> 2x the floor) escalates to
# WARNING. Warn-only in both tiers — no truncation, no rejection.
_SPAWN_BRIEF_SIZE_WARN_PATHOLOGICAL = 2 * _SPAWN_BRIEF_SIZE_WARN


def _clamp_effort_notch(notch: str, ceiling: str) -> str:
    """Clamp an effort notch to a ceiling notch (order = settings.EFFORT_LEVELS)."""
    if settings.EFFORT_LEVELS.index(notch) > settings.EFFORT_LEVELS.index(ceiling):
        return ceiling
    return notch


def _set_explicit_effort_override(instance, raw_value, ceiling: str) -> str:
    """Apply a call_agent effort_level request onto the child, clamped to ``ceiling``.

    Invalid values and requests above the ceiling clamp down to ``ceiling`` (never
    raise), mirroring the caller-clamped numeric budget behavior.
    """
    name = getattr(instance, 'instance_name', '?')
    raw = raw_value.strip().lower() if isinstance(raw_value, str) else ''
    if raw not in settings.EFFORT_LEVELS:
        logger.debug("Invalid effort_level=%r for %s, using caller's effort '%s'",
                     raw_value, name, ceiling)
        target = ceiling
    else:
        target = _clamp_effort_notch(raw, ceiling)
        if target != raw:
            logger.debug("effort_level='%s' for %s exceeds caller's '%s'; clamping to '%s'",
                         raw, name, ceiling, target)
    instance.effort_level_override = target
    return target


class PrefixStabilityError(RuntimeError):
    """Raised by _lint_stable_prefix when a volatile field renders into a stable-class
    conversation[0] Session Metadata section.

    Such a field busts the llama.cpp KV prefix cache on every run (the prefix stops
    matching from the first volatile token onward). The check itself raises hard so the
    build/CI regression test turns drift into a build failure; the runtime caller logs it
    non-fatally, because a cache miss is a perf regression that must not crash a live agent.
    """


def _extract_stable_metadata_lines(prefix_block: str) -> list:
    """Return the contiguous `- ` bullet lines of the `## Session Metadata` section.

    The volatile per-run fields are emitted by _build_session_metadata ONLY as
    `- Label: value` bullets, so the guard scans exactly those lines and nothing else.
    It stops at the first non-bullet line (the block trailer / the soul body), so static
    soul or skill prose is never scanned — no matter what a future soul edit contains.
    (An earlier heading-to-heading extraction did absorb soul prose and could false-positive
    on a date there, which would have hard-raised on a live stable-agent turn.)
    """
    lines = prefix_block.split('\n')
    start = next((i for i, line in enumerate(lines) if line.startswith('## Session Metadata')), None)
    if start is None:
        return []
    out = []
    for line in lines[start + 1:]:
        if not line.startswith('- '):
            break
        out.append(line)
    return out


def _lint_stable_prefix(prefix_block: str, *, tool_names: Optional[Sequence[str]] = None) -> None:
    """Guard: assert a stable-class conversation[0] Session Metadata carries no volatile field.

    Callers gate this to STABLE_SYSTEM_PROMPT_CLASSES. Two independent checks:
      1. The `## Session Metadata` bullet run must contain no pattern from
         _VOLATILE_PREFIX_PATTERNS, except the per-instance-constant System line.
      2. If `tool_names` is supplied, they must be in canonical (sorted) order — a
         reordering of the tool schema is itself a KV prefix bust (the same bust class as
         a changed token; cf. the OpenAI prompt-cache bust table). The schema is assembled
         outside lifecycle_manager, so this check is a SPEC-GUARD for a future production
         wiring (canonical sorted-order check): no production caller supplies `tool_names`
         yet, and it is exercised only by synthetic lists in the regression test. Not wired
         to a caller now (YAGNI).

    Raises PrefixStabilityError on the first violation; otherwise returns None.
    """
    for line in _extract_stable_metadata_lines(prefix_block):
        if _STABLE_PREFIX_CONSTANT_LINE.match(line):
            continue
        for pattern in _VOLATILE_PREFIX_PATTERNS:
            if pattern.search(line):
                raise PrefixStabilityError(
                    f'stable-class conversation[0] Session Metadata contains a volatile '
                    f'field matching {pattern.pattern!r}: {line!r} — this busts the KV prefix cache')
    if tool_names is not None and list(tool_names) != sorted(tool_names):
        raise PrefixStabilityError(
            f'stable-class tool schema is not in canonical (sorted) order — a reordering '
            f'busts the KV prefix cache: {list(tool_names)!r}')


def _inject_metadata_into_message(sys_msg: Message, pool: 'AgentPool', instance: AgentInstance) -> None:
    """Inject the Session Metadata block into a system message if not already present.

    This is the PERSISTING pre-log writer: it runs before logging so the
    metadata block reaches the JSONL on disk for every instance class. The per-turn
    refresh in engine/turn_setup._refresh_system_prompt() only updates an
    already-present block on a frozen prompt; on a fresh prompt it uses the shared
    upsert primitive so a block lost by a legacy path heals. Do NOT remove this call
    assuming the refresh covers persistence.

    Args:
        sys_msg: System Message object to modify in-place
        pool: AgentPool instance (needed for _build_session_metadata)
        instance: AgentInstance whose metadata should be injected
    """
    from agent_cascade.execution_engine import _build_session_metadata

    # Defensive guard for empty content
    if not sys_msg.content or not sys_msg.content.strip():
        return

    # Frozen prompt: skip injection (a missing heading on a frozen prompt is
    # pre-existing degradation, not a bug worth killing a live turn for).
    # Read under _compression_lock so the check and the write below are one
    # atomic unit against a concurrent freeze_system_prompt().
    with instance._compression_lock:
        if getattr(instance, '_system_prompt_frozen', False):
            logger.debug(
                '[SYS_PROMPT_FROZEN] metadata injection skipped on live %s', instance.instance_name)
            return

        if '## Session Metadata' not in sys_msg.content:
            meta_block = _build_session_metadata(pool, instance)
            if meta_block:
                sys_msg.content = upsert_section(
                    sys_msg.content, SECTION_SESSION_METADATA, meta_block,
                    insert=insert_after_identity)
        else:
            # A restored conv[0] already carries the block, but the version token
            # inside it was baked by a prior run and can be pre-upgrade. Re-stamp
            # only that token to the running version (per-session timestamp
            # preserved) before the prompt freezes, so the restored header reflects
            # the live version. Idempotent / KV-safe when the version already matches.
            from agent_cascade.engine.helpers import refresh_system_version_line
            sys_msg.content = refresh_system_version_line(sys_msg.content)


def _stamp_identity_to_instance_name(sys_msg, instance_name: str) -> None:
    """Stamp a system message's identity line to 'You are {instance_name}.' in place.

    Runs at instance-creation time, before the first JSONL write, so a fresh session's
    first logged system message is byte-faithful to the live prompt. Mirrors the in-memory
    identity rewrite in engine/turn_setup.py (same regex, same instance_name source), so
    disk and live prompt agree without turn_setup needing to re-rewrite on first turn.

    Idempotent: an already-correct identity line matches the pattern and rewrites to the
    identical bytes, so a second call (e.g. on reuse, or after build_system_message
    already stamped it) changes nothing and never produces a double stamp. Only the first
    identity occurrence is touched; body prose (e.g. 'You are a curious ...') does not
    match because it is not followed by a word character immediately before the period.

    Args:
        sys_msg: System message to mutate in place. Non-Message objects, empty content, and
            non-string content are left untouched. No message is added or removed.
        instance_name: Canonical instance name to stamp (instance.instance_name).
    """
    content = getattr(sys_msg, 'content', None)
    if not isinstance(content, str) or not content.strip():
        return
    pattern = r'(?i)You are\s+\w+\.'
    if re.search(pattern, content):
        sys_msg.content = re.sub(pattern, f"You are {instance_name}.", content, count=1)


class AgentLifecycleManager:
    """Manages agent instance lifecycle: creation, reuse, and configuration.

    This class handles:
    - Finding or creating instances (with reuse logic)
    - Building system and task messages
    - Propagating settings from parent to child
    - Initializing conversations and logger state

    Usage:
        manager = AgentLifecycleManager(pool)
        inst, is_reuse, session_was_loaded = manager.find_or_create_instance(...)
        sys_msg = manager.build_system_message(...)
        manager.propagate_settings(inst, caller_name, agent_class)
    """

    def __init__(self, pool):
        """Initialize with reference to AgentPool.

        Args:
            pool: AgentPool instance for template lookup and state management
        """
        self.pool = pool
        self._engine = None  # Lazy initialization

    @property
    def engine(self) -> 'ExecutionEngine':
        """Get engine reference (raises if not set)."""
        if self._engine is None:
            raise RuntimeError('AgentLifecycleManager._engine not set. Call ExecutionEngine.initialize().')
        return self._engine

    def set_engine(self, engine: 'ExecutionEngine') -> None:
        """Set engine reference after ExecutionEngine construction completes.

        This breaks the circular dependency during __init__.

        Args:
            engine: ExecutionEngine instance for cross-reference
        """
        self._engine = engine

    def _prepare_instance_for_reuse(self, inst, caller, nest_depth: int) -> None:
        """Re-point a reused instance's ownership + clear its per-run child/skill/stream state.

        Shared by :meth:`find_or_create_instance` and
        ``ExecutionEngine._acquire_reusable_system_agent`` so the two reuse paths stay in lockstep.
        Thread-safety: _children_lock for reading the old parent, _state_lock for mutating instance
        state, and _update_child_relationship to drop the stale link from the previous caller's
        children set. The old parent MUST be captured before it is overwritten.
        """
        # Update _nest_depth to reflect current call chain depth
        inst._nest_depth = nest_depth

        # Reset last_activity when reusing instance so the idle timer starts from the reuse event
        inst.last_activity = time.monotonic()

        # Clear old child tracking — reused instances start fresh with no children.
        # Track old parent for cleanup, then update to new caller (thread-safe).
        # Use _children_lock for pool.children and _state_lock for instance state.
        with self.pool._children_lock:
            old_parent = inst.parent_instance
        with inst._state_lock:
            inst.parent_instance = caller
            inst._child_instances.clear()

        # Clear stale auto-skill state from the previous run. The snapshot
        # (_auto_skill_task_output) shadows the new task's answer in
        # extract_instance_output(), and the one-shot flag would permanently
        # disable skill reflection for this instance on all future recalls.
        inst._auto_skill_task_output = None
        inst._auto_skill_source_task = None
        inst._auto_skill_proposed = False
        inst._auto_skill_dirty_stop = False

        # BUG_0618: reset the derived residency set. Unlike _loaded_skill_names (which survives
        # reuse and is re-merged from the conversation), _resident_skill_names GATES the rebuild
        # resolver — a stale set carried onto a reused/recalled instance would silently filter
        # skills out of the block. None = untracked, so the next rebuild re-derives residency
        # cleanly from the live block (no filtering, legacy behavior) until a cap site re-seeds it.
        inst._resident_skill_names = None

        # TG-STREAM F4: clear the stream-time push flags too — a reused
        # instance must not carry its previous run's "already pushed" state forward,
        # or the first text output / final answer of the new run would be suppressed.
        inst._tg_first_pushed = False
        inst._tg_final_pushed_phase = None
        inst._tg_first_pushed_text = None

        # Streaming partials (agent_instance.py:323) — reset_conversation() does NOT clear
        # _streaming_responses, so a reused instance would otherwise serve its previous run's stale
        # tail on the first frame. It is repopulated from the first LLM yield of the new run. Mirrored
        # in ExecutionEngine._acquire_reusable_system_agent so both reuse paths stay in lockstep.
        inst._streaming_responses = []

        # Remove from old parent's tracking even if new caller is None
        if old_parent is not None:
            self.pool._update_child_relationship(old_parent, inst.instance_name, add=False)

        # Clear a reused TERMINATED instance's stale termination signal.
        # find_or_create_instance explicitly permits reusing an instance whose state is IDLE OR
        # TERMINATED (the AFK-Admin direct-run dispatch relies on this for session continuity). This fix
        # lives in the shared _prepare_instance_for_reuse helper for consistency with its "both reuse
        # paths cannot drift" contract. The other caller, ExecutionEngine._acquire_reusable_system_agent,
        # already gates reuse on state==IDLE and rejects terminated instances, so a TERMINATED instance
        # cannot reach it through that path — the reset there is a defensive no-op, not a separate live
        # repro; the shared placement only prevents the gap from reappearing if a future caller loosens
        # those gates. Without clearing the signal, a reused TERMINATED instance still reports
        # pool.is_instance_terminated()==True, so the child's _stream_child_run bails at its very first
        # line and returns an empty conversation ("agent creation returned no output"). The only other
        # clear (find_or_create_instance's log_file branch) is gated on a log_file, which the AFK-Admin
        # dispatch never supplies, so it is unreachable there.
        # Mirrors _reset_terminated_compressor_for_retry (compression/agent_invoker.py): under
        # _state_lock clear is_terminated and do TERMINATED->IDLE (a terminal state has no normal
        # _transition() out, so set it directly), then under _pool_lock discard from terminated_instances
        # — the predicate ORs both surfaces (pool/slots.py is_instance_terminated), so both must be
        # cleared. Guarded on state==TERMINATED so an already-IDLE or live (RUNNING/SLEEPING/COMPLETING)
        # instance is a strict no-op and a live instance is never clobbered. The guard keys on state alone
        # (not the OR predicate), matching the proven sibling helper: terminate() transitions the flag, the
        # pool set, and the state together, so a TERMINATED-state instance is exactly the case that carries
        # all three stale markers; clearing unconditionally would risk erasing a concurrent terminate. Safe
        # because no engine.run() is in flight at reuse time (we are between dispatches), the same
        # precondition the compressor helper relies on; the L1 race guard still protects every race caller.
        with inst._state_lock:
            if inst.state == AgentState.TERMINATED:
                inst.is_terminated = False
                inst.state = AgentState.IDLE
                was_terminated = True
            else:
                was_terminated = False
        if was_terminated:
            # _pool_lock taken alone (never nested inside a per-instance lock), matching the
            # log_file-branch clear below. discard on an absent name is a no-op.
            with self.pool._pool_lock:
                self.pool.terminated_instances.discard(inst.instance_name)
            logger.info(f"[INSTANCE REUSE] '{inst.instance_name}' cleared stale TERMINATED state "
                        f"->IDLE before reuse")

    def find_or_create_instance(self,
                                agent_class: str,
                                instance_name: str,
                                caller: str,
                                nest_depth: int,
                                force_fresh: bool = False,
                                log_file: Optional[str] = None) -> Tuple[AgentInstance, bool, bool]:
        """Find existing inactive instance or create new one.

        Checks for an existing inactive (IDLE/TERMINATED) instance that can be reused.
        If no reusable instance exists, creates a new AgentInstance.

        Args:
            agent_class: Template class name
            instance_name: Unique instance identifier
            caller: Parent instance name
            nest_depth: Depth in call chain
            force_fresh: If True, always create new instance (for Security/Compressor)
            log_file: Optional path to a JSONL log file to load session history from

        Returns:
            Tuple of (instance, is_reuse, session_was_loaded) where is_reuse indicates
            if existing was reused and session_was_loaded indicates that conversation
            history was loaded from a log file
        """
        instance_name = self.pool._resolve_instance_name(instance_name)
        now = time.monotonic()
        existing = self.pool.instances.get(instance_name)
        # The KV birth TS is a STABLE session identity. If a prior instance already exists
        # under this name, this is a restart/reuse of the SAME session, so carry its kv_birth_ts
        # and the KV save key <name>_<birthTS> stays constant (load(key) finds the earlier save).
        # Captured here because the reuse logic below may set `existing` to None (active case).
        # force_fresh (Security/Compressor) is intentionally a brand-new session -> do NOT carry.
        prior_kv_birth = None if force_fresh else (
            getattr(existing, 'kv_birth_ts', None) if existing is not None else None)
        is_reuse = False
        inst = None  # Initialize to ensure it's always defined
        # Set when an ACTIVE same-named instance is about to be replaced by a fresh create.
        # The reuse branch nulls `existing` below, so without this the overwrite would be
        # silent on the non-force_fresh active path. Drives the warning further down.
        replacing_active = False

        # Skip reuse logic if force_fresh=True (for Security/Compressor agents)
        if not force_fresh and existing is not None:
            # Reuse existing instance if it's IDLE or TERMINATED (not currently
            # executing)
            existing_state = getattr(existing, 'state', None)
            if existing_state in (AgentState.IDLE, AgentState.TERMINATED):
                # Reuse existing inactive instance instead of creating new one
                inst = existing
                is_reuse = True

                # Update _nest_depth to reflect current call chain depth
                inst._nest_depth = nest_depth

                # Reset last_activity when reusing instance so the idle timer
                # starts from the reuse event
                inst.last_activity = now

                # Re-point ownership + clear per-run child/skill/stream state via the shared
                # helper (also used by ExecutionEngine._acquire_reusable_system_agent) so the two
                # reuse paths cannot drift.
                self._prepare_instance_for_reuse(inst, caller, nest_depth=nest_depth)

                logger.debug(f"[INSTANCE REUSE] '{instance_name}' ({agent_class}) reusing existing inactive instance. "
                             f"Conversation history will be preserved and extended.")
            else:
                # Existing instance is still active
                # (RUNNING/SLEEPING/COMPLETING), fall through to create new one
                replacing_active = True
                existing = None  # Clear so we don't incorrectly log about reusing an active instance

        if inst is None or not is_reuse:
            # Create new instance (existing is None or still active)
            inst = AgentInstance(
                instance_name=instance_name,
                agent_class=agent_class,
                conversation=[],
                max_turns=None,  # Will be set below via settings propagation
                parent_instance=caller,
                created_at=now,
                last_activity=now,
                compression_summary=None,
                latest_marker_index=-1,
                _nest_depth=nest_depth,
            )
            # BUG_0508 G1: cross-tree trace_id (see pool/lifecycle.create_instance for the
            # semantics). The actual call_agent child-spawn path is here, not create_instance,
            # so a child inherits its caller's trace_id verbatim. This block runs ONLY on
            # genuine creation (the reuse branch above sets is_reuse=True and skips it), so a
            # reused/recalled instance keeps its original trace_id — instance keeps identity.
            # Falls back to a fresh mint when the caller has no trace_id (e.g. caller is a
            # root created before G1, or an ad-hoc/legacy spawn).
            parent_inst = self.pool.instances.get(caller) if caller else None
            parent_trace = getattr(parent_inst, 'trace_id', '') if parent_inst is not None else ''
            inst.trace_id = parent_trace or uuid.uuid4().hex[:12]
            # Carry the prior session's birth TS on a restart (do NOT re-mint) so the KV save
            # key stays stable across the restart. Only present when a same-named prior instance
            # existed and this is not a force_fresh run; a brand-new session keeps the stamp that
            # __post_init__ already minted.
            if prior_kv_birth:
                inst.kv_birth_ts = prior_kv_birth

            # Stamp the soul-body staleness marker for "refresh souls" (see
            # pool._apply_soul_refresh_to_existing_instances). This is the genuine-creation
            # branch: conv[0] is about to be built from the CURRENT template by the caller's
            # build_system_message → initialize_conversation, so the instance starts up-to-date
            # with the current soul-body hash. A subsequent no-disk-change refresh is then a true
            # no-op for this instance. Restored sessions (find_or_create's log_file branch reuses
            # an instance built by session_io, which leaves the marker at its None default) and
            # the pool.create_instance root path are intentionally left None so the first refresh
            # re-syncs an unknown-vintage conv[0].
            # _compute_template_hash is always present: AgentPool hardwires ConfigPersistMixin as
            # a base, so self.pool is always an AgentPool. Call it directly — a missing method would
            # be a wiring bug worth failing loud on, not a silent degrade-to-None.
            inst._soul_body_hash = self.pool._compute_template_hash(agent_class, instance=inst)

            if existing is not None or replacing_active:
                # Warn about overwriting an active instance
                logger.warning(f"[NEW INSTANCE] '{instance_name}' ({agent_class}) replacing active instance. "
                               f"Previous instance conversation will be replaced.")

        if not is_reuse:
            self.pool.instances[instance_name] = inst
            _known = getattr(self.pool, '_known_instance_names', None)
            if _known is not None:
                _known.add(instance_name)
            # A freshly-created instance is, by definition, not terminated. A prior
            # same-named instance may have been terminated and then dismissed, leaving
            # a stale entry in pool.terminated_instances (terminate_instance adds the
            # name to the set even after the instance is gone, for "terminated-and-gone"
            # status detection). is_instance_terminated() ORs that set with the instance
            # flag, so the stale entry would report this fresh instance as terminated and
            # its child run loop would bail before the first turn ("agent creation
            # returned no output" — the AFK-Admin dispatch symptom). Clear it so the
            # fresh instance runs. (Mirror of the reuse-path clear above; both reuse and
            # fresh-create must drop a stale termination signal for the same name.)
            with self.pool._pool_lock:
                self.pool.terminated_instances.discard(instance_name)
            logger.debug('[CALL_AGENT_DEBUG] _create_and_run_agent — new instance registered in pool for %s',
                         instance_name)

        # Update per-instance child tracking for this caller on BOTH the reuse and fresh-create
        # paths (the helper dedupes). The "remove from old parent" step is intentionally NOT done
        # here — it is already handled inside _prepare_instance_for_reuse(), which captures
        # old_parent under _children_lock before re-pointing ownership and drops the stale link.
        if caller is not None and caller != instance_name:
            self.pool._update_child_relationship(caller, instance_name, add=True)

        # Drain any durable messages sent to this name while it was absent from the
        # pool (a reaped / dismissed destination). Runs on BOTH the reuse and fresh-create
        # paths — the instance is now registered, so a same-named recipient can receive
        # them. Mirrors the log_file load below (a drain-on-registration step). The rename
        # in drain_into_pool is consume-once, so a message never double-fires. Best-effort:
        # an outbox failure must never abort instance creation.
        if settings.DURABLE_MESSAGE_OUTBOX_ENABLED:
            try:
                drained = message_outbox.drain_into_pool(self.pool, instance_name)
                if drained:
                    logger.info(
                        f"[OUTBOX] Drained {drained} durable message(s) into '{instance_name}' "
                        f"on {'reuse' if is_reuse else 'fresh'} registration.")
            except Exception as e:
                logger.warning(f"[OUTBOX] Drain failed for '{instance_name}': {e}", exc_info=True)

        # Load session history from log_file if provided
        session_was_loaded = False
        if log_file:
            # Don't dismiss all instances — we're just loading history into an existing instance
            status = self.pool.load_session_from_log(log_file,
                                                     target_instance=instance_name,
                                                     clear_sub_agents_before_load=False,
                                                     caller_name=caller)
            if status.startswith('Error'):
                logger.warning(f"[LOG_FILE_LOAD] Failed to load session for '{instance_name}': {status}")
                if status.startswith('Error: Log file not found'):
                    # A missing log file is a hard error, not a warn-and-continue.
                    # Other load errors (corrupt file, no messages) keep the existing
                    # warn-and-continue behavior.
                    raise LogFileNotFoundError(log_file)
            else:
                # load_session_from_log creates a new instance in the pool,
                # update our reference
                inst = self.pool.instances.get(instance_name) or inst
                logger.info(f"[LOG_FILE_LOAD] Loaded session for '{instance_name}': {status}")
                session_was_loaded = True

                # A resurrected instance must not be pre-terminated. BUG_0467: the PRIMARY
                # clear now happens inside load_session_from_log (it discards the loaded root
                # from pool.terminated_instances right after its _state_lock block), so in the
                # normal case the set is already clean by the time we get here and was_terminated
                # is False. This block is a redundant SAFETY NET for the narrow post-load window
                # in which a concurrent terminate (e.g. a DMS holder-pass, whose sub-agent names
                # never register a thread in pool._instance_threads and so their entry is
                # immortal) re-adds the name after the load's discard. Idempotent; discard on an
                # absent name is a no-op. Only runs on the log_file branch. Under _pool_lock (the
                # RLock guarding instances + terminated_instances); taken alone here — never
                # nested inside a per-instance lock.
                with self.pool._pool_lock:
                    was_terminated = instance_name in self.pool.terminated_instances
                    self.pool.terminated_instances.discard(instance_name)
                if was_terminated:
                    logger.info(f"[LOG_FILE_LOAD] Cleared stale termination marker for "
                                f"'{instance_name}' so the restored session can run.")

        # Give the child a back-reference to the pool so release_slot_permit can
        # recover the router via holder._pool_ref.api_router (slot_queue.py:578). Without this, call_agent
        # children (registered directly here, not via pool/lifecycle.py:90) silently skip the
        # _last_released_endpoint write + committed-marker cleanup on release. Set UNCONDITIONALLY on the
        # FINAL instance — placed AFTER the session-load block above because load_session_from_log can
        # reassign `inst` to a fresh instance, which would otherwise lose this reference.
        # Covers all three outcomes: fresh-creation, reuse, and session-restored. Touches no lock.
        inst._pool_ref = self.pool

        return inst, is_reuse, session_was_loaded

    def build_system_message(self, agent_class: str, instance_name: str) -> Message:
        """Build system message for new agent.

        Retrieves template and constructs system message with injected instance name.
        Session metadata injection is handled by _setup_turn for all agents uniformly.

        Args:
            agent_class: Template class name
            instance_name: Instance name to inject into template

        Returns:
            System Message object

        Raises:
            ValueError: If no template found for agent_class
        """
        template = self.pool.get_template(agent_class)
        if not template:
            logger.error('NO TEMPLATE for %s/%s', agent_class, instance_name)
            raise ValueError(f"No template for agent class {agent_class}")

        sys_content = soul_base_content(template, instance_name)
        return Message(role=SYSTEM, content=sys_content)

    def build_task_message(self, args: dict, caller: str, *,
                           effective_turn_cap: Optional[int] = None,
                           effort_level: Optional[str] = None) -> Message:
        """Build a plain-text task message from the explicit task and context arguments.

        No images are automatically forwarded from the parent conversation. If the
        caller needs the sub-agent to view an image, it should include the file path
        in the task text; the sub-agent can then call view_image on it.

        Matches main AC branch formatting: always wraps context and task with labeled sections,
        adds caller prefix to context section, and includes a closing instruction.

        Args:
            args: Tool arguments (task, context)
            caller: Parent instance name (used for the "This is a message from {caller}." prefix)

        Returns:
            Task Message object with plain-text content
        """
        task_text = args.get('task', '')
        context_text = args.get('context', '')

        # Flag oversized briefs (they inflate the worker's cold-prefix
        # cost). Measures the raw context/task params as passed to call_agent,
        # BEFORE caller_prefix/budget wrapping below. Warn only — pure
        # observability; the returned message is built identically afterwards.
        # Two-tier signal: the 5400-char band is routine for Coder briefs, so it
        # logs at DEBUG; only a genuinely pathological brief (> 2x the floor)
        # escalates to WARNING. Pure observability in both tiers — no truncation.
        _max_brief = max(len(context_text), len(task_text))
        if _max_brief > _SPAWN_BRIEF_SIZE_WARN_PATHOLOGICAL:
            logger.warning(
                f"spawn_brief_oversized: context={len(context_text)} chars, "
                f"task={len(task_text)} chars "
                f"(pathological threshold {_SPAWN_BRIEF_SIZE_WARN_PATHOLOGICAL})"
            )
        elif _max_brief > _SPAWN_BRIEF_SIZE_WARN:
            logger.debug(
                f"spawn_brief_oversized: context={len(context_text)} chars, "
                f"task={len(task_text)} chars (threshold {_SPAWN_BRIEF_SIZE_WARN})"
            )

        # Task 1: Include max_turns info in context when call_agent was called
        # with a custom turn budget
        # This lets the sub-agent know its allocated turn limit upfront
        max_turns_info = ''
        # Tokens mode takes precedence when a token_budget was requested; otherwise
        # the turn-budget notice stays byte-identical (turns-mode unchanged).
        if 'token_budget' in args and isinstance(args['token_budget'], int) and args['token_budget'] > 0:
            max_turns_info = budget_allocation_notice(args['token_budget'], 'tokens')
        elif isinstance(effective_turn_cap, int) and effective_turn_cap > 1:
            # Pre-resolved (caller-clamped, notch-clamped) cap from
            # _resolve_dispatch_budget; pool-free builder, so the caller
            # resolves it. A 1-turn cap is suppressed (single-turn runs).
            _note = None
            if isinstance(effort_level, str) and effort_level.strip().lower() in settings.EFFORT_TURN_CAPS:
                _lvl = effort_level.strip().lower()
                _note = 'Max Turns per Run' if _lvl == 'ultra' else f'{_lvl} effort'
            max_turns_info = budget_allocation_notice(effective_turn_cap, 'turns', note=_note)
        elif isinstance(effective_turn_cap, int) and effective_turn_cap == 1:
            max_turns_info = ''
        elif 'max_turns' in args and isinstance(args['max_turns'], int) and args['max_turns'] > 1:
            # Legacy pool-free fallback when no cap was pre-resolved
            # (system-agent / preview callers): raw value, as before.
            max_turns_info = budget_allocation_notice(args['max_turns'], 'turns')

        # Match main AC branch formatting behavior
        caller_prefix = f"This is a message from {caller}."
        if context_text:
            context_text = f"{caller_prefix}\n{context_text}"
        else:
            context_text = caller_prefix

        # BUG_0739: explicit expected-output schema for call_agent-side contracts.
        # Enforced only where a contract exists (expect/output given); dormant
        # otherwise — no `output` arg keeps the message byte-identical.
        _output = args.get('output')
        _output_section = ''
        if _output:
            import json as _json
            _output_text = _output if isinstance(_output, str) else _json.dumps(_output, indent=2)
            if _output_text.strip():
                _output_section = f'\n\nOutput: {_output_text}'
        task_text = f'Context: {context_text}{max_turns_info}\n\nTask: {task_text}{_output_section}\n\nPlease help with this task.'

        # Fallback for empty message (match main AC branch behavior)
        if not task_text.strip():
            task_text = 'Please proceed with your task.'

        return Message(role=USER, content=task_text)

    def initialize_conversation(
            self,
            instance: AgentInstance,
            sys_msg: Message,
            task_msg: Message,
            is_reuse: bool,
            instance_name: str,
            agent_class: str,
            from_external_load: bool = False) -> list:
        """Initialize or extend instance conversation.

        For reused instances: resets stale state, updates system message in-place,
        appends task message to preserved conversation, and syncs logger.

        For new instances: builds fresh [system, task] conversation, assigns to instance,
        and logs initial messages.

        Args:
            instance: AgentInstance to initialize
            sys_msg: System message
            task_msg: Task message
            is_reuse: Whether reusing existing instance
            instance_name: Instance name for logger access
            agent_class: Agent class for logger access
            from_external_load: If True, conversation was loaded from a log file and should be preserved

        Returns:
            Conversation list (either preserved or newly created)
        """
        # Idempotent safety net: the single system-prompt builder already stamps identity and
        # metadata into conv[0], so these calls normally no-op. They remain so the block still
        # reaches the JSONL on any path that bypasses the builder, and are unit-tested — harmless
        # to keep. They are NOT the sole persisting writer.
        _stamp_identity_to_instance_name(sys_msg, instance.instance_name)
        _inject_metadata_into_message(sys_msg, self.pool, instance)

        # L1 prefix-stability guard. Stable system-agent classes reuse their KV
        # prefix, so conversation[0] must not carry a per-run volatile field.
        # _build_session_metadata gates them at runtime; this asserts the rendered block
        # came out clean so drift is surfaced. A volatile field is a cache MISS (perf), not
        # a correctness fault — so log it LOUDLY but do not abort a live agent turn. The
        # build/CI regression test (test_stable_prefix_byte_identity.py) renders the real
        # templates and fails the build on the same condition, catching drift before ship.
        # No-op for non-stable classes.
        if instance.agent_class.lower() in STABLE_SYSTEM_PROMPT_CLASSES:
            try:
                _lint_stable_prefix(sys_msg.content)
            except PrefixStabilityError as exc:
                logger.error('[PREFIX_STABILITY] stable-class %s conversation[0] drift: %s',
                             instance.instance_name, exc)

        # Ensure logger metadata reflects the actual supervisor.
        # AgentInstanceLogger defaults to "System" — correct it to the real parent.
        # - New loggers: base_metadata is merged before _initial_save() → correct on disk.
        # - Existing loggers (recall/reuse): patch in-memory via update_supervisor().
        #   The on-disk value retains the original spawner (historically accurate).
        try:
            expected_supervisor = instance.parent_instance or 'User'
            log_inst = self.pool.get_logger(instance_name,
                                            agent_class,
                                            base_metadata={'supervisor': expected_supervisor,
                                                           'parent_instance': instance.parent_instance or ''})
            if log_inst.data['metadata'].get('supervisor') != expected_supervisor:
                log_inst.update_supervisor(expected_supervisor)
        except (AttributeError, KeyError, OSError) as e:
            logger.warning(f"Logger supervisor metadata update failed for {instance_name}: {e}")

        # Initialize before if/else so it's available for both branches.
        is_restored_session = False

        if is_reuse:
            # Thread-safe update of instance state for reuse
            with instance._compression_lock:
                # Reset stale state fields to prepare for the new task.
                instance.compression_summary = None
                instance.latest_marker_index = -1
                instance._generate_cfg_override = None
                instance.max_turns = None
                instance._current_turn = 0

                # Clear the is_terminated flag.
                instance.is_terminated = False
                # Clear the loop-termination reason so a reused child doesn't
                # report a stale cause on a later, unrelated termination.
                instance._terminated_reason = None

                # SLOT_LEAK HARDENING: Release any held slot permit BEFORE clearing it.
                # Normal case is a no-op (reused instances are IDLE/TERMINATED). Guards
                # against stale callbacks that would leak the pool permit (2026-08-16 deadlock).
                # Shared capture-nullify-release-log helper: atomic under _state_lock,
                # drop-reuse line only when a live permit was actually released.
                if getattr(instance, '_slot_release', None) is not None:
                    logger.warning(f"[SLOT_REUSE_RELEASE] '{instance.instance_name}' held a slot permit "
                                   f"on reuse (unexpected — should be IDLE/TERMINATED). Releasing before clearing.")
                from agent_cascade.slot_queue import release_slot_permit
                _reuse_pool = None
                try:
                    _sched = getattr(self.pool, 'scheduler', None)
                    if _sched is not None:
                        _held_key = getattr(instance, '_slot_key', None)
                        _reuse_pool = _sched._pools.get(_held_key) if _held_key else None
                except Exception:
                    pass
                release_slot_permit(instance,
                                    instance.instance_name,
                                    action='drop-reuse',
                                    context='on reuse',
                                    pool=_reuse_pool)

                # Preserve & extend the conversation.
                # Update system message in-place (first message is always
                # system)
                if instance.conversation and len(instance.conversation) > 0:
                    old_sys_msg = instance.conversation[0]

                    # Recall no-op: if system message unchanged, skip edit to preserve prefix cache.
                    if (sys_msg is old_sys_msg) or \
                            (getattr(sys_msg, 'role', None) == getattr(old_sys_msg, 'role', None)
                             and sys_msg.content == old_sys_msg.content):
                        # System prompt unchanged on recall — nothing to rewrite.
                        pass
                    else:
                        # Preserve old system message's timestamp so
                        # update_history() can match it as an update
                        if hasattr(old_sys_msg, 'timestamp') and old_sys_msg.timestamp:
                            try:
                                sys_msg.timestamp = old_sys_msg.timestamp
                            except AttributeError:
                                pass  # Fallback: generate new timestamp below

                        if not getattr(sys_msg, 'timestamp', None):
                            sys_msg.timestamp = datetime.datetime.now().isoformat()

                        # Update the existing system message with new template
                        # content
                        try:
                            instance.edit_message_in_place(0, sys_msg)  # centralized mutation API handles cache sync
                        except SystemPromptFrozenError:
                            logger.warning(
                                '[SYS_PROMPT_FROZEN] edit_message_in_place(0) blocked on live %s — '
                                'system prompt preserved', instance.instance_name)
                else:
                    # Fallback: prepend system message if conversation is empty
                    instance.insert_message_at_head(sys_msg)  # centralized mutation API handles cache sync

                # Get the preserved conversation (will be extended with task
                # below)
                conv = instance.conversation

                # conv is already set above with the system message updated in-place.
            instance.append_message(task_msg)  # centralized mutation API handles cache sync

            # Log the new task message directly instead of calling update_history() with the
            # trimmed working set: the forward-only search in update_history can miss matches
            # against the full history, causing buffer insertions → duplicates.
            try:
                log_inst = self.pool.get_logger(instance_name, agent_class,
                                                base_metadata={'parent_instance': instance.parent_instance or ''})
                log_inst.log_message(task_msg)

                # ── Tail sync check after task logging ──
                if getattr(self.pool.settings, 'tail_sync_check_enabled', True):
                    from agent_cascade.logger.tail_sync_check import check_and_log as _check_tail
                    with instance._compression_lock:
                        current_conv = list(instance.conversation)
                    _check_tail(instance_name, current_conv, log_inst.log_path, context='reused_instance_init')
            except Exception as e:
                logger.debug(f"Logging task message for reused {instance_name} failed (non-critical): {e}")
        else:
            # For new instances: check if session was loaded from a log file
            # (explicit parameter, not flag)
            with instance._compression_lock:
                if from_external_load:
                    # Session loaded from log file — only append task message,
                    # preserve restored conversation
                    instance.append_message(task_msg)  # Centralized mutation API handles cache sync

                    conv = instance.conversation
                    is_restored_session = True
                else:
                    # Build conversation: [system, task] for fresh instances
                    conv = [sys_msg, task_msg]
                    instance.rebuild_conversation(conv)  # centralized mutation API handles full cache invalidation

                    is_restored_session = False

            # Log messages to agent's JSONL file (outside lock — logger has its
            # own synchronization)
            # Note: Direct log_message calls are acceptable here because the
            # initialization path
            # runs single-threaded and messages are already in conversation
            # before logging.
            try:
                log_inst = self.pool.get_logger(instance_name, agent_class,
                                                base_metadata={'parent_instance': instance.parent_instance or ''})
                if is_restored_session:
                    log_inst.log_message(task_msg)
                else:
                    log_inst.log_message(sys_msg)
                    log_inst.log_message(task_msg)

                # ── Tail sync check after session init logging ──
                if getattr(self.pool.settings, 'tail_sync_check_enabled', True):
                    from agent_cascade.logger.tail_sync_check import check_and_log as _check_tail
                    with instance._compression_lock:
                        conv = list(instance.conversation)
                    _check_tail(instance_name, conv, log_inst.log_path, context='session_init')
            except Exception as e:
                logger.debug(f"Logging messages for {instance_name} failed (non-critical): {e}")

        return conv

    def _resolve_dispatch_budget(self, instance, caller, agent_class, call_agent_args=None):
        """Resolve a call_agent child's budget BEFORE its task message is built.

        Single source for the effort override, ``instance.max_turns`` and
        ``instance.token_budget``/``budget_unit`` that ``propagate_settings``
        used to compute after the fact. Returns
        ``(resolved_max_turns, effort_level, token_budget, budget_unit)`` where
        ``resolved_max_turns`` is the caller-clamped (not yet notch-clamped)
        bound; the caller applies ``settings.effective_turn_cap`` to it, the
        same formula ``run_loop._effort_max_turns`` enforces.

        ``call_agent`` exposes only ``effort_level`` (same-or-lower than the
        caller's effective notch). Explicit ``effort_level`` wins over
        auto-effort; omitted inherits the caller's effective effort. The
        hidden legacy numeric ``max_turns`` / ``token_budget`` args still
        resolve through the old caller-clamped path for in-flight callers
        (back-compat), gated by ``enable_agent_budgeting``.

        Early-return parity: when there is no ``api_router`` / caller /
        caller template, ``propagate_settings`` never writes ``max_turns``,
        so this returns ``(None, pool-dial effort, ...)`` and
        ``effective_turn_cap(None, ...)`` reproduces enforcement exactly.
        """
        pool = getattr(self, 'pool', None)
        _pool_settings = getattr(pool, 'settings', None) if pool is not None else None
        _pool_dial = getattr(_pool_settings, 'effort_level', EFFORT_LEVEL_DEFAULT) \
            if _pool_settings is not None else EFFORT_LEVEL_DEFAULT
        _fallback = (None, effective_effort_level(_pool_dial, instance),
                     getattr(instance, 'token_budget', 0) or 0,
                     getattr(instance, 'budget_unit', 'turns'))
        _fallback_dial = effective_effort_level(_pool_dial, None)
        if call_agent_args is not None and call_agent_args.get('effort_level') is not None:
            # No caller lookup available: clamp to the pool dial (the caller's
            # notch is the dial when it has no per-instance override).
            _target = _set_explicit_effort_override(
                instance, call_agent_args.get('effort_level'), _fallback_dial)
            instance.auto_effort_score = None
            _fallback = (None, _target,
                         getattr(instance, 'token_budget', 0) or 0,
                         getattr(instance, 'budget_unit', 'turns'))
        if pool is None or not hasattr(pool, 'api_router') or not pool.api_router:
            return _fallback
        try:
            caller_inst = pool.get_instance(caller)
        except Exception:
            return _fallback
        if not caller_inst:
            return _fallback
        try:
            caller_template = pool.get_template(caller_inst.agent_class)
        except Exception:
            return _fallback
        if not caller_template or not hasattr(caller_template, 'llm'):
            return _fallback

        caller_max_turns = getattr(caller_inst, 'max_turns', None) or DEFAULT_MAX_TURNS
        _pool_dial_norm = effective_effort_level(_pool_dial, None)
        caller_effort = effective_effort_level(_pool_dial, caller_inst)

        if call_agent_args is not None:
            explicit_effort = call_agent_args.get('effort_level')
            if explicit_effort is not None:
                # Explicit selection wins over auto-effort for this dispatch.
                instance.auto_effort_score = None
                _set_explicit_effort_override(instance, explicit_effort, caller_effort)
            elif getattr(_pool_settings, 'auto_effort_enabled', False):
                from agent_cascade.effort_estimator import apply_auto_effort
                apply_auto_effort(
                    pool, instance,
                    task=str(call_agent_args.get('task') or ''),
                    context=str(call_agent_args.get('context') or ''),
                    agent_class=agent_class,
                )
                _auto_override = getattr(instance, 'effort_level_override', None)
                _auto_norm = (_auto_override.strip().lower()
                              if isinstance(_auto_override, str) else '')
                if _auto_norm in settings.EFFORT_LEVELS:
                    _clamped = _clamp_effort_notch(_auto_norm, caller_effort)
                    if _clamped != _auto_norm:
                        logger.debug("Auto-effort notch '%s' for %s exceeds caller's '%s'; "
                                     "clamping to '%s'", _auto_norm,
                                     getattr(instance, 'instance_name', '?'),
                                     caller_effort, _clamped)
                    instance.effort_level_override = _clamped
                else:
                    # Estimator inert/failed: inherit caller's effective notch.
                    instance.effort_level_override = (
                        caller_effort if caller_effort != _pool_dial_norm else None)
            else:
                instance.auto_effort_score = None
                # Omitted: inherit the caller's effective effort. Keep the override
                # unset when it equals the pool dial (byte-identical to old behavior).
                instance.effort_level_override = (
                    caller_effort if caller_effort != _pool_dial_norm else None)

        _effort = effective_effort_level(
            getattr(_pool_settings, 'effort_level', EFFORT_LEVEL_DEFAULT), instance)
        if effort_budgeting_forced_off(_effort):
            enable_agent_budgeting = False
        else:
            enable_agent_budgeting = getattr(_pool_settings, 'enable_agent_budgeting', True) \
                if _pool_settings is not None else True

        if call_agent_args and 'max_turns' in call_agent_args and enable_agent_budgeting:
            requested_max = call_agent_args['max_turns']
            if not isinstance(requested_max, int) or requested_max < 1:
                logger.debug(
                    f"Invalid max_turns={requested_max} for {instance.instance_name}, using caller's limit")
                resolved_max = caller_max_turns
            else:
                resolved_max = min(requested_max, caller_max_turns)
        else:
            resolved_max = caller_max_turns
        instance.max_turns = resolved_max

        caller_token_budget = (
            getattr(caller_inst, 'token_budget', 0) or getattr(
                _pool_settings, 'token_budget', DEFAULT_TOKEN_BUDGET)
            if _pool_settings is not None else getattr(caller_inst, 'token_budget', 0)
        )
        if call_agent_args and 'token_budget' in call_agent_args and enable_agent_budgeting:
            requested_tok = call_agent_args['token_budget']
            if not isinstance(requested_tok, int) or requested_tok < 1:
                logger.debug(f"Invalid token_budget={requested_tok} for {instance.instance_name}, using caller's")
                resolved_tok = caller_token_budget
            else:
                resolved_tok = min(requested_tok, caller_token_budget) if caller_token_budget else requested_tok
            resolved_unit = 'tokens'
        else:
            resolved_tok = caller_token_budget
            resolved_unit = getattr(caller_inst, 'budget_unit', 'turns')
        instance.token_budget = resolved_tok
        instance.budget_unit = resolved_unit
        return (resolved_max, _effort, resolved_tok, resolved_unit)

    def propagate_settings(
        self,
        instance: AgentInstance,
        caller: str,
        agent_class: str,
        call_agent_args: dict = None,
        resolved_budget=None,
    ) -> None:
        """Propagate settings from caller to child instance.

        Propagates max_turns and disabled_tools from the caller agent's configuration
        to the child instance. Uses single lock scope to prevent race conditions where
        another thread reads partial state.

        Note: max_input_tokens is NOT propagated here. It is resolved dynamically
        at call time via _resolve_max_tokens(), which consults the API Router for
        live endpoint values (enabling failover). Baking it into the override would
        freeze the value at spawn time and block router updates.

        Args:
            instance: Child instance to configure
            caller: Parent instance name
            agent_class: Child's agent class
            call_agent_args: Optional args dict from the call_agent tool invocation.
                           If it contains 'max_turns', that value is used (capped by caller's limit).

        Note:
            If target template has no LLM config, max_turns is still set but
            disabled_tools propagation is skipped.
        """
        if not hasattr(self.pool, 'api_router') or not self.pool.api_router:
            logger.debug('Settings propagation skipped — no api_router on pool')
            return

        try:
            caller_inst = self.pool.get_instance(caller)
            if not caller_inst:
                return

            caller_template = self.pool.get_template(caller_inst.agent_class)
            if not caller_template or not hasattr(caller_template, 'llm'):
                return

            # Use caller instance's override first (has user's UI settings),
            # fall back to template's generate_cfg
            llm_cfg = getattr(caller_inst, '_generate_cfg_override', None) or getattr(
                caller_template.llm, 'generate_cfg', {})

            # Budget resolution (auto-effort, max_turns, token_budget) is
            # hoisted into _resolve_dispatch_budget so _initialize_child_run
            # can build the task message first. Reuse the pre-resolved tuple
            # when supplied (initialize_conversation may have nulled
            # instance.max_turns since); otherwise resolve here. Either way
            # apply_auto_effort fires exactly once per dispatch.
            if resolved_budget is None:
                resolved_budget = self._resolve_dispatch_budget(
                    instance, caller, agent_class, call_agent_args=call_agent_args)
            instance.max_turns = resolved_budget[0]
            instance.token_budget = resolved_budget[2]
            instance.budget_unit = resolved_budget[3]

            # Tiered routing (BUG_0503): a fresh/rotated child always starts unsticky —
            # the sticky flag is per-session and must never leak across dispatches.
            instance.routed_tier = None
            instance._preferred_endpoint_id = None  # BUG_0743 residual memo, with sticky

            target_template = self.pool.get_template(agent_class)
            if not target_template or not getattr(target_template, 'llm', None):
                # Target template has no LLM — skip settings propagation but
                # continue execution
                logger.warning(f"Target agent instance ({agent_class}) template has no LLM config — "
                               f"skipping settings propagation (disabled_tools only)")
                return

            # Do NOT bake max_input_tokens into _generate_cfg_override here.
            # Doing so freezes the value at spawn time and short-circuits
            # _resolve_max_tokens() from consulting the API Router for live
            # endpoint values on failover. Per-instance overrides should only
            # contain max_input_tokens when explicitly set via UI (_apply_ui_config),
            # which is already handled correctly there.
            with self.pool._state_lock:
                # Propagate non-LLM config settings from caller to child instance.
                if llm_cfg:
                    cfg = (target_template.llm.generate_cfg or {}).copy()

                    # Ensure max_input_tokens is NOT baked into the override,
                    # so _resolve_max_tokens() can consult the API Router dynamically.
                    cfg.pop('max_input_tokens', None)

                    # Merge UI-level settings from caller's config that should
                    # propagate to children.
                    # Keys in NON_LLM_KEYS are excluded so each agent uses its
                    # own model config (includes max_input_tokens, max_turns, etc.).
                    for k, v in llm_cfg.items():
                        if k not in NON_LLM_KEYS and v is not None:
                            cfg[k] = v

                    instance._generate_cfg_override = cfg

                self._resolve_child_disabled_tools(
                    instance, caller, caller_template, caller_inst,
                    target_template, agent_class,
                )
        except Exception as e:
            logger.debug(f"Settings propagation from {caller} to instance failed (non-critical): {e}")

    def _resolve_child_disabled_tools(self, instance, caller, caller_template, caller_inst,
                                      target_template, agent_class):
        """Centralized disabled_tools resolution — see agent_cascade.utils.disabled_tools."""
        from agent_cascade.utils.disabled_tools import (merge_disabled_tools, normalize_disabled_tools,
                                                        resolve_disabled_tools_for_agent)

        # Resolve caller's full disabled set (includes class defaults via resolver)
        caller_type = getattr(caller_template, 'agent_type', '') or ''
        caller_name = getattr(caller_template, 'name', '') or ''
        caller_disabled = resolve_disabled_tools_for_agent(
            instance_override=getattr(caller_inst, '_generate_cfg_override', None),
            template_cfg=getattr(caller_template.llm, 'generate_cfg', None),
            agent_name=caller_name,
            agent_type=caller_type,
        )

        # Also resolve disabled tools FOR THE CHILD AGENT from the
        # caller's per-agent dict.
        target_name = getattr(target_template, 'name', '') or agent_class
        target_type = getattr(target_template, 'agent_type', '') or ''
        if not target_type:
            target_type = getattr(instance, 'agent_class', '') or ''

        # Read the live pool entry for the child's class FIRST.
        # A live pool entry is explicit user config for that class, but the
        # caller's _generate_cfg_override may be None (unwarmed caller, and
        # the reuse path which nulls it in initialize_conversation). Resolving
        # from a None override leaves the resolver's Layer-4 gate at
        # has_explicit_config=False, which attaches the read-only
        # DEFAULT_NEW_AGENT_DISABLED_TOOLS baseline to the child override.
        # The live-pool union below can only ADD disabled tools, so a pool
        # entry like {'Researcher': ['forget_last']} could never re-enable
        # baseline tools (shell_cmd/write_file/edit_file/...). Feeding the
        # pool entry through instance_override flips has_explicit_config=True
        # so the baseline is skipped and the pool entry becomes authoritative
        # for the child. Soul/discovered agents WITHOUT a pool entry keep the
        # baseline (intended read-only-by-default behavior).
        pool_entry = set()
        if self.pool and hasattr(self.pool, 'get_ui_disabled_tools_for_agent'):
            raw_pool_entry = self.pool.get_ui_disabled_tools_for_agent(target_name, target_type)
            if isinstance(raw_pool_entry, (set, frozenset, list, tuple)):
                pool_entry = set(raw_pool_entry)

        caller_override = getattr(caller_inst, '_generate_cfg_override', None)
        child_override_src = caller_override
        if pool_entry:
            # Preserve the caller's explicit dict-form entries (e.g. per-agent
            # {'Compressor': [...]}). The pool entry is class-level and already
            # reached the child via caller_disabled below, so
            # replacing a flat form with this targeted dict loses nothing.
            base_override = dict(caller_override) if isinstance(caller_override, dict) else {}
            caller_dt = base_override.get('disabled_tools')
            if isinstance(caller_dt, dict):
                merged_dt = dict(caller_dt)
                merged_dt[target_name] = sorted(pool_entry | normalize_disabled_tools(caller_dt.get(target_name)))
            else:
                merged_dt = {target_name: sorted(pool_entry)}
            base_override['disabled_tools'] = merged_dt
            child_override_src = base_override

        child_disabled_from_caller_cfg = resolve_disabled_tools_for_agent(
            instance_override=child_override_src,
            template_cfg=getattr(caller_template.llm, 'generate_cfg', None),
            agent_name=target_name,
            agent_type=target_type,
        )

        # Propagate caller's disabled tools into child instance override.
        # Merge with any existing disabled_tools already on the child config.
        cfg = (copy.deepcopy(instance._generate_cfg_override) if instance._generate_cfg_override else
               (target_template.llm.generate_cfg or {}).copy())

        existing_disabled = normalize_disabled_tools(cfg.get('disabled_tools'))
        # The caller's disabled tools restrict the child only to the extent the
        # caller was *explicitly* configured with them. A caller whose override
        # and template both lack 'disabled_tools' resolves to the read-only
        # DEFAULT_NEW_AGENT_DISABLED_TOOLS baseline purely by absence (unwarmed
        # caller / reuse-nulled override). OR-ing that inherited baseline into the
        # child would silently re-disable tools the child's own UI config enables —
        # the pool union below can only ADD, never subtract, so an explicitly
        # configured child (e.g. a Reviewer) would lose shell_cmd/write_file/
        # edit_file/code_interpreter it never asked to lose. Mirror the child-side
        # has_explicit_config flip above: when the child has a live pool entry,
        # drop the caller's baseline-by-absence contribution so only caller-INTENDED
        # disables propagate. Tools the child's config truly disables are re-added
        # by the pool union below, so nothing caller-intended is lost.
        caller_effective = caller_disabled
        caller_gen_cfg = getattr(caller_template.llm, 'generate_cfg', None)
        caller_has_explicit = (
            (isinstance(caller_override, dict) and 'disabled_tools' in caller_override)
            or (isinstance(caller_gen_cfg, dict) and 'disabled_tools' in caller_gen_cfg)
        )
        if pool_entry and not caller_has_explicit:
            # Strip the baseline-by-absence so only caller-INTENDED disables
            # propagate. For admin/reviewer the read-only floor is re-applied
            # independently at engine/system_agent.py, engine/helpers.py, and
            # engine/tool_execution.py — see REVIEWER/ADMIN_CLASS_READ_ONLY_DISABLED_TOOLS.
            caller_effective = caller_disabled - DEFAULT_NEW_AGENT_DISABLED_TOOLS
        merged = merge_disabled_tools(existing_disabled, caller_effective)
        # Also merge child-specific disabled tools extracted from
        # caller's per-agent dict.
        merged = merge_disabled_tools(merged, child_disabled_from_caller_cfg)

        # Check live pool config for real-time tool updates.
        # (pool_entry was already read above for the baseline
        # decision; re-unioning it here is idempotent and keeps caller
        # explicit disables additive.)
        merged = merge_disabled_tools(merged, pool_entry)

        cfg['disabled_tools'] = list(merged)  # store as list for JSON serialization
        instance._generate_cfg_override = cfg
