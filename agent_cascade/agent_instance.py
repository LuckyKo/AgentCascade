"""
Unified Agent Instance Model — Phase 1 of the AgentCascade Architecture Rewrite.

Every agent (including the "main" orchestrator) is represented as an AgentInstance.
There is no inheritance hierarchy — the orchestrator is simply the first instance
created in the pool with agent_class="Orchestrator".

"""

import datetime
import json  # Serializes non-string values in cache previews
from agent_cascade.log import _AppLoggerProxy
import threading
import time
import uuid
from collections import deque  # Rolling buffer for cache pool
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, List, Optional, Set, Tuple

from agent_cascade.llm.schema import SYSTEM, Message
from agent_cascade.settings import (
    AGENT_IDLE_CHECK_INTERVAL, AGENT_IDLE_TIMEOUT, AGENT_MAX_AUTO_ROLLBACKS, AGENT_MAX_NESTING_DEPTH, AGENT_MAX_WORKERS,
    AGENT_SLEEPING_TIMEOUT, AGENT_SLEEPING_WAKEUP_INTERVAL, AUTO_ASYNC_TIMEOUT_THRESHOLD, AUTO_EFFORT_ENABLED, AUTO_EFFORT_ESTIMATOR, AUTO_SKILL_EXTRA_TURNS, AUTO_SKILL_MIN_TURNS, CACHE_POOL_ENABLED, CACHE_POOL_SIZE, CACHE_THRESHOLD_CHARS, HOLDER_DMS_WINDOW_S, HOLDER_DMS_MAX_BOUND_S,
    CI_EXECUTION_TIMEOUT, CI_STALE_CONTAINER_TTL, CI_WATCHDOG_TIMEOUT, CLI_AGENT_AGY_AUTH_VOLUME, CLI_AGENT_RATE_LIMIT_SECONDS, CLI_AGENT_TIMEOUT, CLI_AGENT_PATHS_RO_DEFAULT, COMPRESSION_CONSOLIDATION_THRESHOLD, COMPRESSION_COUNT_TRIGGER_ENABLED, COMPRESSION_FORCE_THRESHOLD, COMPRESSION_KV_PRECHECKPOINT, COMPRESSION_KV_PRECHECKPOINT_THRESHOLD, COMPRESSION_MARKER_PILE_MIN_TOKENS,
    COMPRESSION_MIN_USAGE_PCT, COMPRESSION_REVIEW_MAX_RETRIES, COMPRESSION_SECURITY_CHECK_TIMEOUT, COMPRESSION_SIZE_TRIGGER_ENABLED, COMPRESSION_TIMEOUT, COMPRESSION_WARNING_BAND_DEDUP, COMPRESSION_WARNING_BAND_SIZE, COMPRESSION_WARNING_THRESHOLD,
    DEFAULT_AUTO_SKILL_MODE, DEFAULT_COMPRESSION_CONTEXT_RESERVE_TOKENS, DEFAULT_COMPRESSION_COOLDOWN_SECONDS,
    DEFAULT_COMPRESSION_MAX_ATTEMPTS, DEFAULT_COMPRESSION_PROACTIVE_THRESHOLD, DEFAULT_LOAD_SKILL_MODE,
    DEFAULT_MAX_TURNS, DEFAULT_TOKEN_BUDGET, DISMISS_THREAD_JOIN_TIMEOUT, EFFORT_LEVEL_DEFAULT, MAX_CLI_AGENT_CHILDREN, SAFE_MODE_AUTO_RAM_FLOOR_MB, SAFE_MODE_AUTO_VRAM_FLOOR_MB, SELF_COMPRESSION_ENABLED, SKILL_BANDIT_WEIGHT, SKILL_SELECTOR_MODE_KEYWORD, SOFT_TURN_LIMIT, STREAM_MAX_SILENCE_SECONDS,
    STATE_SAVE_COOLDOWN_S, STATE_SAVE_MIN_CONTEXT_TOKENS, STREAM_MAX_TOTAL_SECONDS, SYSTEM_AGENT_IDLE_TIMEOUT, WARM_AGENT_IDLE_TIMEOUT, TOOL_LOOP_DETECTION_ENABLED, TOOL_LOOP_SIM_THRESHOLD,
    LOOP_EXACT_ROLLBACK_ENABLED, LOOP_FUZZY_WARNING_ENABLED, TOOL_LOOP_FUZZY_ROLLBACK_ENABLED,
    UNLOAD_UNUSED_TOOLS_POST_COMPRESSION)

logger = _AppLoggerProxy()


class AgentState(Enum):
    """Agent lifecycle states for the state machine.

    States and valid transitions:
    - IDLE: Agent exists but is not currently executing (initial state after creation)
    - RUNNING: Agent is actively processing inside engine.run()
    - SLEEPING: Agent is waiting for async background tools to complete
    - COMPLETING: Agent has finished its work, cleaning up
    - TERMINATED: Agent has been terminated (final state)

    Valid transitions are enforced by _transition() method.

    The state machine fully replaces the old is_active boolean field:
    - IDLE replaces is_active=False (agent not executing)
    - RUNNING replaces is_active=True (agent executing)
    """
    IDLE = auto()
    RUNNING = auto()
    SLEEPING = auto()
    COMPLETING = auto()
    TERMINATED = auto()


# States considered "active" — agent is executing or waiting, not idle/terminated.
# Used for termination checks, dismissal guards, and activity tracking.
ACTIVE_STATES: set[AgentState] = {AgentState.RUNNING, AgentState.SLEEPING, AgentState.COMPLETING}


# Prefix identifying quick-job "solo" instances (ephemeral job personas minted
# parentless). They share the session root's parent_instance is None shape but must
# NOT inherit root privileges (idle-dismiss protection, dismiss-anything authority).
# Centralized so the guards in idle_manager, tool_dispatcher and ws_handlers stay in sync.
QUICK_JOB_INSTANCE_PREFIX = 'job-quick_'


def is_quick_job_instance(name: str) -> bool:
    """True if ``name`` is a quick-job solo instance (parentless like the session root)."""
    return name.startswith(QUICK_JOB_INSTANCE_PREFIX)


class InvalidStateTransition(Exception):
    """Raised when an invalid state transition is attempted."""

    def __init__(self, current_state: AgentState, new_state: AgentState):
        self.current_state = current_state
        self.new_state = new_state
        super().__init__(f"Invalid transition from {current_state.name} to {new_state.name}")


class SystemPromptFrozenError(Exception):
    """Raised when a mutation targets conversation[0] of a frozen live instance.

    Public (no underscore) because it is imported across the module boundary by
    lifecycle_manager.py, which wraps its single index==0 edit call in
    try/except and logs a [SYS_PROMPT_FROZEN] warning.
    """


# ── Cache Pool Data Structures ────────────────────────────────────────────────


@dataclass(slots=True)
class CacheEntry:
    """Single entry in the argument/output cache pool.

    Stores a tool argument dict or output string along with metadata
    for display and resolution via {USE_CACHED_ENTRY_N} syntax.
    """
    index: int  # Sequential N for {USE_CACHED_ENTRY_N} (monotonic, never wraps)
    category: str  # "arg" or "output"
    source_tool: str  # Tool name that generated this entry
    value: Any  # Full cached value (for resolution via deep copy)
    preview: str  # Truncated display string (< 200 chars)
    char_count: int  # Length of full string representation


class ArgumentCachePool:
    """Thread-safe rolling cache pool for tool arguments and outputs.

    Per-instance scope with a fixed-size deque that wraps around,
    overwriting oldest entries when the limit is reached.

    Indices grow monotonically (never reset). An evicted entry's index
    becomes stale — lookups return None, which signals callers to leave
    placeholders as-is.
    """
    __slots__ = ('_entries', '_lock', '_next_index', 'max_size', 'enabled')

    def __init__(self, max_size: int = 50):
        self._entries: deque[CacheEntry] = deque(maxlen=max_size)
        self._lock = threading.Lock()
        self._next_index = 1  # Monotonically increasing (never wraps/reset)
        self.max_size = max_size
        self.enabled = True  # Toggle on/off

    def add(self, category: str, source_tool: str, value: Any, threshold: int = 0) -> int:
        """Add entry and return its index N. Returns -1 when disabled or below threshold.

        Args:
            category: "arg" or "output"
            source_tool: Tool name (e.g. "read_file", "read_file.path")
            value: The value to cache
            threshold: Min char count to trigger caching (0 = always cache)
        """
        # Serialize to string for preview/length — with error handling
        try:
            val_str = json.dumps(value) if not isinstance(value, str) else value
        except (TypeError, ValueError):
            # Fallback for unserializable objects (e.g., custom types, cycles)
            val_str = str(value)

        # Skip if below threshold
        if len(val_str) <= threshold:
            return -1

        # Store head + tail for meaningful mid-truncation display (start ... end)
        if len(val_str) > 200:
            preview = val_str[:100] + val_str[-100:]
        else:
            preview = val_str

        with self._lock:
            # Check enabled flag inside lock to avoid race with config toggle
            if not self.enabled:
                return -1

            entry = CacheEntry(
                index=self._next_index,
                category=category,
                source_tool=source_tool,
                value=value,
                preview=preview,
                char_count=len(val_str),
            )
            self._entries.append(entry)  # deque maxlen handles eviction automatically
            idx = self._next_index
            self._next_index += 1
            return idx

    def get(self, index: int) -> Optional['CacheEntry']:
        """Look up entry by its N index. Returns None if evicted or not found."""
        with self._lock:
            for entry in reversed(self._entries):
                if entry.index == index:
                    return entry
            return None  # Entry was evicted (too old) — caller should leave placeholder as-is

    def get_state_summary(self, max_display: int = 10) -> str:
        """Return truncated state string for system_info display.

        Uses _next_index as the insert head to show [idx-max_display : idx] range.
        Format (one line per entry, no code blocks):
          [N=  1] [OUT] system_info        (1247 chars)  "preview_head ... preview_tail"
        """
        with self._lock:
            entries = list(self._entries)
            head = self._next_index  # Next index to be assigned (exclusive upper bound)

        if not entries:
            return '  Cache Pool: empty\n'

        lines = [f"  Cache Pool: {len(entries)}/{self.max_size} entries (enabled={self.enabled})\n"]
        # Show entries in [head - max_display : head) range, newest first
        cutoff = head - max_display
        display_entries = [e for e in entries if e.index > cutoff]
        display_entries.sort(key=lambda e: e.index, reverse=True)
        for e in display_entries:
            marker = 'ARG' if e.category == 'arg' else 'OUT'
            # Escape whitespace as visible sequences (\n, \r, \t), then mid-truncate
            p = e.preview.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')
            if len(p) > 120:
                half = 50
                p = p[:half] + ' ... ' + p[-half:]
            # Pad source_tool to 24 chars for column alignment; wrap preview in quotes
            tool_label = f"{e.source_tool:<24}"
            lines.append(f"    [N={e.index:>3}] [{marker}] {tool_label}"
                         f"({e.char_count} chars)  \"{p}\"")

        older = [e for e in entries if e.index <= cutoff]
        if older:
            indices = ', '.join(str(e.index) for e in older[:5])
            lines.append(f"    ... and {len(older)} older entries (oldest: N={indices}...)")

        return '\n'.join(lines)


