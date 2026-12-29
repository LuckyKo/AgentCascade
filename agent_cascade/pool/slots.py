"""
SlotsMixin — endpoint slot acquisition, async call registration, and pause/resume state. Moved verbatim from agent_pool.py (Phase 2).
"""

from __future__ import annotations

import os
import signal
import time
from typing import Callable, List, Optional

from agent_cascade import settings
from agent_cascade.async_shell_pkg.windows import ON_WINDOWS, _send_windows_ctrl_c
from agent_cascade.log import logger
from agent_cascade.shell_utils import guarded_windows_descendants, log_process_kill
from agent_cascade.slot_queue import QUEUE_WAIT_TIMEOUT, SLOT_QUEUE_HARD_CAP_DEFAULT

# Per-instance code_interpreter kernel teardown (BUG_0457): cleanup_kernels_for_session
# is session-scoped (keyed by instance name) and pop-scoped, so it is idempotent and a
# strict no-op when an instance owns no kernels. Imported defensively (zmq is optional,
# mirrors pool/core.py and pool/lifecycle.py) so the pool still loads without it.
try:
    from agent_cascade.tools.code_interpreter import cleanup_kernels_for_session
except ImportError:  # pragma: no cover — zmq optional
    cleanup_kernels_for_session = None

# Dead-man's-switch hard-cap derivation (see _queue_limits): the cap is not a second
# knob but is derived from the activity window so the invalid state cap <= window is
# unrepresentable. The multiplier hits the design target (300s window -> 1800s cap)
# and the floor guarantees a safety ceiling even for a tiny window.
SLOT_QUEUE_WINDOW_MULTIPLIER = 6   # hard cap = 6x the activity window (design target: 300s -> 1800s)
SLOT_QUEUE_CAP_FLOOR = 60          # minimum hard cap so a tiny window still has a safety ceiling

# Truncation width for the command field of a foreground detach record — matches the 200-char
# width the shell command messages already use, so a record stays bounded without a second knob.
_DETACH_COMMAND_MAX_CHARS = 200


def _fallback_kill_foreground_handle(proc) -> bool:
    """Last-resort direct kill of ONE foreground handle when the OperationManager
    tree-kill helper is unreachable (degrade guard).

    A simplified last-resort version of the cross-platform strategy of
    ``OperationManager._terminate_shell_process`` (which does a two-pass taskkill +
    WMIC descendant sweep): Windows ``taskkill /F /T`` tree sweep (reusing the shared module-level
    ``_run_taskkill``), POSIX ``killpg`` on the process group — then ``proc.kill()``
    as the floor so the Popen handle itself is always signalled. Best-effort: each
    stage failure is logged and the next stage still runs.

    The Windows ``/T`` sweep is protected-PID filtered (the degrade path had no
    never-kill set at all, so a stale ParentProcessId under a reused root could
    reach the server ancestry): when the guarded walk finds a protected PID inside
    the root's closure, the unfilterable ``/T`` is replaced by leaf-by-leaf ``/F``
    kills of the clean closure (protected PIDs are skipped and logged by
    ``guarded_windows_descendants``). Markers: ``_run_taskkill`` already emits the
    standard ``[ProcessKill] shell:`` line, so the tree stages are not re-marked
    here; the POSIX ``killpg`` and the ``proc.kill()`` floor get their own.

    Returns:
        True if the handle was killed (``proc.kill()`` did not raise).
    """
    pid = getattr(proc, 'pid', None)
    if pid:
        try:
            if os.name == 'nt':
                from agent_cascade.operation_manager.shell import _run_taskkill
                descendants, protected_skipped, _enumeration_ok = guarded_windows_descendants(
                    pid, 'slots-fallback')
                if not protected_skipped:
                    # Marked inside _run_taskkill via shell.py — do not double-mark.
                    _run_taskkill(pid, tree=True)
                else:
                    # Guarded mode: reap the clean closure leaves first, root last,
                    # plain /F per PID — never ask taskkill to walk a tree it
                    # cannot exclude from.
                    for dpid in reversed(descendants):
                        _run_taskkill(dpid)
                    _run_taskkill(pid)
            else:
                log_process_kill('slots-fallback', pid, action='killpg SIGKILL')
                os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception as e:
            logger.debug(f'Foreground degrade fallback: tree sweep failed for pid {pid}: {e}')
    try:
        if pid is not None:
            log_process_kill('slots-fallback', pid, action='proc.kill()')
        proc.kill()
        return True
    except Exception as e:
        logger.debug(f'Foreground degrade fallback: proc.kill failed for pid {pid}: {e}')
        return False


