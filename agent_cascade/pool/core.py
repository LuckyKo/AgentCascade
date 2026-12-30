"""
AgentPool — thin coordinator for all agent state. Composes the Phase-2 mixins (lifecycle, conversation, message queue, slots, config persistence, rollback, session I/O). __init__, properties, and small helper methods live here.
"""

from __future__ import annotations

import atexit
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent_cascade.agents import Assistant
from agent_cascade.instance_id import instance_scoped_filename
from agent_cascade.llm.schema import USER, Message
from agent_cascade.log import logger
from agent_cascade.utils import boot_timing
from agent_cascade import settings
from agent_cascade.prompts.dna import COMPRESSION_MARKER
from agent_cascade.runtime_state import state as _runtime_state

from ..agent_instance import ACTIVE_STATES, AgentInstance, PoolSettings
from ..async_tools import AsyncToolRegistry
try:
    # ZMQ kernel-client teardown (drains sockets, terms the owned context LAST). Imported
    # defensively so the pool still loads when zmq is unavailable (mirrors lifecycle.py).
    from agent_cascade.tools.code_interpreter import cleanup_kernels_for_session
except ImportError:  # pragma: no cover — zmq optional
    cleanup_kernels_for_session = None
from .config_persist import ConfigPersistMixin
from .conversation import ConversationMixin
from .idle_manager import IdleManager
from .lifecycle import LifecycleMixin
from .logger_mgr import LoggerManager
from .message_queue import MessageQueueMixin
from .parallel_manager import ParallelAgentManager
from .rollback import RollbackMixin
from .session_io import SessionIOMixin
from .slots import SlotsMixin

# Stack size (bytes) applied to this process's threads via threading.stack_size() at
# pool init. Windows' default per-thread stack is only 32KB, which is too small for the
# deep C-extension call chains the pool's background workers run (skill candidate
# evaluation, rebalance scoring, memory-hint matching — each touches pydantic/JSON/
# LLM-client code). A 32KB thread running such a chain can overflow its stack and kill
# the whole process with a hard access violation that Python's faulthandler cannot catch
# (observed as an intermittent xdist worker death). 1MB is 32x the default yet still
# modest per thread. NOTE: threading.stack_size() is process-global and only affects
# threads created AFTER the call, so it's set once at the top of AgentPool.__init__ —
# before any background thread is started. (threading.Thread has NO per-thread stacksize
# kwarg; that was a bug.)
BACKGROUND_THREAD_STACKSIZE = 1048576


def _apply_background_thread_stacksize() -> None:
    """Set the process-wide thread stack size for subsequently-created threads.

    Best-effort and idempotent: threading.stack_size() may raise on platforms/limits
    where the requested size is unsupported; a failure here must never block pool init
    (it just leaves threads at the platform default).
    """
    try:
        threading.stack_size(BACKGROUND_THREAD_STACKSIZE)
    except Exception as e:  # noqa: BLE001 — non-critical tuning, never break init
        logger.debug(f"Failed to set background thread stack size (non-critical): {e}")


def _rebalance_due(last_at: float, now: float, min_interval: float) -> bool:
    """Pure cooldown decision for the run-end skill rebalance (BUG_0710).

    Due when never fired (``last_at == 0.0`` sentinel) or at least
    ``min_interval`` seconds have elapsed since the last claim.
    Boundary is inclusive (``>=``).
    """
    if last_at == 0.0:
        return True
    return (now - last_at) >= min_interval


