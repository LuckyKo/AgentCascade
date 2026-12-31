"""BUG_0657: async Windows kill must not use unguarded ``taskkill /T`` when a
protected PID lies in the root's closure.

``taskkill /F /T`` resolves the tree internally with no exclusion support. The
BUG_0656 guard filters the descendant walk and the survivor sweep, but if PID
reuse/query race places the AgentCascade server (``os.getpid()``) or an ancestor
inside the tracked wrapper's closure, ``/T`` can still reach it. The fix only
uses ``/T`` when a non-empty PPID map including the root proves the closure has
no protected PID; otherwise it kills the guarded closure leaf-by-leaf with plain
``/F`` per PID (root last). ``expect_root_exited`` still skips the first pass
and the survivor sweep still runs unconditionally.

All tests mock the CIM/taskkill subprocess layer and monkeypatch ``ON_WINDOWS``
so they run on any platform. No real processes are touched.
"""

import csv
import io
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from agent_cascade.async_shell import AsyncShellTracker  # noqa: E402
from agent_cascade.async_shell_pkg import tracker as tracker_mod  # noqa: E402

ME = os.getpid()
ROOT = 1000
LEGIT = 4444
SERVER_WORKER = 8888
ANCESTOR = 25988


def _cim_csv(ppid_map):
    """PowerShell CSV body from a ``{pid: parent_pid}`` map."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['ProcessId', 'ParentProcessId'])
    for child, parent in ppid_map.items():
        writer.writerow([child, parent])
    return buf.getvalue()


def _running_proc(pid=ROOT, dead=False):
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = 0 if dead else None
    return proc


def _drive(monkeypatch, ppid_map, *, expect_root_exited=False,
           alive_responses=None, use_empty_map=False):
    """Run the real ``_kill_process_tree`` with only subprocess mocked.

    Returns the list of taskkill argv lists in call order. CIM queries answer
    from ``ppid_map``; ``ExpandProperty ProcessId`` liveness checks pop ``alive_responses``.
    """
    monkeypatch.setattr(tracker_mod, 'ON_WINDOWS', True)
    monkeypatch.setattr(tracker_mod.time, 'sleep', lambda s: None)

    taskkill_calls = []
    alive_queue = list(alive_responses or [])

    def _fake_run(cmd, **kwargs):
        cmd_list = list(cmd)
        joined = ' '.join(cmd_list)
        if 'taskkill' in cmd_list:
            taskkill_calls.append(cmd_list)
            return MagicMock(returncode=0, stdout='', stderr='')
        if 'ConvertTo-Csv' in joined:
            if use_empty_map:
                return MagicMock(returncode=0, stdout='', stderr='')
            return MagicMock(returncode=0, stdout=_cim_csv(ppid_map), stderr='')
        if 'ExpandProperty ProcessId' in joined:
            stdout = alive_queue.pop(0) if alive_queue else ''
            return MagicMock(returncode=0, stdout=stdout, stderr='')
        return MagicMock(returncode=0, stdout='', stderr='')

    tracker = AsyncShellTracker(pool=None)
    proc = _running_proc(dead=expect_root_exited)
    with patch.object(tracker_mod.subprocess, 'run', side_effect=_fake_run):
        tracker._kill_process_tree(
            proc, 'test_agent', 1, expect_root_exited=expect_root_exited)
    return taskkill_calls


def _killed_pids(taskkill_calls):
    return {int(c[-1]) for c in taskkill_calls if c and c[0] == 'taskkill'}


class TestProtectedClosureSkipsTreeFlag:
    def test_no_tree_flag_when_self_is_in_root_closure(self, monkeypatch):
        """Root lists os.getpid() as a child (PID reuse): no /T, and neither the
        protected PID nor the server's children are ever taskkilled."""
        ppid_map = {
            ROOT: 4,
            4: 0,
            ME: ROOT,
            LEGIT: ROOT,
            SERVER_WORKER: ME,
        }
        calls = _drive(monkeypatch, ppid_map)

        tree_kills = [c for c in calls if '/T' in c]
        assert not tree_kills, f'guarded closure must not use taskkill /T, got {calls}'

        killed = _killed_pids(calls)
        assert ME not in killed, f'self-kill regression: taskkill issued for {ME}: {calls}'
        assert SERVER_WORKER not in killed, \
            f'server child must never be killed, got {calls}'
        assert killed == {ROOT, LEGIT}, \
            f'expected guarded closure (root + genuine orphan) killed, got {killed}'

        # Leaf-by-leaf: the genuine orphan is killed before the root.
        order = [int(c[-1]) for c in calls if 'taskkill' in c[0]]
        assert order.index(LEGIT) < order.index(ROOT), \
            f'expected descendants before root in leaf-by-leaf kill order, got {order}'

    def test_no_tree_flag_when_protected_pid_is_nested_descendant(self, monkeypatch):
        """A protected PID deeper in the closure is also detected."""
        mid = 3000
        ppid_map = {
            ROOT: 4,
            4: 0,
            mid: ROOT,
            ME: mid,
            LEGIT: ROOT,
        }
        calls = _drive(monkeypatch, ppid_map)

        assert not [c for c in calls if '/T' in c], \
            f'nested protected descendant must disable /T, got {calls}'
        killed = _killed_pids(calls)
        assert ME not in killed and killed == {ROOT, mid, LEGIT}, \
            f'expected only guarded closure killed, got {killed}'

    def test_tree_flag_kept_when_closure_is_clean(self, monkeypatch):
        """Positive control: a complete map with no protected descendant keeps
        the first-pass tree kill (existing behavior for normal trees)."""
        ppid_map = {
            ROOT: 4,
            4: 0,
            LEGIT: ROOT,
        }
        calls = _drive(monkeypatch, ppid_map)

        tree_kills = [c for c in calls if '/T' in c]
        assert tree_kills == [['taskkill', '/F', '/T', '/PID', str(ROOT)]], \
            f'clean closure should use taskkill /T on root, got {calls}'

    def test_unavailable_ppid_map_falls_back_to_individual_kills(self, monkeypatch):
        """Fail safe: if the PPID map cannot be read, do not issue /T blind."""
        calls = _drive(monkeypatch, {}, use_empty_map=True)

        assert not [c for c in calls if '/T' in c], \
            f'empty/unavailable PPID map must not use /T, got {calls}'
        assert ['taskkill', '/F', '/PID', str(ROOT)] in calls, \
            f'root should still be killed individually, got {calls}'

    def test_expect_root_exited_skips_guarded_first_pass_and_keeps_survivor_sweep(
            self, monkeypatch):
        """Dead-root completion path: no first pass (even in fallback mode),
        but the survivor sweep still reaps the orphaned descendant."""
        ppid_map = {
            ROOT: 4,
            4: 0,
            ME: ROOT,
            LEGIT: ROOT,
        }
        calls = _drive(
            monkeypatch, ppid_map,
            expect_root_exited=True,
            alive_responses=[f'{LEGIT}\n', ''],
        )

        assert not [c for c in calls if '/T' in c], \
            f'dead-root path must not issue /T, got {calls}'
        killed = _killed_pids(calls)
        assert ROOT not in killed, \
            f'dead root must not be re-killed by the first pass, got {calls}'
        assert killed == {LEGIT}, \
            f'survivor sweep should still reap the orphan {LEGIT}, got {killed}'


