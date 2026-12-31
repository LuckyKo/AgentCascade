"""Tests for foreground Stop escalation + explicit Detach on the terminate-tools path.

Covers three behaviour families and the wiring that reaches them:

* **Stop escalation** (``pool.stop_foreground_processes``) — the flag-ON replacement for the
  immediate foreground tree-kill. It applies a liveness gate, a Windows creation-time
  fingerprint gate, a graceful Ctrl+C/SIGINT phase, and a forced escalation, all under a
  per-instance wall-clock ceiling.
* **Detach** (``request_terminate_tools(detach=True)``) — kills NOTHING (foreground or
  background), snapshots the handles into a JSON-safe detach record, and names the still-live
  PIDs so the engine's marker says so.
* **Marker selection** (``ToolExecMixin._terminate_marker_text``) — peeks the pool's
  non-consuming mode + detached PIDs to choose the detached vs terminated marker text, and
  degrades to today's terminated text on legacy pools.

Doubles subclass the real ``SlotsMixin`` so the production methods run unmodified; only the
process handle, the CIM creation-time query, and the operation-manager tree-killer are faked.
Grace/poll/ceiling are patched to ~0.01 s so the time-based tests stay fast.

``ON_WINDOWS`` is patched ``True`` on the fingerprint / Windows-graceful tests so they behave
identically on a non-Windows CI runner; the host is Windows anyway.
"""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_cascade import settings
from agent_cascade.pool.slots import SlotsMixin
from agent_cascade.snapshot import TOOL_DETACHED_TEXT, TOOL_TERMINATED_TEXT
from agent_cascade.engine.tool_execution import ToolExecMixin
from agent_cascade.ws_handlers import WsEnvelope, MsgType
from tests.test_terminate_tools import _make_handler, _make_pool

import agent_cascade.pool.slots as slots_mod


# ── Fakes ────────────────────────────────────────────────────────────────────


class _FakeProc:
    """A foreground handle stand-in with controllable liveness.

    ``poll()`` returns ``None`` while alive, ``0`` once dead. A graceful Ctrl+C/SIGINT
    (``sigint``) kills it only when ``dies_on_sigint``; ``ignore_grace`` models a process that
    shrugs off the soft signal and must be force-killed.
    """

    def __init__(self, pid, args=('sleep', '30'), alive=True, dies_on_sigint=True):
        self.pid = pid
        self.args = list(args)
        self._alive = alive
        self._dies_on_sigint = dies_on_sigint
        self.sigint_count = 0

    def poll(self):
        return None if self._alive else 0

    def recv_sigint(self):
        """Invoked by the patched graceful sender; exits only if well-behaved."""
        self.sigint_count += 1
        if self._dies_on_sigint:
            self._alive = False

    def kill(self):
        self._alive = False

    def terminate(self):
        self._alive = False


class _Tracker:
    """Fake async-shell tracker exposing only the CIM creation-time helper the gates call."""

    def __init__(self, ctimes=None):
        self._ctimes = ctimes if ctimes is not None else {}
        self.queries = []

    def _get_windows_pid_ctimes(self, pids):
        self.queries.append(tuple(pids))
        return {pid: self._ctimes[pid] for pid in pids if pid in self._ctimes}


class _FGPool(SlotsMixin):
    """Minimal SlotsMixin host carrying the full foreground feature state (no AgentPool ctor).

    ``operation_manager._terminate_shell_process`` records ``(proc, args, kwargs)`` for every
    forced kill, which is how the "exactly one positional arg, no exec_start" contract is
    pinned. ``_async_shell_tracker`` feeds the fingerprint re-query.
    """

    def __init__(self, ctimes=None):
        self._terminate_tools_requested = set()
        self._terminate_tools_lock = threading.Lock()
        self._foreground_processes = {}
        self._foreground_lock = threading.Lock()
        self._foreground_fingerprints = {}
        self._detached_processes = {}
        self._terminate_tools_mode = {}
        self.instances = {}
        self.term_calls = []
        self.operation_manager = SimpleNamespace(_terminate_shell_process=self._term)
        self._async_shell_tracker = _Tracker(ctimes)

    def _term(self, proc, *args, **kwargs):
        self.term_calls.append((proc, args, kwargs))


