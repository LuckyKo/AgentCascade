"""BUG_0353 root cause: a process-tree reap must never kill its own host.

The incident: a *completed* sync shell_cmd ran the dead-root completion sweep
(``_terminate_process_tree_windows`` with ``expect_root_exited=True``). The WMIC
descendant walk reported the live AgentCascade server PID as a child of the
already-exited shell wrapper (Windows recycles PIDs eagerly, and the parent-PID
map can be read mid-reuse), and the sweep taskkilled it — the server died
silently (0-byte stderr, no atexit banner).

The guard is ``build_protected_kill_pids`` (agent_cascade.shell_utils): the
current process plus every ancestor of the tree root, discovered by walking
ParentProcessId upward, best-effort and depth-bounded. It is applied at
*discovery* time in the sync sweep (so the walk also never descends into the
server's subtree) and at both Windows kill decisions in the async tracker
(survivor sweep + the BUG_0606 creation-time-gated stray reap).

All mock-only: no real taskkill, no real wmic/powershell, no real processes.
``ON_WINDOWS`` is monkeypatched so the async cases run on any platform.
"""

import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from agent_cascade.async_shell import AsyncShellTask, AsyncShellTracker  # noqa: E402
from agent_cascade.async_shell_pkg import tracker as tracker_mod  # noqa: E402
from agent_cascade.operation_manager import shell as shell_mod  # noqa: E402
from agent_cascade.operation_manager.shell import ShellMixin  # noqa: E402
from agent_cascade.shell_utils import build_protected_kill_pids  # noqa: E402

ME = os.getpid()
ROOT = 100          # shell wrapper being reaped
ANCESTOR = 25988    # e.g. the AgentCascade server — parent of ROOT
LEGIT = 4444        # a real orphaned descendant that MUST still be reaped


# ────────────────────────────────────────────────────────────────────────────────
# build_protected_kill_pids — the shared guard
# ────────────────────────────────────────────────────────────────────────────────
class TestBuildProtectedKillPids:
    def test_always_includes_self_and_root(self):
        """Even with no usable parent info, self + root are protected (the
        catastrophic case is self, and that lookup never fails)."""
        assert build_protected_kill_pids(ROOT, lambda p: None) == {ME, ROOT}

    def test_walks_the_full_ancestor_chain(self):
        parent_of = {ROOT: ANCESTOR, ANCESTOR: 900, 900: 4, 4: 0}
        protected = build_protected_kill_pids(ROOT, parent_of.get)
        assert protected == {ME, ROOT, ANCESTOR, 900, 4}

    def test_stops_on_cycle(self):
        """A malformed map cannot loop; the chain terminates on revisit."""
        parent_of = {ROOT: ANCESTOR, ANCESTOR: ROOT}
        assert build_protected_kill_pids(ROOT, parent_of.get) == {ME, ROOT, ANCESTOR}

    def test_depth_is_bounded(self):
        parent_of = {p: p + 1 for p in range(ROOT, ROOT + 100)}
        protected = build_protected_kill_pids(ROOT, parent_of.get, max_depth=5)
        assert protected == {ME} | set(range(ROOT, ROOT + 6))

    def test_raising_lookup_is_best_effort(self):
        """A failing query must not propagate into the kill flow."""
        def _boom(_pid):
            raise RuntimeError('wmic exploded')
        assert build_protected_kill_pids(ROOT, _boom) == {ME, ROOT}

    def test_falsy_root_returns_only_self(self):
        assert build_protected_kill_pids(0, lambda p: None) == {ME}


# ────────────────────────────────────────────────────────────────────────────────
# Sync sweep (operation_manager/shell.py)
# ────────────────────────────────────────────────────────────────────────────────
def _fake_shell_killer_run(calls, children_by_parent, parent_of):
    """subprocess.run stand-in for the sync tree-killer's query layer.

    Dispatches on the command shape and records both taskkill calls and the PIDs
    the sweep queried for children, so a test can prove the walk never even
    *descends into* a protected PID.
    """
    def _run(args, **kwargs):
        cmd = list(args)
        calls.append(cmd)
        joined = ' '.join(cmd)
        if joined.startswith('taskkill'):
            return MagicMock(returncode=0, stdout='', stderr='')
        if 'ParentProcessId=' in joined:  # child sweep (substring-safe: check first)
            parent = int(joined.split('ParentProcessId=')[1].split()[0])
            calls.append(('queried_children_of', parent))
            body = ''.join(f'{c}\n' for c in children_by_parent.get(parent, []))
            return MagicMock(returncode=0, stdout=f'ProcessId\n{body}', stderr='')
        if 'ProcessId=' in joined:  # ancestor walk
            target = int(joined.split('ProcessId=')[1].split()[0])
            parent = parent_of.get(target)
            body = f'{parent}\n' if parent else ''
            return MagicMock(returncode=0, stdout=f'ParentProcessId\n{body}', stderr='')
        return MagicMock(returncode=0, stdout='', stderr='')
    return _run