@dataclass(slots=True)
class AgentInstance:
    """
    The canonical representation of any agent — main or sub.

    Required fields (no default): instance_name, agent_class, conversation,
        created_at, last_activity, latest_marker_index.

    Optional fields (has defaults): state (default IDLE), and all remaining fields
        for compression, token tracking, nesting, etc.

    The instance_name uniquely identifies an agent in the pool.

    Design principle: AgentInstance is primarily DATA. All orchestration logic
    lives in ExecutionEngine, not here. This dataclass just holds state.

    State machine replaces the old is_active boolean field. Use the state property
    or is_running() helper method to check execution status.
    """

    # ── Identity (no defaults) ─────────────────────────────────────────
    instance_name: str  # Unique identifier (e.g., "Main", "Coder1", "Researcher3")
    agent_class: str  # Template class name (e.g., "Orchestrator", "coder", "researcher")

    # ── Conversation State (no defaults) ────────────────────────────────
    conversation: List[Message]  # Full cumulative history for this instance

    # ── Metadata (no defaults) ──────────────────────────────────────────
    created_at: float  # time.monotonic() timestamp
    last_activity: float  # time.monotonic() timestamp of last message

    # ── Compression State (no defaults) ─────────────────────────────────
    latest_marker_index: int  # Index in conversation where latest summary marker was inserted

    # ── Execution State (with defaults) ─────────────────────────────────
    state: AgentState = field(default=AgentState.IDLE)  # Current lifecycle state (default: IDLE, not RUNNING)
    _state_lock: threading.RLock = field(default_factory=threading.RLock)  # Lock for state transitions

    # SLEEPING state tracking fields (for async tools) - part of Execution State
    sleeping_since: Optional[float] = None  # time.monotonic() when entered SLEEPING state
    _last_wakeup_log: float = field(default=0.0)  # Last time wakeup message was logged
    _last_waiting_debug_log: float = field(default=0.0)  # Last time waiting debug message was logged (throttle)

    # LLM activity tracking (FIFO head-stall alarm): written by the
    # engine's LLM-call generator (start/end + per-chunk stamp). The pool reads
    # them getattr-guarded from the wait loop with _cond released — they are a
    # liveness signal for "is the holder actually making progress?", not part of
    # the state machine.
    _last_llm_activity: float = field(default=0.0)  # time.monotonic() of last LLM stream chunk (or LLM call start)
    _llm_call_active: bool = field(default=False)  # True between LLM call start and end
    # Set by _defer_drop_exit_release to the watch_stream reader-thread
    # completion Event of an abandoned run's LLM stream. The deferred drop-exit release WAITS
    # on it, and the reuse gate refuses to reclaim the held permit / reuse the instance while
    # it is unset (the endpoint is BUSY). None = no abandoned in-flight reader (inert).
    _stream_reader_done: Optional[threading.Event] = None

    # Holder-side DMS blocking-tool marker. Set to a 3-tuple
    # (tool_name, start_monotonic, bound_seconds) while the instance is inside a
    # legitimately-bounded blocking tool (shell_cmd / media_gen / image_gen); None otherwise.
    # The idle-checker's DMS pass reads it getattr-guarded and excludes the holder from
    # preemption while (now - start_monotonic) < bound_seconds. MUST be declared here — the
    # write sites (operation_manager/shell.py, tools/media_gen.py, tools/image_gen.py) assign to
    # it directly, so an undeclared attribute raises AttributeError on the first blocking tool.
    _in_blocking_tool: Optional[Tuple[str, float, float]] = field(
        default=None
    )  # (tool_name, start_monotonic, bound_seconds) while in a bounded blocking tool; None otherwise

    # ── Remaining Fields with defaults ──────────────────────────────────
    is_terminated: bool = False  # Set when terminate_instance() is called on this instance
    restricted_shell: bool = False  # Set True in _create_system_agent; shell_cmd hard-rejects non-read-only commands (no user approval for system agents)
    max_turns: Optional[int] = None  # Per-instance turn limit (None = use default 50)
    # Cost/token-budget Slice 2: additive per-instance budget on GENERATED
    # (completion-only) tokens. 0 = disabled (default OFF) so turns-mode is unchanged.
    # Set by call_agent (gated on enable_agent_budgeting) and read by run_loop tokens mode.
    token_budget: int = 0
    budget_unit: str = 'turns'  # 'turns' | 'tokens'; carried for child budget mode display/intent
    # Auto effort mode: per-dispatch effort notch chosen for THIS run, set by
    # effort_estimator.apply_auto_effort on a new call_agent child when the toggle is ON.
    # None = use the pool dial (default; feature inert). effective_effort_level resolves it.
    effort_level_override: Optional[str] = None
    auto_effort_score: Optional[float] = None  # Diagnostics: the 0..1 estimate behind the override
    # Tiered routing sticky flag: 'strong' once escalated (tool-arg fault / LLM retry /
    # user retry); cleared by compression or lifecycle reuse. None = not sticky (decide
    # scores normally). Default None → feature inert until llm_router escalates it.
    routed_tier: Optional[str] = None
    # BUG_0743 residual: the preferred endpoint id from the most recent
    # llm_router.decide() call (written at the decide site in llm_call.py).
    # Label-only memo so _inner_loop_endpoint_head can name the endpoint actually
    # prepended without re-running decide (which can arm sticky state).
    # Cleared alongside routed_tier at compression / lifecycle resets.
    _preferred_endpoint_id: Optional[str] = None
    # Cost/token-budget Slice 2 runtime state: set by run_loop only when token_budget > 0.
    # Declared as fields so AgentInstance's __slots__ accepts them (slotted dataclass);
    # default OFF → turns-mode path is byte-identical when token_budget == 0.
    _token_budget: int = 0  # Effective token budget for the current run (resolved value)
    _token_baseline: int = 0  # Generated-token accumulator at run start (per-run baseline)
    _token_warned_50: bool = False  # 50% token warning already emitted this run
    _token_warned_90: bool = False  # 90% token warning already emitted this run
    _token_final_fired: bool = False  # Final token-budget cut already fired this run
    _token_last_warn_past: int = 0  # Last logged token "past" count (debounce for warnings)
    # BUG_0471/0483: swap-park / ancestor-preservation runtime state, written by run_loop
    # (_run_preflight reset + swap-gate / clean-exit sets). MUST be declared here — the
    # write sites assign to them directly, so undeclared attributes raise AttributeError
    # on this slotted dataclass (a fresh AgentInstance crashes at _run_preflight).
    # Default False → flag-off / no-swap paths are byte-identical.
    _preserve_waiting_ancestor: bool = False  # set True on the swap-interrupt clean-exit so _run_finalize preserves the ancestor SLEEPING
    # BUG_0483 (§10): the park-marker trio (_run_interrupted_by_swap / _park_truncated /
    # _suspended_park) and the freeze resume carriers (_park_resume_needed /
    # _park_resume_boundary / _park_open_tool_calls / _park_pending_security_rid /
    # _park_resume_driven) are DELETED — the durable QPL classification (snapshot
    # ``park_state`` + ``pending_op_ledger``) supersedes them. What remains:
    # _park_state_before is the ONE durable "was live at the barrier" trace (stamped by
    # snapshot._stamp_pre_park_state and the run-loop swap gate; read by the capture's
    # park_state derivation, _blocking_edges' second pass, and run_child_core's harvest
    # guard); _park_state mirrors the DURABLE captured park_state onto the live instance
    # (written by snapshot._instantiate_instance under the freeze gate, read by
    # _freeze_resume_names in the boot path's normalization passes).
    _park_state_before: Optional[AgentState] = None  # pre-park state stamped before any IDLE transition
    _park_state: Optional[str] = None  # mirrored snapshot park_state ('idle_parked' | 'reissue'); None until restore
    _current_turn: int = field(default=0)  # Current turn number during execution (for system_info display)
    # Endpoint failover observability (BUG_0664), surfaced by system_info's "Endpoint Health" block.
    # GIL-atomic simple fields (same no-lock posture as the fuzzy counters below): router
    # call_with_fallback increments the count and records the last from->to transition ONLY when a
    # successful call landed off the chain head (cfg_idx != 0); reset_conversation() clears both at
    # the session boundary. system_info reads them via getattr(inst, ..., default) and never raises.
    _endpoint_failover_count: int = field(default=0)  # Calls this session that fell off the assigned chain head
    _last_endpoint_failover: Optional[str] = field(default=None)  # "from_model@base -> to_model@base : reason @ YYYY-MM-DD HH:MM"; None until first failover
    _turn_consumed: bool = field(
        default=False
    )  # True once a run() consumes its first turn; reset at each run() start so the first consumption counts as one user turn in telemetry
    parent_instance: Optional[str] = None  # Who called this agent (None for root/main)
    # Authoritative "this is the session root" marker — the ONLY instance exempt from idle
    # dismissal (pool/idle_manager.py). Unlike parent_instance, it does not wrongly catch the
    # warm-reuse and quick-job instances, which are also minted parentless. Set True by
    # create_main_agent_instance / session resume for the session main, and by boot-restore from
    # the snapshot's root_instance tag; every child and warm agent keeps the False default.
    is_root: bool = False
    # Cross-run delegation-tree id (BUG_0508): one hex token shared by every instance in a
    # single delegation tree, so the whole run is joinable with one key instead of walking
    # parent_instance chains. Minted ONCE at root creation and inherited VERBATIM by every
    # child on spawn; NOT re-minted on logger reuse/recall (the instance keeps its identity).
    # '' means "not set" (back-compat for instances loaded from a pre-BUG_0508 checkpoint).
    trace_id: str = ''
    display_name: Optional[str] = None  # UI-facing name (clean display label; defaults to instance_name)
    system_started_at: Optional[str] = None  # Wall-clock start (YYYY-MM-DD HH:MM); set once at creation (frozen with the prompt); rendered in Session Metadata
    # Per-session KV save key birth timestamp (YYYYMMDD_HHMMSS), captured ONCE at genuine
    # instance creation. It is a STABLE session identity: carried VERBATIM across restart /
    # resume-from-log / D-CONTINUE rehydrate (never re-minted), so the KV save key
    # <instance_name>_<kv_birth_ts> (see state_ops.kv_save_label) survives so that a later
    # load(key) finds the earlier save(key). Empty until __post_init__ mints it (mint only
    # for a fresh instance); the carry paths assign it after construction.
    kv_birth_ts: str = ''
    # Per-instance prompt-cache routing key (UUID4 hex, minted once in __post_init__). Pushed
    # on OAI-compatible LLM requests as ``prompt_cache_key`` so a backend can keep this
    # instance's prompt cache warm/sticky. Stable for the instance's life: carried VERBATIM
    # across snapshot/session restore (snapshot clocks + session-file envelope), never
    # re-minted on reuse; a genuinely new / force_fresh / replacing instance gets a new key.
    # Empty until __post_init__ mints it; restore paths overwrite with the carried value.
    prompt_cache_key: str = ''
    _child_instances: List[str] = field(
        default_factory=list
    )  # Direct children spawned by this agent (for per-instance tree tracking / recursive dismissal visibility)
    # Deferred (MCP) tools this instance unlocked via tool_search, in discovery order. MUST be a
    # declared field: this dataclass is slots=True, and the write sites (tool_search appends in
    # place; session_io re-derives on load_session_from_log) assign to it directly — an undeclared
    # attribute would raise AttributeError on the first unlock and hard-crash every session reload.
    _discovered_mcp_tools: List[str] = field(
        default_factory=list
    )  # Unlocked deferred (MCP) tool names this instance may be offered, in discovery order
    # Deferred (MCP) names this instance DISCOVERED but that have since been UNLOADED (after a
    # post-L1 unload of unused tools). MUST be a declared field for the same reason as
    # _discovered_mcp_tools: slots=True, and both compression/core.py and session_io re-derive
    # assign to it directly. Kept SEPARATE from _discovered_mcp_tools so the discovery history stays
    # intact and unload is a distinct axis; re-unlock just pops a name back out of this list.
    _unloaded_mcp_tools: List[str] = field(
        default_factory=list
    )  # Discovered MCP names currently unloaded (suppressed from the offered set), append order
    # Deferred-tail >50% warning already emitted for this instance (re-arms when the
    # tail drops back at/below the fraction). Declared: slots=True.
    _deferred_tail_warned: bool = False
    # MCP tool names marked for unload by the post-L1 unload hook. The hook marks
    # every still-loaded MCP tool on a compression and unloads only tools still
    # marked at the next compression; the tool-dispatch path (engine/tool_execution.py)
    # discards the mark on each MCP call that returns a result. Declared field —
    # slots=True — written directly by both seams. Empty by construction after a
    # session reload, so a restored instance gets a first-compression grace.
    _mcp_tools_marked_for_unload: Set[str] = field(
        default_factory=set
    )  # MCP tool names marked for unload at the next L1 unload
    # Monotonic per-instance counter of post-compression MCP unload events. Embedded as a #<n>
    # discriminator in each unload marker so re-unloads of an identical tool set produce distinct
    # log lines (the notification dedup is exact-text, and an identical re-unload would otherwise be
    # dropped → over-offer on reload). Seeded from the replayed marker count on session reload
    # (pool/session_io) so post-reload discriminators continue past the existing ones.
    _mcp_unload_seq: int = field(default=0)  # count of MCP unload markers emitted this instance
    compression_summary: Optional[str] = None  # Current cumulative summary (if any)
    _compression_lock: threading.RLock = field(
        default_factory=threading.RLock)  # RLock: recovery paths may re-acquire via instance_conversations.__setitem__

    # ── Auto-Skill Tracking ────────────────────────────────────────────────
    _auto_skill_proposed: bool = field(
        default=False)  # Tracks if the in-loop auto-skill trigger fired for this run (one-shot per run; reset on instance reuse/recall)
    _auto_skill_task_output: Optional[
        str] = None  # Pre-reflection task output snapshot taken when the in-loop trigger fires (read by extract_instance_output(instance=...))
    _auto_skill_source_task: Optional[
        str] = None  # Run task that produced this auto-skill reflection (captured at run start); propose_skill screens against it, so Tier-2 self-match cannot be skipped. Reset with the other auto-skill fields.
    _auto_skill_orig_max_turns: Optional[
        int] = None  # Pre-trigger max_turns snapshot; run()'s exit finally restores it (R6) so the extended budget never leaks into the next run
    _auto_skill_dirty_stop: bool = field(
        default=False)  # True when the in-loop trigger fired via the LAST-TURN-TOOL-CALL path — i.e. the run did not end on a clean no-tool answer before reflecting. extract_instance_output returns the LAST reflection message (not the pre-reflection snapshot) when this is set. Reset alongside _auto_skill_proposed/_auto_skill_task_output on instance reuse/recall (lifecycle_manager.py).
    _loaded_skill_names: Optional[List[str]] = field(
        default=None)  # This run's resolved skill names, set in _create_and_run_agent so the in-loop auto-skill trigger can render them in the reflection prompt
    _resident_skill_names: Optional[set] = field(
        default=None
    )  # Lowercased skill names CURRENTLY resident in the `## Active Skills` block (BUG_0618). Written by both cap sites (spawn + rebuild) to the kept-after-cap set, so skills truncated out of the cap are dropped from this set and do NOT resurrect on the next rebuild; the resolver filters the name list by it. None = untracked (no filtering). Cleared on fresh load via inject_skill when re-injected.
    # TG-STREAM F4: per-run stream-time push state. Replaces the old _tg_pushed bool
    # (which structurally could not express "pushed pre, must still push post"). Set only when
    # notify_user returns True; reset at every run start — main-agent path in
    # run_agent_unified._reset_run_scoped_tg_state, sub-agent reuse in lifecycle_manager.
    _tg_first_pushed: bool = field(default=False)  # True once this run's first text output was pushed to TG
    _tg_final_pushed_phase: Optional[str] = None   # 'pre' or 'post' once that phase's final-answer push succeeded; None = not yet
    _tg_first_pushed_text: Optional[str] = None  # text of this run's successful F1 push (dup guard vs F2)

    # ── System Prompt Initialization Tracking ────────────────
    _system_prompt_initialized: bool = field(
        default=False
    )  # Track if system prompt has been initialized once. Once set, session metadata and resources are frozen — they won't update even if the environment changes.

    # ── Token Count Cache ────────────────────────────────────────
    _cached_token_count: int = field(default=0)  # Cached cumulative token count for conversation
    _cached_conversation_tokens: int = field(
        default=0)  # Cached MESSAGE-ONLY token count (tool schemas are added per call)
    _last_token_count_conversation_length: int = field(
        default=0)  # Length of conversation when tokens were last counted
    _cached_tool_schema_tokens: int = field(default=0)  # Cached tokens of the active tool schemas
    _cached_tool_schema_key: Optional[tuple] = field(
        default=None)  # Toolset identity for _cached_tool_schema_tokens

    # ── Ground-Truth Token Counts from LLM API (Fix Force Compression Loop) ──
    _last_actual_token_count: int = field(default=0)  # Actual token count from LLM API response (ground truth)
    _allocated_max_input_tokens: int = field(default=0)  # Max input tokens allocated for the last LLM call

    # ── Compression Cooldown and Overfeeding Detection ───────────────────────
    # Monotonic timestamp (time.monotonic()) of last successful KV state save;
    # None = never saved (sentinel — never do arithmetic on a bare 0.0).
    _last_kv_save_ts: Optional[float] = field(default=None)
    _last_force_compress_time: float = field(default=0.0)  # Monotonic timestamp of last forced compression attempt
    _force_compress_count: int = field(default=0)  # Number of forced compressions in current session
    _force_compress_fail_streak: int = field(
        default=0)  # Consecutive forced-compression failures (drives BUG-7 backoff gate)
    _last_force_compress_fail_at: float = field(default=0.0)  # Monotonic timestamp of last forced-compression failure
    # COMPRESSION_KV_PRECHECKPOINT once-gate: True after an L1ckp_<name> checkpoint was saved for
    # the current stay in the save band; re-armed (False) when usage drops back below the band so
    # the next climb saves a fresh warm prefix. MUST be declared here — engine/compression_exec.py
    # assigns it directly, so an undeclared attribute raises AttributeError on this slotted
    # dataclass and aborts the run. Default False = feature inert / no checkpoint saved.
    _preckpt_saved_this_window: bool = field(default=False)

    # ── Nesting Depth (Fix: prevent infinite nesting) ──────────────────────
    _nest_depth: int = field(default=0)  # Depth in the agent call chain (0 = root)

    # ── Per-instance LLM config override (Fix: avoid template mutation) ────
    _generate_cfg_override: Optional[dict] = field(
        default=None)  # Merged into generate_cfg at call time without mutating template

    # True on SYSTEM-launched Security advisors (guard, skill advisor). When set, the offered-tool
    # schema gate (engine/helpers._get_active_functions_from_template) skips the live UI per-agent
    # union, so the advisor resolves to ONLY its own _generate_cfg_override (the fixed
    # settings.ADVISOR_AGENT_DISABLED_TOOLS set). The UI set keeps governing user-/agent-called
    # sub-agents. Display-only resolvers (Agent._get_*) ignore the flag — they are not enforcement.
    # MUST be a declared field: this dataclass is slots=True, and a bare write from an undeclared
    # attribute raises AttributeError at the first advisor spawn.
    _exclusive_disabled_tools: bool = False

    # ── Streaming State (Streaming UI Content Update Fix) ──────────────────
    _streaming_responses: List[Message] = field(
        default_factory=list)  # Partial LLM content during streaming, updated every ~150ms

    # BUG_0666: scoped flag that lets the self-compression summary sub-turn stream to the live
    # UI bubble despite ``ephemeral=True``. Set by summarize_self_compression inside its try and
    # cleared in its finally; read at four sites in engine/llm_call — :652/:930/:950 relax the
    # three streaming-WRITE gates, and :1201 suppresses the pool-mutating loop-recovery
    # compression. The pool-mutating FCR raise (:612) stays keyed on bare ephemeral.
    # MUST be a declared field: this dataclass is slots=True, and the first
    # ``instance._summary_sub_turn = True`` from an undeclared attribute raises AttributeError,
    # which self_compressor's consume-loop ``except Exception`` would launder into a silent
    # SelfCompressionFailed → legacy Compressor fallback on every compression (feature dead).
    # Default False keeps every non-compression path byte-identical.
    _summary_sub_turn: bool = False

    # ── Concurrency Slot Management (Parent Slot Acquisition Fix) ───────────
    _pool_ref: Optional['AgentPool'] = None  # Reference back to parent pool for queue cleanup on terminate()
    _slot_release: Optional[Callable[
        [], None]] = None  # Callback to release the endpoint concurrency slot when transitioning to SLEEPING or exiting
    _slot_key: Optional[
        str] = None  # Slot key of currently held SlotPool slot ('_shared_sequential_slot_' for conc=0, or normalized api_base)
    _slot_acquire_timeout: Optional[
        float] = None  # Per-instance override for the INITIAL slot-acquire wait (seconds); None = use the pool's live queue window. Set by the transient Skill/Admin advisor so it fails fast strictly below holder_dms_window_s.
    _compression_suspended_at: float = field(
        default=0.0)  # Monotonic timestamp of last compression-halt wait entry (0.0 = never suspended this run)

    # ── Persistent Working Set Caching (Fix LLM Reprocessing) ────────────────
    # These fields cache the working set to preserve LLM prefix caching across turns.
    # Simple model: if config unchanged, extend with new messages; otherwise rebuild.
    _cached_messages: List[Message] = field(default_factory=list)  # Full conversation working set

    # ── Slot State Tracking (KV cache save/restore) ────────────────────────
    _state_label: Optional[str] = None  # Last saved state label for this instance
    _last_endpoint_config: Optional[
        dict] = None  # Cached endpoint config (api_base, model, state_save_enabled) for state save/restore decisions
    _boot_kv_restore_pending: bool = False  # One-shot boot KV restore armed at session-load, consumed at first slot-held turn
    # One-shot control-flow flag (BUG_0575): set True by ToolDispatcher._run_child_sync's last-child
    # SYNC defer branch when it defers the parent's KV restore to the engine post-check. The engine's
    # post-tool compression check (engine/tool_execution.py) reads-and-clears it: it runs the deferred
    # restore UNLESS compression will rebuild the working set (which would discard the restore). NOT a
    # deferral flag and distinct from reached_last_ca — only the SYNC last child sets it, so an ASYNC
    # last child (label intentionally left pending for self-heal) never arms it and gets no in-batch
    # restore. Cleared at start of every batch and on termination so it cannot leak across turns.
    _last_ca_sync_deferred_restore: bool = False
    # True while this instance is running a shell_cmd `safe`-mode command — forces KV
    # save/restore ON for the window regardless of the checkpoint toggle (see
    # state_ops.kv_save_effectively_enabled). Set/cleared by shell_cmd._execute_safe;
    # also cleared on termination below.
    _safe_mode_kv: bool = False
    # Per-session work folders restored from a session log's metadata dict.
    # {'ro': [...], 'rw': [...]} or None. None = use the live operation_manager folders
    # (a fresh instance). Set only on restored sessions whose log carried folder keys, so
    # old logs and folder-less restores leave it None (a no-op). Consumed by
    # engine.helpers._build_session_metadata (display) and pool.session_io (enforcement).
    _saved_work_folders: Optional[dict] = None
    # Per-session endpoint fallback lists restored from a session log's metadata
    # dict — {normalized_agent_class: [endpoint_id, ...]} or None. None = resolve against the
    # live global api_router (a fresh instance). Set only on restored sessions whose log
    # carried a non-empty snapshot, so old logs and snapshot-less restores stay a no-op.
    _saved_agent_priorities: Optional[dict] = None
    _cached_llm_messages: List[Message] = field(default_factory=list)  # Sliced working set for LLM
    _last_config_version: int = field(default=-1)  # Pool config version at last rebuild
    # Fingerprint of the MCP enabled-set/tool-set last rendered into the
    # '### Available MCP Servers' subsection of conversation[0]. None = unknown
    # vintage (force the first reconcile to re-stamp). Not reset by
    # reset_conversation/rebuild_conversation: those already force a working-set
    # rebuild and the next reconcile re-syncs. See
    # engine.turn_setup.TurnSetupMixin._reconcile_mcp_resources_block.
    _last_seen_mcp_fp: Optional[str] = field(default=None)
    _system_prompt_frozen: bool = field(
        default=False)  # True after first successful _setup_turn; conversation[0] is immutable
    # Soul-body staleness marker for the "refresh souls" feature (see pool.refresh_agents /
    # _apply_soul_refresh_to_existing_instances). Holds pool._compute_template_hash(agent_class,
    # instance=self) — the hash of the soul body (template.system_message) currently embedded in
    # conv[0], folded with the workflow variant selected at mint. It is a
    # SEPARATE marker because conv[0].content is soul-body + injected volatile sections and is never
    # equal to the raw template.system_message, so content cannot be the staleness signal.
    # Set to the current hash at genuine instance creation (find_or_create_instance fresh branch,
    # where conv[0] is about to be built from the current template) and updated by the soul-sync.
    # Defaults to None for instances built by restore paths (snapshot/session_io) and the
    # pool.create_instance root path: an unknown-vintage restored conv[0] must be treated as stale
    # so the first "refresh souls" re-syncs it. A None/older hash != current triggers a rewrite;
    # an equal hash is a true no-op (no conv[0] touch, no config bump).
    _soul_body_hash: Optional[str] = None
    # BUG_0568: caller-supplied bespoke base for a bespoke root/job prompt. When set,
    # build_instance_system_prompt uses THIS text as the soul base (identity-stamped)
    # instead of deriving it from template.system_message, so a soul refresh never clobbers
    # a caller-authored base. Stashed at creation (runner root path / job mint) and
    # persisted through save→restore on SessionFile.bespoke_base_override. None = derive
    # from the template (the normal case). Read via getattr() so a missing value is inert.
    _bespoke_base_override: Optional[str] = field(default=None, repr=False, compare=False)

    # ── Loop Detection Cooldown (Fix /compress Bug) ───────────────────────────
    # After compression/rollback, the conversation state has concentrated patterns that can trigger
    # false-positive loop detection. This flag suppresses loop detection on the next turn only.
    _suppress_loop_detection_next_turn: bool = field(
        default=False)  # Cooldown flag for loop detection after compression/rollback
    _loop_rollback_count: int = field(default=0)  # Track rollback count to prevent infinite recovery loops
    # Machine-readable reason recorded when the loop detector exhausts its
    # auto-rollback budget and terminates the instance. Survives terminate() (which
    # does not clear it) so the parent can report *why* the child died, and so the
    # re-arm helper (utils/termination_recovery.py) can distinguish a recoverable
    # loop-termination from a dismissal/cascade teardown (which leave this None).
    _terminated_reason: Optional[str] = field(default=None)

    # ── Fuzzy (Tier 2) loop-detection state machine (two-tier redesign) ───────
    # Warning-first throttling + optional escalation countdown, driven per
    # _pre_llm_checks pass. GIL-atomic simple fields (same pattern as the
    # cooldown flag above); turn source = _current_turn (set every iteration in
    # engine/core.py before _pre_llm_checks). All three are reset on the
    # post-compression cooldown path, at every run start (_run_preflight), and
    # at the session boundary (reset_conversation).
    _fuzzy_warn_armed: bool = field(
        default=True)  # Warning may be injected right now (throttle gate; True after re-arm, False after issuing one)
    _fuzzy_warn_last_turn: int = field(
        default=-10**9)  # _current_turn at which the last warning was issued (-10**9 = never)
    _fuzzy_escalation_armed: bool = field(
        default=False)  # Escalation countdown active (True between a warning and re-arm / escalated rollback)

    # ── BUG_0510 Phase 0: non-LLM progress-proxy (stuck) signal ───────────────
    # Consecutive reasoning-only / repeated-tool-call turns, reset on any
    # high-novelty turn. Only maintained while PROGRESS_SIGNAL_ENABLED > 0.
    _low_novelty_streak: int = field(default=0)  # Streak of consecutive low-novelty turns (0 = making progress)
    _progress_last_tool_fp: Optional[tuple] = field(
        default=None)  # Tool-call fingerprint of the most recent tool turn (for repeat detection)

    # ── Continue Button Message Merge (Fix Duplication Bug Option B) ───────────
    # When Continue is clicked, the last assistant message is popped from conversation
    # and stored here temporarily. After LLM generates its response, this content is
    # merged with the new response to create a single concatenated message.
    _continue_saved_msg: Optional[Message] = field(default=None)  # Temporary storage for Continue button merge

    # ── Auto-Continue State Tracking ──────────────────────────────────────────
    _auto_continue_count: int = field(
        default=0)  # Consecutive auto-continue attempt counter (capped to prevent infinite loops)
    _continue_extra_appended: bool = field(
        default=False)  # Set when continue-saved fallback append happens, for rollback accounting
    _continue_fallback_append: bool = field(
        default=False)  # Set when continue fallback append occurs, for rollback accounting

    # ── Reasoning-only soft-continue state (pure-resend before full retry) ────────
    # Episode budget for the soft path: total soft continues attempted since the last
    # normal completion / cap-hit. Guard for the soft branch (< REASONING_ONLY_CONTINUE_ATTEMPTS).
    # NEVER reset mid-episode, so once it reaches N the soft path is permanently closed and we
    # fall through to full retry (N3). Reset to 0 only at cap-hit and normal completion.
    _reasoning_only_soft_attempts: int = field(default=0)
    # Rollback accounting: number of soft-continue nudges currently sitting in context that a
    # rollback must pop. Only non-zero when SOFT_CONTINUE_NUDGE_ENABLED is True (a nudge was
    # actually injected — the current default); with the flag disabled (AGENT_CASCADE_SOFT_CONTINUE_NUDGE=0)
    # it stays 0 because the pure-resend path adds nothing to context. Zeroed immediately after
    # any rollback that pops them (N1).
    _reasoning_only_pending_nudges: int = field(default=0)

    # ── Compression-Specific Notification Queue ───────────────────────────────
    # Used by compression/handler.py to queue notifications during forced compression.
    # These are drained and surfaced after compression completes.
    _pending_notifications: List[str] = field(default_factory=list)  # Compression notification queue

    # ── Generic Tool Warning Queue ────────────────────────────────────────────
    # Separate from _pending_notifications (compression-specific). Used by tools
    # like path resolution to queue warnings that are drained into tool results.
    _tool_warnings: List[str] = field(default_factory=list)  # Generic warning queue for tool responses

    # Turn number at which the context-window capacity warning was last injected.
    # The warning is emitted at most once per turn: the proactive post-tool/async check and
    # the pre-LLM guard can each cross the warning threshold in the same turn, measuring a
    # slightly different token count (e.g. 95.0% vs 95.1%), so the exact-string queue dedup
    # cannot collapse them. -1 sentinel = none injected yet, so the first turn always fires.
    _last_compression_warning_turn: int = field(default=-1)

    # Escalation band (usage_pct floored to a 10% step) at which a context-window warning was
    # last injected. Once-per-band cross-cycle dedup (BUG_0605): within a band the banner fires
    # at most once across turns/cycles; crossing to a HIGHER band re-fires to preserve escalation
    # urgency. None = none injected yet (first over-threshold reading always fires).
    _last_compression_warning_bucket: Optional[int] = field(default=None)

    # Whether the full (advisory "Consider saving...") context-window warning has ever been shown
    # to this instance. The first banner uses the full text; later banners use the terse form.
    # Per-instance (not per-drain): the advisory clause is a one-time heads-up, not a promise.
    _context_warning_full_shown: bool = field(default=False)

    # ── Memory-Hint State (feature: memory_hint) ──────────────────────────────
    # Vault-relative paths of lessons already read via read_file; never re-hint a
    # memory in this set. All six fields below are mutated under _compression_lock; all
    # but _skill_hint_counts are reset by _reset_memory_hint_state() (L1/L2 compression
    # + session reset). _skill_hint_counts is the exception: it is cleared by
    # reset_conversation() (the true session boundary) AND at the L2-compaction boundary
    # (compression/core.py _consolidate_markers) — NOT by _reset_memory_hint_state(),
    # which also runs on L1 (which retains a tail where the counts stay valid).
    _memories_read: set = field(default_factory=set)
    # Vault-relative path -> last-hint monotonic timestamp (cooldown guard).
    _recently_hinted: dict = field(default_factory=dict)
    # Last turn a hint was issued (secondary throttle; diagnostics).
    _last_memory_hint_turn: int = field(default=-1)
    # Skill-hint cooldown map: skill name -> last-hint monotonic timestamp
    # (feature: skills-in-memory-hints; mirrors _recently_hinted).
    _recently_skill_hinted: dict = field(default_factory=dict)
    # Last turn a skill hint was issued (diagnostics; mirrors _last_memory_hint_turn).
    _last_skill_hint_turn: int = field(default=-1)
    # Count of how many times each skill name has been hinted (recurrence marker
    # on the skill-hint block). Tracks IN-CONTEXT hints: reset by reset_conversation()
    # (session boundary) AND at the L2-compaction boundary (compression/core.py
    # _consolidate_markers) — NOT by _reset_memory_hint_state(), which also runs
    # on L1 (which retains a tail where the counts stay valid).
    _skill_hint_counts: dict = field(default_factory=dict)
    # Same-turn delivery completion handle, set by the Phase-3/4 submit hook
    # and read by the post-Phase-4 peek. ENGINE-THREAD-ONLY state (read/written on the
    # single run-loop thread per instance), so it needs no lock and is intentionally NOT
    # cleared by _reset_memory_hint_state() — it is transient per-turn state, replaced on
    # every submit and dropped when the instance is GC'd. None = no pending hint (the
    # OFF-by-default path never reads or sets it).
    _pending_hint_job: Any = None

    # ── Cache Notification Queue ──────────────────────────────────────────────
    # Parallel to _tool_warnings but for cache pool events. Drained into tool
    # results so the agent knows when its args/outputs were cached by the system.
    _cache_notifications: List[str] = field(default_factory=list)

    # ── Cache Pool (Feature: USE_PREV_ARG → full caching system) ────────────
    # Initialized lazily by execution engine on first access to avoid issues with
    # dataclass default_factory and threading. Each instance gets its own pool.
    cache_pool: Optional['ArgumentCachePool'] = None

    def __post_init__(self):
        if not self.display_name:
            self.display_name = self.instance_name
        if self.system_started_at is None:
            self.system_started_at = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
        # Mint the KV birth TS only for a genuinely NEW instance. The carry paths (snapshot
        # D-CONTINUE rehydrate, session_io.load_session_from_log, lifecycle_manager restart)
        # assign kv_birth_ts AFTER construction, so an empty value here means a fresh birth.
        if not self.kv_birth_ts:
            self.kv_birth_ts = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        # Mint the prompt-cache key once for a genuinely NEW instance. Restore paths that
        # carry a prior key assign it AFTER construction (overwriting this mint), so an
        # empty value here means a fresh identity.
        if not self.prompt_cache_key:
            self.prompt_cache_key = uuid.uuid4().hex

    # ── Centralized Message Mutation API (Phase 3) ───────────────────────
    # These methods encapsulate ALL conversation-LIST mutations, keeping cached
    # lists in sync and invalidating caches according to the update schema:
    #   - append operations: extend cached lists, invalidate token cache only
    #   - edit/trim operations: invalidate working set cache (content changed)
    #   - rebuild/reset operations: full cache invalidation
    # All methods are thread-safe using _compression_lock.
    # Must be called after AgentInstance is fully initialized.
    # NOTE: Message.content is written directly by _setup_turn,
    # _inject_metadata_into_message, and _inject_skills_to_system_message —
    # those sites do NOT go through this API.

    def append_message(self, message: Message) -> None:
        """Append a single message. Updates cached lists atomically.

        Delegates to :meth:`append_messages` (single-element batch) so the
        timestamp-stamp / extend / invalidate logic lives in exactly one place.

        Thread Safety: Uses _compression_lock (via append_messages) for atomic update
        """
        self.append_messages([message])

    def append_messages(self, messages: List[Message]) -> None:
        """Append multiple messages. Same as append_message but batched for efficiency.

        Update Schema Operation: add message/tool response/user msg (append, batched)
        Cache Behavior: Same as append_message but for multiple messages

        Thread Safety: Uses _compression_lock for atomic update
        """
        if not messages:
            return
        with self._compression_lock:
            # Stamp a real completion timestamp (unix seconds) at commit time on
            # EVERY message in the batch. Stored in the declared Message.ts field,
            # which is excluded from all model dumps (exclude=True), so it can never
            # leak into LLM payloads on any backend. Idempotent per element:
            # re-appending an object that already has a ts must not reset it.
            now = time.time()
            for m in messages:
                if m.ts is None:
                    m.ts = now
            self.conversation.extend(messages)
            self._cached_messages.extend(messages)
            self._cached_llm_messages.extend(messages)
            self._last_token_count_conversation_length = -1

    def edit_message_in_place(self, index: int, new_message: Message) -> None:
        """Replace message at index. Invalidates working set cache (content changed).

        Update Schema Operation: user history edit (edit)
        Cache Behavior:
            - _cached_messages: REPLACE at same index
            - _cached_llm_messages: REPLACE at same index (if within bounds)
            - _last_token_count_conversation_length: INVALIDATE (-1)
            - Working set cache: PARTIALLY INVALIDATED (content changed)

        Thread Safety: Uses _compression_lock for atomic update
        """
        with self._compression_lock:
            if index == 0 and self._system_prompt_frozen:
                raise SystemPromptFrozenError(
                    f'edit_message_in_place(0) on frozen {self.instance_name}')
            # Stamp a completion timestamp on the replacement if it has none —
            # an edited message must not lose its clock. Only stamp when absent so
            # a pre-existing ts is preserved (all three lists share this object).
            if new_message.ts is None:
                new_message.ts = time.time()
            self.conversation[index] = new_message
            if index < len(self._cached_messages):
                self._cached_messages[index] = new_message
            if index < len(self._cached_llm_messages):
                self._cached_llm_messages[index] = new_message
            self._last_token_count_conversation_length = -1
            # _cached_llm_messages may hold the transient spine ToC (a synthetic message
            # that is NOT in `conversation`), so the in-place index edit above can misalign it.
            # Forcing config version=-1 makes can_use_cache False next turn, so the LLM view is
            # rebuilt by the slice chokepoint with the ToC re-inserted (transient-cache staleness is
            # discarded before it reaches the LLM). Mirrors rebuild_conversation/reset_conversation.
            self._last_config_version = -1

    def insert_message_at_head(self, message: Message) -> None:
        """Insert message at the beginning (index 0). Invalidates working set cache.

        Used for system message injection. Inserting at head shifts all indices,
        requiring working set cache invalidation.

        Update Schema Operation: P7 system prompt injection (special case of edit)
        Cache Behavior:
            - _cached_messages: CLEAR (indices shifted)
            - _cached_llm_messages: CLEAR (indices shifted)
            - _last_token_count_conversation_length: INVALIDATE (-1)

        Thread Safety: Uses _compression_lock for atomic update

        Note: Clears cached lists rather than inserting into them.
        Inserting at index 0 shifts all indices, requiring a full rebuild on next turn.
        """
        with self._compression_lock:
            if self._system_prompt_frozen:
                raise SystemPromptFrozenError(
                    f'insert_message_at_head on frozen {self.instance_name}')
            self.conversation.insert(0, message)
            self._last_token_count_conversation_length = -1
            self._cached_messages.clear()
            self._cached_llm_messages.clear()

    def freeze_system_prompt(self) -> None:
        """Idempotent. Called at the END of the first successful _setup_turn.

        After this, conversation[0] is immutable for the lifetime of the object.
        The only thaw is reset_conversation(); rebuild_conversation (compression)
        deliberately does NOT unfreeze.

        Thread Safety: Uses _compression_lock; safe to call concurrently and from
        within a section that already holds it (RLock).
        """
        with self._compression_lock:
            if self._system_prompt_frozen or not self.conversation:
                return
            if getattr(self.conversation[0], 'role', None) != SYSTEM:
                return
            self._system_prompt_frozen = True

    def request_system_prompt_rebuild(self) -> None:
        """Thaw the system prompt and force exactly ONE working-set rebuild.

        Companion to ``freeze_system_prompt``: called when the *toolset* changes (a
        deferred-tool ``tool_search`` unlock, or an MCP enabled-set change) so the normal
        per-turn refresh — the NOT-frozen branch of ``_refresh_system_prompt`` — MAY
        re-derive conversation[0] from live sources and pick up any other stale content
        (e.g. a work-folder change) while the barrier is down. It does NOT itself rebuild
        and does NOT mandate a refresh; it only removes the freeze barrier at the change
        moment. A toolset change lands mid-turn (during tool dispatch), so the rebuild runs
        on the NEXT ``_setup_turn``; its ``_sync_turn_cache`` then calls ``freeze_system_prompt``,
        which bounds the thaw to exactly one rebuild rather than leaving it permanently open.

        ``_last_config_version = -1`` (the house invalidation idiom, cf.
        ``reset_conversation``) guarantees that next working-set pass misses the cache, so the
        thaw actually reaches ``_refresh_system_prompt`` before the re-freeze.
        Unlike ``reset_conversation`` this clears NOTHING else — caches, identity, and the
        bespoke base (``_bespoke_base_override``, re-read by the builder) all survive.

        Idempotent, thread-safe (``_compression_lock`` is an RLock, so it is safe to call
        from a section that already holds it), and never raises.
        """
        with self._compression_lock:
            self._system_prompt_frozen = False
            self._last_config_version = -1

    def trim_tail(self, count: int) -> List[Message]:
        """Remove last N messages. Returns removed messages. Updates cached lists.

        Update Schema Operation: rollback (edit) / retry (edit)
        Cache Behavior:
            - _cached_messages: TRIM tail to match conversation
            - _cached_llm_messages: TRIM tail to match conversation
            - _last_token_count_conversation_length: INVALIDATE (-1)

        Args:
            count: Number of messages to remove from the end

        Returns:
            List of removed Message objects

        Thread Safety: Uses _compression_lock for atomic update
        """
        if count <= 0:
            return []
        with self._compression_lock:
            new_len = max(0, len(self.conversation) - count)
            removed = list(self.conversation[new_len:])
            del self.conversation[new_len:]
            del self._cached_messages[new_len:]
            del self._cached_llm_messages[new_len:]
            self._last_token_count_conversation_length = -1
            # The transient spine ToC makes _cached_llm_messages one message longer than
            # conversation, so the `new_len` tail-delete above is off-by-one when the ToC is present.
            # config version=-1 forces a full re-slice next turn (rebuilds the LLM view with the ToC).
            self._last_config_version = -1
        return removed

    def insert_message_at(self, index: int, message: Message) -> None:
        """Insert message at arbitrary position. Invalidates working set cache.

        Used for re-inserting user messages during retry/resume operations.
        Inserting at arbitrary positions shifts indices, requiring working set cache invalidation.

        Update Schema Operation: retry resume (edit - special case of insert)
        Cache Behavior:
            - _cached_messages: CLEAR (indices shifted)
            - _cached_llm_messages: CLEAR (indices shifted)
            - _last_token_count_conversation_length: INVALIDATE (-1)
            - _cached_token_count: RESET to 0
            - _last_actual_token_count: RESET to 0

        Args:
            index: Position to insert the message (0-based)
            message: Message object to insert

        Thread Safety: Uses _compression_lock for atomic update

        Note: Clears cached lists rather than inserting into them.
        Inserting at arbitrary positions shifts all subsequent indices,
        requiring a full rebuild on next turn.
        """
        with self._compression_lock:
            # Clamp index to valid range
            index = max(0, min(index, len(self.conversation)))
            self.conversation.insert(index, message)
            self._last_token_count_conversation_length = -1
            self._cached_messages.clear()
            self._cached_llm_messages.clear()
            # Reset token count caches for consistency with rebuild_conversation (reviewer feedback)
            self._cached_token_count = 0
            self._last_actual_token_count = 0

    def rebuild_conversation(self, new_messages: List[Message]) -> None:
        """Replace entire conversation. Full cache invalidation.

        Update Schema Operation: compression (regen) / session load (replace from json) / server startup
        Cache Behavior:
            - _cached_messages: REPLACE entirely
            - _cached_llm_messages: REPLACE entirely
            - _last_token_count_conversation_length: INVALIDATE (-1)
            - _cached_token_count: 0
            - _last_actual_token_count: 0
            - _last_config_version: INVALIDATE (-1)

        IMPORTANT: This method does NOT sync the logger or UI. Callers must handle
        logger/UI sync separately (e.g., log_inst.update_history(conv)).

        Args:
            new_messages: Complete replacement conversation

        Thread Safety: Uses _compression_lock for atomic update
        """
        with self._compression_lock:
            self.conversation = list(new_messages)
            self._cached_messages = list(new_messages)
            self._cached_llm_messages = list(new_messages)
            self._cached_token_count = 0
            self._last_token_count_conversation_length = -1
            self._last_actual_token_count = 0
            self._pending_notifications = []
            self._last_config_version = -1

    def reset_conversation(self) -> None:
        """Clear everything. Full cache invalidation.

        Update Schema Operation: new session (reset)
        Cache Behavior:
            - _cached_messages: CLEAR
            - _cached_llm_messages: CLEAR
            - _last_token_count_conversation_length: INVALIDATE (-1)
            - _cached_token_count: 0
            - _last_actual_token_count: 0
            - _last_force_compress_time: 0.0
            - _force_compress_count: 0
            - _preckpt_saved_this_window: False

        Thread Safety: Uses _compression_lock for atomic update
        """
        with self._compression_lock:
            self.conversation.clear()
            self._cached_messages.clear()
            self._cached_llm_messages.clear()
            self._cached_token_count = 0
            self._last_token_count_conversation_length = -1
            self._last_actual_token_count = 0
            self._last_config_version = -1
            self._system_prompt_frozen = False
            self._last_force_compress_time = 0.0
            self._force_compress_count = 0
            # Session boundary re-arms the pre-checkpoint once-gate: any L1ckp_ checkpoint saved
            # for the previous window no longer describes this conversation's prefix.
            self._preckpt_saved_this_window = False
            self._current_turn = 0
            # Session boundary clears endpoint-failover observability (BUG_0664): the count is
            # per-session and the last-transition timestamp would be stale across a reset.
            self._endpoint_failover_count = 0
            self._last_endpoint_failover = None
            # Session boundary clears the Tier-2 fuzzy detector state (its turn
            # stamps are relative to _current_turn, which reset above).
            self._fuzzy_warn_armed = True
            self._fuzzy_escalation_armed = False
            self._fuzzy_warn_last_turn = -10**9
            self._pending_notifications = []
            self._tool_warnings = []
            self._last_compression_warning_turn = -1
            self._last_compression_warning_bucket = None
            self._context_warning_full_shown = False
            self._cache_notifications = []
            # Memory-hint state resets with the session (feature: memory_hint).
            self._memories_read = set()
            self._recently_hinted = {}
            self._last_memory_hint_turn = -1
            # Skill-hint cooldown state resets with the session (skills-in-memory-hints).
            self._recently_skill_hinted = {}
            self._last_skill_hint_turn = -1
            self._skill_hint_counts = {}

    def _reset_memory_hint_state(self) -> None:
        """Clear the memory-hint read-set and cooldown state under _compression_lock.

        Called on L1/L2 compression success and session reset. Resets
        the WHOLE read-set + cooldown map (not a reconstruction of which files were
        in the compressed window), including the skill-hint cooldown
        state (_recently_skill_hinted / _last_skill_hint_turn, feature:
        skills-in-memory-hints). The in-context _skill_hint_counts is deliberately
        EXCLUDED (see NOTE in the reset block below) — it is cleared by
        reset_conversation() (session boundary) AND at the L2-compaction boundary
        (core.py _consolidate_markers). Best-effort: never raises.
        """
        try:
            with self._compression_lock:
                self._memories_read = set()
                self._recently_hinted = {}
                self._last_memory_hint_turn = -1
                self._recently_skill_hinted = {}
                self._last_skill_hint_turn = -1
                # NOTE: _skill_hint_counts is intentionally NOT reset here. It tracks
                # in-context hints and is reset at the L2-compaction boundary (core.py
                # _consolidate_markers) and by reset_conversation() (session
                # boundary) — but NOT here, because this method also runs on L1 (which
                # retains a tail where the counts stay valid).
        except Exception as e:  # noqa: BLE001 — best-effort, never affect the caller
            logger.debug('[MEMORY_HINT] _reset_memory_hint_state failed: %s', e)

    def _transition(self, new_state: AgentState) -> None:
        """Transition to a new state with validation.

        Args:
            new_state: The target state to transition to.

        Raises:
            InvalidStateTransition: If the transition is not valid.
        """
        # Valid transitions matrix
        valid_transitions = {
            AgentState.RUNNING: {AgentState.SLEEPING, AgentState.COMPLETING, AgentState.TERMINATED, AgentState.IDLE},
            AgentState.SLEEPING: {AgentState.RUNNING, AgentState.COMPLETING, AgentState.TERMINATED, AgentState.IDLE},
            AgentState.COMPLETING: {AgentState.TERMINATED, AgentState.IDLE},
            AgentState.TERMINATED: set(),  # Terminal state - no transitions out
            AgentState.IDLE: {AgentState.RUNNING, AgentState.TERMINATED},
        }

        if new_state not in valid_transitions.get(self.state, set()):
            raise InvalidStateTransition(self.state, new_state)

        self.state = new_state

    # ── Helper properties (replaces the old is_active boolean) ──────────

    @property
    def is_running(self) -> bool:
        """Check if this agent is currently executing inside engine.run().

        Replaces the old is_active boolean field. Returns True when state is RUNNING.
        Thread-safe: reads self.state under _state_lock protection.

        Returns:
            bool: True if state == AgentState.RUNNING, False otherwise.
        """
        with self._state_lock:
            return self.state == AgentState.RUNNING

    def terminate(self) -> None:
        """Mark this instance as terminated and clean up volatile state.

        This is the canonical way to terminate an AgentInstance. It sets the
        durable is_terminated flag, transitions to TERMINATED state (if in an
        active state), and clears streaming responses so partial content is
        discarded.

        Pool-level operations (cascading children, killing shells, removing from
        pool) are handled by the caller (typically agent_pool.terminate_instance()).

        Phase 3: Also cancels any pending queue tickets for this agent via the
        scheduler to prevent stale entries blocking other agents.

        Safe to call multiple times (idempotent). Thread-safe: uses _state_lock
        and _compression_lock as appropriate.
        """
        # Set durable termination flag — this persists even after pool removal,
        # allowing the running thread to detect dismissal via its local reference.
        self.is_terminated = True

        # Transition to TERMINATED if in an active state (RUNNING/SLEEPING/COMPLETING).
        # If already terminal or idle, skip the transition — idempotent.
        with self._state_lock:
            if self.state in ACTIVE_STATES:
                self._transition(AgentState.TERMINATED)

        # Clear volatile streaming state so partial LLM output is discarded.
        try:
            with self._compression_lock:
                self._streaming_responses.clear()
        except Exception:
            pass  # Best-effort — don't fail termination on lock issues

        # Clear cached endpoint config to avoid stale references.
        with self._state_lock:
            self._state_label = None
            self._last_endpoint_config = None
            self._safe_mode_kv = False  # safe-mode KV override must not leak past termination
            self._boot_kv_restore_pending = False  # One-shot boot restore must not survive termination
            self._last_ca_sync_deferred_restore = False  # BUG_0575 deferred-restore signal must not survive termination

        # Phase 3: Cancel any pending tickets for this agent.
        # This is best-effort — the pool reference may not be available here,
        # but if it is, clean up to prevent stale queue entries.
        try:
            pool_ref = getattr(self, '_pool_ref', None)
            if pool_ref and hasattr(pool_ref, 'api_router') and pool_ref.api_router:
                pool_ref.api_router.scheduler.terminate_for_agent(self.instance_name)
        except Exception as e:
            # Non-critical — termination itself succeeded.
            logger.debug(
                f"[TERMINATION] Failed to clean up queue entries for {self.instance_name}: {e}")