class TestPpidClosureViaAsyncKill:
    """Closure detection observable at the subprocess boundary: a protected
    PID (direct, nested, or behind a cycle) in the root's closure disables
    the ``/T`` first pass; a clean closure keeps it."""

    def test_protected_direct_and_nested_disable_tree_flag(self, monkeypatch):
        # ME is a direct child and 77 sits under ME; both are in the protected
        # subtree, so only the genuine orphan and the root are killed, leaf first.
        calls = _drive(monkeypatch, {ROOT: 4, ME: ROOT, 77: ME, LEGIT: ROOT})
        assert not [c for c in calls if '/T' in c], f'protected closure must not use /T, got {calls}'
        assert _killed_pids(calls) == {ROOT, LEGIT}, f'got {calls}'

    def test_clean_closure_keeps_tree_flag(self, monkeypatch):
        calls = _drive(monkeypatch, {ROOT: 4, 4: 0, LEGIT: ROOT})
        assert [['taskkill', '/F', '/T', '/PID', str(ROOT)]] == [c for c in calls if '/T' in c], \
            f'clean closure should use taskkill /T on root, got {calls}'

    def test_cycle_in_parent_chain_disables_tree_flag(self, monkeypatch):
        # Parent chain cycles ROOT -> 4 -> ME -> ROOT; detection must terminate
        # and still see ME inside the closure.
        calls = _drive(monkeypatch, {ROOT: 4, ME: ROOT, 4: ME})
        assert not [c for c in calls if '/T' in c], f'cyclic protected closure must not use /T, got {calls}'
        assert _killed_pids(calls) == {ROOT}, f'only the root is killable, got {calls}'


class TestTreeFlagSafeViaAsyncKill:
    """Discriminator at the kill boundary: ``/T`` only on a proven-clean
    closure, fail-safe individual kills on protected hits and
    unanswerable/rootless maps."""

    def test_protected_pid_in_closure_is_unsafe(self, monkeypatch):
        for ppid_map in ({ROOT: 4, ME: ROOT, LEGIT: ROOT},
                         {ROOT: 4, LEGIT: ROOT, ME: LEGIT}):
            calls = _drive(monkeypatch, ppid_map)
            assert not [c for c in calls if '/T' in c], f'protected hit must disable /T, got {calls}'
            assert ME not in _killed_pids(calls), f'protected PID must never be killed, got {calls}'

    def test_unanswerable_or_rootless_map_is_unsafe(self, monkeypatch):
        calls = _drive(monkeypatch, {}, use_empty_map=True)
        assert not [c for c in calls if '/T' in c], f'empty map must not use /T, got {calls}'
        assert ['taskkill', '/F', '/PID', str(ROOT)] in calls, f'root still killed individually, got {calls}'
        calls = _drive(monkeypatch, {LEGIT: ROOT})
        assert not [c for c in calls if '/T' in c], f'rootless map must not use /T, got {calls}'
        assert ['taskkill', '/F', '/PID', str(ROOT)] in calls, f'root still killed individually, got {calls}'


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