def _make_om():
    from agent_cascade.operation_manager import OperationManager
    om = OperationManager.__new__(OperationManager)
    om.base_dir = '/tmp'
    om.agent_pool = None
    return om


class TestSyncSweepSkipsProtectedPids:
    """The completion-reap sweep must kill the orphan but never itself/ancestors."""

    @staticmethod
    def _scenario():
        # ROOT's children include US and the server (PID-reuse / query race), plus
        # one genuine orphan. The server has children of its own — if the walk
        # recursed into it, those would be swept next and the whole instance lost.
        children_by_parent = {
            ROOT: [ME, ANCESTOR, LEGIT],
            ANCESTOR: [8888, 8889],   # the server's real workload — must stay untouched
            LEGIT: [],
        }
        parent_of = {ROOT: ANCESTOR, ANCESTOR: 4, 4: 0}
        return children_by_parent, parent_of

    @pytest.mark.parametrize('expect_root_exited', [True, False],
                             ids=['completion_reap', 'live_root'])
    def test_never_taskkills_self_or_ancestor(self, monkeypatch, expect_root_exited):
        calls = []
        children_by_parent, parent_of = self._scenario()
        monkeypatch.setattr(shell_mod.subprocess, 'run',
                            _fake_shell_killer_run(calls, children_by_parent, parent_of))
        monkeypatch.setattr(shell_mod.time, 'sleep', lambda s: None)

        _make_om()._terminate_process_tree_windows(ROOT, expect_root_exited=expect_root_exited)

        killed = {int(c[-1]) for c in calls if c[0] == 'taskkill'}
        assert LEGIT in killed, f'legitimate orphan must still be reaped, got {killed}'
        assert ME not in killed, f'self-kill regression: taskkill issued for {ME}'
        assert ANCESTOR not in killed, f'ancestor-kill regression: taskkill issued for {ANCESTOR}'
        assert 8888 not in killed and 8889 not in killed, \
            'server subtree must not be enumerated or swept'

    @pytest.mark.parametrize('expect_root_exited', [True, False],
                             ids=['completion_reap', 'live_root'])
    def test_walk_does_not_descend_into_protected_pid(self, monkeypatch, expect_root_exited):
        """Discovery-time skip: no child query is ever issued for a protected PID.

        Without this, the sweep would enumerate the server's children and kill all
        of them even if the server PID itself were filtered at kill time.
        """
        calls = []
        children_by_parent, parent_of = self._scenario()
        monkeypatch.setattr(shell_mod.subprocess, 'run',
                            _fake_shell_killer_run(calls, children_by_parent, parent_of))
        monkeypatch.setattr(shell_mod.time, 'sleep', lambda s: None)

        _make_om()._terminate_process_tree_windows(ROOT, expect_root_exited=expect_root_exited)

        queried = {payload for payload in calls if isinstance(payload, tuple)}
        assert ('queried_children_of', ROOT) in queried, f'root sweep missing: {queried}'
        assert ('queried_children_of', LEGIT) in queried, f'orphan sweep missing: {queried}'
        assert ('queried_children_of', ME) not in queried, \
            f'walked into our own process: {queried}'
        assert ('queried_children_of', ANCESTOR) not in queried, \
            f'walked into an ancestor: {queried}'


# ────────────────────────────────────────────────────────────────────────────────
# Async tracker (async_shell_pkg/tracker.py)
# ────────────────────────────────────────────────────────────────────────────────
def _setup_task(tracker, task):
    with tracker._lock:
        tracker._tasks.setdefault('test_agent', {})[task.tool_id] = task


def _running_proc(pid=ROOT):
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = None
    return proc