@dataclass
class PoolSettings:
    """Configurable thresholds and timeouts for the agent pool."""

    idle_timeout_seconds: float = AGENT_IDLE_TIMEOUT  # Auto-dismiss regular agents after this much inactivity
    system_agent_idle_timeout_seconds: float = SYSTEM_AGENT_IDLE_TIMEOUT  # Auto-dismiss Compressor/Security after this much inactivity
    # Idle-dismiss window for warm-reuse system agents (Security guard/advisor, warm Compressor/
    # reviewer) — their own long window so the cached prompt/KV prefix stays hot across a practical
    # gap, then an idle one is reaped instead of living forever. Units: seconds. Default from
    # WARM_AGENT_IDLE_TIMEOUT (3600s), deliberately longer than the two timeouts above. 0 = off.
    warm_agent_idle_timeout_seconds: float = WARM_AGENT_IDLE_TIMEOUT
    idle_check_interval: float = AGENT_IDLE_CHECK_INTERVAL  # Check every N seconds
    # Holder-side dead-man's-switch window. 0 disables the watchdog.
    holder_dms_window_s: float = HOLDER_DMS_WINDOW_S
    # Fallback DMS bound for a sync tool that declares no finite dms_bound(). The
    # dispatch boundary carries this as the marker bound so an unbounded marker never shields forever.
    holder_dms_max_bound_s: float = HOLDER_DMS_MAX_BOUND_S
    compression_force_threshold: float = COMPRESSION_FORCE_THRESHOLD  # Force compress at X% usage
    compression_warning_threshold: float = COMPRESSION_WARNING_THRESHOLD  # Warn at X% usage
    # User-configurable save band for COMPRESSION_KV_PRECHECKPOINT (pre-checkpoint warm KV). When
    # the pre-checkpoint toggle is ON, AC pre-saves L1ckp_<instance> once usage_pct exceeds THIS
    # percentage (independent of the warning/force thresholds). Default 90.0 == warning threshold.
    compression_kv_precheckpoint_threshold: float = COMPRESSION_KV_PRECHECKPOINT_THRESHOLD
    compression_proactive_threshold: float = DEFAULT_COMPRESSION_PROACTIVE_THRESHOLD  # Proactive compress at X% (post-tool, async drain)
    compression_min_usage_pct: float = COMPRESSION_MIN_USAGE_PCT  # Refuse agent-triggered compression below X% usage
    compression_context_reserve_tokens: int = DEFAULT_COMPRESSION_CONTEXT_RESERVE_TOKENS  # Tokens reserved for LLM overhead
    compression_timeout: float = COMPRESSION_TIMEOUT  # Max seconds for compression to complete
    compression_force_cooldown: float = DEFAULT_COMPRESSION_COOLDOWN_SECONDS  # Minimum seconds between forced compressions (prevent thrashing)
    compression_max_attempts: int = DEFAULT_COMPRESSION_MAX_ATTEMPTS  # Safety net max forced compressions (overridable via env var)
    compression_review_max_retries: int = COMPRESSION_REVIEW_MAX_RETRIES  # L2 consolidation review rounds on a LOSS verdict (0 = gate off)
    compression_consolidation_threshold: int = COMPRESSION_CONSOLIDATION_THRESHOLD  # L1 markers at which L2 consolidation fires (count branch)
    compression_count_trigger_enabled: bool = COMPRESSION_COUNT_TRIGGER_ENABLED  # Marker-count L2 trigger on/off (ON default; OFF = size-trigger-only)
    compression_marker_pile_min_tokens: int = COMPRESSION_MARKER_PILE_MIN_TOKENS  # Floor (tokens) for the marker-pile token budget used by the size trigger
    compression_size_trigger_enabled: bool = COMPRESSION_SIZE_TRIGGER_ENABLED  # Opt-in marker-pile token-budget L2 trigger (OFF = count-only)
    compression_warning_band_dedup: bool = COMPRESSION_WARNING_BAND_DEDUP  # Context-warning band dedup (OFF default = re-fire every turn; ON = once per band)
    compression_warning_band_size: int = COMPRESSION_WARNING_BAND_SIZE  # Escalation-band width (pct points) for the warning dedup (min 1; only when band dedup is ON)
    security_check_timeout: float = COMPRESSION_SECURITY_CHECK_TIMEOUT  # Max seconds for security advisor
    max_auto_rollbacks: int = AGENT_MAX_AUTO_ROLLBACKS  # Max loop recovery retries
    max_nesting_depth: int = AGENT_MAX_NESTING_DEPTH  # Max depth of nested agent calls (prevent infinite chains)
    max_workers: int = AGENT_MAX_WORKERS  # ThreadPoolExecutor workers for parallel agent execution
    auto_continue: bool = True  # Auto-continue on message truncation (respects user toggle)
    # Completion classifier at natural end (Recovery & Continuity toggle). When True, a
    # text-only/tool-call-free turn is judged by the shared decision model; 'incomplete'
    # feeds the existing generic auto-continue retry path. Fail-open: no verdict = no change.
    # Default OFF: this is the single source of truth for the toggle's default.
    completion_classifier_enabled: bool = False

    # SLEEPING state settings (for async tools)
    # DEPRECATED: sleeping_timeout is no longer used; agents stay SLEEPING until woken by messages or completed.
    sleeping_timeout: float = AGENT_SLEEPING_TIMEOUT  # Max seconds to wait for background tools before timeout
    sleeping_wakeup_interval: float = AGENT_SLEEPING_WAKEUP_INTERVAL  # Wakeup log interval while SLEEPING

    # Agent execution settings
    max_turns: int = DEFAULT_MAX_TURNS  # Default turn limit per agent execution
    # Soft turn limit: allow the run to continue past max_turns (with periodic wrap-up
    # warnings) up to settings.SOFT_TURN_LIMIT_ABSOLUTE_MAX. Default OFF = hard stop.
    soft_turn_limit: bool = SOFT_TURN_LIMIT
    # Trust-boundary wrapper (OWASP LLM01): when True, tool output from the
    # _UNTRUSTED_TOOLS allowlist is wrapped in <untrusted> delimiters and a standing
    # trust-boundary line is injected into conv[0]. Default OFF. The env var
    # AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT overrides this (env wins if set) for
    # deployments that don't use the WebUI. Runtime read/writer: engine/turn_setup.py.
    untrusted_tool_output_wrapper: bool = False
    # Cost/token-budget Slice 2: pool-default token budget (generated tokens), a
    # SECOND budget alongside the turn limit. 0 = disabled (default OFF) so the
    # turns path stays byte-identical. Per-instance token_budget (call_agent) takes
    # precedence; this is the fallback for instances that carry no per-instance value.
    token_budget: int = DEFAULT_TOKEN_BUDGET
    auto_rollback_on_loop: bool = True  # Auto-rollback on detected loops (loop recovery toggle)

    # Two-tier loop detection (2026-08 redesign).
    # DEPRECATED (kill switch only): legacy flag that can still DISABLE the fuzzy
    # (Tier 2) tier but cannot enable it on its own. Tier-2 enablement is
    # settings.loop_fuzzy_warning_enabled AND tool_loop_detection_enabled,
    # evaluated in _pre_llm_checks. Removed in a later cleanup release.
    tool_loop_detection_enabled: bool = TOOL_LOOP_DETECTION_ENABLED  # Legacy kill switch for the fuzzy tier
    tool_loop_sim_threshold: float = TOOL_LOOP_SIM_THRESHOLD  # Tier 2 (fuzzy) similarity floor for near-duplicate cores (default from TOOL_LOOP_SIM_THRESHOLD, 0.95)
    # Loop-recovery toggles (persisted; consumed via getattr in engine/llm_call.py).
    loop_exact_rollback_enabled: bool = LOOP_EXACT_ROLLBACK_ENABLED  # Roll back on an exact (Tier 1) loop
    loop_fuzzy_warning_enabled: bool = LOOP_FUZZY_WARNING_ENABLED  # Warn on a fuzzy (Tier 2) loop
    tool_loop_fuzzy_rollback_enabled: bool = TOOL_LOOP_FUZZY_ROLLBACK_ENABLED  # Roll back on a fuzzy tool loop

    # Inner-loop detection toggle (enabled by default for loop prevention)
    inner_loop_detect_enabled: bool = True  # Enable in-message loop detection during streaming
    loop_min_chars: int = 4000  # Min chars before activating heavy checks
    loop_max_chars: int = 60960  # Hard char limit — force-trigger detection if exceeded (~12K tokens)

    # Per-mode toggles for inner-loop detector (individual detection modes)
    loop_char_run_enabled: bool = True  # Character run detection
    loop_char_run_limit: int = 129  # Character run limit (consecutive identical chars)

    # Max chars guard toggle — controls the hard character limit detection guard.
    loop_max_chars_enabled: bool = True  # Enable max chars hard limit guard

    # Two-phase semantic loop detection toggles (replaces scoring-based modes)
    loop_two_phase_enabled: bool = True  # Enable two-phase semantic loop detection
    loop_suspicion_threshold: int = 7  # N-gram occurrence count to trigger suspicion [5-15]
    loop_confirm_required: int = 5  # Exact matches required for confirmation [2-6]
    loop_cooldown_feeds: int = 50  # Feeds to suppress after failed confirmation [10-200]

    # Retry policy settings (Phase 6 — exposed via UI/Config with validation)
    retry_max_attempts: int = 3  # Total outer retry attempts [1, 6]
    endpoint_max_retries: int = 1  # Per-endpoint retries before failover [0, 2]
    retry_base_delay: float = 1.0  # Initial backoff delay in seconds [≥0.1]
    retry_max_delay: float = 8.0  # Maximum backoff cap in seconds [≥1.0]

    # Slot pool queueing (dead-man's switch)
    # This is the ACTIVITY WINDOW, not a throughput cap: it is reset every time the slot
    # holder shows a sign of life (new turn or LLM output), so a healthy long-running
    # holder never kills its waiters. It only fires on genuine silence, and carries the
    # holder's name + quiet duration so the failure is diagnosable. The hard ceiling
    # (6 × this value) is DERIVED at acquire time in pool/slots.py::_queue_limits — never
    # a second knob. Read live at acquire time; not cached at import.
    slot_queue_timeout_seconds: int = 300  # Activity window in seconds [30, 7200]

    # Code interpreter settings (Feature: CI session sharing)
    ci_execution_timeout: int = CI_EXECUTION_TIMEOUT  # Per-call code execution timeout (seconds)
    ci_watchdog_timeout: int = CI_WATCHDOG_TIMEOUT  # Kernel inactivity watchdog timeout (seconds)
    ci_stale_container_ttl: int = CI_STALE_CONTAINER_TTL  # Stale container cleanup TTL (seconds)

    # External CLI coding-agent (call_cli_agent) settings
    cli_agent_timeout: int = CLI_AGENT_TIMEOUT  # Hard wall-clock cap per one-shot external-CLI run (seconds)
    max_cli_agent_children: int = MAX_CLI_AGENT_CHILDREN  # Concurrent one-shot external-CLI containers cap
    cli_agent_enabled: dict = field(default_factory=dict)  # {harness: bool}; empty == every harness OFF
    cli_agent_images: dict = field(default_factory=dict)  # {harness: image:tag}; empty -> runner fallback chain
    cli_agent_models: dict = field(default_factory=dict)  # {harness: model}; empty -> CLI's own default model
    cli_agent_paths_ro: bool = CLI_AGENT_PATHS_RO_DEFAULT  # Mount inherited extra-paths read-only (0/False = off)
    cli_agent_agy_auth_volume: str = CLI_AGENT_AGY_AUTH_VOLUME  # Docker volume holding agy's OAuth store ('' / '0' = off)
    cli_agent_rate_limit_seconds: float = CLI_AGENT_RATE_LIMIT_SECONDS  # Min spacing between run starts per harness (0 = off)

    # Tail sync check
    tail_sync_check_enabled: bool = True  # Enable lightweight tail-length checks after writes

    # Cache pool settings (Feature: USE_CACHED_ENTRY_N)
    cache_pool_enabled: bool = CACHE_POOL_ENABLED  # Toggle on/off (default: disabled)
    cache_pool_size: int = CACHE_POOL_SIZE  # Rolling buffer entries per instance
    cache_threshold_chars: int = CACHE_THRESHOLD_CHARS  # Min chars for output & granular arg caching

    # Skills system settings
    default_load_skill_mode: str = DEFAULT_LOAD_SKILL_MODE  # "AUTO" (default) or "NONE" — controls whether skills auto-load on call_agent
    auto_skill_enabled: bool = False  # Controls whether auto-skill generation/proposal is allowed

    # Telegram bridge (Phase 3): when True, AC runs the bridge in-process as a daemon
    # thread via agent_pool.telegram_supervisor. Default OFF; persisted to pool_settings.json.
    telegram_bridge_enabled: bool = False

    # User-message log (t154): append every message pushed to the UI's Agent Messages tab
    # to an instance-isolated JSONL file (agent_cascade/user_message_log.py). Default ON.
    user_message_log_enabled: bool = True
    auto_skill_min_turns: int = AUTO_SKILL_MIN_TURNS  # Min turns effectuated before a natural finish triggers auto-skill reflection (strictly-greater gate)
    auto_skill_extra_turns: int = AUTO_SKILL_EXTRA_TURNS  # Fresh turn budget granted at in-loop trigger time for reflection
    # Skill-hint Thompson-Sampling bandit: master toggle + blend weight [0,1]. 0.0 = OFF
    # (default, byte-identical precision path); >0 enables the rank-only bandit re-rank LIVE via
    # config_handlers.apply_skill_bandit_weight (patches memory_hint.manager.SKILL_BANDIT_WEIGHT).
    skill_bandit_weight: float = SKILL_BANDIT_WEIGHT
    # AUTO Skill Helper sub-mode (only applies when default_load_skill_mode == "AUTO"):
    #   "basic"    — keyword-only matching via resolve_load_skill() (existing behavior)
    #   "advanced" — invokes the Skill Advisor (Security agent) for semantic matching + validation
    #   "none"     — disables system-injected auto-matched skills (no Basic match, no Advanced
    #                advisor); Self-Augmentation and caller-explicit load_skill lists still apply
    auto_skill_mode: str = DEFAULT_AUTO_SKILL_MODE  # "basic" (default), "advanced", or "none"
    # Skill selector mode — strategy backing SkillManager.match_skills auto-matching:
    #   "keyword" (default) — existing keyword matcher only (today's behavior)
    #   "api"             — decision-model endpoint picks the best skill, degrading to keyword on failure
    skill_selector_mode: str = SKILL_SELECTOR_MODE_KEYWORD  # "keyword" (default) or "api"

    # Agent budgeting settings
    enable_agent_budgeting: bool = False  # Enable max_turns propagation/budgeting for agent calls

    # Effort preset: coarse dial bounding per-call turns, nested depth, and the
    # budgeting gate (low/med/high force budgeting off at read time; ultra honors the
    # toggle above). 'ultra' imposes no notch cap. See settings.EFFORT_* tables.
    effort_level: str = EFFORT_LEVEL_DEFAULT

    # Auto effort mode: when enabled, a fresh call_agent child's effort notch is estimated
    # per dispatch (see effort_estimator) instead of inheriting effort_level. Default OFF —
    # with it off effort_level_override is never set and behavior is byte-identical. The
    # manual effort_level above is a CEILING on the auto notch when the ceiling flag is on.
    auto_effort_enabled: bool = AUTO_EFFORT_ENABLED
    # 'classifier' (bounded decision-model call, heuristic fallback) or 'heuristic' (zero-cost).
    auto_effort_estimator: str = AUTO_EFFORT_ESTIMATOR

    # Tiered model routing (FrugalGPT-style cascade, BUG_0503). Master toggle default OFF →
    # llm_router.decide() always returns 'strong' and behavior is byte-identical to today.
    # Weak tier only engages when this is True AND (weak_model or weak_endpoint_id) is set.
    tiered_routing_enabled: bool = False
    # Model NAME for the cheap tier (same-endpoint swap via merged_cfg['model']); non-empty
    # weak_model is the model-level on-switch with tiered_routing_enabled. Ignored for a tier
    # that has an endpoint_id (that endpoint carries its own model).
    weak_model: str = ''
    # Model NAME for the strong tier (same-endpoint swap). Empty → no override, the serving
    # endpoint's configured model is used unchanged.
    strong_model: str = ''
    # Endpoint UUID for the cheap tier (different-endpoint routing, e.g. local llama.cpp weak
    # / cloud strong). Prepended to the fallback chain by call_with_fallback; takes precedence
    # over weak_model for that tier. None → weak_model path (same endpoint).
    weak_endpoint_id: Optional[str] = None
    # Endpoint UUID for the strong tier (see weak_endpoint_id). None → strong_model path.
    strong_endpoint_id: Optional[str] = None
    # Turn-difficulty score (0..1) cut-off: weak iff score < this. Conservative default 0.55
    # routes only clearly-easy turns weak; live-tunable via update_settings.
    tier_threshold: float = 0.55
    # Per-agent-class difficulty weight table, comma-separated 'Class:weight' (weight 0..1),
    # e.g. 'Compressor:0.2,Coder:0.65,Security:0.8'. Unknown class defaults to 0.5.
    tier_class_weights: str = ''

    # Master dispatch-mode switch: when False, every call_agent takes the SYNC path
    # regardless of slot-collision analysis (tool_dispatcher.py:397).
    allow_parallel_agents: bool = True

    # MCP tool-unload toggle (web UI "Unload Unused MCP After Compression"). When True, on every L1
    # summarize the compression module marks still-loaded MCP tools for unload and unloads only
    # those still marked at the next summarize (a dispatch unmarks; tools named in the summary
    # are exempt while named; compression/core.py: _maybe_unload_unused_mcp_tools). Default is
    # seeded from the AGENT_CASCADE_UNLOAD_UNUSED_TOOLS_POST_COMPRESSION env var (False when
    # unset), so documented env opt-in still works in pool-backed runs; a UI change overrides it
    # live and persists. The consumer reads pool.settings live so this applies without a restart.
    unload_unused_tools_post_compression: bool = UNLOAD_UNUSED_TOOLS_POST_COMPRESSION

    # BUG_0631 self-compression toggle (web UI "Self-Compression (same-agent, prefix-cache)").
    # When True AND the compression call carries a live engine (in-loop forced/fallback paths), L1
    # may summarize the discard window on the SAME instance (prefix-cache hit) instead of spawning a
    # separate Compressor (compression/self_compressor.py). Default is seeded from the
    # AGENT_CASCADE_SELF_COMPRESSION_ENABLED env var (False when unset) so documented env opt-in
    # works in pool-backed runs; a UI change overrides it live and persists. The consumer reads
    # pool.settings live (compression/core.py: _self_compression_enabled) so it applies without a
    # restart. When False — or when engine is None — the feature is fully inert and the existing
    # invoke_compression_agent path runs byte-for-byte.
    self_compression_enabled: bool = SELF_COMPRESSION_ENABLED

    # BUG_0631 companion — warm-prefix KV checkpoint (off by default). When True, AC saves a
    # dedicated ``L1ckp_<instance>`` checkpoint at the compression warning threshold and restores
    # it before the same-agent self-compression turn so the prefix cache hits the warm prefix.
    # Default seeded from AGENT_CASCADE_COMPRESSION_KV_PRECHECKPOINT (False when unset); a UI
    # change overrides it live and persists. Consumers read pool.settings live
    # (engine/compression_exec.py: _get_pool_setting). When False, no save/restore at all.
    # The L1ckp_ label does NOT match _cleanup_old_states' <instance>_ pattern and AC does no
    # cleanup here — the autoloader's eviction reaps old checkpoints; the file is kept for reuse.
    compression_kv_precheckpoint: bool = COMPRESSION_KV_PRECHECKPOINT

    # AUTOMATIC system-agent checkpoint toggle ONLY — NOT a global KV master switch.
    # Gates the engine's automatic slot-yield/sleep checkpoint saves & restores
    # (core.py kv_save_effectively_enabled). The manual Web UI / Telegram Save/Load
    # buttons do NOT read this: they gate on per-endpoint capability
    # (is_state_save_capable, state_ops.py) and work with this toggle off.
    # When False, automatic checkpoint save/restore is skipped (autoloader only).
    # Default-off: the engine's pressure planner handles state retention (demote-to-host);
    # users opt in explicitly via the Web UI / Telegram setting, and shell_cmd 'safe'
    # forces it on for its window via the _safe_mode_kv override.
    state_kv_save_enabled: bool = False

    # KV state-save gates: minimum seconds between successful saves per instance
    # (0 disables) and minimum context tokens worth persisting (0 disables;
    # unknown context — _last_actual_token_count <= 0 — always saves).
    state_save_cooldown_s: float = STATE_SAVE_COOLDOWN_S
    state_save_min_context_tokens: int = STATE_SAVE_MIN_CONTEXT_TOKENS

    # shell_cmd AUTO low-RAM guard floors (see state_ops.ram_vram_pressure + shell_cmd hook):
    # below the RAM floor AUTO forces safe mode; VRAM is advisory-only. Explicit 'sync'/'safe' win.
    safe_mode_auto_ram_floor_mb: int = SAFE_MODE_AUTO_RAM_FLOOR_MB   # HARD — force safe mode
    safe_mode_auto_vram_floor_mb: int = SAFE_MODE_AUTO_VRAM_FLOOR_MB  # ADVISORY — warn only

    # shell_cmd auto-async threshold (seconds): when execution_mode is omitted/'auto' and a
    # command's timeout exceeds this value, shell_cmd backgrounds it to async. 0 disables
    # auto-async entirely — long jobs then run blocking sync unless the caller explicitly
    # passes execution_mode='async'. Explicit execution_mode (sync/async/safe) always wins.
    # Read live by tools/custom/shell_cmd.py::_resolve_auto_async_threshold (BUG_0723).
    auto_async_timeout_threshold: int = AUTO_ASYNC_TIMEOUT_THRESHOLD

    # Streaming timeout settings (layered defense against stuck streams)
    stream_max_silence_seconds: float = STREAM_MAX_SILENCE_SECONDS  # Max seconds between chunks before considering stream stalled
    stream_max_total_seconds: float = STREAM_MAX_TOTAL_SECONDS  # Max total duration of a streaming response

    # Dismiss thread join timeout (seconds to wait for agent thread to stop cooperatively)
    dismiss_thread_join_timeout: float = DISMISS_THREAD_JOIN_TIMEOUT

    # Image caption mode — controls when images are auto-captioned before an LLM call.
    #   "auto"   (default) — skip captioning when the instance's active endpoint is already
    #                        vision-capable; otherwise full-caption all uncaptioned images
    #                        before running a text-only endpoint.
    #   "always" — always caption every new (uncaptioned) image, regardless of endpoint.
    #   "off"    — never caption; images stay uncaptioned (text-only endpoints strip them).
    # Invalid/unknown values are normalized to "auto" at read time.
    image_caption_mode: str = 'auto'

    # SQLite FTS5 log + knowledge index (log_index/). When False (default) no index
    # is built or queried — zero overhead. When True, read_logs' search mode and
    # /api/logs/search build the index incrementally on first use and query it.
    # Disabled by default; set enable_log_index to true in pool_settings.json to
    # opt in.
    enable_log_index: bool = False

    # Dead-file prune for log_index.db (BUG_0470): when True (default), drop index
    # rows whose source .jsonl / knowledge file no longer exists on disk and reset
    # their incremental cursor so a reappearing file re-scans from scratch. On-disk
    # logs stay fully searchable (near-zero fidelity loss).
    log_index_prune_dead_files: bool = True

    # DB size cap for log_index.db in MB (BUG_0470). 0 (default) = disabled. When
    # > 0, evict oldest-by-timestamp log_entries (bounded per pass) and fold the
    # WAL so freed rows and the -wal side-car are reclaimed. This bounds growth
    # but is not a hard cap — the main DB's free pages only return to the OS via
    # an offline VACUUM (separate follow-up). Opt-in only.
    log_index_max_db_mb: int = 0

    # When True, edit_file's tool-XML tag guard (_FORBIDDEN_FRAGMENTS) is bypassed,
    # allowing edits whose content legitimately mentions tool-call tag fragments
    # (e.g. documentation about the guard itself, bug reports quoting tag text).
    # Disabled by default; set allow_tool_xml_in_edits to true in pool_settings.json
    # to opt in.
    allow_tool_xml_in_edits: bool = False

    def to_dict(self) -> dict:
        """Serialize settings to a JSON-safe dictionary.

        Excludes sleeping_timeout (deprecated since 2026-08, agents stay SLEEPING until woken).
        """
        from dataclasses import asdict
        result = asdict(self)
        # sleeping_timeout is a handler-only key (settings_registry._HANDLER_ONLY_KEYS):
        # kept in the dataclass so handler coverage stays bidirectional, but excluded
        # from persisted output here.
        result.pop('sleeping_timeout', None)
        return result

    @classmethod
    def from_dict(cls, data: dict) -> 'PoolSettings':
        """Deserialize settings from a dictionary.

        Gracefully handles missing keys (uses defaults) and unknown keys (ignores).
        Uses dataclass __init__ with filtered kwargs for type safety.
        """
        try:
            # Filter to only known fields, let dataclass defaults fill gaps
            instance = cls()
            kwargs = {k: v for k, v in data.items() if hasattr(instance, k)}
            return cls(**kwargs)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Invalid pool_settings.json: {e}") from e
