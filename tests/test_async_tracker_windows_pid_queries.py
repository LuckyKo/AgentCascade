"""BUG_0665 guard: live WQL filter used by the async tracker's PID queries.

The batched ``Get-CimInstance -Filter "ProcessId IN (...)"`` form was rejected by
the CIM provider (rc=1), making ``_check_windows_pids_alive`` and
``_get_windows_pid_ctimes`` silently return empty on every call. This test runs
the real (unmocked) helpers against the live process table: if the filter syntax
is ever regressed, both assertions fail immediately.
"""

import os

import pytest

from agent_cascade.async_shell_pkg.tracker import AsyncShellTracker

# PID that must not exist on this host for the duration of the test (Windows PIDs
# are even, monotonically increasing, and rarely reach six digits).
DEAD_PID = 999999


@pytest.mark.skipif(os.name != 'nt', reason='Windows-only: Get-CimInstance process queries')
def test_live_and_dead_pid_queries_return_real_results():
    tracker = AsyncShellTracker(pool=None)
    live_pid = os.getpid()

    alive = tracker._check_windows_pids_alive([live_pid, DEAD_PID])
    assert live_pid in alive, f"own PID {live_pid} not reported alive: {alive}"
    assert DEAD_PID not in alive, f"dead PID {DEAD_PID} unexpectedly reported alive: {alive}"

    ctimes = tracker._get_windows_pid_ctimes([live_pid, DEAD_PID])
    assert ctimes, 'expected non-empty ctime map for a live PID'
    assert DEAD_PID not in ctimes, f"dead PID {DEAD_PID} unexpectedly present in ctime map"
    assert live_pid in ctimes, f"own PID {live_pid} missing from ctime map: {ctimes}"
    creation_time, _name = ctimes[live_pid]
    assert creation_time, f"empty creation-time string for own PID: {ctimes[live_pid]}"