def _register(pool, name, proc):
    """Register through the public spawn path with Windows fingerprint capture on.

    The flag-ON capture is the only route that seeds both the handle set and the
    creation-time fingerprint, so tests exercise ``stop_foreground_processes``
    against state built exactly as production builds it at spawn.
    """
    with patch.object(slots_mod, 'ON_WINDOWS', True):
        pool.register_foreground_process(name, proc)


def _tiny_windows(monkeypatch):
    """Force the graceful-phase timings to near-zero so time-based tests stay fast."""
    monkeypatch.setattr(settings, 'FOREGROUND_KILL_GRACE_S', 0.02)
    monkeypatch.setattr(settings, 'FOREGROUND_KILL_POLL_S', 0.005)
    monkeypatch.setattr(settings, 'FOREGROUND_KILL_HARD_CEILING_S', 5.0)


# ── 1. Feature OFF = byte-identical legacy path ──────────────────────────────


def test_default_off_uses_legacy_tree_kill(monkeypatch):
    """Flag OFF: no fingerprint captured at spawn, the immediate tree-kill runs with the
    legacy single-arg call shape, and the pending mode is a plain 'stop'."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', False)
    pool = _FGPool(ctimes={4001: ('20200101.000000', 'sleep.exe')})
    proc = _FakeProc(pid=4001)

    pool.register_foreground_process('X', proc)
    # No fingerprint was captured on the off path: flipping the flag on now and
    # stopping must skip the handle (unprovable identity), never signal it.
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    _tiny_windows(monkeypatch)
    with patch.object(slots_mod, 'ON_WINDOWS', True):
        assert pool.stop_foreground_processes('X') == 0
    assert proc.sigint_count == 0
    assert pool.term_calls == []

    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', False)
    pool.request_terminate_tools('X')
    # Legacy kill_foreground_process_trees → operation_manager with (proc,) only.
    assert pool.term_calls == [(proc, (), {})]
    assert pool.terminate_tools_mode('X') == 'stop'
    pool.unregister_foreground_process('X', proc)


# ── 2. Stop: graceful Ctrl+C succeeds, no forced kill ────────────────────────


def test_stop_graceful_success_skips_forced(monkeypatch):
    """Flag ON: a well-behaved child dies to the graceful signal; the forced tree-kill is
    never invoked (zero forced calls)."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    _tiny_windows(monkeypatch)
    pid = 5002
    ct = ('20200101.000000', 'sleep.exe')
    pool = _FGPool(ctimes={pid: ct})
    proc = _FakeProc(pid=pid)
    _register(pool, 'X', proc)

    def _ctrl_c(p):
        proc.recv_sigint()
        return True

    with patch.object(slots_mod, 'ON_WINDOWS', True), \
         patch.object(slots_mod, '_send_windows_ctrl_c', side_effect=_ctrl_c):
        killed = pool.stop_foreground_processes('X')

    assert killed == 1
    assert proc.sigint_count == 1
    assert pool.term_calls == []  # graceful did the job — zero forced kills


# ── 3. Stop: graceful ignored → forced kill, exact call shape ────────────────


def test_stop_forced_when_graceful_ignored_exact_shape(monkeypatch):
    """A child that ignores the graceful signal is force-killed via the operation manager
    with EXACTLY (proc,) positional and zero kwargs — no exec_start kwarg."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    _tiny_windows(monkeypatch)
    pid = 5003
    ct = ('20200101.000000', 'hang.exe')
    pool = _FGPool(ctimes={pid: ct})
    proc = _FakeProc(pid=pid, dies_on_sigint=False)
    _register(pool, 'X', proc)
    graceful_sends = []

    def _ctrl_c(p):
        graceful_sends.append(p)  # graceful attempted, but the handle stays alive
        return True

    with patch.object(slots_mod, 'ON_WINDOWS', True), \
         patch.object(slots_mod, '_send_windows_ctrl_c', side_effect=_ctrl_c):
        killed = pool.stop_foreground_processes('X')

    assert killed == 1
    assert graceful_sends == [pid]  # graceful was attempted first, exactly once
    assert pool.term_calls == [(proc, (), {})]  # forced, one positional, no kwargs


# ── 4. Detach: kills nothing, handle stays alive, PIDs named ────────────────


def test_detach_leaves_process_alive_and_named(monkeypatch):
    """request_terminate_tools(detach=True) does NOT kill the foreground handle, records it,
    and surfaces its PID via detached_process_pids. The signal is still armed."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    pid = 6001
    pool = _FGPool(ctimes={pid: ('20200101.000000', 'job.exe')})
    proc = _FakeProc(pid=pid)
    _register(pool, 'X', proc)

    pool.request_terminate_tools('X', detach=True)

    assert proc.poll() is None  # STILL RUNNING — nothing was killed
    assert pool.term_calls == []  # no forced kill either
    assert pool.detached_process_pids('X') == [pid]
    assert pool.terminate_tools_mode('X') == 'detach'
    assert pool.has_terminate_tools_requested('X') is True  # signal armed so turn completes


