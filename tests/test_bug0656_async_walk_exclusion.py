"""BUG_0656: the async tracker's descendant walk must stop at protected PIDs.

Root cause (ticket BUG_0656): ``_get_windows_descendant_pids`` built the full
PPID closure and only the *output list* was later filtered against
``protected_pids``. When Windows PID reuse makes the AgentCascade server
(``os.getpid()``) or an ancestor appear as a child of the tracked wrapper, the
walk descended **through** it and enumerated the server's real children (sub-agent
shells, MCP servers, browser helpers), which the survivor sweep then reaped as
collateral — the server PID itself survived, its workload did not.

The fix adds ``exclude_pids`` to the helper so the walk stops at the boundary:
a protected child is neither collected nor descended into. ``_kill_process_tree``
passes ``protected_pids`` there (the output filter stays as defense-in-depth).

Layers (mirroring test_bug0353_protected_kill_pids.py mock style):
  * Behavior: drive the REAL helper, patch only the CIM transport
    (``subprocess.run``), assert the returned closure.
  * Falsification: with no/empty ``exclude_pids`` the SAME tree reproduces the
    unsafe walk (protected children returned) — the guard is load-bearing.
  * Wiring: drive the real ``_kill_process_tree`` with the helper mocked to
    capture kwargs, assert ``exclude_pids`` is the non-empty protected set.

All mock-only: no real taskkill, no real powershell, no real processes.
"""

import csv
import io
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from agent_cascade.async_shell import AsyncShellTask, AsyncShellTracker  # noqa: E402
from agent_cascade.async_shell_pkg import tracker as tracker_mod  # noqa: E402

ME = os.getpid()
ROOT = 100          # shell wrapper being reaped
ANCESTOR = 25988    # an ancestor that could appear as a child of ROOT via reuse
LEGIT = 4444        # a genuine orphaned descendant that MUST still be returned
SERVER_WORKER_A = 8888   # the server's real child — must never be enumerated
SERVER_WORKER_B = 8889   # ditto


def _cim_csv(edges):
    """Build the PowerShell ``Get-CimInstance ... ConvertTo-Csv`` body from a
    ``{child: parent}`` edge map, matching the real header/quoted-row format."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['ProcessId', 'ParentProcessId'])
    for child, parent in edges.items():
        w.writerow([child, parent])
    return buf.getvalue()


def _fake_cim_run(edges):
    """subprocess.run stand-in returning a successful CIM CSV for ``edges``."""
    def _run(cmd, **kwargs):
        return MagicMock(returncode=0, stdout=_cim_csv(edges), stderr='')
    return _run


# Scenario edges (child -> parent). The wrapper ROOT is reaped; it spuriously
# lists the server (ME) and an ancestor as its own children (PID reuse), each
# with its own subtree; LEGIT is the one real orphan.
SCENARIO_EDGES = {
    ME: ROOT,
    ANCESTOR: ROOT,
    LEGIT: ROOT,
    SERVER_WORKER_A: ANCESTOR,
    SERVER_WORKER_B: ANCESTOR,
}


class TestWalkStopsAtProtectedBoundary:
    """Behavior layer: real ``_get_windows_descendant_pids``, CIM-only mock."""

    def _walk(self, monkeypatch, edges, **kwargs):
        monkeypatch.setattr(tracker_mod, 'ON_WINDOWS', True)
        tracker = AsyncShellTracker(pool=None)
        with patch.object(tracker_mod.subprocess, 'run', side_effect=_fake_cim_run(edges)):
            return set(tracker._get_windows_descendant_pids(ROOT, **kwargs))

    def test_excluded_boundary_never_descended_into(self, monkeypatch):
        """The protected boundary is not collected nor traversed: only LEGIT
        survives; the protected PIDs and their children (server workload) are gone."""
        result = self._walk(monkeypatch, SCENARIO_EDGES,
                            exclude_pids={ME, ANCESTOR})
        assert result == {LEGIT}, \
            f'walk must return only the genuine orphan, got {result}'
        for blocked in (ME, ANCESTOR, SERVER_WORKER_A, SERVER_WORKER_B):
            assert blocked not in result, \
                f'protected PID or its child {blocked} leaked into the closure'

    def test_no_exclude_reproduces_unsafe_walk(self, monkeypatch):
        """Falsification: with no ``exclude_pids`` the SAME tree returns the
        server workload — this is the BUG_0656 unsafe closure."""
        result = self._walk(monkeypatch, SCENARIO_EDGES)
        assert SERVER_WORKER_A in result and SERVER_WORKER_B in result, \
            f'unguarded walk must reproduce the unsafe enumeration, got {result}'
        assert {ME, ANCESTOR, LEGIT} <= result, \
            f'unguarded walk must still list the children, got {result}'

    def test_empty_exclude_set_is_no_exclusion(self, monkeypatch):
        """Falsification twin: an EMPTY ``exclude_pids`` is treated as "no
        exclusions", so the unsafe closure reproduces exactly as above."""
        result = self._walk(monkeypatch, SCENARIO_EDGES, exclude_pids=set())
        assert SERVER_WORKER_A in result and SERVER_WORKER_B in result, \
            f'empty exclusion set must be a no-op, got {result}'

    def test_partial_boundary_only_prunes_that_subtree(self, monkeypatch):
        """Only the protected subtree is cut. Excluding just ANCESTOR leaves the
        (non-excluded) protected-looking ME subtree intact and still reaps LEGIT."""
        result = self._walk(monkeypatch, SCENARIO_EDGES, exclude_pids={ANCESTOR})
        assert SERVER_WORKER_A not in result and SERVER_WORKER_B not in result, \
            f'ANCESTOR subtree must be pruned, got {result}'
        assert ME in result and LEGIT in result, \
            f'non-excluded children must still be returned, got {result}'