def _queue_limits(pool) -> tuple:
    """Resolve the slot-queue (window, hard_cap) pair for one acquire.

    The window is the dead-man's-switch ACTIVITY WINDOW: it is reset every time the
    slot holder shows a sign of life, so a healthy long-running holder never kills its
    waiters. The hard cap is the unconditional wall-clock ceiling that closes the hole
    when holder-activity detection is broken outright.

    The cap is DERIVED as ``max(6 × window, 60)``, never a second knob: 1800 = 6 × 300
    matches the design target exactly, and deriving it makes the invalid state
    ``cap <= window`` unrepresentable by construction (plan §3 A2).

    MUST be called at ACQUIRE time, never cached at import — the value is a live UI
    setting and caching it would make every change a no-op until restart (gotcha #10).
    The fallback path reads the LIVE module constant so the suites that monkeypatch
    ``QUEUE_WAIT_TIMEOUT`` (tests/stress/harness.py, the two e2e security suites) keep
    resolving against their shortened value.
    """
    try:
        window = float(pool.settings.slot_queue_timeout_seconds)
        if window <= 0:
            window = float(QUEUE_WAIT_TIMEOUT)
        return window, max(SLOT_QUEUE_WINDOW_MULTIPLIER * window, SLOT_QUEUE_CAP_FLOOR)
    except Exception:
        return float(QUEUE_WAIT_TIMEOUT), SLOT_QUEUE_HARD_CAP_DEFAULT