# ── 5. Detach record schema is complete and JSON-safe ────────────────────────


@pytest.mark.blackbox_exempt('JWB: detach-record schema has no public accessor — only detached_process_pids() exposes PIDs; full record fields/JSON-safety are only observable in _detached_processes')
def test_detach_record_schema_json_safe(monkeypatch):
    """The detach record carries every documented field and round-trips through json."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    pid = 6002
    pool = _FGPool(ctimes={pid: ('20200101.000000', 'cmd.exe'), 7: ('', '')})
    proc = _FakeProc(pid=pid, args=['C:\\cmd.exe', '/c', 'sleep'])
    _register(pool, 'X', proc)

    n = pool.record_detached_processes('X')
    assert n == 1
    assert pool.detached_process_pids('X') == [pid]
    rec = pool._detached_processes['X'][0]
    expected = {
        'pid', 'creation_time', 'name', 'command', 'instance',
        'turn_id', 'detached_at', 'agent',
    }
    assert set(rec.keys()) == expected
    assert rec['pid'] == pid
    assert rec['creation_time'] == '20200101.000000'
    assert rec['name'] == 'cmd.exe'
    assert rec['instance'] == 'X'
    # command truncates to the documented width
    long_proc = _FakeProc(pid=7, args=['x' * 500])
    _register(pool, 'Y', long_proc)
    pool.record_detached_processes('Y')
    assert len(pool._detached_processes['Y'][0]['command']) == 200
    # JSON-safe (no Popen object leaked into the record)
    json.dumps(pool._detached_processes['X'])


# ── 6. Stale fingerprint (recycled PID) → drop, no signal ────────────────────


def test_stale_fingerprint_drops_no_signal(monkeypatch):
    """If the current creation-time differs from the recorded fingerprint, the PID was
    recycled: never signal it, never force-kill it."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    _tiny_windows(monkeypatch)
    pid = 7001
    pool = _FGPool(ctimes={pid: ('20200101.000000', 'orig.exe')})  # fingerprint at spawn
    proc = _FakeProc(pid=pid)
    _register(pool, 'X', proc)
    # The PID is then recycled: the live creation time no longer matches.
    pool._async_shell_tracker = _Tracker({pid: ('20210101.000000', 'other.exe')})

    def _ctrl_c(p):
        proc.recv_sigint()
        return True

    with patch.object(slots_mod, 'ON_WINDOWS', True), \
         patch.object(slots_mod, '_send_windows_ctrl_c', side_effect=_ctrl_c):
        killed = pool.stop_foreground_processes('X')

    assert killed == 0
    assert proc.sigint_count == 0  # recycled PID never signalled
    assert pool.term_calls == []


# ── 7. Dead root (poll() not None) → skip ────────────────────────────────────


def test_dead_root_skipped(monkeypatch):
    """A handle whose root already exited is skipped — the liveness gate is correct on both
    platforms and prevents signalling a possibly-recycled PID."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    _tiny_windows(monkeypatch)
    pool = _FGPool()
    proc = _FakeProc(pid=8001, alive=False)
    _register(pool, 'X', proc)

    killed = pool.stop_foreground_processes('X')
    assert killed == 0
    assert pool.term_calls == []


# ── 8. No fingerprint recorded → kill-safe skip (Windows) ────────────────────


def test_absent_fingerprint_skips(monkeypatch):
    """On Windows, a handle with NO recorded fingerprint has unprovable identity: skip
    (kill-safe) rather than risk signalling a recycled PID."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    _tiny_windows(monkeypatch)
    pool = _FGPool(ctimes={})  # no fingerprint available
    proc = _FakeProc(pid=9001)
    # Register with the flag off: the handle is tracked but no fingerprint is
    # captured, so the flag-ON stop below has no provable identity to signal.
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', False)
    pool.register_foreground_process('X', proc)
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)

    with patch.object(slots_mod, 'ON_WINDOWS', True), \
         patch.object(slots_mod, '_send_windows_ctrl_c', return_value=True):
        killed = pool.stop_foreground_processes('X')

    assert killed == 0
    assert proc.sigint_count == 0
    assert pool.term_calls == []


