"""Tests for the UI "Terminate tool" button (``terminate_tools`` WS command).

The terminate_tools path REUSES the existing ``kill_all`` primitives — the same
calls the dismissal path already makes (``pool/lifecycle.py``) — to kill
in-flight background tool runners (async shell + CLI-agent) for an instance
while leaving the instance ALIVE and resumable. No new kill machinery is
introduced.

Layers (mirror the WS-seam style of tests/test_manual_kv_buttons.py):
- **Wiring:** drive the real ``WsMessageHandler.dispatch`` with a mocked pool;
  assert BOTH trackers' ``kill_all`` fire for the instance (``assert_any_call``,
  non-vacuous), a one-shot terminate signal is requested (NO message is enqueued
  into the alive instance), and the sticky-slot permit is NOT released (the
  instance stays resumable).
- **Effect:** drive a REAL tracker with a stubbed running process; assert the
  kill flag is set (deactivation is gated on completion delivery, modelled).
- **Contract:** the pre-existing CLI-agent permit-release path releases the
  container-concurrency semaphore exactly once (the D4 leak-free precondition
  terminate_tools relies on) — exercised, not re-implemented.
"""

import asyncio
import threading
from unittest.mock import MagicMock, patch

from agent_cascade.ws_handlers import WsMessageHandler, WsEnvelope, MsgType
from agent_cascade.async_shell_pkg.tracker import AsyncShellTracker
from agent_cascade.async_shell_pkg.task import AsyncShellTask
from agent_cascade.async_shell_pkg.cli_agent_tracker import CliAgentTracker


class _FakePopen:
    """Stand-in for a running subprocess: ``poll()`` returns None (still alive)."""

    def __init__(self):
        self._dead = False

    def poll(self):
        return None if not self._dead else 0

    def kill(self):
        self._dead = True


def _make_handler(pool):
    """A WsMessageHandler wired to a (mocked) pool with a recording broadcast_fn."""
    frames = []

    async def _broadcast(frame):
        frames.append(frame)

    session = {'session_name': 'X', 'generating': False, 'generation_id': 0}
    handler = WsMessageHandler(
        session=session,
        agent_pool=pool,
        agents=[],
        send_queue=None,
        broadcast_fn=_broadcast,
        build_state_fn=lambda **kw: {},
        start_gen_fn=lambda: None,
        session_lock=threading.Lock(),
        app=None,
    )
    return handler, frames


def _make_pool(*, parent_instance, shell_count=0, cli_count=0):
    """A mocked pool exposing real (inspectable) trackers + a fixed get_instance.

    ``parent_instance`` is the value of the fake instance's ``parent_instance``
    (None => root orchestrator)."""
    inst = MagicMock()
    inst.parent_instance = parent_instance
    shell = MagicMock()
    shell.kill_all.return_value = shell_count
    cli = MagicMock()
    cli.kill_all.return_value = cli_count
    pool = MagicMock()
    pool.get_instance.return_value = inst
    pool._async_shell_tracker = shell
    pool._cli_agent_tracker = cli
    return pool, shell, cli


# ────────────────────────────────────────────────────────────────────────────
# Wiring layer — the handler routes to both trackers and keeps the instance alive
# ────────────────────────────────────────────────────────────────────────────


class TestWiring:

    def test_calls_both_trackers_for_instance(self):
        """Both kill_all calls fire for the named instance; call lists non-empty first."""
        pool, shell, cli = _make_pool(parent_instance='X-parent', shell_count=2, cli_count=1)
        handler, frames = _make_handler(pool)
        asyncio.run(handler.dispatch({'type': 'terminate_tools', 'instance_name': 'X'}))

        # Both trackers' kill_all must have been invoked with the instance name.
        # assert_any_call is non-vacuous: it fails if NO recorded call used 'X'.
        shell.kill_all.assert_any_call('X')
        cli.kill_all.assert_any_call('X')
        # Corrected spec: NO user/system message is enqueued — instead the one-shot
        # terminate signal is requested so the engine crashes out the batch with
        # [TOOL TERMINATED] markers while the instance stays alive.
        pool.enqueue_message.assert_not_called()
        pool.request_terminate_tools.assert_called_once_with('X')
        # The transient INFO frame is broadcast before the state refresh so the
        # clicked-button result is visible immediately.
        assert frames, 'expected at least one broadcast frame'
        assert frames[0][WsEnvelope.TYPE] == MsgType.INFO

    def test_unknown_instance_is_noop(self):
        """get_instance -> None: no kill, no enqueue, no raise (idle/unknown twin)."""
        pool, shell, cli = _make_pool(parent_instance='X-parent')
        pool.get_instance.return_value = None
        handler, _ = _make_handler(pool)
        asyncio.run(handler.dispatch({'type': 'terminate_tools', 'instance_name': 'ghost'}))
        shell.kill_all.assert_not_called()
        cli.kill_all.assert_not_called()
        pool.enqueue_message.assert_not_called()
        pool.request_terminate_tools.assert_not_called()

    def test_root_orchestrator_kill_all_is_called(self):
        """The root orchestrator IS a valid target for terminate_tools (it is
        non-destructive; the dominant killable runners are keyed by the caller,
        which is the root). kill_all fires for root."""
        pool, shell, cli = _make_pool(parent_instance=None, shell_count=1, cli_count=1)
        handler, _ = _make_handler(pool)
        asyncio.run(handler.dispatch({'type': 'terminate_tools', 'instance_name': 'root'}))
        shell.kill_all.assert_any_call('root')
        cli.kill_all.assert_any_call('root')
        # Corrected spec: signal requested, no message enqueued.
        pool.enqueue_message.assert_not_called()
        pool.request_terminate_tools.assert_called_once_with('root')

    def test_does_not_release_slot_permit(self):
        """The instance stays resumable: release_slot_permit is NOT invoked.

        This is a forward-regression guard against a future local-import of
        release_slot_permit inside the terminate_tools handler.
        It has zero active-path discriminating power today (no code path in
        terminate_tools calls release_slot_permit) — kept as documentation of
        the invariant that the instance remains alive and resumable.
        """
        pool, _, _ = _make_pool(parent_instance='X-parent', shell_count=1, cli_count=1)
        handler, _ = _make_handler(pool)
        with patch('agent_cascade.slot_queue.release_slot_permit') as m_release:
            asyncio.run(handler.dispatch({'type': 'terminate_tools', 'instance_name': 'X'}))
        m_release.assert_not_called()