class TestAsyncTrackerSkipsProtectedPids:
    def _run(self, monkeypatch, *, descendants, survivors, ppid_map, tracked_pids=None,
             guard_disabled=False):
        """Drive the real ``_kill_process_tree`` and return the PIDs it taskkilled.

        ``ON_WINDOWS`` and the CIM query layer are mocked, so this runs anywhere.
        ``guard_disabled`` swaps in a no-op protected set (falsification only).
        """
        taskkill_calls = []

        def _fake_run(cmd, **kwargs):
            cmd_list = list(cmd)
            # Record only the kill-by-PID calls (no /T): the root ``taskkill /F /T``
            # pass targets the tracked wrapper itself and is legitimate by design.
            if cmd_list[0] == 'taskkill' and '/T' not in cmd_list:
                taskkill_calls.append(cmd_list)
            return MagicMock(returncode=0, stdout='', stderr='')

        monkeypatch.setattr(tracker_mod, 'ON_WINDOWS', True)
        monkeypatch.setattr(tracker_mod.time, 'sleep', lambda s: None)
        if guard_disabled:
            monkeypatch.setattr(tracker_mod, 'build_protected_kill_pids', lambda *a, **k: set())
        tracker = AsyncShellTracker(pool=None)
        proc = _running_proc()

        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = dict(tracked_pids or {})
        _setup_task(tracker, task)

        with patch.object(tracker, '_get_windows_ppid_map', return_value=dict(ppid_map)), \
             patch.object(tracker, '_get_windows_descendant_pids', return_value=list(descendants)), \
             patch.object(tracker, '_check_windows_pids_alive', side_effect=[list(survivors), []]), \
             patch.object(tracker, '_get_windows_pid_ctimes',
                          side_effect=lambda pids: {p: ('CT', 'x') for p in pids}), \
             patch.object(tracker_mod.subprocess, 'run', side_effect=_fake_run):
            tracker._kill_process_tree(proc, 'test_agent', 1)

        return {int(c[-1]) for c in taskkill_calls if c[0] == 'taskkill'}

    def test_survivor_sweep_skips_self_and_ancestor(self, monkeypatch):
        """A recycled PID that is us/our ancestor must not get the second-pass kill."""
        killed = self._run(
            monkeypatch,
            descendants=[ME, ANCESTOR, LEGIT],
            survivors=[ME, ANCESTOR, LEGIT],
            ppid_map={ROOT: ANCESTOR, ANCESTOR: 4, 4: 0},
        )
        assert killed == {LEGIT}, f'expected only the orphan killed, got {killed}'

    def test_stray_reap_skips_self_and_ancestor(self, monkeypatch):
        """BUG_0606 gate: even a ctime-matching tracked PID is skipped when it is
        our own process or an ancestor. The creation-time gate is unchanged."""
        killed = self._run(
            monkeypatch,
            descendants=[],
            survivors=[],
            ppid_map={ROOT: ANCESTOR, ANCESTOR: 4, 4: 0},
            tracked_pids={ME: ('CT', 'server.exe'),
                          ANCESTOR: ('CT', 'python.exe'),
                          LEGIT: ('CT', 'worker.exe')},
        )
        assert killed == {LEGIT}, f'expected only the stray orphan killed, got {killed}'

    def test_surviving_root_is_still_reaped(self, monkeypatch):
        """The root is the tracked CHILD, not a protected PID.

        Regression found during development: protecting the root as well suppressed
        the second-pass kill of a main process that survived ``taskkill /T``. Only
        our own process and its ancestry are off-limits.
        """
        killed = self._run(
            monkeypatch,
            descendants=[],
            survivors=[ROOT],
            ppid_map={ROOT: ANCESTOR, ANCESTOR: 4, 4: 0},
        )
        assert killed == {ROOT}, f'a surviving root must still be reaped, got {killed}'

    def test_legit_paths_still_killed(self, monkeypatch):
        """Control: the guard is a filter, not a shutdown of the kill path."""
        killed = self._run(
            monkeypatch,
            descendants=[LEGIT],
            survivors=[LEGIT],
            ppid_map={ROOT: 4, 4: 0},
            tracked_pids={7777: ('CT', 'stray.exe')},
        )
        assert killed == {LEGIT, 7777}, f'expected both kill paths live, got {killed}'


# ────────────────────────────────────────────────────────────────────────────────
# _get_windows_ppid_map — the tracker's new ancestor-query helper
# ────────────────────────────────────────────────────────────────────────────────
class TestGetWindowsPpidMap:
    def test_parses_cim_csv(self, monkeypatch):
        monkeypatch.setattr(tracker_mod, 'ON_WINDOWS', True)
        tracker = AsyncShellTracker(pool=None)
        fake = MagicMock(returncode=0,
                         stdout='"ProcessId","ParentProcessId"\n'
                                '"1000","4"\n"2000","1000"\n"bad","row"\n')
        with patch.object(tracker_mod.subprocess, 'run', return_value=fake):
            assert tracker._get_windows_ppid_map() == {1000: 4, 2000: 1000}

    def test_empty_on_query_failure(self, monkeypatch):
        monkeypatch.setattr(tracker_mod, 'ON_WINDOWS', True)
        tracker = AsyncShellTracker(pool=None)
        fake = MagicMock(returncode=1, stdout='', stderr='boom')
        with patch.object(tracker_mod.subprocess, 'run', return_value=fake):
            assert tracker._get_windows_ppid_map() == {}

    def test_empty_on_raising_subprocess(self, monkeypatch):
        """Best-effort: a powershell that cannot launch must not break the kill path."""
        monkeypatch.setattr(tracker_mod, 'ON_WINDOWS', True)
        tracker = AsyncShellTracker(pool=None)
        with patch.object(tracker_mod.subprocess, 'run', side_effect=OSError('no powershell')):
            assert tracker._get_windows_ppid_map() == {}