# ── 9. Graceful send fails → forced kill ─────────────────────────────────────


def test_graceful_send_failure_falls_back_to_forced(monkeypatch):
    """When the graceful sender returns False (Ctrl+C refused), the handle is force-killed."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    _tiny_windows(monkeypatch)
    pid = 10001
    pool = _FGPool(ctimes={pid: ('20200101.000000', 'x.exe')})
    proc = _FakeProc(pid=pid)
    _register(pool, 'X', proc)

    with patch.object(slots_mod, 'ON_WINDOWS', True), \
         patch.object(slots_mod, '_send_windows_ctrl_c', return_value=False):
        killed = pool.stop_foreground_processes('X')

    assert killed == 1
    assert pool.term_calls == [(proc, (), {})]  # forced because graceful was refused


# ── 10. Hard ceiling: first handle breaches → remaining forced-only ──────────


def test_hard_ceiling_forces_remaining(monkeypatch):
    """Once the per-instance wall-clock ceiling is breached, remaining handles skip the
    graceful phase and go straight to forced kill. The FIRST handle legitimately gets the
    graceful phase; it is the ones after the breach that are forced-only."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    monkeypatch.setattr(settings, 'FOREGROUND_KILL_GRACE_S', 0.10)
    monkeypatch.setattr(settings, 'FOREGROUND_KILL_POLL_S', 0.005)
    monkeypatch.setattr(settings, 'FOREGROUND_KILL_HARD_CEILING_S', 0.05)  # breach during 1st grace

    pool = _FGPool(ctimes={})
    # Two handles that ignore the graceful signal. The first sends graceful, its grace
    # window overruns the 0.05 s ceiling, so the second skips graceful entirely.
    p1 = _FakeProc(pid=11001)
    p2 = _FakeProc(pid=11002)
    pool.register_foreground_process('X', p1)
    pool.register_foreground_process('X', p2)

    graceful_sends = []
    fake_os = SimpleNamespace(
        killpg=lambda pgid, sig: graceful_sends.append(pgid))
    with patch.object(slots_mod, 'ON_WINDOWS', False), \
         patch.object(slots_mod, 'os', fake_os):
        killed = pool.stop_foreground_processes('X')

    assert killed == 2
    assert len(pool.term_calls) == 2  # both force-killed
    assert len(graceful_sends) == 1  # only the first handle reached the graceful phase
    for _called_proc, extra_args, kwargs in pool.term_calls:
        assert extra_args == () and kwargs == {}  # forced kill: handle only, no exec_start


# ── 11. Hot path OFF: mode peek + one-shot consume + backward-compat ─────────


def test_mode_peek_and_consume_one_shot():
    """No pending signal → empty mode. A plain request → 'stop' (backward-compat with a
    signal recorded without a mode, e.g. legacy doubles). consume is a one-shot bool."""
    pool = _FGPool()
    assert pool.terminate_tools_mode('X') == ''

    pool.request_terminate_tools('X')  # plain stop
    assert pool.terminate_tools_mode('X') == 'stop'
    assert pool.consume_terminate_tools('X') is True  # one-shot bool
    assert pool.consume_terminate_tools('X') is False  # already consumed
    # The mode map survives consume on purpose: markers are built AFTER the consume, so they
    # must still be able to read the mode. It is overwritten by the next request, so it can
    # never be stale for a fresh batch.
    assert pool.terminate_tools_mode('X') == 'stop'
    assert pool.has_terminate_tools_requested('X') is False
    pool.request_terminate_tools('X', detach=True)  # next request overwrites
    assert pool.terminate_tools_mode('X') == 'detach'


@pytest.mark.blackbox_exempt('JWB: backward-compat branch needs a pending signal with no mode entry — unreachable via request_terminate_tools, which always records a mode')
def test_mode_peek_pending_signal_without_mode_reports_stop():
    """A pending signal recorded without a mode (legacy doubles) still reports 'stop'."""
    pool = _FGPool()
    pool._terminate_tools_requested.add('Z')
    assert pool.terminate_tools_mode('Z') == 'stop'
    pool._terminate_tools_requested.discard('Z')