class AgentPool(LifecycleMixin, ConversationMixin, MessageQueueMixin, SlotsMixin, ConfigPersistMixin, RollbackMixin,
                SessionIOMixin):
    """
    Thin coordinator for all agent state. Delegates to focused managers
    rather than holding 25+ unrelated attributes.

    The pool coordinates — it doesn't own everything.

    Core design principle: Only data structures that genuinely need to be in one
    place live here. Halt state and message routing are simple dicts/sets.
    LoggerManager and IdleManager are separate modules (they have distinct
    lifecycles: file I/O, background threads).
    """

    # Auto_security is a class-level property delegating to the process-level
    # runtime_state.state singleton (single owner of UI-settable state).
    @property
    def auto_security(self) -> bool:
        return _runtime_state.auto_security

    @auto_security.setter
    def auto_security(self, value: bool) -> None:
        # Boot/load-path writes update state WITHOUT persisting — the setter is the
        # assignment channel, not the toggle API. Persistence belongs to
        # set_auto_security() (the single writer).
        _runtime_state._assign_auto_security(bool(value))

    @property
    def session_name(self) -> Optional[str]:
        """Return the current root instance name (the session's identity)."""
        for name, inst in self.instances.items():
            if getattr(inst, 'parent_instance', None) is None:
                return name
        return None

    def __init__(
        self,
        llm_cfg: dict,
        agents_dir: str = 'agents',
        workspace_dir: Optional[str] = None,
        api_router=None,
        telemetry=None,
        operation_manager=None,
    ):
        """Initialize the lean AgentPool.

        Args:
            llm_cfg: LLM configuration dictionary.
            agents_dir: Path to the agents directory.
            workspace_dir: Path to the workspace directory.
            api_router: APIRouter for multi-endpoint management (injected, not owned).
            telemetry: TelemetryCollector for performance tracking (injected, not owned).
            operation_manager: OperationManager for blocking approvals (injected, not owned).
        """
        self._init_data_structures(llm_cfg, api_router, telemetry, operation_manager)
        self._init_state_and_managers(workspace_dir)
        self._init_skills(agents_dir)
        self._init_skill_background_threads()
        self._init_memory_hints()
        # ── Agent discovery ──────────────────────────────────────────────────
        with boot_timing.Phase('discover_agents'):
            self._discover_agents(agents_dir)

    # ── __init__ extracted helpers ───────────────────────────────────────────

    def _init_data_structures(
        self,
        llm_cfg: dict,
        api_router,
        telemetry,
        operation_manager,
    ) -> None:
        """Initialize injected dependencies, core registries, config, and settings persistence.

        Sets the process-wide thread stack size, wires up the API router (creating one
        when not injected), stores injected deps (telemetry / operation_manager), builds
        the core registries (instances, templates, soul-file bookkeeping), sets
        configuration (llm_cfg, PoolSettings), initializes attributes required by the
        settings-load path, then calls _load_pool_settings() and _apply_pending_config().
        """
        # Set the process-wide thread stack size BEFORE any background thread is
        # created below (threading.stack_size() only affects threads started after the
        # call). Prevents a 32KB-default worker thread from overflowing on deep C-extension
        # chains and killing the process with an uncatchable hard access violation.
        _apply_background_thread_stacksize()

        # ── Injected dependencies (not owned by pool) ────────────────────────
        # If api_router is not injected, create one (matches main branch behavior).
        # This ensures agents loaded during _discover_agents() get their correct endpoints.
        if api_router is not None:
            self.api_router = api_router
        else:
            from agent_cascade.api_router import APIRouter

            # config_dir=None defers to APIRouter's settings.resolve_config_dir():
            # honors AGENT_CASCADE_CONFIG_DIR, else the project-root config/ dir.
            self.api_router = APIRouter(default_llm_cfg=llm_cfg, config_dir=None)
            # Back-reference so api_router can check terminated_instances during retries
            self.api_router._pool = self
        boot_timing.mark('api_router')
        self.telemetry = telemetry
        self.operation_manager = operation_manager

        # ── Core registries (owned directly) ─────────────────────────────────
        self.instances: Dict[str, AgentInstance] = {}  # instance_name -> AgentInstance
        # Persistent set of every instance name this pool has EVER registered. Kept
        # across reaping/dismissal (only cleared on full shutdown) so the durable
        # message-outbox gate can tell a reaped-but-real destination (queue it) from a
        # name that was never an agent (reject it — the BUG_0094 resolver guard).
        # Guarded by _pool_lock (declared below).
        self._known_instance_names: set = set()
        self.templates: Dict[str, Assistant] = {}  # agent_class -> template
        # Soul-file bookkeeping for mtime-based template invalidation.
        # `templates` is a startup cache filled once by _discover_agents(); with no
        # invalidation path, a soul edited on disk is NEVER served to agents spawned
        # later in the same process (no explicit refresh/restart). These two dicts let
        # get_template() cheaply detect a stale soul via a single os.stat and reload just
        # that one template. They are keyed by the SAME name templates uses (e.g. 'coder')
        # and populated wherever a template enters templates: _discover_agents(), the
        # on-demand path in load_agent(), and refresh_agents(). _template_lock (RLock -
        # refresh_agents() nests _discover_agents() under it) serializes every mutation of
        # `templates` + these dicts, used by BOTH refresh_agents() and get_template()'s
        # reload path. The content-hash double-check in _reload_template_if_stale() keeps
        # swaps byte-stable, so an mtime-only touch never fires a spurious
        # notify_config_changed()/prefix-cache rebuild. See _reload_template_if_stale().
        self._template_source: Dict[str, str] = {}  # template name -> soul file path
        self._template_mtime: Dict[str, float] = {}  # template name -> recorded mtime
        self._template_lock = threading.RLock()  # guards templates + the two dicts above

        # ── Configuration ───────────────────────────────────────────────────
        self.llm_cfg = llm_cfg  # fallback LLM config when no api_router
        self.settings = PoolSettings()  # configurable thresholds and timeouts

        # ── Defaults for attributes that can be overridden by persisted settings ──
        self._enable_async_shell_console_window = False  # default OFF; _load_pool_settings may override
        self._enable_async_shell_durable_registry = False  # default OFF; _load_pool_settings may override

        # ── PoolSettings persistence ────────────────────────────────────────
        self._pool_settings_path = self.api_router._config_dir / instance_scoped_filename('pool_settings')
        self._settings_save_lock = threading.Lock()  # guards concurrent save operations
        # Seeds runtime_state.state.auto_security through the class-level
        # property (assignment channel - no persistence). Must stay BEFORE _load_pool_settings()
        # so the load path can write through it.
        self.auto_security = True
        self._loaded_auto_security = None  # persistence shadow (None = no persisted value on disk)
        # --yolo launch flag (BUG_0488): auto-approve every user-bound approval when
        # Auto-Ask Security is OFF. Default False; set by the launcher, read live by
        # approval.request_user_approval. Not persisted — a per-launch opt-in.
        self.yolo_mode = False
        # ── Live UI disabled_tools cache (real-time tool assignment) ─────────
        # Stores the current per-agent disabled_tools dict from the UI settings panel.
        # All agent instances read from this during each turn for real-time updates.
        # Must be created BEFORE _load_pool_settings(): the load path calls
        # _apply_loaded_disabled_tools() -> set_ui_disabled_tools() which acquires this lock.
        self._ui_disabled_tools: Dict[str, Any] = {}
        self._ui_disabled_tools_lock = threading.RLock()
        # ── Live UI auto_load_skills cache (per-class always-load skill lists) ──
        # Per-agent-class always-load skill list from the UI settings panel, keyed
        # dict[agent_class -> list[str]]. Read at injection time by
        # engine/helpers._inject_self_augmentation_skill and system_agent's fresh-child
        # path (both via get_ui_auto_load_skills_for_agent). An absent class falls back
        # to settings.DEFAULT_AUTO_LOAD_SKILLS; a present-but-empty list means "none".
        # Must be created BEFORE _load_pool_settings(): the load path calls
        # _apply_loaded_auto_load_skills() -> set_ui_auto_load_skills() which acquires this lock.
        self._ui_auto_load_skills: Dict[str, list] = {}
        self._ui_auto_load_skills_lock = threading.RLock()
        # Live UI delegator_workflow cache (per-class boolean). Absent class =
        # ON for orchestrator, OFF for others (see getter).
        # Must exist BEFORE _load_pool_settings(): its load path calls the setter.
        self._ui_delegator_workflow: Dict[str, bool] = {}
        self._ui_delegator_workflow_lock = threading.RLock()
        # Pending-config deferral attribute: initialize to None BEFORE _load_pool_settings()
        # so it always exists. The load path sets it to a dict when the persisted keys are
        # present; _apply_pending_config (called right after) reads it once operation_manager
        # exists. Previously the attribute was only ever created by the load path itself, so a
        # `hasattr` guard on it was always False on first load and persisted work folders never
        # reached the live OM state after a restart (the UI's extra-folders list came back empty).
        self._pending_work_folders = None
        self._load_pool_settings()  # load persisted values, overriding defaults
        self._apply_pending_config()  # apply work folders/workspace that need operation_manager
        boot_timing.mark('pool_settings_load')

    def _init_state_and_managers(self, workspace_dir: Optional[str]) -> None:
        """Initialize focused managers, simple pool state, async infrastructure, and global state.

        Creates the delegation targets (ParallelAgentManager, LoggerManager, IdleManager),
        the per-instance state structures (halt/terminate/foreground/thread registries,
        pool lock, children map), async tool/shell infrastructure, global shutdown flags,
        version counters, one-time class-default migration, and dismissal callback list.
        """
        # ── Focused managers (delegation targets) ───────────────────────────
        # Only LoggerManager and IdleManager get their own files - they have
        # distinct lifecycles (file I/O, background thread). Halt state and
        # message routing are simple data structures that belong on the pool.
        self._execution = ParallelAgentManager(self)  # parallel execution + active_stack
        self._logger = LoggerManager(self, workspace_dir)  # logger lifecycle + recovery
        self._idle = IdleManager(self)  # idle detection + auto-dismissal

        # ── Simple state (owned directly by pool, no separate manager) ───────
        self._paused = threading.Event()  # global pause flag; set=resumed, clear=paused
        self._paused.set()  # start in resumed state
        self.server_info = None  # set by launcher: (host, port) tuple of the AC API server
        self._halted_instances: set = set()  # per-instance manual-halt state (paired with _compression_halted)
        self._compression_halted: set = set()  # halted by forced compression (not manual)
        # Per-name wake signals paired with _compression_halted membership. Created unset
        # on a compression-halt and set on resume, so a turn loop parked in
        # _wait_for_compression_to_clear leaves at once instead of waiting out a poll tick.
        # Absent for names halted without it (halt_all_instances) — those poll as before.
        self._compression_wake_events: Dict[str, threading.Event] = {}
        # Per-name reference counts behind the halt flags. A name stays suspended while
        # its count is > 0; entry drops from _compression_halted / _halted_instances only
        # when the count reaches 0. _compression_halt_refcount fixes overlapping jobs (two
        # quick jobs sharing a holder: the second joins the halt, the first's release does
        # not un-suspend it). _manual_halt_refcount fixes the ownership leak (a user/manual
        # halt taken inside a job window survives the driver's finally, which now releases
        # only its own ref). Both are maintained exclusively by the halt/resume primitives.
        self._compression_halt_refcount: Dict[str, int] = {}
        self._manual_halt_refcount: Dict[str, int] = {}
        self.terminated_instances: set = set()  # marked for immediate termination

        # ── terminate-tools (abort the in-flight tool batch, keep the run) ──────────
        # A ONE-SHOT, per-instance signal, distinct from _halted_instances (suspend,
        # resumable) and terminated_instances (run-kill). When set, the turn's tool
        # loop crashes out the in-flight batch, substituting a TOOL_TERMINATED marker
        # for each tool result, and the turn COMPLETES normally (agent stays RUNNING;
        # no state-machine transition, no run abort). Cleared on consume, so it is
        # scoped to one batch. _terminate_tools_lock makes the check-and-clear atomic;
        # it is a leaf lock (never held while acquiring _pool_lock/_foreground_lock).
        self._terminate_tools_requested: set = set()
        self._terminate_tools_lock = threading.Lock()

        # Per-instance foreground-process registry: OS handles of the tools currently
        # blocking the engine thread (sync shell_cmd and any other sync child that
        # exposes a Popen). request_terminate_tools uses it to OS-tree-kill the blocking
        # process so the sync call unblocks immediately. _foreground_lock is a leaf lock;
        # kills are performed OUTSIDE it. Best-effort - a kill failure never blocks the
        # result-marker path.
        self._foreground_processes: Dict[str,
                                        set] = {}  # instance_name -> set(Popen handles)
        self._foreground_lock = threading.Lock()

        # Creation-time fingerprints of the foreground handles above:
        # instance_name -> {pid: (creation_time, name)}. Captured at spawn (the only moment
        # identity is provable) ONLY when FOREGROUND_STOP_DETACH is ON, so an empty map means
        # the feature is off and the Stop path is byte-identical to the legacy one. Keyed by
        # PID (unique among live processes, self-verifying against proc.pid), never id(proc).
        # Cleared in the same unregister as the handle. Same leaf lock guards it.
        self._foreground_fingerprints: Dict[str, Dict[int, tuple]] = {}
        # Processes explicitly DETACHED (left running at user request) rather than killed:
        # instance_name -> [detach record dicts]. A record is plain JSON-safe
        # {pid, creation_time, name, command, instance, turn_id, detached_at, agent} so a
        # future crash-adopt reader needs no adapter. NOT cleared on unregister (the process
        # is alive by design); cleared on instance dismissal. Same leaf lock guards it.
        self._detached_processes: Dict[str, List[dict]] = {}
        # Terminate-signal mode per instance: instance_name -> 'stop' | 'detach', written by
        # request_terminate_tools alongside the signal. The engine's marker sites peek it (via
        # terminate_tools_mode, non-consuming) to choose TOOL_TERMINATED_TEXT vs TOOL_DETACHED_TEXT.
        # Overwritten on every request (never stale for a fresh consume); cleared on dismissal.
        self._terminate_tools_mode: Dict[str, str] = {}

        self._instance_threads: Dict[str,
                                     threading.Thread] = {}  # instance_name -> execution thread (join on dismissal)
        self._instance_threads_lock = threading.Lock()  # guards _instance_threads access
        # Envelopes whose freeze-the-stack re-drive could not run because the pool was
        # stopped (``park_resume._arm_deferred_resume``). The ``stopped`` setter drains
        # this on the stop->run transition so a mid-turn park is not stranded forever.
        self._deferred_resume: List[Any] = []
        self._pool_lock = threading.RLock()  # guards instances dict + terminated_instances set
        self.children: Dict[str, List[str]] = {}  # parent_name -> [child_names] for cascade termination
        self._children_lock = threading.RLock()  # guards pool.children + _child_instances

        # Lock hierarchy (for future reference - never nest locks in reverse order):
        #   _pool_lock -> _state_lock -> _instance_threads_lock / _children_lock
        # Current code uses these locks separately (no nesting), but if nested locking is added,
        # always acquire in the above order to prevent deadlocks.

        # ── Run generation counter (prevents resume race condition) ───────────
        # Each time a new execution thread starts, this is incremented. Old threads
        # check their captured generation value to detect they've been superseded.
        self._run_generation = 0  # monotonically increasing run ID

        # ── Attributes required by api_server.py and agent_invoker.py ──
        # These bridge the new unified model with existing call patterns.
        self.instance_summaries: Dict[str, str] = {}  # per-instance compression summaries
        self._ws_loop = None  # asyncio event loop ref (set by api_server at runtime)

        # instance_state bridges the old WebUI state pattern with the new unified model.
        # Maintained for agent_invoker.py and session rename patterns.
        self.instance_state: Dict[str, dict] = {}
        self.message_queues: Dict[str, List[str]] = {}  # per-agent message queues
        self._queue_lock = threading.Lock()  # Protects message_queues mutations
        self._message_condition = threading.Condition(self._queue_lock)  # For __wait blocking support
        # BUG_0752: aligned per-message provenance metadata + active steering captures.
        self._message_queue_meta: Dict[str, List[Optional[dict]]] = {}
        self._steering_captures: Dict[str, List[dict]] = {}
        self._message_enqueue_seq: int = 0

        # ── Async Tools Infrastructure (SLEEPING state support) ─────────────
        # These attributes support the SLEEPING state guard for async background tools.
        # _async_registry: tracks pending async tool calls by instance name
        self._async_registry: AsyncToolRegistry = AsyncToolRegistry(pool=self)

        # ── Async Shell Infrastructure (background shell_cmd support) ────────
        from agent_cascade.async_shell import AsyncShellTracker
        self._async_shell_tracker = AsyncShellTracker(pool=self)
        # Background (async) execution for call_cli_agent: a SEPARATE tracker instance so its
        # tool_id namespace is isolated from shell_cmd's, and docker-kill teardown + completion-only
        # notification apply only to CLI runs.
        from agent_cascade.async_shell_pkg import CliAgentTracker
        self._cli_agent_tracker = CliAgentTracker(pool=self)

        # ── Global state ─────────────────────────────────────────────────────
        self._stopped_event = threading.Event()  # M3 fix: stopped flag for emergency shutdown
        self._shutdown_done = False  # idempotency guard for the terminal shutdown() teardown

        # ── Stack swap - gated, absent when ENABLE_STACK_SWAP is off ──
        # _pending_swap_event is the turn-boundary latch: set by park_active_stack to
        # make each in-flight run loop stop at its next turn boundary (run_loop.py).
        # Created lazily under the swap feature flag so the off-path pool is byte-identical
        # (run_loop reads it with getattr default; a missing attribute is inert).
        if settings.ENABLE_STACK_SWAP:
            self._pending_swap_event = threading.Event()
            # A1: True across the capture/clear window of park_active_stack
            # (snapshot._swap_guarded); the run-loop turn boundary reads it with a
            # getattr default, so the flag-off pool never carries the attribute.
            self._swap_in_progress = False

        # ── Version counter for lazy sync of instance_conversations ──
        self._instances_version = 0  # increments on create/remove/dismiss/reset
        self._mapping_synced_to_version = -1  # tracks last version instance_conversations was synced to

        # ── Configuration Version (Fix LLM Reprocessing) ─────────────────────
        # Incremented when global config changes (workspace dir, extra folders, refresh_agents).
        # Used by ExecutionEngine._setup_turn() to detect if system prompt needs rebuild.
        self._config_version = 0

        # One-time migration: seed per-class tool defaults into UI config so the UI is the single
        # source of truth after Layer 3 removal. Must run after _ui_disabled_tools_lock exists.
        self._migrate_class_defaults_to_ui_config()

        # Dismissal callbacks (used by api_server to broadcast real-time tab removal)
        self._on_dismissed_callbacks: list = []

    def _init_skills(self, agents_dir: str) -> None:
        """Initialize SkillManager, discover skills across all tiers, run candidate gate and metrics migration.

        Creates the SkillManager singleton (with pool back-reference), scans four skill
        tiers (system, agent, user, candidate) and discovers them in priority order,
        runs the candidate decision gate once, and performs the one-time schema-1.3
        metrics migration. All non-critical failures are swallowed to avoid blocking pool init.
        """
        # ── Skills System: Initialize SkillManager and discover skills ────────
        from agent_cascade.skills import SkillManager
        self.skill_manager = SkillManager()
        # Back-reference so the manager can read pool-level llm_cfg (e.g. skill_always_protected)
        # without a circular import; set immediately after construction, before any rebalance pass.
        self.skill_manager.pool = self
        self._init_skill_rebalance_cooldown()

        # Discover skills from ALL declared tiers (priority: system < agent < user).
        _project_root = Path(__file__).resolve().parent.parent.parent
        self.agents_dir = Path(agents_dir)
        _skill_tiers = []

        # Tier 1 - system/global skills (agents/global/skills/); path below is a legacy no-op, auto-discovered via Tier 2
        _system_skills = _project_root / '.qwen' / 'skills'
        if _system_skills.exists():
            _skill_tiers.append(_system_skills)

        # Tier 2 - agent-specific: agents/<name>/skills/
        if self.agents_dir.is_dir():
            for _agent_dir in sorted(self.agents_dir.iterdir()):
                _agent_skills = _agent_dir / 'skills'
                if _agent_skills.is_dir():
                    _skill_tiers.append(_agent_skills)

        # Tier 3 - user-defined: workspace/skills/
        _user_skills = _project_root / 'workspace' / 'skills'
        if _user_skills.exists():
            _skill_tiers.append(_user_skills)

        # Tier 4 - upgrade candidates: agents/global/candidates/ (highest priority; a
        # candidate always wins the serving race while it exists until the decision gate
        # promotes or discards it). Scan order is irrelevant - priority decides.
        _candidate_skills = self.agents_dir / 'global' / 'candidates'
        if _candidate_skills.exists():
            _skill_tiers.append(_candidate_skills)

        if _skill_tiers:
            with boot_timing.Phase('skill_discover'):
                self.skill_manager.discover(_skill_tiers)

        # Run the candidate decision gate once after discovery completes (catches
        # candidates left pending from a previous session).
        try:
            self.skill_manager.evaluate_candidates()
        except Exception as e:  # noqa: BLE001 - never block pool init on the gate
            logger.warning(f"Initial candidate evaluation failed (non-critical): {e}")

        # ── Skill invalidation: one-time metrics migration to schema 1.3 ───────
        # Best-effort, idempotent and cheap - runs synchronously post-discover so the
        # registry + _skill_paths are populated (needed for the orphan guard + status
        # defaults). Guarantees migration on first 1.3-aware startup; manual re-runs go
        # through POST /api/skills/migrate. Never blocks pool init.
        try:
            with boot_timing.Phase('migrate_metrics_v13'):
                self.skill_manager._migrate_metrics_to_v13()
        except Exception as e:  # noqa: BLE001 - never block pool init on the migration
            logger.warning(f"Skill metrics migration to schema 1.3 failed (non-critical): {e}")

    def _init_skill_rebalance_cooldown(self) -> None:
        """Init pool-level run-end rebalance cooldown state (BUG_0710).

        One shared throttle for every instance: a single user turn fans out to
        N+1 run-ends, so a per-instance flag would fire N+1 passes.
        """
        self._skill_rebalance_cooldown_lock = threading.Lock()
        self._skill_rebalance_last_at = 0.0  # monotonic; 0.0 = never fired

    def _skill_rebalance_min_interval(self) -> float:
        """Cooldown window in seconds, read live from llm_cfg on every call.

        ``llm_cfg['skill_rebalance_min_interval']`` overrides the env default
        (``AGENT_CASCADE_SKILL_REBALANCE_MIN_INTERVAL``, 300.0s); clamped via
        the SKILL_SCORE_SETTINGS single source of truth. Live read (not cached
        at pool init) so a config change takes effect at the next run-end.
        """
        from agent_cascade.settings import clamp_skill_setting
        return clamp_skill_setting('skill_rebalance_min_interval',
                                   (self.llm_cfg or {}).get('skill_rebalance_min_interval'))

    def _skill_rebalance_kwargs(self) -> dict:
        """Rebalance kwargs built from live llm_cfg (shared by boot + run-end)."""
        from agent_cascade.settings import clamp_skill_setting
        _cfg = self.llm_cfg or {}
        return {
            'k': float(_cfg.get('skill_active_target_k', 1.0)),
            'min_cap': int(_cfg.get('skill_active_min_cap', 20)),
            'max_cap': int(_cfg.get('skill_active_max_cap', 200)),
            'q0': clamp_skill_setting('skill_score_q0', _cfg.get('skill_score_q0')),
            'kq': clamp_skill_setting('skill_score_kq', _cfg.get('skill_score_kq')),
            'n_half': clamp_skill_setting('skill_score_nhalf', _cfg.get('skill_score_nhalf')),
            'g_half': clamp_skill_setting('skill_score_ghalf', _cfg.get('skill_score_ghalf')),
            'r_floor': clamp_skill_setting('skill_score_rflood', _cfg.get('skill_score_rflood')),
            'tau_turns': clamp_skill_setting('skill_score_tau_turns', _cfg.get('skill_score_tau_turns')),
            'dq': clamp_skill_setting('skill_score_dq', _cfg.get('skill_score_dq')),
            'n_min': clamp_skill_setting('skill_score_nmin', _cfg.get('skill_score_nmin')),
            'fair_window_turns': clamp_skill_setting('skill_fair_window_turns', _cfg.get('skill_fair_window_turns')),
            'max_evictions_per_pass': clamp_skill_setting('skill_max_evictions_per_pass', _cfg.get('skill_max_evictions_per_pass')),
        }

    def maybe_rebalance_after_run(self, instance=None, early_exit: bool = False, now=None) -> bool:
        """Run-end skill rebalance trigger (BUG_0710). Returns True iff a pass fired.

        Synchronous, on the run thread, called from ``run()``'s finally after
        ``_run_finalize`` (state transitioned; slot released or deferred by
        ``_run_finalize`` itself). Best-effort: the caller
        wraps this in try/except, and ``rebalance_active_skills`` itself never
        raises. Gates, in order: early-exit wakeups consume no cooldown; the
        ``skill_auto_invalidate_enabled`` master switch (same as boot); then an
        atomic cooldown claim under a dedicated lock — claimed *before* the
        pass so concurrent run-ends fire exactly one pass. The pass runs
        outside the lock. ``now`` is injectable for tests (default
        ``time.monotonic()``).
        """
        if early_exit:
            return False
        if not (self.llm_cfg or {}).get('skill_auto_invalidate_enabled', True):
            return False
        if now is None:
            now = time.monotonic()
        with self._skill_rebalance_cooldown_lock:
            if not _rebalance_due(self._skill_rebalance_last_at, now, self._skill_rebalance_min_interval()):
                return False
            self._skill_rebalance_last_at = now  # claim before effect
        try:
            self.skill_manager.rebalance_active_skills(**self._skill_rebalance_kwargs())
        except Exception:  # noqa: BLE001 — rebalance must never break a finished run
            logger.debug('[BUG_0710] run-end rebalance pass failed for %s (non-critical)',
                         getattr(instance, 'instance_name', instance), exc_info=True)
        return True

    def _init_skill_background_threads(self) -> None:
        """Launch skill rebalance, candidate-eval, and cache-idle-tick background threads.

        All three are best-effort daemon threads launched post-discovery. Each is
        individually try/except-wrapped (rebalance) or self-gating so that a failure
        never blocks pool init.
        """
        # ── Skill invalidation: adaptive count-cap rebalance (feature: skill_invalidation) ──
        # One-shot, background, AFTER discover()+candidate-gate+migration so it sees a
        # consistent registry and an already-migrated store. Best-effort; gated by the UI
        # setting (default ON). Never blocks pool init.
        try:
            if (self.llm_cfg or {}).get('skill_auto_invalidate_enabled', True):
                # Scoring constants: optional llm_cfg keys, each re-clamped via
                # the single source-of-truth table (settings.SKILL_SCORE_SETTINGS);
                # shared with the run-end trigger via _skill_rebalance_kwargs().
                self._skill_rebalance_stop = threading.Event()
                self._skill_rebalance_thread = threading.Thread(
                    target=self.skill_manager.rebalance_active_skills,
                    kwargs={'stop_event': self._skill_rebalance_stop, **self._skill_rebalance_kwargs()},
                    name='skill-rebalance',
                    daemon=True,
                )
                self._skill_rebalance_thread.start()
        except Exception as e:  # noqa: BLE001 - never block pool init on the rebalance pass
            logger.warning(f"Skill rebalance launch failed (non-critical): {e}")

        # Safety-net timer: re-runs the gate every CANDIDATE_EVAL_INTERVAL_SECONDS to catch
        # orphaned candidates (manual file deletions) and out-of-band rating changes.
        from agent_cascade.settings import CANDIDATE_EVAL_INTERVAL_SECONDS
        self._candidate_eval_stop = threading.Event()
        self._candidate_eval_thread = threading.Thread(
            target=self._candidate_eval_loop,
            args=(CANDIDATE_EVAL_INTERVAL_SECONDS,),
            name='skill-candidate-eval',
            daemon=True,
        )
        self._candidate_eval_thread.start()

        # Idle safety tick: eviction otherwise only runs at a root task boundary, so a long-idle
        # pool never gets one. This slow periodic timer lets cache_evict_tick shadow-observe
        # probation TTL / over-target eviction decisions while idle - the production call sites
        # pass commit=False (log-only), so no real eviction happens until commit is enabled. The
        # tick self-gates on skill_cache_active_enabled -> a no-op call when the cache is off.
        from agent_cascade.settings import SKILL_CACHE_IDLE_TICK_SECONDS
        self._skill_cache_idle_stop = threading.Event()
        self._skill_cache_idle_thread = threading.Thread(
            target=self._skill_cache_idle_loop,
            args=(SKILL_CACHE_IDLE_TICK_SECONDS,),
            name='skill-cache-idle-tick',
            daemon=True,
        )
        self._skill_cache_idle_thread.start()

    def _init_memory_hints(self) -> None:
        """Initialize and optionally start the MemoryHintManager.

        Best-effort: the manager is always created (so a runtime UI toggle takes
        effect without restart), but its worker + startup rescan only run when
        memory_hint_enabled. Any init failure is swallowed - hints are non-critical.
        """
        # ── Memory-Hint System ─────────────────────────────────────────────────
        # Best-effort: the manager is always created (so a runtime UI toggle takes
        # effect without restart), but its worker + startup rescan only run when
        # memory_hint_enabled. Any init failure is swallowed - hints are non-critical.
        try:
            from agent_cascade.memory_hint import MemoryHintManager
            self.memory_hint_manager = MemoryHintManager(self)
            if (self.llm_cfg or {}).get('memory_hint_enabled', False):
                self.memory_hint_manager.start()
                # Rescan is backgrounded; see MemoryHintManager.rescan_vaults_background()
                # for the single-source-of-truth empty-window invariant.
                self.memory_hint_manager.rescan_vaults_background()
                # Kickoff only - the vault walk is backgrounded, so this times the thread
                # spawn, not the rescan. Inside the guard so it never fires when hints are off.
                boot_timing.mark('memory_hint_rescan')
        except Exception as e:  # noqa: BLE001 - never block pool init on the hint system
            logger.warning(f"Memory-hint manager init failed (non-critical): {e}")
            self.memory_hint_manager = None


    def has_active_agent(self) -> bool:
        """Return True if any pool instance is in an active state.

        SLEEPING counts as active — the agent is merely waiting on an async tool,
        not idle. Used to gate the candidate-eval safety-net timer so it doesn't
        re-scan while every agent is idle/terminated.
        """
        return any(inst.state in ACTIVE_STATES for inst in self.instances.values())

    def _candidate_eval_interval(self, fallback: float) -> float:
        """Live interval for the candidate-eval safety timer: the llm_cfg override when present
        and a valid (>0) number, else the compiled default. Re-read each tick so changing
        candidate_eval_interval_seconds in the UI applies without restarting the pool."""
        try:
            cfg = getattr(self, 'llm_cfg', None)
            if isinstance(cfg, dict):
                val = cfg.get('candidate_eval_interval_seconds')
                if val is not None:
                    val = float(val)
                    if val > 0:
                        return val
        except (TypeError, ValueError):
            pass
        return fallback

    def _candidate_eval_loop(self, interval: float):
        """Periodically re-run the skill candidate decision gate (safety net).

        The wait interval is re-read from live llm_cfg each tick (via _candidate_eval_interval), so
        candidate_eval_interval_seconds applies without a pool restart; the passed-in ``interval``
        — the module constant captured at thread-spawn time — is the fallback."""
        while not self._candidate_eval_stop.wait(self._candidate_eval_interval(interval)):
            try:
                # Skip the tick when no agent is active — a full re-scan is pointless
                # while everything is idle/terminated (see has_active_agent()).
                if not self.has_active_agent():
                    continue
                self.skill_manager.evaluate_candidates()
            except Exception as e:  # noqa: BLE001 — a gate hiccup must not kill the timer
                logger.debug(f"Candidate eval tick failed (non-critical): {e}")

    def _skill_cache_idle_loop(self, interval: float):
        """Idle safety tick: periodically run cache_evict_tick so a long-idle pool (which never
        reaches a root task boundary) still gets its eviction decisions evaluated. The commit
        flag is resolved live from skill_cache_commit_enabled, so it shadow-observes (logs)
        probation TTL / over-target eviction candidates while that flag is off, and performs real
        eviction only once both the active and commit flags are on.

        Unlike the candidate-eval net this does NOT skip when no agent is active — idleness is
        exactly the case this tick exists for. cache_evict_tick self-gates on
        skill_cache_active_enabled, so each call is a no-op when the cache is off (zero behavior
        change, just a sleep)."""
        while not self._skill_cache_idle_stop.wait(interval):
            try:
                self.skill_manager.cache_evict_tick(
                    commit=self.skill_manager._cache_commit_enabled())
            except Exception as e:  # noqa: BLE001 — an idle tick hiccup must not kill the timer
                logger.debug(f"Skill-cache idle tick failed (non-critical): {e}")

    def start(self):
        """Start background services (idle checker, etc.). Call after pool initialization."""
        self._idle.start()

    # ── Properties ───────────────────────────────────────────────────────────

    @property
    def stopped(self) -> bool:
        """Check if pool has been told to stop."""
        return self._stopped_event.is_set()

    @stopped.setter
    def stopped(self, value: bool):

        if value:
            self._stopped_event.set()
            # Signal-only teardown of background services (resume-capable: stops the
            # timers/managers without joining their threads; the bounded thread joins
            # are performed by the blocking shutdown() via the same shared helper).
            self._perform_teardown(join_threads=False)
            # Final metrics flush: ratings bypass batching, but load counters are
            # still batched and would be lost without a flush on pool stop.
            try:
                self.skill_manager._flush_metrics_to_disk()
            except Exception as e:
                logger.debug(f"Skill metrics final flush failed (non-critical): {e}")
            logger.debug('Background services shut down (idle_checker + async_registry)')
        else:
            self._stopped_event.clear()
            # Restart background services on resume (they were shut down during stop)
            try:
                self._idle.start()
                logger.debug('Idle checker restarted')
            except Exception as e:
                logger.debug(f"Idle manager restart (non-critical): {e}")
            # Restart async registry executor via the thread-safe resize path.
            # This recreates a fresh executor sized from settings (old one drains).
            try:
                if self._async_registry is not None and self._async_registry.resize_executor(self.settings.max_workers):
                    logger.debug('Async registry executor resized on resume')
                else:
                    logger.debug('Async registry resize skipped (missing or failed, non-critical)')
            except Exception as e:
                logger.debug(f"Async registry restart (non-critical): {e}")
            # Restart the memory-hint worker on resume — it was stopped by the value=True
            # branch above. Without this, every stop→resume cycle permanently kills the
            # daemon thread and no further hints are ever delivered until a full process
            # restart (todo162). start() is now liveness-aware: idempotent if somehow still
            # alive, revives it if dead. Mirrors the idle-checker restart above. Best-effort:
            # never block resume on the hint system.
            try:
                if self.memory_hint_manager is not None and (self.llm_cfg or {}).get('memory_hint_enabled', False):
                    self.memory_hint_manager.start()
                    logger.debug('Memory-hint worker restarted on resume')
            except Exception as e:
                logger.debug(f"Memory-hint manager restart (non-critical): {e}")
            logger.debug('Stopped flag cleared — ready for new execution')
            # Freeze-the-stack deferred re-drive: a park restore that landed while the
            # pool was stopped could not spawn its REISSUE driver (park_resume bails on
            # a stopped pool). Execution is permitted again, so hand it off now.
            # Best-effort and a no-op when nothing was deferred.
            try:
                from agent_cascade import park_resume
                park_resume.wake_deferred_resume(self)
            except Exception as e:  # noqa: BLE001 — resume must never be blocked
                logger.debug(f"Deferred park-resume wake failed (non-critical): {e}")

    def _perform_teardown(self, *, join_threads: bool) -> None:
        """Signal the pool's background services to stop; bounded-join their threads
        when ``join_threads`` is True.

        Single source of truth for the ordered background-service stop sequence, shared
        by the signal-only, resume-capable ``stopped`` setter (``join_threads=False``)
        and the blocking ``shutdown()`` (``join_threads=True``), so the two teardown
        paths can no longer drift. Each stop is best-effort — a raising step never
        aborts the rest of teardown. Path-specific extras stay with the caller: the
        ``stopped`` event and the metrics flush (setter); the ``_shutdown_done``
        idempotency guard and the per-instance ZMQ client drain (shutdown).

        Ordered (work threads FIRST): idle-checker, skill-rebalance join,
        candidate-eval, skill-cache idle tick, memory-hint worker, async executor.
        """
        # ── (1) idle-checker: signal-only stop, or bounded stop+join ────────────
        try:
            if join_threads:
                self._idle.stop_and_join(timeout=2.0)
            else:
                self._idle.stop()
        except Exception as e:  # noqa: BLE001 — a failing stop must never break teardown
            logger.debug(f"Idle checker stop failed (non-critical): {e}")

        # ── (1b) skill-rebalance: cooperative stop-signal, then bounded join ────────────
        # Signal the one-shot to exit at its next safe boundary BEFORE joining, so a pass that
        # reached a slow/blocking step returns promptly instead of always consuming the full 2.0s
        # join timeout — a still-live rebalance thread pins its bound pool as a permanent GC root.
        try:
            _rstop = getattr(self, '_skill_rebalance_stop', None)
            if isinstance(_rstop, threading.Event):
                _rstop.set()  # stop the one-shot rebalance pass
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Skill rebalance stop signal failed (non-critical): {e}")
        if join_threads:
            _rebal = getattr(self, '_skill_rebalance_thread', None)
            if isinstance(_rebal, threading.Thread) and _rebal.is_alive():
                try:
                    _rebal.join(timeout=2.0)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"Skill rebalance thread join failed (non-critical): {e}")

        # ── (2) candidate-eval: signal the timer, then bounded-join the thread ──
        try:
            self._candidate_eval_stop.set()  # stop the candidate decision-gate timer
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Candidate eval timer signal failed (non-critical): {e}")
        if join_threads:
            _cet = getattr(self, '_candidate_eval_thread', None)
            if isinstance(_cet, threading.Thread) and _cet.is_alive():
                try:
                    _cet.join(timeout=2.0)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"Candidate eval thread join failed (non-critical): {e}")

        # ── (2b) skill-cache idle tick: signal the timer, then bounded-join the thread ──
        try:
            self._skill_cache_idle_stop.set()  # stop the skill-cache idle safety tick
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Skill-cache idle tick signal failed (non-critical): {e}")
        if join_threads:
            _sit = getattr(self, '_skill_cache_idle_thread', None)
            if isinstance(_sit, threading.Thread) and _sit.is_alive():
                try:
                    _sit.join(timeout=2.0)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"Skill-cache idle tick thread join failed (non-critical): {e}")

        # ── (3) memory-hint: sentinel stop, then bounded-join the worker ──
        _mhm = getattr(self, 'memory_hint_manager', None)
        if _mhm is not None:
            try:
                _mhm.stop()
            except Exception as e:  # noqa: BLE001
                logger.debug(f"Memory-hint manager stop failed (non-critical): {e}")
            if join_threads:
                _worker = getattr(_mhm, '_worker', None)
                if isinstance(_worker, threading.Thread) and _worker.is_alive():
                    try:
                        _worker.join(timeout=2.0)
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"Memory-hint worker join failed (non-critical): {e}")

        # ── (4) async executor: quick stop; cancel_futures only when joining, so
        # queued-but-not-started tools don't keep workers alive. When joining, the
        # worker join cannot be bounded via the public API (ThreadPoolExecutor.shutdown
        # has no timeout kwarg in 3.12), so we best-effort join the executor's private
        # _threads set — a lingering worker is acceptable (the goal is to not block, and
        # to reclaim the non-daemon workers deterministically rather than leaving them
        # to CPython _python_exit at interpreter shutdown).
        _registry = getattr(self, '_async_registry', None)
        if _registry is not None:
            # Preserve each path's exact kwargs: signal-only stop is shutdown(wait=False);
            # the blocking stop adds cancel_futures=True.
            _kwargs = {'wait': False, 'cancel_futures': True} if join_threads else {'wait': False}
            try:
                _registry.shutdown(**_kwargs)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"Async registry shutdown failed (non-critical): {e}")
            if join_threads:
                _executor = getattr(_registry, '_executor', None)
                _exec_threads = getattr(_executor, '_threads', set())
                for _t in list(_exec_threads):
                    if isinstance(_t, threading.Thread) and _t.is_alive():
                        try:
                            _t.join(timeout=2.0)
                        except Exception as e:  # noqa: BLE001
                            logger.debug(f"Async executor worker join failed (non-critical): {e}")

    def shutdown(self):
        """Full deterministic stop+join teardown of the pool background threads + ZMQ clients.

        This is the blocking teardown counterpart to the signal-only ``stopped`` setter
        (which stays fast and resume-capable): ``shutdown()`` performs the *blocking* bounded
        joins so no background thread or ZMQ context is left to race interpreter/GC teardown —
        a leaked non-daemon async executor rides CPython's ``_python_exit``, and a leaked
        ``zmq.Context`` hangs in ``__del__ -> term()``. Wired into the test-suite conftest
        teardown (the empirically-dominant window for that race); not called on the production
        stop/resume path.

        Ordered stop+join (work threads FIRST, ZMQ LAST):
          1. idle-checker   -> IdleManager.stop_and_join(timeout=2.0)
          2. candidate-eval -> _candidate_eval_stop.set() + _candidate_eval_thread.join(2.0)
          3. memory-hint    -> memory_hint_manager.stop() + _worker.join(2.0)
          4. async executor -> shutdown(wait=False, cancel_futures=True) + best-effort join
                               of the executor's private _threads (a lingering worker there
                               is acceptable — the point is not to block indefinitely, and to
                               remove the interpreter-exit race deterministically)
          4b. job worker + scheduler -> .stop() then atexit.unregister() so the bound-method
                               registrations (process-global GC roots) stop pinning the pool.
          4c. OperationManager + TelemetryCollector -> atexit.unregister() their bound
                               handlers (per-pool under the test harness, so each pins the
                               whole pool graph), then telemetry.close() to flush the handle.
          5. ZMQ clients    -> cleanup_kernels_for_session(...) per instance: drains the
                               sockets, then terms the owned zmq.Context LAST (the ordering
                               that prevents the observed zmq.Context.__del__->term() hang).
          6. instances/templates -> .clear() so gc.collect() can free the AgentInstance
                               objects (message lists, tool results, LLM history buffers).

        Every stop/join is bounded (timeout<=2.0) and null/type-safe; a raising stop is
        swallowed (it never breaks teardown). Idempotent: a second call is a no-op.
        """
        if getattr(self, '_shutdown_done', False):
            return
        self._shutdown_done = True

        # ── (1)-(4) Ordered stop+join of every pool background service ──────────
        # Work threads FIRST (idle-checker, skill-rebalance, candidate-eval, skill-cache
        # tick, memory-hint, async executor) — delegated to the shared _perform_teardown()
        # helper. join_threads=True runs the bounded joins that make this the blocking
        # counterpart to the signal-only ``stopped`` setter. The ZMQ client drain below
        # runs LAST, after these threads have been joined.
        self._perform_teardown(join_threads=True)

        # ── (4b) job worker + scheduler: retire per-pool services registered with atexit ──
        # These are created lazily per pool and register their bound ``.stop`` with
        # atexit (job_driver.py, job_scheduler.py). The atexit registry is a process-global
        # permanent GC root, so each registered bound method pins the service → the service
        # pins its ``_pool`` for the whole process lifetime — keeping the pool (and all its
        # message lists / tool results / history buffers) reachable even after _ATRACKERS was
        # made weak. Stop the service first (its .stop is the same clean shutdown the atexit
        # hook would perform: signal + bounded join, idempotent), then unregister so the pin
        # is gone. Both are null/type-safe; a raising stop/unregister never breaks teardown.
        # Skipped entirely when the pool never used async jobs (attributes absent).
        for _svc_attr in ('_job_worker', '_job_scheduler'):
            _svc = getattr(self, _svc_attr, None)
            if _svc is None:
                continue
            try:
                _svc.stop()
            except Exception as e:  # noqa: BLE001 — a failing stop must never break teardown
                logger.debug(f"{_svc_attr} stop failed (non-critical): {e}")
            try:
                atexit.unregister(_svc.stop)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"{_svc_attr} atexit unregister failed (non-critical): {e}")

        # ── (4c) OperationManager + TelemetryCollector: release their atexit pins ──
        # These are per-pool (not process singletons) under the test harness, so
        # atexit.register() pins the entire pool graph (OM -> agent_pool ->
        # instances -> message/conversation buffers) as a permanent GC root.
        # shutdown() is test-teardown-only (see docstring), so unregistering here
        # changes no production behavior. Both are null/type-safe and idempotent
        # (a double unregister is a no-op in CPython); a raising unregister or
        # close never breaks teardown.
        _om = getattr(self, 'operation_manager', None)
        if _om is not None:
            try:
                atexit.unregister(_om.cleanup_backups)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"operation_manager atexit unregister failed (non-critical): {e}")
        _tel = getattr(self, 'telemetry', None)
        if _tel is not None:
            try:
                atexit.unregister(_tel._atexit_checkpoint)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"telemetry atexit unregister failed (non-critical): {e}")
            try:
                _tel.close()
            except Exception as e:  # noqa: BLE001
                logger.debug(f"telemetry close failed (non-critical): {e}")

        # ── (5) ZMQ clients: drain the sockets, then term the owned context LAST ──
        # cleanup_kernels_for_session() shuts down each session's kernel-client sockets and
        # destroys (terms) the owned zmq.Context only AFTER the sockets are drained — the
        # exact ordering that prevents the observed zmq.Context.__del__->term() hang.
        if cleanup_kernels_for_session is not None:
            for _name in list(getattr(self, 'instances', {}).keys()):
                try:
                    cleanup_kernels_for_session(_name)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"ZMQ kernel cleanup for '{_name}' failed (non-critical): {e}")

        # ── (6) Release instance references so gc.collect() can free the data ──
        # The instances dict holds all AgentInstance objects, which in turn hold
        # message lists, tool results, and LLM history buffers. Without clearing
        # it, the pool (and all its data) stays reachable from any reference to
        # the pool object, defeating gc.collect(). shutdown() is test-teardown-
        # only, so clearing is safe — the pool is not reused after shutdown.
        self.instances.clear()
        self.templates.clear()

        # ── (7) Release sub-manager references to break the pool↔sub-manager cycle ──
        # Each sub-manager (SkillManager, APIRouter, ParallelAgentManager, etc.) holds
        # a back-reference to the pool (self.pool / self._pool). The pool holds a forward
        # reference to each sub-manager (self.skill_manager, self.api_router, …). This
        # cycle is collectable by gc.collect() ONLY if no external GC root pins it.
        # Under the test harness, atexit pins and module-level registries can pin the
        # cycle, so we break it explicitly by nulling the forward references. shutdown()
        # is test-teardown-only, so nulling is safe — the pool is not reused after shutdown.
        for _attr in (
            'skill_manager', 'api_router', 'parallel_manager', 'logger_manager',
            'idle_manager', 'async_tool_registry', 'async_shell_tracker',
            'cli_agent_tracker', 'operation_manager', 'telemetry',
            'memory_hint_manager', '_job_worker', '_job_scheduler',
        ):
            _sub = getattr(self, _attr, None)
            if _sub is not None:
                # Clear the back-reference in the sub-manager (self.pool / self._pool)
                for _back in ('pool', '_pool'):
                    if hasattr(_sub, _back):
                        setattr(_sub, _back, None)
            setattr(self, _attr, None)

        # Force collection of the now-orphaned sub-managers and their data.
        # The sub-managers (SkillManager, APIRouter, etc.) held message lists,
        # tool results, and LLM history buffers. Without an explicit collect,
        # CPython's generational GC defers cycle collection, letting worker RSS
        # grow until host OOM.
        import gc as _gc
        _gc.collect()

        logger.debug('Pool shutdown complete (work threads joined, ZMQ clients drained, instances + sub-managers released)')

    def set_auto_security(self, enabled: bool) -> None:
        """The single writer for auto-security mode.

        Thin delegate to ``runtime_state.state.set_auto_security`` (the toggle channel),
        wrapped with change-detection and persistence: saves pool settings ONLY when the
        value actually changed (avoids a redundant disk write on startup re-application).
        All former writers of ``app.current_auto_security`` (create_app, WS/REST handlers,
        the settings-import path) route through this method — so no manual mirror can
        desync anymore.
        """
        new_value = bool(enabled)
        if self.auto_security == new_value:
            return  # no-op: value unchanged (e.g. startup re-applying a persisted value)
        _runtime_state.set_auto_security(new_value)
        self._loaded_auto_security = new_value
        try:
            self._save_pool_settings()
        except Exception as e:  # noqa: BLE001 — persistence failure must not break the toggle
            logger.warning(f"[PoolSettings] Failed to persist auto_security toggle: {e}")

    def _update_child_relationship(self, parent_name: str, child_name: str, add: bool = True) -> None:
        """Update both pool.children and parent's _child_instances.

        Uses _children_lock for pool.children dict and _state_lock for instance._child_instances list.
        Locks are acquired separately (not nested) to avoid deadlock.

        Args:
            parent_name: Name of the parent instance.
            child_name: Name of the child instance.
            add: If True, add the relationship; if False, remove it.
        """
        # Update pool.children under _children_lock
        with self._children_lock:
            if add:
                if parent_name not in self.children:
                    self.children[parent_name] = []
                if child_name not in self.children[parent_name]:
                    self.children[parent_name].append(child_name)
            else:
                if child_name in self.children.get(parent_name, []):
                    self.children[parent_name].remove(child_name)

        # Update parent instance's _child_instances under its _state_lock
        parent_inst = self.get_instance(parent_name)
        if parent_inst:
            try:
                with parent_inst._state_lock:
                    if add:
                        if child_name not in parent_inst._child_instances:
                            parent_inst._child_instances.append(child_name)
                    else:
                        if child_name in parent_inst._child_instances:
                            parent_inst._child_instances.remove(child_name)
            except Exception as e:
                logger.debug(f"Updating _child_instances for {parent_name} failed (non-critical): {e}")

    def get_agent(self, name: str):
        """Get an agent template by name. Returns None if not found."""
        return self.get_template(name)

    def load_agent(self, name: str):
        """Load a single agent template by name (if not already loaded)."""
        from agent_cascade.agent_factory import load_agent_template

        cached = self.get_template(name)
        if cached is not None:
            return cached

        llm_cfg = (getattr(self.api_router, 'default_llm_cfg', {}) if self.api_router else {})
        try:
            template = load_agent_template(self, name, llm_cfg)
            # Register via _register_template so the soul mtime is recorded atomically
            # for mtime invalidation. If the soul file doesn't exist (synthetic
            # default-prompt template) no watch source is recorded and get_template skips
            # the staleness check for it.
            self._register_template(name, template, self.agents_dir / f'{name}_soul.md')
            logger.info('[OK] Loaded agent on demand: %s', name)
            return template
        except Exception as e:
            logger.error('[ERROR] Failed to load agent %s: %s', name, e)
            raise

    def on_dismissed(self, callback):
        """Register a callback invoked when an agent instance is dismissed.

        Callback signature: callback(instance_name: str, log_path: Optional[str])
        """
        self._on_dismissed_callbacks.append(callback)

    def _fire_on_dismissed(self, instance_name: str, log_path=None):
        """Fire all registered dismissal callbacks for a dismissed agent."""
        for cb in self._on_dismissed_callbacks:
            try:
                cb(instance_name, log_path)
            except Exception as e:
                logger.error(f"Error in on_dismissed callback for {instance_name}: {e}")

    @property
    def instance_classes(self) -> Dict[str, str]:
        """Mapping of instance_name → agent_class (derived from instances dict)."""
        return {name: inst.agent_class for name, inst in self.instances.items()}

    @property
    def instance_loggers(self) -> Dict[str, Any]:
        """Return a snapshot of per-instance loggers (string-keyed by instance_name for backward compatibility)."""
        with self._logger._lock:
            return {k[0]: v for k, v in self._logger._loggers.items()}

    @property
    def agents(self) -> Dict[str, Assistant]:
        """Alias for templates — old api_server code accesses pool.agents."""
        return self.templates

    def get_logger(self, instance_name: str, agent_class: str, base_metadata: Optional[Dict] = None):
        """Get or create a logger for an instance.

        Passes base_metadata through to LoggerManager.get_logger for supervisor tracking.
        """
        return self._logger.get_logger(instance_name, agent_class, base_metadata=base_metadata)

    # ── Agent discovery (unchanged from existing implementation) ───────────

    def _register_template(self, name: str, template: Assistant, soul_path: Optional[Path]):
        """Single mutation point for self.templates + soul bookkeeping.

        Registers `template` under `name` and records the soul file's mtime for
        mtime-based invalidation, atomically under _template_lock so get_template()
        never observes a registered template with half-populated bookkeeping. Pass
        `soul_path` pointing at the *_soul.md that backs the template; if the file
        doesn't exist (synthetic default-prompt template) or vanished mid-call, no
        watch source is recorded — get_template() then skips the staleness check for
        it (plan edge case). Callers do the (potentially slow) load_agent_template()
        OUTSIDE this method; the critical section here is pure dict writes.

        Used by _discover_agents(), the on-demand path in load_agent(), and
        ConfigPersistMixin._reload_template_if_stale().
        """
        with self._template_lock:
            self.templates[name] = template
            if soul_path is not None:
                try:
                    self._template_source[name] = str(soul_path)
                    # One mtime accessor everywhere (os.path.getmtime) so the recorded value
                    # can never drift from the value get_template() compares against.
                    self._template_mtime[name] = os.path.getmtime(soul_path)
                except OSError:
                    # Soul vanished between load and stat — register without a watch
                    # source so get_template() leaves this template untouched.
                    self._template_source.pop(name, None)
                    self._template_mtime.pop(name, None)
            else:
                self._template_source.pop(name, None)
                self._template_mtime.pop(name, None)

    def _discover_agents(self, agents_dir: str):
        """Load all agent templates from the agents directory.

        Mirrors the old AgentPool._discover_agents() — scans for *_soul.md files
        and loads each one via load_agent_template(). Each template is registered
        through _register_template() so its soul mtime is recorded for
        on-disk invalidation.
        """
        from agent_cascade.agent_factory import load_agent_template

        agents_path = Path(agents_dir)
        if not agents_path.exists():
            agents_path.mkdir(exist_ok=True)
            return

        for soul_file in agents_path.glob('*_soul.md'):
            agent_name = soul_file.name.replace('_soul.md', '')
            try:
                # Need llm_cfg from api_router or fall back to empty dict
                llm_cfg = (getattr(self.api_router, 'default_llm_cfg', {}) if self.api_router else {})
                # Per-agent sub-mark at DEBUG: 12 lines would spam INFO, but they let us
                # see which template (first one pays heavy tool-module imports) dominates.
                with boot_timing.Phase(f'load_agent:{agent_name}', debug=True):
                    template = load_agent_template(self, agent_name, llm_cfg)
                    self._register_template(agent_name, template, soul_file)
                logger.info('[OK] Loaded agent: %s', agent_name)
            except Exception as e:
                logger.error('[ERROR] Failed to load agent %s: %s', agent_name, e)

    def _clear_all_state_dicts(self):
        """Clear all per-instance state dictionaries."""
        self.instance_state.clear()
        with self._pool_lock:
            self.terminated_instances.clear()
        with self._children_lock:
            self.children.clear()
        self.instance_summaries.clear()
        self._halted_instances.clear()
        self._compression_halted.clear()
        self._compression_wake_events.clear()
        self._compression_halt_refcount.clear()
        self._manual_halt_refcount.clear()
        if hasattr(self, '_instance_conversations'):
            self._instance_conversations.clear()

    @staticmethod
    def find_last_marker(history: List[Message]) -> int:
        """Find the index of the last COMPRESSION_MARKER message in a conversation.

        Only considers messages with role=USER (compression markers are user messages).
        Returns -1 if no marker is found.
        """
        for i in range(len(history) - 1, -1, -1):
            msg = history[i]
            role = AgentPool._msg_field(msg, 'role')
            content = AgentPool._msg_field(msg, 'content')
            # Only consider USER messages (compression markers are always user role)
            if role == USER and isinstance(content, str) and content.startswith(COMPRESSION_MARKER):
                return i
        return -1

    @staticmethod
    def count_markers(history: List[Message]) -> int:
        """Count valid compression markers in conversation.

        Detection criteria and rationale:
        - role=USER: Compression markers are injected as user messages to signal context
          boundaries without interfering with assistant flow.
        - starts with COMPRESSION_MARKER prefix: Identifies the message as a system-generated
          marker rather than regular user input.
        - contains <context_summary> tags: Required structural element that holds the actual
          summary content; prevents false positives from arbitrary user messages that might
          coincidentally start with the marker prefix string.

        Args:
            history: Conversation history (list of Message objects or dicts).

        Returns:
            Number of valid compression markers found.
        """
        count = 0
        for msg in history:
            role = AgentPool._msg_field(msg, 'role')
            content = AgentPool._msg_field(msg, 'content')
            if (role == USER and isinstance(content, str) and content.startswith(COMPRESSION_MARKER) and
                    '<context_summary>' in content):
                count += 1
        return count

    @staticmethod
    def find_all_marker_indices(history: List[Message]) -> List[int]:
        """Return indices of all valid compression markers in chronological order.

        Detection criteria and rationale:
        - role=USER: Compression markers are injected as user messages to signal context
          boundaries without interfering with assistant flow.
        - starts with COMPRESSION_MARKER prefix: Identifies the message as a system-generated
          marker rather than regular user input.
        - contains <context_summary> tags: Required structural element that holds the actual
          summary content; prevents false positives from arbitrary user messages that might
          coincidentally start with the marker prefix string.

        Used by consolidation logic to determine which markers to merge hierarchically.

        Args:
            history: Conversation history (list of Message objects or dicts).

        Returns:
            List of indices where valid compression markers appear, from earliest to latest.
        """
        indices = []
        for i, msg in enumerate(history):
            role = AgentPool._msg_field(msg, 'role')
            content = AgentPool._msg_field(msg, 'content')
            if (role == USER and isinstance(content, str) and content.startswith(COMPRESSION_MARKER) and
                    '<context_summary>' in content):
                indices.append(i)
        return indices

    def inject_skill(self, agent_name: str, skill_name: str,
                     agent_selected: bool = False) -> tuple:
        """Inject *skill_name*'s full instructions into *agent_name*'s conversation as a
        USER message — the single source of truth shared by the ``load_skill`` tool and
        the memory-hint auto-loader.

        Args:
            agent_selected: When True, this inject is a DELIBERATE choice (the
                ``load_skill`` tool), so the load also bumps ``agent_selected_loads``.
                The memory-hint auto-loader leaves it False (harness-driven).

        Performs the whole per-skill job: resolve instance + ``skill_manager`` ->
        ``load_full_instructions`` -> re-activate a previously-disabled skill -> dedup
        case-insensitively against ``inst._loaded_skill_names`` -> ``enqueue_message``
        with ``_SKILL_MSG_PREFIX`` -> record the name on the instance (order-preserving
        dedup) -> telemetry ``record_skills_loaded(..., 'runtime')``.

        Args:
            agent_name: Target instance name.
            skill_name: Skill name. Assumed already validated (non-empty, regex-clean) —
                name validation stays with the ``load_skill`` tool so invalid inputs never
                reach here.

        Returns:
            ``(status, re_enabled)`` where ``status`` is ``'loaded'``, ``'already_loaded'``
            or ``'failed'`` (instance missing / not found / disabled-not-loadable / load
            error), and ``re_enabled`` is True when a previously-disabled skill was
            re-activated as a side effect of loading. The skill name is reported verbatim
            (the tool dedups/displays it).

        Thread-safety: callers must NOT hold ``inst._compression_lock`` — this takes
        ``_queue_lock`` (via ``enqueue_message``) and ``_telemetry_lock`` (via
        ``record_skills_loaded``), whose established order relative to the engine-owned
        compression lock is "outside it" (see memory_hint/manager.py bump_skill_hints).
        """
        skill_manager = getattr(self, 'skill_manager', None)
        if skill_manager is None:
            logger.warning('[SKILLS] inject_skill: no skills system available')
            return ('failed', False)

        inst = self.get_instance(agent_name)
        if inst is None:
            logger.warning("[SKILLS] inject_skill: could not find instance '%s'", agent_name)
            return ('failed', False)

        # Dedup guard membership is resolved BEFORE the load so a skipped re-load of an
        # already-active skill does NOT bump the durable load counters (BUG_0618). The
        # body load below is passed count_load=False for an already-loaded name, so
        # total_loads / agent_selected_loads stay flat on a no-op re-load. Re-enable
        # (below) is independent of dedup and is still performed. Compare case-
        # insensitively against inst._loaded_skill_names (which may carry mixed casing).
        loaded_lower = {
            str(x).lower() for x in (getattr(inst, '_loaded_skill_names', None) or []) if isinstance(x, str)
        }
        already_loaded = skill_name.lower() in loaded_lower

        # Load instructions (mirrors load_skill: exact match then case-insensitive fallback).
        try:
            body = skill_manager.load_full_instructions(
                skill_name, count_load=not already_loaded, agent_selected=agent_selected)
        except Exception as e:  # noqa: BLE001 — surface as failed, never crash the caller
            logger.warning("[SKILLS] inject_skill: error loading skill '%s': %s", skill_name, e)
            return ('failed', False)

        if body is None:
            # Distinguish a disabled-but-not-servable skill from a plain "not found": a
            # disabled skill whose file is NOT at a servable one-level location can't be
            # loaded, so we must NOT flip its status (a status flip alone can't make a
            # non-servable file servable). Report it distinctly; still counts as failed.
            if skill_manager.is_skill_disabled(skill_name):
                logger.info("[SKILLS] inject_skill: '%s' is disabled and not loadable "
                            '(file not at a servable location)', skill_name)
            else:
                logger.warning("[SKILLS] inject_skill: skill '%s' not found", skill_name)
            return ('failed', False)

        # Re-activate a previously-disabled skill as part of loading, BEFORE the dedup so the
        # system-level enabled state is corrected even when the body was already injected on
        # this instance (re-enable is independent of dedup). enable_skill persists status=
        # active to disk and invalidates the discovery cache. check-then-enable is not atomic
        # but enable_skill is idempotent, so no lock is needed here.
        re_enabled = False
        if skill_manager.is_skill_disabled(skill_name):
            ok, msg = skill_manager.enable_skill(skill_name)
            if ok:
                re_enabled = True
                logger.info('[SKILLS] inject_skill: re-enabled previously-disabled skill '
                            "'%s' (%s)", skill_name, msg)
            else:
                logger.warning("[SKILLS] inject_skill: could not re-enable '%s': %s", skill_name, msg)

        # Dedup guard: a skill is injected as a USER message at most once per instance.
        # Membership was resolved up front (``already_loaded``) so the body load above
        # could skip counting a no-op re-load (BUG_0618). Because this method updates
        # that list immediately after a successful enqueue, repeated names within one
        # load_skill call dedup naturally.
        if already_loaded:
            logger.info("[SKILLS] inject_skill: skill '%s' already loaded for instance '%s', "
                        'skipping re-injection', skill_name, agent_name)
            return ('already_loaded', re_enabled)

        # Sanitize the skill name in the message body (strip newlines / control chars to
        # prevent message injection), then queue as a USER message via the pool. Enqueuing
        # after the tool result preserves OpenAI API ordering (A->F->U->A). Imported locally
        # to avoid a pool<->engine.helpers import cycle at module load.
        from agent_cascade.engine.helpers import _SKILL_MSG_PREFIX
        safe_name = ''.join(c for c in skill_name if c.isprintable() and c not in '\x00\x1b')
        content = (f"{_SKILL_MSG_PREFIX}{safe_name}\n\n{body}\n\n"
                   'Apply the above guidelines to your current task.')
        self.enqueue_message(agent_name, content)

        # Record the successfully-loaded name on the instance so the auto-skill reflection
        # prompt's "Skills loaded this run" list is accurate. Preserve init-time names and
        # dedupe while keeping order; a record failure must never break injection.
        try:
            existing = getattr(inst, '_loaded_skill_names', None) or []
            inst._loaded_skill_names = list(dict.fromkeys(existing + [skill_name]))
        except Exception as e:  # noqa: BLE001 — best-effort recording
            logger.warning('[SKILLS] inject_skill: failed to record _loaded_skill_names for '
                           "'%s': %s", agent_name, e)

        # BUG_0618: mark this freshly-injected skill resident so the rebuild resolver
        # keeps it in the ## Active Skills block. Only the inject_skill path touches this
        # (an explicit re-load); best-effort — never break injection on a marker failure.
        try:
            resident = getattr(inst, '_resident_skill_names', None)
            if not isinstance(resident, set):
                resident = set()
                inst._resident_skill_names = resident
            resident.add(skill_name.lower())
        except Exception as e:  # noqa: BLE001 — best-effort residency marker
            logger.warning('[SKILLS] inject_skill: failed to mark residency for '
                           "'%s': %s", agent_name, e)

        # Telemetry: capture runtime (mid-task) skill loads. Only successfully-loaded names
        # are counted; recorded once per skill, equivalent to a single batched call because
        # record_skills_loaded increments one per (deduped) name.
        tel = getattr(self, 'telemetry', None)
        if tel is not None:
            try:
                agent_class = getattr(inst, 'agent_class', '') or ''
                tel.record_skills_loaded(agent_class, [skill_name], 'runtime')
            except Exception as e:  # noqa: BLE001 — telemetry must never break injection
                logger.warning("[SKILLS] inject_skill: telemetry record failed for '%s': %s", skill_name, e)

        logger.info("[SKILLS] inject_skill: queued skill '%s' for instance '%s'", skill_name, agent_name)
        return ('loaded', re_enabled)