class SlotsMixin:
    def _acquire_slot(
        self,
        agent_class: str,
        instance_name: str,
        **kwargs,
    ) -> Optional[Callable[[], None]]:
        """Acquire an endpoint scheduling slot. Returns a release callback or None for unlimited endpoints."""

        if not hasattr(self, 'api_router') or not self.api_router:
            return None

        router = self.api_router

        try:
            # Cursor-aware resolution (sticky slot plan change #4): resolve the slot for
            # the endpoint this instance will ACTUALLY call next (chain rotated by its
            # cursor), not the raw chain head. Falls back to the legacy chain-head
            # resolvers when the router lacks the helper (e.g. minimal test doubles).
            if hasattr(router, 'get_effective_slot_info'):
                slot_info = router.get_effective_slot_info(agent_class, instance_name=instance_name)
                api_base = slot_info.get('api_base') or 'unknown'
                concurrency_limit = slot_info.get('concurrency_limit', 0)
                _ep_name = slot_info.get('endpoint_name') or ''
                _model = slot_info.get('model') or ''
            else:
                # Get the effective concurrency for this agent class (includes default fallback)
                concurrency_limit = router.get_effective_concurrency(agent_class)

                # Resolve the actual api_base that will be used
                llm_cfg = router.get_llm_config(agent_class)
                api_base = llm_cfg.get('api_base') or llm_cfg.get('model_server', 'unknown')
                _ep_name = ''
                _model = llm_cfg.get('model', '')

            # Acquire the endpoint slot (blocks if at capacity)
            # SLOT_TIMEOUT FIX v2: Pass instance_name and agent_class for tracking.
            # `pool` is forwarded to SlotPool.acquire (plan §3.3 option a) so the
            # FIFO head-stall alarm can resolve holder state/activity context via
            # pool.get_instance; every other call site passes None and degrades
            # gracefully to a context-free line.
            #
            # `timeout`/`hard_cap` come from _queue_limits(self) — the LIVE UI setting
            # read at call time (plan §3 A2). Passing no explicit timeout here would
            # leave EndpointScheduler.acquire to resolve the module constant instead,
            # which is why the setting would silently never apply.
            _window, _hard_cap = _queue_limits(self)
            # Per-instance fixed-wait override (transient advisors). When a positive
            # slot_acquire_timeout is passed, collapse BOTH timeout and hard_cap to
            # min(window, override): a plain fixed wait that holder activity must NOT
            # slide, because the caller runs synchronously on a thread whose dead-man's-
            # switch clock keeps ticking. This lets a lightweight advisor fail fast instead
            # of converging with the holder-DMS window. Absent -> unchanged live-activity
            # (window, max(6*window, 60)) behavior.
            _acquire_override = kwargs.get('slot_acquire_timeout')
            if _acquire_override is not None and _acquire_override > 0:
                _fixed_wait = min(_window, float(_acquire_override))
                _window, _hard_cap = _fixed_wait, _fixed_wait
            return router.scheduler.acquire(
                api_base, concurrency_limit, instance_name, agent_class, pool=self,
                endpoint_name=_ep_name, model=_model,
                timeout=_window, hard_cap=_hard_cap,
            )
        except Exception as e:
            logger.error(f"Failed to acquire endpoint slot for {instance_name}: {e}")
            raise

    def register_async_call(self, instance_name: str, function_id: Optional[str] = None,
                            agent_class: Optional[str] = None, child_instance_name: Optional[str] = None,
                            args: Optional[dict] = None, caller: Optional[str] = None, nest_depth: int = 0):
        """Register and execute an async tool call via AsyncToolRegistry.

        Creates a callable that wraps the child agent execution logic (endpoint slot
        acquisition, ExecutionEngine creation, result extraction) and submits it to
        the thread pool via AsyncToolRegistry.

        Args:
            instance_name: The caller's instance name (results go here)
            function_id: The LLM's tool_call_id for this call
            agent_class: Class of child agent to run
            child_instance_name: Name of the child agent instance
            args: Tool arguments for the child agent
            caller: Name of the calling agent
            nest_depth: Nesting depth for max_nesting_depth enforcement
        """
        if not agent_class or not child_instance_name:
            logger.error(f"register_async_call requires agent_class and child_instance_name")
            return

        def run_child_agent() -> str:
            """Callable that runs the child agent and returns the result string.

            NOTE: We do NOT acquire the endpoint slot here — engine.run() inside
            _create_and_run_agent acquires its own slot at line 348 of execution_engine.py.
            Acquiring before AND inside would deadlock on Semaphore(1) (same thread,
            same semaphore). The child's engine.run() handles all concurrency control.
            """
            from agent_cascade.child_runner import (ChildAgentFailedError,
                                                    ChildAgentInterruptedBySwap,
                                                    run_child_core)
            from agent_cascade.execution_engine import ExecutionEngine

            engine = ExecutionEngine(self)
            # initialize() now called automatically in __init__ (Phase 4.5 cleanup)

            try:
                result = run_child_core(
                    engine=engine,
                    pool=self,
                    agent_class=agent_class,
                    instance_name=child_instance_name,
                    args=args,
                    caller_name=caller,
                    child_depth=nest_depth,
                    prefix='Agent',
                )

                # Save child's state after async completion (state save/restore flow step 4).
                try:
                    from agent_cascade.state_ops import save_instance_state
                    child_inst = self.get_instance(child_instance_name)
                    if child_inst:
                        save_instance_state(child_inst)
                except Exception as e:
                    logger.debug(f"Failed to save async child state for {child_instance_name}: {e}")

                return result
            except ChildAgentInterruptedBySwap:
                # BUG_0471: re-raise (do NOT dismiss / return a '[Failed]' string, which would
                # close the parent's open call_agent). The raise reaches async_tools._execute,
                # which marks the entry abandoned for a swap-interrupt → no [Background Tool
                # Error] is enqueued and no idle relaunch fires; restore continues the chain.
                logger.debug(f"[BUG_0471] async child '{child_instance_name}' interrupted by swap "
                             f"at an answered-tool boundary; propagating to registry for abandonment")
                raise
            except ChildAgentFailedError:
                # The child's only output was a system error or termination notice.
                # Re-raise so async_tools._execute sets entry.error → the parent receives
                # [Background Tool Error] instead of [Background Tool Result].
                # Clean up the zombie instance first.
                try:
                    self.dismiss_instance(child_instance_name)
                except Exception as cleanup_err:
                    logger.warning(f"Failed to dismiss child {child_instance_name} during failure cleanup: {cleanup_err}")
                raise
            except Exception as e:
                # Cleanup zombie instance on failure (e.g., slot timeout after instance creation)
                try:
                    self.dismiss_instance(child_instance_name)
                except Exception as cleanup_err:
                    logger.warning(f"Failed to dismiss zombie instance {child_instance_name} during error cleanup: {cleanup_err}")
                return f"[Agent '{child_instance_name}' Failed]:\n{str(e)}"

        self._async_registry.register(instance_name, run_child_agent, function_id=function_id, child_instance_name=child_instance_name)

        # NOTE: Slot acquisition happens later when the child agent actually runs,
        # not at spawn time. Spawn just registers the async task.
        #
        # DESIGN GOAL (2026-08-16): There is NO slot borrowing/inheritance. Every agent
        # meters against its OWN resolved endpoint pool. Sync children run inline on the
        # parent's thread, but they do NOT inherit the parent's permit — the parent
        # RELEASES its slot (tool_dispatcher._run_child_sync) and the child acquires its
        # own via engine.run(). The old "Rule 4: sync children inherit parent's permit"
        # behavior was removed in the Stage 3/4 slot consolidation.

    # ── Pause/Resume state management ───────────────────────────────────────

    # ── Pause/Resume state management ───────────────────────────────────────

    def pause(self):
        """Pause ALL instances by clearing the internal ``_paused`` Event.

        Note the inverted semantics: ``_paused.clear()`` means PAUSED (Event set =
        resumed). While cleared, agents block in wait_if_paused() until :meth:`resume`.
        Unlike stop(), this does NOT trigger idle.stop() or async_registry.shutdown() —
        those are side effects of pool.stopped=True (the stop path), not pause.

        Also invalidates the incremental stream-serialization cache so the next
        broadcast re-serializes instances with the new pause state (a pause/resume
        does not change any instance's message version, so the cache would otherwise
        keep serving a stale per-instance dict — including is_halted — for ~100 ticks).
        """
        self._paused.clear()
        self._invalidate_stream_cache_on_pause_change()

    def resume(self):
        """Resume all paused instances by setting the internal ``_paused`` Event
        (inverted semantics: Event set = resumed, so agents unblock from wait_if_paused()).

        Also invalidates the stream cache (see :meth:`pause`) so the frontend sees
        the cleared pause state promptly instead of waiting for the periodic refresh.
        """
        self._paused.set()
        self._invalidate_stream_cache_on_pause_change()

    def _invalidate_stream_cache_on_pause_change(self) -> None:
        """Evict per-instance stream-serialization caches whenever the global pause state changes.

        The incremental serializer (state_builder._serialize_instances_incremental) only
        re-serializes an instance when its message version changes or on a forced full
        refresh (~every 100 ticks). Changing the pause state does not change any
        instance's message version, so without this eviction the frontend could keep
        seeing a stale is_halted / paused value for up to ~100 ticks. Evicting forces
        the next broadcast to re-serialize every instance.

        Called from EVERY path that flips ``_paused``: :meth:`pause`, :meth:`resume`,
        and the stop()/reset() paths (session_io.stop, lifecycle.reset) which set
        ``_paused.set()`` directly rather than going through resume(). This keeps the
        frontend in sync regardless of how the pause state changes.

        Lazy import avoids any module-level circular dependency; best-effort — a failure
        here must not break the pause/resume/stop/reset transition itself.

        NOTE: O(n) over instances, but only ever called on user-initiated
        pause/resume/stop/reset transitions (never in hot loops), so the cost is negligible.
        """
        try:
            from agent_cascade.api_integration_pkg.cache import _cache_mgr
            for name in list(self.instances.keys()):
                _cache_mgr.evict_instance(name)
        except Exception as e:  # pragma: no cover - defensive, never break pause/resume
            logger.warning(f"[PAUSE_CACHE_EVICT] non-critical cache eviction failed: {e}")

    def is_paused(self) -> bool:
        """Check if the pool is currently paused."""
        return not self._paused.is_set()

    def wait_if_paused(self, timeout: float = 1.0) -> None:
        """Block until resumed or timeout expires. Used by execution loop to wait efficiently on pause."""
        self._paused.wait(timeout=timeout)

    # ── Instance halt check (per-instance halt ONLY — NOT global pause) ─────

    def is_instance_halted(self, instance_name: str) -> bool:
        """Check if an instance is genuinely halted.

        Returns True ONLY when the instance is in ``_halted_instances`` — a genuine
        per-instance halt (compression-halt or manual stop). This checks ONLY
        per-instance halt; it does NOT reflect global pause. Global pause state is
        separate and queried via :meth:`is_paused`, and never affects this return value."""
        return instance_name in self._halted_instances

    # (internal helpers used by compression handler and REST endpoints)

    def halt_instance(self, instance_name: str):
        """Halt a specific instance (per-instance tracking, reference-counted).

        Each halt is a claim on ``instance_name``; it stays halted until every holder
        releases (``resume_instance``). A name halted by a quick-job driver AND re-halted
        by a user mid-window has two holders, so the driver's release leaves it halted.
        """
        self._manual_halt_refcount[instance_name] = self._manual_halt_refcount.get(instance_name, 0) + 1
        self._halted_instances.add(instance_name)

    def resume_instance(self, instance_name: str, *, force: bool = False):
        """Release one halt holder (per-instance tracking).

        With ``force=False`` (default) this releases a single reference: the halt flag
        (``_halted_instances``) is cleared ONLY when the last holder lets go, so a halt
        this caller does not own — e.g. a user Stop applied inside a quick-job window —
        survives. ``force=True`` ignores the refcount and clears the halt unconditionally
        (used by explicit stop/reset endpoints that must always un-halt). A name with no
        recorded refcount is treated as a single holder, so plain halt→resume pairs and
        boot-style clears still clear cleanly.
        """
        if force:
            self._manual_halt_refcount.pop(instance_name, None)
            self._halted_instances.discard(instance_name)
            return
        count = max(self._manual_halt_refcount.get(instance_name, 1) - 1, 0)
        if count <= 0:
            self._manual_halt_refcount.pop(instance_name, None)
            self._halted_instances.discard(instance_name)
        else:
            self._manual_halt_refcount[instance_name] = count

    # ── terminate-tools (abort the in-flight tool batch, keep the run) ──────────────
    #
    # A one-shot per-instance signal distinct from halt (suspend/resume) and terminal
    # stop (run-kill). When requested, the turn's tool loop crashes out the in-flight
    # batch with a TOOL_TERMINATED marker in place of each result and the turn
    # COMPLETES normally — the agent stays RUNNING, no state-machine transition, and no
    # user/system message is injected. request/consume are atomic check-and-clear under
    # a leaf lock so the signal fires exactly once per batch.

    def request_terminate_tools(self, instance_name: str, detach: bool = False):
        """Signal the instance's in-flight tool batch to crash out with markers.

        Sets the one-shot signal FIRST (so the engine's loop-head/post-dispatch checks
        observe it), then best-effort tears down every killable OS surface for the
        instance, each isolated so one failure never aborts the others nor the signal
        above (the engine-side [TOOL TERMINATED] marker stands regardless of kill
        outcome):

          1. Foreground OS-tree-kill of the handles currently blocking the engine
             thread (sync shell_cmd, media_gen's registered local-subprocess backends,
             and any other sync child exposing a Popen) so a blocking call unblocks
             immediately.
          2. Cancel/discard pending async-tool futures (``call_agent`` background
             tools). ``Future.cancel()`` only stops not-yet-started work — a running
             thread still finishes, but its result is dropped with the pending list.
          3. Kill this instance's ``code_interpreter`` Jupyter kernel containers via the
             per-session ``cleanup_kernels_for_session`` — NOT the global atexit/SIGTERM
             handler, which would tear down every session's kernels.

        Background shell/CLI runners are torn down separately by the caller
        (``kill_instance_tools``). The in-flight LLM HTTP request and pure sync
        blocking-I/O tools (grep/read_file/web_*) expose no killable handle and can only
        get the marker swap — that is the honest ceiling of this signal.
        """
        instance_name = instance_name.strip()
        # Record the abort MODE first (peeked by the engine's marker sites). Overwritten on
        # every request so it is never stale for a fresh consume; cleared on instance dismissal.
        with self._terminate_tools_lock:
            self._terminate_tools_requested.add(instance_name)
            if hasattr(self, '_terminate_tools_mode'):
                self._terminate_tools_mode[instance_name] = 'detach' if detach else 'stop'
        # (1) Foreground OS handles currently blocking the engine thread.
        #   Stop: escalate graceful->forced (flag ON) or today's immediate tree-kill (flag OFF).
        #   Detach: kill NOTHING foreground — snapshot + record the handles instead, so the
        #   response names the still-running PIDs and a future crash-adopt reader has a record.
        try:
            if detach:
                self.record_detached_processes(instance_name)
            elif settings.FOREGROUND_STOP_DETACH:
                self.stop_foreground_processes(instance_name)
            else:
                self.kill_foreground_process_trees(instance_name)
        except Exception as e:  # best-effort; the signal above already stands
            logger.debug(f'request_terminate_tools foreground step failed for {instance_name}: {e}')
        # (2) Pending async-tool futures: cancel not-yet-started work and drop results.
        # Mirrors the dismiss path (pool/lifecycle.py) — same primitive, same best-effort
        # posture. No-op when there is no registry or nothing is pending.
        try:
            registry = getattr(self, '_async_registry', None)
            if registry is not None:
                cleared = registry.clear_pending(instance_name)
                if cleared:
                    logger.debug(
                        f'request_terminate_tools cleared {cleared} pending async tool(s) '
                        f'for {instance_name}')
        except Exception as e:  # noqa: BLE001 — best-effort; signal already stands
            logger.debug(f'request_terminate_tools async clear_pending failed for {instance_name}: {e}')
        # (3) Per-instance code_interpreter kernel containers. cleanup_kernels_for_session
        # pops _AGENT_KERNELS[instance_name] atomically, so it is idempotent and safe to
        # call concurrently with the dismiss path. No-op when the instance owns no kernels.
        if cleanup_kernels_for_session is not None:
            try:
                cleaned = cleanup_kernels_for_session(instance_name)
                if cleaned:
                    logger.debug(
                        f'request_terminate_tools cleaned {cleaned} code_interpreter kernel(s) '
                        f'for {instance_name}')
            except Exception as e:  # noqa: BLE001 — best-effort; signal already stands
                logger.debug(f'request_terminate_tools code_interpreter kill failed for {instance_name}: {e}')

    def consume_terminate_tools(self, instance_name: str) -> bool:
        """Atomically check-and-clear the terminate signal for an instance.

        Returns True exactly once per ``request_terminate_tools`` call, so the batch
        scope is one-shot. Short-circuits (returns False) when no request is pending —
        this is the off-path fast rejection used by the tool-execution loop.
        """
        instance_name = instance_name.strip()
        with self._terminate_tools_lock:
            if instance_name in self._terminate_tools_requested:
                self._terminate_tools_requested.discard(instance_name)
                return True
            return False

    def has_terminate_tools_requested(self, instance_name: str) -> bool:
        """Non-consuming peek of the terminate signal for an instance.

        Does not clear it. Used by the ``request_user_approval`` poll loop (BUG_0611) to
        unblock an approval wait on a user tool-abort without stealing the one-shot flag
        that the engine's post-dispatch consume (tool_execution.py) needs to emit the
        schema-valid ``[TOOL TERMINATED]`` marker — the wait loop must peek, never consume.
        """
        instance_name = instance_name.strip()
        with self._terminate_tools_lock:
            return instance_name in self._terminate_tools_requested

    def terminate_tools_mode(self, instance_name: str) -> str:
        """Non-consuming peek of the terminate-signal MODE for an instance.

        Returns ``'detach'`` when ``request_terminate_tools(detach=True)`` armed the signal,
        ``'stop'`` when a plain terminate is pending, and ``''`` when nothing is pending. The
        engine's marker sites peek this (never consume it) to choose ``TOOL_DETACHED_TEXT`` vs
        ``TOOL_TERMINATED_TEXT``; the consuming ``consume_terminate_tools`` still returns a bare
        bool. The mode survives consume (it is overwritten on the next request and cleared on
        dismissal) so markers built after a consume still see the correct mode."""
        instance_name = instance_name.strip()
        with self._terminate_tools_lock:
            mode = getattr(self, '_terminate_tools_mode', {})
            if instance_name in mode:
                return mode[instance_name]
            # Backward-compat: a pending signal with no recorded mode predates detach support
            # and is always a plain Stop.
            return 'stop' if instance_name in self._terminate_tools_requested else ''

    def register_foreground_process(self, instance_name: str, proc) -> None:
        """Track a foreground OS handle currently blocking ``instance_name``'s engine
        thread so ``request_terminate_tools`` can tree-kill it. Best-effort; a sync tool
        registers immediately after spawn and unregisters in its finally.

        When ``settings.FOREGROUND_STOP_DETACH`` is ON (Windows only), also capture the
        handle's creation-time fingerprint at spawn — the only moment its identity is
        provable — for the Stop escalation's recycled-PID gate. OFF (default): one bool read,
        no process query, and the fingerprint map stays empty (byte-identical to legacy)."""
        if proc is None:
            return
        instance_name = instance_name.strip()
        # Fingerprint capture OUTSIDE the leaf lock (it shells out to PowerShell); the
        # off-state short-circuits on a single settings-bool + platform read.
        fingerprint = None
        if settings.FOREGROUND_STOP_DETACH and ON_WINDOWS:
            getter = getattr(getattr(self, '_async_shell_tracker', None),
                             '_get_windows_pid_ctimes', None)
            if getter is not None:
                try:
                    fingerprint = (getter([proc.pid]) or {}).get(proc.pid)
                except Exception as e:  # noqa: BLE001 — capture is best-effort, never fatal
                    logger.debug(
                        f'register_foreground_process fingerprint capture failed '
                        f'for pid={getattr(proc, 'pid', None)}: {e}')
        with self._foreground_lock:
            self._foreground_processes.setdefault(instance_name, set()).add(proc)
            if fingerprint is not None and hasattr(self, '_foreground_fingerprints'):
                self._foreground_fingerprints.setdefault(instance_name, {})[proc.pid] = fingerprint

    def unregister_foreground_process(self, instance_name: str, proc) -> None:
        """Drop a foreground handle when the blocking call returns (success/timeout/kill),
        along with any fingerprint recorded for its PID."""
        if proc is None:
            return
        instance_name = instance_name.strip()
        with self._foreground_lock:
            handles = self._foreground_processes.get(instance_name)
            if handles:
                handles.discard(proc)
                if not handles:
                    self._foreground_processes.pop(instance_name, None)
            fingerprints = getattr(self, '_foreground_fingerprints', None)
            if fingerprints is not None:
                entry = fingerprints.get(instance_name)
                if entry:
                    entry.pop(getattr(proc, 'pid', None), None)
                    if not entry:
                        fingerprints.pop(instance_name, None)

    def kill_foreground_process_trees(self, instance_name: str) -> int:
        """Best-effort OS-tree-kill of every registered foreground handle for an
        instance. Snapshots under ``_foreground_lock`` then kills OUTSIDE the lock
        (the kill may block; never hold it across OS calls). Reuses
        ``OperationManager._terminate_shell_process`` — the same Windows taskkill-tree /
        POSIX killpg path the Stop/timeout shells use — when it is available; a missing
        handle or a kill failure is swallowed (the result-marker path is unaffected).
        Returns the number of kill attempts that did not raise."""
        instance_name = instance_name.strip()
        with self._foreground_lock:
            handles = list(self._foreground_processes.get(instance_name, ()))
        if not handles:
            return 0
        # Reuse the proven cross-platform tree-kill when reachable; when
        # operation_manager is absent (tests/mocks) or lacks the helper, degrade to a
        # direct per-handle kill (WARNING — a terminate must never be silent) instead
        # of silently skipping the handles.
        terminate_fn = getattr(getattr(self, 'operation_manager', None), '_terminate_shell_process', None)
        if terminate_fn is None:
            logger.warning(
                f'kill_foreground_process_trees: operation_manager._terminate_shell_process '
                f'unavailable for {instance_name}; falling back to direct per-handle kill '
                f'of {len(handles)} handle(s)'
            )
            killed = 0
            for proc in handles:
                if _fallback_kill_foreground_handle(proc):
                    killed += 1
            return killed
        killed = 0
        for proc in handles:
            try:
                # exec_start is deliberately NOT passed: foreground handles have no
                # launch baseline captured here, so the WMIC sweep stays ungated
                # (current behavior) — these are AC-owned foreground handles being
                # terminated on request, not the clean-exit completion reap where
                # the BUG_0663 creation-time gate applies.
                terminate_fn(proc)
                killed += 1
            except Exception as e:
                logger.debug(f'kill_foreground_process_trees failed for a {instance_name} handle: {e}')
        return killed

    def record_detached_processes(self, instance_name: str) -> int:
        """Snapshot the instance's foreground handles into ``_detached_processes`` as
        JSON-safe records and emit the ``fg-detach`` marker for each — the DETACH branch of
        ``request_terminate_tools``. This kills NOTHING: the point is to leave the blocking
        call running while still completing the turn, so the handle stays registered and the
        record is what the response text and a future crash-adopt reader name. Handles and
        fingerprints are snapshotted under ``_foreground_lock``, then the records appended in a
        second short lock acquisition (the leaf lock is never held across the log emit).
        Returns the number of records appended."""
        instance_name = instance_name.strip()
        inst = self.instances.get(instance_name) if hasattr(self, 'instances') else None
        agent = getattr(inst, 'agent_class', '') or ''
        turn_id = getattr(inst, 'turn_id', None)
        with self._foreground_lock:
            handles = list(self._foreground_processes.get(instance_name, ()))
            fingerprints = dict(getattr(self, '_foreground_fingerprints', {}).get(instance_name, {}))
        if not handles:
            return 0
        now = time.time()
        records = []
        for proc in handles:
            pid = getattr(proc, 'pid', None)
            creation_time, name = fingerprints.get(pid, ('', ''))
            records.append({
                'pid': pid,
                'creation_time': creation_time,
                'name': name,
                'command': str(getattr(proc, 'args', '') or '')[:_DETACH_COMMAND_MAX_CHARS],
                'instance': instance_name,
                'turn_id': turn_id,
                'detached_at': now,
                'agent': agent,
            })
            if pid:
                log_process_kill('fg-detach', pid, action='left running (user detach)')
        with self._foreground_lock:
            self._detached_processes.setdefault(instance_name, []).extend(records)
        return len(records)

    def detached_process_pids(self, instance_name: str) -> List[int]:
        """The PIDs recorded as DETACHED for an instance (peek, non-clearing), in snapshot
        order. The engine's marker sites name these in ``TOOL_DETACHED_TEXT``; a future
        crash-adopt reader consumes the full records. Returns ``[]`` when nothing is detached."""
        instance_name = instance_name.strip()
        with self._foreground_lock:
            records = getattr(self, '_detached_processes', {}).get(instance_name) or []
            return [r['pid'] for r in records if r.get('pid')]

    def stop_foreground_processes(self, instance_name: str) -> int:
        """Graceful->forced Stop escalation of every registered foreground handle for an
        instance — the flag-ON replacement for ``kill_foreground_process_trees``'s immediate
        tree-kill. Per handle (all signals issued OUTSIDE the leaf lock, in snapshot order):

          1. Liveness gate: ``proc.poll() is not None`` -> skip (dead root; signalling a
             recycled PID is the latent hole this closes). Correct on both platforms.
          2. Fingerprint gate (Windows only): no recorded fingerprint -> skip (identity
             unprovable, kill-safe); re-query the creation time -> PID absent means already
             gone, skip; a creation-time mismatch means the PID was recycled -> DROP with a
             warning and never signal it.
          3. Graceful: Windows ``GenerateConsoleCtrlEvent``, POSIX ``killpg(pid, SIGINT)``
             (pgid == pid because the sync spawn used ``start_new_session=True``). The
             ``[ProcessKill] fg-stop`` marker is emitted first; a refused/failed send falls
             through to forced.
          4. Grace window: poll every ``FOREGROUND_KILL_POLL_S`` up to ``FOREGROUND_KILL_GRACE_S``.
          5. Forced: still alive -> ``_terminate_shell_process(proc)`` (exactly one positional
             arg, no ``exec_start``, matching the legacy foreground call shape; its
             ``[ProcessKill] shell:`` marker is emitted inside, so it is not re-marked).

        A per-instance wall-clock ceiling (``FOREGROUND_KILL_HARD_CEILING_S``) is checked
        before each handle and after each forced kill: once breached, remaining handles skip
        graceful and go forced-only (one warning), so a turn never hangs on the grace window.
        Degradation is monotonic: graceful -> forced -> the independent marker path, which
        stands regardless. Returns the number of kill attempts that did not raise."""
        instance_name = instance_name.strip()
        with self._foreground_lock:
            handles = list(self._foreground_processes.get(instance_name, ()))
            fingerprints = dict(getattr(self, '_foreground_fingerprints', {}).get(instance_name, {}))
        if not handles:
            return 0
        terminate_fn = getattr(getattr(self, 'operation_manager', None), '_terminate_shell_process', None)
        if terminate_fn is None:
            logger.warning(
                f'stop_foreground_processes: operation_manager._terminate_shell_process '
                f'unavailable for {instance_name}; falling back to direct per-handle kill '
                f'of {len(handles)} handle(s)'
            )
            killed = 0
            for proc in handles:
                if _fallback_kill_foreground_handle(proc):
                    killed += 1
            return killed
        grace = settings.FOREGROUND_KILL_GRACE_S
        poll = settings.FOREGROUND_KILL_POLL_S
        ceiling = settings.FOREGROUND_KILL_HARD_CEILING_S
        deadline = time.monotonic() + ceiling if ceiling > 0 else float('inf')
        killed = 0
        over_ceiling = False
        warned = False
        for proc in handles:
            pid = getattr(proc, 'pid', None)
            # (1) Liveness gate — a dead root must never be signalled.
            if pid is None or proc.poll() is not None:
                continue
            # (2) Fingerprint gate (Windows only).
            if ON_WINDOWS:
                stored = fingerprints.get(pid)
                if stored is None:
                    continue  # identity unprovable — kill-safe default
                cur = None
                getter = getattr(getattr(self, '_async_shell_tracker', None),
                                 '_get_windows_pid_ctimes', None)
                if getter is not None:
                    try:
                        cur = (getter([pid]) or {}).get(pid)
                    except Exception as e:  # noqa: BLE001 — a failed query proves nothing
                        logger.debug(f'stop_foreground_processes ctime re-query failed for pid={pid}: {e}')
                if cur is None:
                    continue  # already gone, or the query could not answer — kill-safe
                if cur[0] != stored[0]:
                    logger.warning(
                        f'[ProcessKill] fg-stop: pid={pid} recycled (ctime mismatch) — not killed')
                    continue
            # (3)+(4) Graceful phase + grace window — skipped once past the hard ceiling.
            if not over_ceiling and grace > 0:
                if time.monotonic() >= deadline:
                    over_ceiling = True
                    if not warned:
                        logger.warning(
                            f'stop_foreground_processes: {instance_name} exceeded the '
                            f'{ceiling:.1f}s hard ceiling; remaining handles forced-only')
                        warned = True
            if not over_ceiling and grace > 0:
                log_process_kill('fg-stop', pid, action='SIGINT (graceful)')
                sent = False
                try:
                    if ON_WINDOWS:
                        sent = _send_windows_ctrl_c(pid) is True
                    else:
                        os.killpg(pid, signal.SIGINT)  # pgid == pid (start_new_session)
                        sent = True
                except Exception as e:  # noqa: BLE001 — a failed graceful send falls to forced
                    logger.debug(f'stop_foreground_processes graceful SIGINT failed for pid={pid}: {e}')
                if sent:
                    grace_deadline = time.monotonic() + grace
                    while proc.poll() is None and time.monotonic() < grace_deadline:
                        time.sleep(poll)
                if proc.poll() is not None:
                    killed += 1
                    continue
            # (5) Forced kill.
            try:
                terminate_fn(proc)
                killed += 1
            except Exception as e:
                logger.debug(
                    f'stop_foreground_processes forced kill failed for a {instance_name} handle: {e}')
            if not over_ceiling and time.monotonic() >= deadline:
                over_ceiling = True
                if not warned:
                    logger.warning(
                        f'stop_foreground_processes: {instance_name} exceeded the '
                        f'{ceiling:.1f}s hard ceiling; remaining handles forced-only')
                    warned = True
        return killed

    # ── Activity tracking ──────────────────────────────────────────────────

    def _mark_activity(self, instance_name: str):
        """Update last_activity timestamp for an instance."""
        instance_name = instance_name.strip()
        inst = self.instances.get(instance_name)
        if inst:
            inst.last_activity = time.monotonic()

    # ── Convenience methods (thin wrappers around instance state) ───────────

    def is_active(self, instance_name: str) -> bool:
        """Check if an instance is currently executing (derived from state machine)."""
        instance_name = instance_name.strip()
        inst = self.instances.get(instance_name)
        return inst.is_running if inst else False

    def is_instance_terminated(self, instance_name: str) -> bool:
        """Check if an instance has been marked for termination.

        Per-instance check (unlike _stopped_event). Checks terminated_instances set, then inst.is_terminated flag.
        Thread-safe via _pool_lock.
        """
        instance_name = instance_name.strip()
        with self._pool_lock:
            in_set = instance_name in self.terminated_instances
            inst = self.instances.get(instance_name)
            inst_flag = inst.is_terminated if inst else False
            result = in_set or inst_flag
            return result