# ── Marker-text selection (engine seam) ──────────────────────────────────────


class _ModePool:
    """Non-SlotsMixin pool exposing just the peek API the marker helper uses."""

    def __init__(self, mode, pids):
        self._mode = mode
        self._pids = pids

    def terminate_tools_mode(self, _name):
        return self._mode

    def detached_process_pids(self, _name):
        return list(self._pids)


@pytest.mark.blackbox_exempt('JWB: _terminate_marker_text has no public wrapper — only the engine tool loop calls it; the returned marker text is the user-facing observable')
def test_marker_text_detach_variant_names_pids():
    """detach mode → TOOL_DETACHED_TEXT naming the PIDs; stop mode → TOOL_TERMINATED_TEXT."""
    eng = ToolExecMixin()
    eng.pool = _ModePool('detach', [6001, 6002])
    text = eng._terminate_marker_text('X')
    assert text == TOOL_DETACHED_TEXT.format(inst_name='X', pid_list='6001, 6002')

    eng.pool = _ModePool('stop', [])
    assert eng._terminate_marker_text('X') == TOOL_TERMINATED_TEXT.format(inst_name='X')


@pytest.mark.blackbox_exempt('JWB: _terminate_marker_text has no public wrapper — only the engine tool loop calls it; the returned marker text is the user-facing observable')
def test_marker_text_detach_unknown_pid_and_legacy_pool():
    """detach with no recorded PIDs → 'unknown'; a pool without the mode API degrades to the
    terminated text (never raises)."""
    eng = ToolExecMixin()
    eng.pool = _ModePool('detach', [])
    text = eng._terminate_marker_text('X')
    assert text == TOOL_DETACHED_TEXT.format(inst_name='X', pid_list='unknown')

    # Legacy pool: terminate_tools_mode does not exist.
    eng.pool = SimpleNamespace()
    assert eng._terminate_marker_text('X') == TOOL_TERMINATED_TEXT.format(inst_name='X')


# ── 12. Handler wiring: detach flag-gate routes the background kill ──────────


def test_handler_detach_skips_background_kill(monkeypatch):
    """detach=true with the flag ON: the background kill is NOT called, the pool request
    carries detach=True, and the INFO frame is the [TOOL DETACHED] one."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', True)
    pool, _shell, _cli = _make_pool(parent_instance='X-parent', shell_count=2, cli_count=1)
    handler, frames = _make_handler(pool)
    with patch('agent_cascade.async_shell_pkg.kill.kill_instance_tools') as kill_mock:
        asyncio.run(handler.dispatch({'type': 'terminate_tools', 'instance_name': 'X',
                                      'detach': True}))

    kill_mock.assert_not_called()  # detach must NOT tear down the background runners
    pool.request_terminate_tools.assert_called_once_with('X', True)
    infos = [f for f in frames if f.get(WsEnvelope.TYPE) == MsgType.INFO]
    assert infos and '[TOOL DETACHED]' in infos[0][WsEnvelope.MESSAGE]


def test_handler_detach_ignored_when_flag_off(monkeypatch):
    """detach=true with the flag OFF is ignored: the background kill runs and the pool is
    asked to stop with today's call shape (no detach kwarg, so nothing is detach-recorded)."""
    monkeypatch.setattr(settings, 'FOREGROUND_STOP_DETACH', False)
    pool, _shell, _cli = _make_pool(parent_instance='X-parent', shell_count=2, cli_count=1)
    handler, frames = _make_handler(pool)
    with patch('agent_cascade.async_shell_pkg.kill.kill_instance_tools',
               return_value=(2, 1)) as kill_mock:
        asyncio.run(handler.dispatch({'type': 'terminate_tools', 'instance_name': 'X',
                                      'detach': True}))

    kill_mock.assert_called_once_with(pool, 'X')  # background runners still killed
    pool.request_terminate_tools.assert_called_once_with('X')  # legacy call, detach ignored
    infos = [f for f in frames if f.get(WsEnvelope.TYPE) == MsgType.INFO]
    assert infos and 'killed' in infos[0][WsEnvelope.MESSAGE]


if __name__ == '__main__':
    import sys
    sys.exit(pytest.main([__file__, '-v']))