# ────────────────────────────────────────────────────────────────────────────
# Effect layer — the kill is real (the flag is set), not just "called"
# ────────────────────────────────────────────────────────────────────────────


class TestShellEffect:

    def test_kill_all_sets_kill_flag(self):
        """A REAL tracker: kill_all sets the kill flag. Deactivation is gated on the
        tracking thread delivering the completion (modelled below), not caused by the
        kill itself — kill_all is fire-and-forget."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='X', command='sleep 100')
        proc = _FakePopen()
        with task._lock:
            task.process = proc
        with tracker._lock:
            tracker._tasks['X'] = {1: task}

        with patch.object(tracker, '_kill_process_tree') as kill_pt:
            # Shrink the BUG_0474 confirm-dead wait: _FakePopen never dies on its
            # own and the tracking thread (the actual killer) is not running here.
            with patch('agent_cascade.async_shell_pkg.constants.KILL_WAIT_TIMEOUT', 0.3):
                count = tracker.kill_all('X')

        assert count == 1
        with task._lock:
            assert task.killed is True
        # kill_all is fire-and-forget: it does NOT itself tear down the process —
        # the tracking thread does — so the tree-kill is not invoked synchronously.
        kill_pt.assert_not_called()
        # Model the tracking-thread delivery: once the completion is enqueued the
        # task is no longer active.
        with task._lock:
            task.completion_delivered = True
        assert tracker.has_active_tasks('X') is False


class TestForegroundDegradeGuard:
    """BUG_0474: with operation_manager ABSENT the foreground degrade guard must
    not silently skip — it WARNINGs and directly kills the real process tree."""

    def test_degrade_guard_kills_real_process_without_operation_manager(self):
        import time as _time

        class _DegradePool(SlotsMixin):
            """Minimal host carrying foreground-registration state but NO
            operation_manager, so kill_foreground_process_trees hits the
            terminate_fn-is-None degrade path."""

            def __init__(self):
                self._foreground_processes = {}
                self._foreground_lock = threading.Lock()

        pool = _DegradePool()
        if os.name == 'nt':
            cmd = ['cmd', '/c', 'ping', '-n', '30', '127.0.0.1']
        else:
            cmd = ['sleep', '30']
        proc = subprocess.Popen(cmd, creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                                if os.name == 'nt' else 0,
                                start_new_session=os.name != 'nt',
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with pool._foreground_lock:
            # Production registers handles in a set (slots.py register_foreground_process);
            # match that container shape so the test exercises the production path.
            pool._foreground_processes['degrade_test'] = {proc}

        killed = 0
        try:
            with patch('agent_cascade.pool.slots.logger') as mock_logger:
                killed = pool.kill_foreground_process_trees('degrade_test')
            assert killed == 1, f'degrade guard killed {killed} of 1 handle'
            assert mock_logger.warning.called, 'degrade path must log a WARNING (never silent)'
            # Bounded confirm-dead: the real process must die within 10s.
            deadline = _time.time() + 10.0
            while proc.poll() is None and _time.time() < deadline:
                _time.sleep(0.1)
            assert proc.poll() is not None, 'degrade guard failed to kill the real process within 10s'
        finally:
            # Orphan-proof: never leave a 30s sleeper behind on failure.
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass


# ────────────────────────────────────────────────────────────────────────────
# Contract layer — the pre-existing CLI permit-release path (D4 precondition)
# ────────────────────────────────────────────────────────────────────────────


class TestCliAgentPermitRelease:

    def test_sem_released_exactly_once_and_nullified(self):
        """Existing-behavior contract (D4): the CLI container permit is released exactly
        once when the run finalizes, then the guard is nullified so a second release
        cannot happen. This is the precondition that makes terminate_tools leak-free.
        It exercises the pre-existing _record_completed_run, NOT the new terminate path
        (the wiring test above already proves cli.kill_all fires for the instance, and
        CliAgentTracker.kill_all is the same inherited method proven by TestShellEffect)."""
        tracker = CliAgentTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='X', command='run-123')
        sem = threading.Semaphore(1)
        sem.acquire()  # model the run holding the container permit (now 0 available)
        task._cli_sem = sem
        task.return_code = 0

        tracker._record_completed_run('X', 1, task)

        # The single permit was released exactly once, then the guard nullified it.
        assert sem.acquire(blocking=False) is True    # the one release
        assert sem.acquire(blocking=False) is False   # no second release
        assert task._cli_sem is None


# ────────────────────────────────────────────────────────────────────────────
# Pool signal layer — one-shot signal + best-effort foreground tree-kill
# ────────────────────────────────────────────────────────────────────────────

import json
from types import SimpleNamespace

from agent_cascade.pool.slots import SlotsMixin
from agent_cascade.engine.tool_execution import ToolExecMixin
from agent_cascade.llm.schema import FUNCTION
import time

from agent_cascade.operation_manager.approval import ApprovalMixin

import os
import subprocess
import sys

from agent_cascade.tools.media_backends.base import (
    MediaRequest, run_registered_subprocess,
)


class _SignalPool(SlotsMixin):
    """Minimal host for SlotsMixin's terminate-tools methods (no full AgentPool ctor).

    ``operation_manager._terminate_shell_process`` is a recording stub so the foreground
    kill path is exercised without touching real processes. ``kill_ok=False`` makes the
    tree-kill raise, to prove a kill failure never breaks the signal. ``async_registry``
    is an optional recording stand-in for the pending-async-tool registry (item 1).
    """

    def __init__(self, kill_ok=True, async_registry=None):
        self._terminate_tools_requested = set()
        self._terminate_tools_lock = threading.Lock()
        self._foreground_processes = {}
        self._foreground_lock = threading.Lock()
        self.kill_calls = []
        self._kill_ok = kill_ok
        self.operation_manager = SimpleNamespace(_terminate_shell_process=self._fake_term)
        if async_registry is not None:
            self._async_registry = async_registry

    def _fake_term(self, proc):
        self.kill_calls.append(proc)
        if not self._kill_ok:
            raise RuntimeError('tree-kill failed')


class _RecordingRegistry:
    """Stand-in for ``pool._async_registry``: records ``clear_pending`` calls, optionally raises."""

    def __init__(self, cleared=0, raises=False):
        self.calls = []
        self._cleared = cleared
        self._raises = raises

    def clear_pending(self, instance_name):
        self.calls.append(instance_name)
        if self._raises:
            raise RuntimeError('clear_pending failed')
        return self._cleared


class TestTerminateSignal:

    def test_request_then_consume_is_one_shot(self):
        """consume returns True exactly once; the signal clears afterward (batch scope)."""
        p = _SignalPool()
        p.request_terminate_tools('X')
        assert p.has_terminate_tools_requested('X') is True
        assert p.consume_terminate_tools('X') is True
        assert p.consume_terminate_tools('X') is False
        assert p.has_terminate_tools_requested('X') is False

    def test_foreground_handle_killed_on_request(self):
        """A registered foreground handle is tree-killed when terminate is requested;
        the signal is still set (kill is best-effort, signal is authoritative)."""
        p = _SignalPool()
        proc = _FakePopen()
        p.register_foreground_process('X', proc)
        p.request_terminate_tools('X')
        assert proc in p.kill_calls
        assert p.has_terminate_tools_requested('X') is True
        p.unregister_foreground_process('X', proc)
        assert 'X' not in p._foreground_processes

    def test_kill_failure_still_sets_signal(self):
        """A failing OS tree-kill must NOT raise nor clear the signal — the engine-side
        result-marker path still stands regardless of kill outcome."""
        p = _SignalPool(kill_ok=False)
        p.register_foreground_process('X', _FakePopen())
        p.request_terminate_tools('X')  # must not raise
        assert p.has_terminate_tools_requested('X') is True

    def test_pending_async_futures_cleared_for_instance(self):
        """Item 1: terminate cancels the instance's pending async-tool futures via
        pool._async_registry.clear_pending (same primitive as the dismiss path)."""
        reg = _RecordingRegistry(cleared=2)
        p = _SignalPool(async_registry=reg)
        p.request_terminate_tools('X')
        assert reg.calls == ['X']

    def test_no_async_registry_is_a_safe_noop(self):
        """Item 1: an instance with no async registry must not raise — the getattr guard
        keeps terminate correct for a host that never builds one."""
        p = _SignalPool()  # no _async_registry attribute at all
        p.request_terminate_tools('X')
        assert p.has_terminate_tools_requested('X') is True

    def test_clear_pending_failure_does_not_break_signal(self):
        """Item 1: a raising clear_pending must be swallowed (best-effort) — the signal
        is authoritative and the marker path still stands."""
        reg = _RecordingRegistry(raises=True)
        p = _SignalPool(async_registry=reg)
        p.request_terminate_tools('X')  # must not raise
        assert reg.calls == ['X']
        assert p.has_terminate_tools_requested('X') is True

    def test_kernel_cleanup_called_for_instance(self):
        """Item 2: terminate kills this instance's code_interpreter kernels via the
        per-session cleanup_kernels_for_session, keyed by the instance name."""
        p = _SignalPool()
        with patch('agent_cascade.pool.slots.cleanup_kernels_for_session') as cleanup:
            cleanup.return_value = 1
            p.request_terminate_tools('X')
            cleanup.assert_called_once_with('X')

    def test_kernel_cleanup_none_symbol_is_a_safe_noop(self):
        """Item 2: when the optional code_interpreter import failed (symbol is None),
        terminate must skip the kernel step cleanly."""
        p = _SignalPool()
        with patch('agent_cascade.pool.slots.cleanup_kernels_for_session', None):
            p.request_terminate_tools('X')  # must not raise
            assert p.has_terminate_tools_requested('X') is True

    def test_kernel_cleanup_failure_does_not_break_signal(self):
        """Item 2: a raising kernel cleanup must be swallowed (best-effort) — the signal
        still stands and the earlier foreground/async kills already happened."""
        p = _SignalPool()
        with patch('agent_cascade.pool.slots.cleanup_kernels_for_session',
                   side_effect=RuntimeError('docker kill failed')):
            p.request_terminate_tools('X')  # must not raise
            assert p.has_terminate_tools_requested('X') is True


# ────────────────────────────────────────────────────────────────────────────
# Engine marker layer — schema-valid [TOOL TERMINATED] FUNCTION results
# ────────────────────────────────────────────────────────────────────────────


def _tool_calls(n, name='noop'):
    """n ordered generic tool-call messages (dict form the real loop accepts)."""
    return [{
        'role': 'assistant', 'content': '',
        'function_call': {'name': name, 'arguments': json.dumps({'x': i})},
        'extra': {'function_id': f'fc-{i}'},
    } for i in range(n)]


class _ScriptedPool:
    """Pool stand-in: consume_terminate_tools replays a scripted bool sequence (the real
    bool singletons, so the engine's ``is True`` guard is exercised faithfully)."""

    def __init__(self, consume_seq):
        self._seq = list(consume_seq)
        # cache_threshold_chars is read by the dispatch path (tool_execution.py) as the
        # argument to _cache_tool_output, so the dispatch-path tests need it modeled.
        self.settings = SimpleNamespace(shell_char_limit=2048, cache_threshold_chars=8192)
        # pool.instances must hold the live instance so the stack-swap identity guard
        # (_swap_identity_lost) sees identity intact and lets the normal FUNCTION append
        # run — exactly as it does in production. Without it the guard mis-reads the
        # instance as parked and silently drops the dispatched result.
        self.instances = {}

    def consume_terminate_tools(self, inst_name):
        return self._seq.pop(0) if self._seq else False

    def get_instance(self, name):
        return None

    def is_paused(self):
        return False

    def wait_if_paused(self, timeout=1.0):
        return None

    def request_terminate(self):
        """Simulate a terminate signal arriving DURING a blocking call: forces the next
        ``consume_terminate_tools`` to return the ``True`` singleton, so a test can drive
        the engine's post-dispatch overwrite."""
        self._seq.insert(0, True)


class _RecordingDispatcher:
    """Dispatcher stand-in for the dispatch-path tests. Records the dispatched tool,
    calls ``harness.on_execute`` (which may simulate a terminate signal landing DURING the
    blocking call) and returns its result, so the engine's post-dispatch overwrite is
    exercised with a real-looking tool output in hand."""

    def __init__(self, harness):
        self._harness = harness

    def execute_tool(self, instance, tool_name, tool_args, llm_messages, **kwargs):
        self._harness.dispatched.append(tool_name)
        return self._harness.on_execute(tool_name)


class _MarkerHarness(ToolExecMixin):
    """Bare ToolExecMixin host for the terminate marker helpers + a loop-head-terminate
    run of the REAL ``_execute_detected_tools``. The loop-head path fires before any
    dispatch, so none of the dispatch/approval machinery is exercised — this isolates the
    marker batch. Collaborators the helpers touch are stubbed; helpers themselves are
    production code (pinned via ``__func__`` below)."""

    def __init__(self, consume_seq):
        self.pool = _ScriptedPool(consume_seq)
        self.compression_handler = None
        self.appended = []
        # Dispatch-path support (post-dispatch overwrite / partial batch). on_execute is
        # the stubbed tool body; override it to simulate a terminate arriving mid-call.
        self.dispatched = []
        self.tool_dispatcher = _RecordingDispatcher(self)
        self.on_execute = lambda tool_name: 'REAL_RESULT_OK'

    # ── collaborators unrelated to the marker batch ──
    def _telemetry(self):
        return None

    def _detect_tool(self, out):
        fc = out.get('function_call')
        if not fc:
            return (False, None, None, '')
        return (True, fc['name'], {}, '')

    def _resolve_tool_policy(self, instance):
        return (None, set(), {})

    def _scan_tool_batch_indices(self, turn_output, inst_name):
        return ([], [], [])

    def _is_terminal_stop(self, inst_name):
        return False

    def _is_suspended_by_compression(self, inst_name):
        return False

    def _is_stopped(self, inst_name):
        return False

    def _auto_deny_reason(self, template, disabled_tools, function_map, tool_name):
        return None

    def _cache_tool_output(self, *a, **k):
        return None

    def _detect_tool_result_failure(self, tool_result):
        # Stubbed so a dispatched result is treated as successful; the post-dispatch
        # overwrite then decides the final tool_success regardless of this.
        return (True, '')

    def _append_and_log(self, instance, message, **kwargs):
        self.appended.append(message)

    def _run_deferred_state_restore_safety_nets(self, instance, inst_name, **kwargs):
        return None

    def _proactive_compression_check(self, *a, **k):
        return None


class TestTerminateMarkers:

    def test_helpers_are_production_code(self):
        h = _MarkerHarness([])
        assert h._terminate_remaining_tools.__func__ is ToolExecMixin._terminate_remaining_tools
        assert h._emit_terminated_fn_msg.__func__ is ToolExecMixin._emit_terminated_fn_msg

    def test_terminate_remaining_tools_emits_one_function_per_open_call(self):
        """Each still-open tool call gets exactly one FUNCTION marker with the correct
        function_id and tool_success=False; already-closed indices are skipped."""
        h = _MarkerHarness([])
        calls = _tool_calls(3)
        response, executed, closed = [], [], {0}  # index 0 already closed
        n = h._terminate_remaining_tools(
            SimpleNamespace(), 'coder', calls, response, executed, closed)
        assert n == 2  # indices 1,2 only
        fn = [m for m in response if m.role == FUNCTION]
        assert len(fn) == 2
        assert {m.extra['function_id'] for m in fn} == {'fc-1', 'fc-2'}
        assert all(m.extra['tool_success'] is False for m in fn)
        assert all('TOOL TERMINATED' in m.content for m in fn)
        assert {1, 2}.issubset(closed)
        # idempotent: a second call closes nothing further
        assert h._terminate_remaining_tools(
            SimpleNamespace(), 'coder', calls, response, executed, closed) == 0

    def test_emit_terminated_fn_msg_schema(self):
        """A single marker is a proper FUNCTION message carrying the call's function_id
        so no tool_call is orphaned on replay (no API 400)."""
        h = _MarkerHarness([])
        out = {'role': 'assistant', 'content': '',
               'function_call': {'name': 'noop', 'arguments': '{}'},
               'extra': {'function_id': 'fc-7'}}
        response = []
        h._emit_terminated_fn_msg(SimpleNamespace(), out, 'noop', 0, 'coder', response)
        assert len(response) == 1
        msg = response[0]
        assert msg.role == FUNCTION
        assert msg.extra == {'function_id': 'fc-7', 'tool_success': False}
        assert 'TOOL TERMINATED' in msg.content

    def test_loop_head_terminate_closes_batch_and_completes_turn(self):
        """Terminate observed at the loop head: every tool is replaced with a marker, the
        batch closes cleanly (N calls -> N FUNCTION results, no orphan), the turn
        completes (used_any True) with NO dispatch and NO run abort."""
        assert _MarkerHarness([])._execute_detected_tools.__func__ is ToolExecMixin._execute_detected_tools
        h = _MarkerHarness([True])  # consume_seq [True] == [head(0)]: terminate at tool 0's loop head.
        calls = _tool_calls(3)
        response = []
        used = h._execute_detected_tools(SimpleNamespace(), 'coder', calls, list(calls), [], response)
        assert used is True
        fn = [m for m in response if m.role == FUNCTION]
        assert len(fn) == 3
        assert {m.extra['function_id'] for m in fn} == {'fc-0', 'fc-1', 'fc-2'}
        assert all(m.extra['tool_success'] is False for m in fn)
        assert all('TOOL TERMINATED' in m.content for m in fn)
        # appended == response length: every marker is persisted too (no in-flight gaps)
        assert len(h.appended) == 3

    def test_post_dispatch_overwrite_marks_blocking_call(self):
        """The 60s-sync repro at engine level (the headline case): ONE tool is dispatched
        (loop head sees no signal), the terminate signal is set DURING the blocking call,
        and the engine's post-dispatch overwrite replaces the real output with the marker.
        Asserts the emitted fn_msg has tool_success=False, carries TOOL_TERMINATED (and NOT
        the real output), and the turn completes (used_any True) with no run abort."""
        # consume_seq [False] == [head(0)]; request_terminate() injects the True the post-dispatch consume reads.
        h = _MarkerHarness([False])  # loop-head consume -> False -> we actually dispatch
        # Simulate the user pressing Terminate while the blocking call is still running.
        h.on_execute = lambda tool_name: (h.pool.request_terminate(), 'REAL_RESULT_OK')[1]
        calls = _tool_calls(1, name='shell_cmd')
        response = []
        inst = SimpleNamespace()
        h.pool.instances['coder'] = inst  # keep stack-swap identity intact (production shape)
        used = h._execute_detected_tools(inst, 'coder', calls, list(calls), [], response)
        assert used is True
        assert h.dispatched == ['shell_cmd']           # the dispatcher really ran
        fn = [m for m in response if m.role == FUNCTION]
        assert len(fn) == 1
        assert 'REAL_RESULT_OK' not in fn[0].content   # real blocking output discarded
        assert 'TOOL TERMINATED' in fn[0].content      # marker stands
        assert fn[0].extra['function_id'] == 'fc-0'
        assert fn[0].extra['tool_success'] is False
        assert len(h.appended) == 1

    def test_partial_batch_keeps_earlier_real_result(self):
        """A tool that completed with a real result BEFORE terminate is observed must NOT
        be replaced — only the not-yet-run tools get markers. consume_seq [False, False,
        True]: tool 0 dispatches + closes for real, then terminate latches at tool 1's loop
        head and closes it with a marker."""
        # consume_seq [False, False, True] == [head(0), post-dispatch(0), head(1)].
        h = _MarkerHarness([False, False, True])
        calls = _tool_calls(2, name='shell_cmd')
        response = []
        inst = SimpleNamespace()
        h.pool.instances['coder'] = inst  # keep stack-swap identity intact (production shape)
        used = h._execute_detected_tools(inst, 'coder', calls, list(calls), [], response)
        assert used is True
        assert h.dispatched == ['shell_cmd']           # only tool 0 ran; tool 1 never dispatched
        fn = [m for m in response if m.role == FUNCTION]
        assert len(fn) == 2
        first = next(m for m in fn if m.extra['function_id'] == 'fc-0')
        second = next(m for m in fn if m.extra['function_id'] == 'fc-1')
        # tool 0's real result is preserved untouched (not replaced by a marker).
        assert 'REAL_RESULT_OK' in first.content
        assert 'TOOL TERMINATED' not in first.content
        assert first.extra['tool_success'] is True
        # only tool 1 (not-yet-run) gets the marker.
        assert 'TOOL TERMINATED' in second.content
        assert second.extra['tool_success'] is False

    def test_consume_degrades_false_on_bare_and_mock_pools(self):
        """_consume_terminate_tools must never open the terminate path on a pool that
        cannot actually signal: a bare SimpleNamespace pool has no consume_terminate_tools
        (getattr -> None), and a MagicMock pool auto-fabricates a TRUTHY child mock that
        the ``is True`` identity guard rejects. Both must return the False singleton."""
        bare = SimpleNamespace(pool=SimpleNamespace())
        assert ToolExecMixin._consume_terminate_tools(bare, 'x') is False
        mocked = SimpleNamespace(pool=MagicMock())
        assert ToolExecMixin._consume_terminate_tools(mocked, 'x') is False


# ────────────────────────────────────────────────────────────────────────────
# Approval-wait cooperative terminate (BUG_0611) — unblock a blocked tool at once
# ────────────────────────────────────────────────────────────────────────────


class _TerminatePeekPool:
    """Pool stand-in for the approval-wait loop: not stopped, not parked, and its
    terminate-tools peek flips to True after ``flip_after`` polls — modelling the user
    pressing "Terminate Tool" mid-wait. ``peek_log`` records every poll so a test can
    prove the loop re-evaluates the peek inside the wait. ``release_slot_permit`` and
    ``consume_terminate_tools`` are counting sentinels (D.4 / D.2): the approval path must
    never release the sticky-slot permit nor consume the one-shot flag (that would drop
    the engine's post-dispatch [TOOL TERMINATED] marker)."""

    def __init__(self, flip_after=2):
        self.stopped = False
        self._pending_swap_event = None
        self._flip_after = flip_after
        self.peek_log = []
        self.release_permit_calls = 0
        self.consume_calls = 0

    def has_terminate_tools_requested(self, agent_name):
        self.peek_log.append(agent_name)
        return len(self.peek_log) > self._flip_after

    def consume_terminate_tools(self, *a, **k):  # pragma: no cover - guard sentinel
        self.consume_calls += 1

    def release_slot_permit(self, *a, **k):  # pragma: no cover - guard sentinel
        self.release_permit_calls += 1


class _ApprovalHost(ApprovalMixin):
    """Minimal ``ApprovalMixin`` host to drive the REAL ``request_user_approval`` poll
    loop without a full OperationManager. Only the attributes the wait path reads are
    set; with ``auto_security`` absent (so it defaults True) the YOLO / AFK / Telegram
    early-return branches are skipped and the loop runs to its cooperative-exit checks."""

    def __init__(self, pool, timeout_seconds=30, enable_timeout=True):
        self.agent_pool = pool
        self.approval_timeout_seconds = timeout_seconds
        self.enable_timeout = enable_timeout
        self.afk_enabled = False
        self._lock = threading.Lock()
        self.pending = {}


class TestApprovalTerminatePeek:
    """BUG_0611 — a user tool-abort must unblock an in-flight approval wait at once
    instead of stalling to the approval timeout (the BUG_0610 hold). The fix is a
    non-consuming terminate peek in the ``request_user_approval`` poll loop; the engine's
    existing post-dispatch latch then emits the schema-valid [TOOL TERMINATED] marker."""

    def test_approval_wait_unblocks_on_terminate_peek(self):
        """D.1 (the BUG_0610 repro): a blocked approval wait returns promptly — well under
        the 30s timeout — once the terminate signal flips mid-poll, closing not-approved."""
        pool = _TerminatePeekPool(flip_after=2)  # signal visible to the 3rd poll
        host = _ApprovalHost(pool, timeout_seconds=30, enable_timeout=True)
        t0 = time.monotonic()
        approved, reason = host.request_user_approval('coder', 'delete_file', {'path': 'x'})
        elapsed = time.monotonic() - t0
        assert approved is False
        assert reason == 'Tool terminated by user request'
        assert elapsed < 1.0  # cooperative exit, not the 30s timeout
        assert host.pending == {}  # approval cleanup ran — no leaked pending entry
        assert pool.consume_calls == 0  # wait loop PEEKED, never consumed (marker survives)
        assert len(pool.peek_log) >= 2  # peek re-evaluated INSIDE the loop (signal seen mid-wait)

    def test_approval_peek_is_nonconsuming(self):
        """D.2 (peek contract): the has_* peek the approval loop relies on must NOT clear
        the flag — two peeks both see True, and the engine's post-dispatch consume still
        returns True exactly once. If the wait loop consumed, the marker would be dropped."""
        p = _SignalPool()
        p.request_terminate_tools('X')
        assert p.has_terminate_tools_requested('X') is True
        assert p.has_terminate_tools_requested('X') is True  # peek does not consume
        assert p.consume_terminate_tools('X') is True        # engine consume still fires
        assert p.has_terminate_tools_requested('X') is False

    def test_approval_terminated_reason_marked_at_post_dispatch(self):
        """D.3 (composition): a blocking tool body that exits returning Fix 1's terminated
        reason STILL yields the schema-valid [TOOL TERMINATED] marker via the engine's
        post-dispatch consume — proving the approval-loop peek and the marker latch compose
        and the prompt return releases resources without orphaning the function_call."""
        h = _MarkerHarness([False])  # loop-head consume -> False -> we actually dispatch
        # Body returns Fix-1's reason AND sets the terminate flag, exactly as
        # request_user_approval does after its peek breaks. The post-dispatch consume
        # (still set, we only peeked) then swaps the result for the canonical marker.
        def body(tool_name):
            h.pool.request_terminate()
            return 'Tool terminated by user request'
        h.on_execute = body
        calls = _tool_calls(1, name='delete_file')
        response = []
        inst = SimpleNamespace()
        h.pool.instances['coder'] = inst
        used = h._execute_detected_tools(inst, 'coder', calls, list(calls), [], response)
        assert used is True
        fn = [m for m in response if m.role == FUNCTION]
        assert len(fn) == 1
        assert 'TOOL TERMINATED' in fn[0].content   # canonical marker stands
        assert 'Tool terminated by user request' not in fn[0].content  # inner reason replaced
        assert fn[0].extra['function_id'] == 'fc-0'
        assert fn[0].extra['tool_success'] is False
        assert len(h.appended) == 1

    def test_approval_terminate_keeps_permit_and_run_alive(self):
        """D.4: tool-abort via the approval path must NOT release the sticky-slot permit
        nor trigger a run-level stop — it returns approved=False and closes the single
        tool call, leaving the instance resumable (the turn stays alive, no exception)."""
        pool = _TerminatePeekPool(flip_after=0)  # signal present at the first poll
        host = _ApprovalHost(pool, timeout_seconds=30)
        approved, reason = host.request_user_approval('coder', 'delete_file', {'path': 'x'})
        assert approved is False
        assert reason == 'Tool terminated by user request'
        assert pool.release_permit_calls == 0  # sticky-slot permit held (resumable)
        assert pool.stopped is False           # no run-level stop conflated in

    def test_peek_inert_on_auto_fabricated_mock_pool(self):
        """Guard (magicmock-pool-setting-truthy-default): the terminate peek uses an
        ``is True`` identity check, so a MagicMock pool — whose auto-fabricated
        ``has_terminate_tools_requested`` returns a truthy non-True Mock — must NOT
        auto-terminate the approval wait. With .stopped pinned to the real False and no
        park latch, the wait falls through to its timeout reason, NOT the terminate reason.
        (Fails under a plain truthy check.)"""
        pool = MagicMock()
        pool.stopped = False               # real False, past the stop check
        pool._pending_swap_event = None    # real None, past the park check
        host = _ApprovalHost(pool, timeout_seconds=0.3, enable_timeout=True)
        approved, reason = host.request_user_approval('coder', 'delete_file', {})
        assert approved is False
        assert reason != 'Tool terminated by user request'  # mock did NOT trigger the peek


# ────────────────────────────────────────────────────────────────────────────
# media_gen foreground-handle registration layer (item 3) — run_registered_subprocess
# ────────────────────────────────────────────────────────────────────────────


class _RecordingForegroundPool:
    """Stand-in for the agent pool: records foreground register/unregister calls."""

    def __init__(self):
        self.registered = []   # [(instance_name, proc)]
        self.unregistered = []  # [(instance_name, proc)]

    def register_foreground_process(self, instance_name, proc):
        self.registered.append((instance_name, proc))

    def unregister_foreground_process(self, instance_name, proc):
        self.unregistered.append((instance_name, proc))


class _FakePopenForHelper:
    """Fake Popen for the group-isolation kwargs test — no real process is spawned."""

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.returncode = 0

    def communicate(self, timeout=None):
        return (b'', None)

    def poll(self):
        return 0


class TestRunRegisteredSubprocess:

    def test_registers_and_unregisters_real_child(self):
        """A real short-lived child is registered before the wait and unregistered after,
        both keyed by the instance name; subprocess.run's CompletedProcess is returned."""
        pool = _RecordingForegroundPool()
        req = MediaRequest(agent_pool=pool, agent_instance_name='coder')
        cp = run_registered_subprocess(
            [sys.executable, '-c', 'print("hi")'], req, timeout=15, capture_output=True)
        assert cp.returncode == 0
        assert cp.stdout.strip() == b'hi'   # platform-agnostic (Windows emits \r\n)
        assert [i for i, _ in pool.registered] == ['coder']
        assert [i for i, _ in pool.unregistered] == ['coder']
        assert len(pool.registered) == 1 and len(pool.unregistered) == 1
        # Same handle registered and unregistered.
        assert pool.registered[0][1] is pool.unregistered[0][1]

    def test_no_pool_is_a_safe_noop(self):
        """Without a pool/instance the helper behaves exactly like subprocess.run: the
        child runs, the result is returned, and there is nothing to register."""
        req = MediaRequest()  # agent_pool None, agent_instance_name None
        cp = run_registered_subprocess(
            [sys.executable, '-c', 'import sys; sys.exit(0)'], req, timeout=15)
        assert cp.returncode == 0

    def test_child_is_started_as_group_leader(self):
        """SECURITY invariant: the child MUST be its own session/process-group leader,
        else the terminate path's POSIX ``os.killpg(getpgid(pid))`` reaches
        AgentCascade's OWN group. Verifies the isolation flag without spawning."""
        seen = {}

        def _fake_popen(argv, **kwargs):
            seen.update(kwargs)
            return _FakePopenForHelper(argv, **kwargs)

        pool = _RecordingForegroundPool()
        req = MediaRequest(agent_pool=pool, agent_instance_name='coder')
        with patch('agent_cascade.tools.media_backends.base.subprocess.Popen',
                   _fake_popen):
            cp = run_registered_subprocess(['anything'], req, timeout=5)
        assert cp.returncode == 0
        if os.name == 'nt':
            assert seen['creationflags'] & getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
        else:
            assert seen.get('start_new_session') is True
        # And it was registered for the instance despite the fake Popen.
        assert [i for i, _ in pool.registered] == ['coder']


# ────────────────────────────────────────────────────────────────────────────
# media_gen foreground-handle registration layer (item 3) — kobold_tts per-backend
# ────────────────────────────────────────────────────────────────────────────

import tempfile

from agent_cascade.tools.media_backends import kobold_tts as _kobold_tts


def _drive_tts_spawn(pool, body_exc=None):
    """Drive ``_kobold_tts_server`` with Popen/_wait_until_ready/_terminate faked, so ONLY
    the spawn kwargs + register/unregister + finally logic runs (no real server, network,
    or process tree is touched). Returns the kwargs the spawned ``Popen`` received.

    ``body_exc`` is raised inside the ``with`` body (and swallowed here) to exercise the
    failure path — the finally-block unregister must still fire regardless.
    """
    seen = {}

    def _fake_popen(argv, **kwargs):
        seen.update(kwargs)
        return MagicMock(name='tts_server_proc')

    fd, log_path = tempfile.mkstemp(suffix='.log')
    os.close(fd)
    try:
        with patch('agent_cascade.tools.media_backends.kobold_tts.subprocess.Popen', _fake_popen), \
                patch('agent_cascade.tools.media_backends.kobold_tts._wait_until_ready'), \
                patch('agent_cascade.tools.media_backends.kobold_tts._terminate'):
            try:
                with _kobold_tts._kobold_tts_server(
                        ['koboldcpp'], log_path, 5150, 1, pool, 'coder') as base_url:
                    assert base_url == 'http://127.0.0.1:5150'  # reached the yield
                    if body_exc is not None:
                        raise body_exc
            except RuntimeError:
                pass  # body-failure path; the finally (unregister) must still have run
    finally:
        # Normal path already unlinked via the context manager's finally; this is the
        # safety net so a raised assertion never leaves a stray temp log behind.
        try:
            os.unlink(log_path)
        except OSError:
            pass
    return seen


class TestKoboldTtsForegroundRegistration:
    """kobold_tts is the one media backend that does NOT route through the central
    ``run_registered_subprocess`` helper — ``_kobold_tts_server`` owns its own Popen and its
    own copy of the POSIX ``start_new_session`` / Windows ``CREATE_NEW_PROCESS_GROUP``
    isolation-flag logic. These are the per-backend twins of the helper's group-leader test;
    they fail if the isolation flag is dropped from kobold_tts.py."""

    def test_spawns_as_group_leader_and_registers(self):
        """The server child must be its OWN session/group leader AND registered for the
        instance, then unregistered exactly once. SECURITY invariant: the terminate path's
        POSIX ``os.killpg(getpgid(pid))`` only works on a group-leader child — a non-leader
        child would resolve to AgentCascade's own group and SIGKILL the parent. The flag is
        gated on the live platform (not skipped) so the host's branch is always enforced."""
        pool = _RecordingForegroundPool()
        seen = _drive_tts_spawn(pool)
        # Isolation flag — mechanism is platform-specific, so assert the live one.
        if os.name == 'nt':
            assert seen['creationflags'] & getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
        else:
            assert seen.get('start_new_session') is True
        # Registered once before the wait and unregistered after, both keyed by the
        # instance name, and the SAME handle both times (a different unregister target
        # would leave the real process registered and un-killable by terminate).
        assert [i for i, _ in pool.registered] == ['coder']
        assert [i for i, _ in pool.unregistered] == ['coder']
        assert len(pool.registered) == 1 and len(pool.unregistered) == 1
        assert pool.registered[0][1] is pool.unregistered[0][1]

    def test_unregister_runs_even_when_body_raises(self):
        """``unregister_foreground_process`` is wired in the ``finally``, not at the tail of
        the ``with`` body: a generation failure (exception inside the body) must STILL
        unregister the registered handle, otherwise a crashed call leaks a foreground-process
        entry that never gets cleared and blocks re-registration on the next call."""
        pool = _RecordingForegroundPool()
        _drive_tts_spawn(pool, body_exc=RuntimeError('simulated generation failure'))
        # Registration happened before the body ran, and the finally still unregistered
        # exactly once — the exception is what proves the unregister sits in finally.
        assert [i for i, _ in pool.registered] == ['coder']
        assert len(pool.registered) == 1
        assert [i for i, _ in pool.unregistered] == ['coder']
        assert len(pool.unregistered) == 1