class TestKillProcessTreeWiring:
    """Wiring layer: real ``_kill_process_tree`` passes protected_pids through."""

    def test_passes_protected_pids_as_exclude_pids(self, monkeypatch):
        monkeypatch.setattr(tracker_mod, 'ON_WINDOWS', True)
        monkeypatch.setattr(tracker_mod.time, 'sleep', lambda s: None)

        def _fake_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout='', stderr='')

        desc_mock = MagicMock(return_value=[LEGIT])
        tracker = AsyncShellTracker(pool=None)
        proc = MagicMock()
        proc.pid = ROOT
        proc.poll.return_value = None

        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {}
        with tracker._lock:
            tracker._tasks.setdefault('test_agent', {})[task.tool_id] = task

        ppid_map = {ROOT: ANCESTOR, ANCESTOR: 4, 4: 0}
        with patch.object(tracker, '_get_windows_ppid_map', return_value=dict(ppid_map)), \
             patch.object(tracker, '_get_windows_descendant_pids', desc_mock), \
             patch.object(tracker, '_check_windows_pids_alive', side_effect=[[], []]), \
             patch.object(tracker, '_get_windows_pid_ctimes',
                          side_effect=lambda pids: {p: ('CT', 'x') for p in pids}), \
             patch.object(tracker_mod.subprocess, 'run', side_effect=_fake_run):
            tracker._kill_process_tree(proc, 'test_agent', 1)

        targeted = [c for c in desc_mock.call_args_list if c.args and c.args[0] == ROOT]
        assert targeted, f'_get_windows_descendant_pids must be called for the root; got {desc_mock.call_args_list}'
        passed = (targeted[0].kwargs or {}).get('exclude_pids')
        assert passed is not None, 'exclude_pids must be passed to the walk'
        # protected set = {ME} ∪ ancestry(ROOT) minus {ROOT}: must contain ME and ANCESTOR
        assert ME in passed and ANCESTOR in passed, \
            f'exclude_pids must protect self + ancestry, got {passed}'


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