# ────────────────────────────────────────────────────────────────────────────────
# Falsification — prove the guard assertions above can actually fail
# ────────────────────────────────────────────────────────────────────────────────
class TestGuardIsLoadBearing:
    """A guard test is only a guard if removing the guard fails it.

    These swap in a no-op protected set and assert the UNSAFE behaviour the
    incident produced (self/ancestor taskkills issued). They share the mock
    harness of the positive tests, so the only variable is the guard itself.
    All subprocess calls are mocked — nothing is really killed.
    """

    def test_sync_sweep_without_guard_kills_self_and_ancestor(self, monkeypatch):
        calls = []
        children_by_parent = {ROOT: [ME, ANCESTOR, LEGIT], ANCESTOR: [8888], LEGIT: []}
        parent_of = {ROOT: ANCESTOR, ANCESTOR: 4, 4: 0}
        monkeypatch.setattr(shell_mod.subprocess, 'run',
                            _fake_shell_killer_run(calls, children_by_parent, parent_of))
        monkeypatch.setattr(shell_mod.time, 'sleep', lambda s: None)
        monkeypatch.setattr(shell_mod, 'build_protected_kill_pids', lambda *a, **k: set())

        _make_om()._terminate_process_tree_windows(ROOT, expect_root_exited=True)

        killed = {int(c[-1]) for c in calls if c[0] == 'taskkill'}
        assert ME in killed and ANCESTOR in killed, \
            f'unguarded sweep did not reproduce the unsafe kill: {killed}'

    def test_tracker_survivor_sweep_without_guard_kills_self_and_ancestor(self, monkeypatch):
        killed = TestAsyncTrackerSkipsProtectedPids._run(
            self, monkeypatch,
            descendants=[ME, ANCESTOR, LEGIT],
            survivors=[ME, ANCESTOR, LEGIT],
            ppid_map={ROOT: ANCESTOR, ANCESTOR: 4, 4: 0},
            guard_disabled=True,
        )
        assert ME in killed and ANCESTOR in killed, \
            f'unguarded survivor sweep did not reproduce the unsafe kill: {killed}'


class TestSyncTreeFlagGateDiscriminator:
    """Live-root /T gate: a protected PID in the closure must suppress /T
    (and only /T) while the guarded sweep still reaps the legit orphan."""

    def test_dirty_closure_skips_tree_flag(self, monkeypatch):
        calls = []
        children_by_parent = {ROOT: [ME, LEGIT], LEGIT: []}
        parent_of = {ROOT: ANCESTOR, ANCESTOR: 4, 4: 0}
        monkeypatch.setattr(shell_mod.subprocess, 'run',
                            _fake_shell_killer_run(calls, children_by_parent, parent_of))
        monkeypatch.setattr(shell_mod.time, 'sleep', lambda s: None)
        _make_om()._terminate_process_tree_windows(ROOT, expect_root_exited=False)
        taskkills = [c for c in calls if c and c[0] == 'taskkill']
        assert taskkills, 'expected guarded fallback kills'
        assert all('/T' not in c for c in taskkills), \
            f'/T issued despite protected PID in closure: {taskkills}'
        assert LEGIT in {int(c[-1]) for c in taskkills}, 'legit orphan must be reaped'
        assert ME not in {int(c[-1]) for c in taskkills}

    def test_clean_closure_keeps_tree_flag(self, monkeypatch):
        calls = []
        children_by_parent = {ROOT: [LEGIT], LEGIT: []}
        parent_of = {ROOT: ANCESTOR, ANCESTOR: 4, 4: 0}
        monkeypatch.setattr(shell_mod.subprocess, 'run',
                            _fake_shell_killer_run(calls, children_by_parent, parent_of))
        monkeypatch.setattr(shell_mod.time, 'sleep', lambda s: None)
        _make_om()._terminate_process_tree_windows(ROOT, expect_root_exited=False)
        taskkills = [c for c in calls if c and c[0] == 'taskkill']
        assert taskkills[0] == ['taskkill', '/F', '/T', '/PID', str(ROOT)], taskkills


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
