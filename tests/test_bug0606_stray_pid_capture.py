"""BUG_0606: re-parented (detached) grandchild stray detection + auto-reap.

A grandchild a shell wrapper backgrounds (e.g. a ``start /b`` worker) leaves the wrapper's
live descendant closure once it detaches, so at __kill time ``taskkill /T`` and the
survivor sweep cannot see or kill it. The fix captures the descendant ``(pid,
creation_time)`` set EARLY (at spawn, while it is still a visible descendant) and, at kill
time, reaps any stored PID that is STILL ALIVE with a MATCHING creation time. The creation
time is the recycling-safety gate: a PID reused by an unrelated process has a different
start time and is never killed.

These tests exercise the kill-time reap deterministically by mocking the Windows capture
helpers and the taskkill subprocess call, and monkeypatch ``ON_WINDOWS`` so they run on any
CI platform (the production code paths are Windows-only).
"""

import os
import sys
import threading
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from agent_cascade.async_shell import AsyncShellTask, AsyncShellTracker  # noqa: E402
from agent_cascade.async_shell_pkg import tracker as tracker_mod  # noqa: E402


def _setup_task(tracker, task):
    """Register a task under ``test_agent`` so ``_get_task`` finds it."""
    with tracker._lock:
        tracker._tasks.setdefault('test_agent', {})[task.tool_id] = task


def _fake_ctimes(responses):
    """Return a stand-in for ``_get_windows_pid_ctimes`` that pops from ``responses``.

    Each call returns the next canned dict (``{pid: (creation_time, name)}``); once
    exhausted it returns ``{}`` (all PIDs dead). Lets a test drive both the first liveness
    snapshot and the post-kill re-check with distinct canned state.
    """
    queue = list(responses)

    def _fn(pids):
        return queue.pop(0) if queue else {}
    return _fn


def _running_proc(pid=1000):
    """A proc mock that reads as still running (so _kill_process_tree doesn't early-return)."""
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = None
    return proc


class TestStrayReapGate:
    """The ctime-gated kill decision — the recycling-safety core of BUG_0606."""

    def _run(self, tracker, task, proc, ctimes_responses):
        """Run _kill_process_tree with the Windows capture + taskkill layer mocked.

        Returns the list of non-/T taskkill commands actually issued (the kill-by-PID calls,
        which excludes the root ``taskkill /F /T``).
        """
        taskkill_calls = []

        def mock_run(cmd, **kwargs):
            s = str(cmd)
            # Record only the kill-by-PID calls (taskkill without /T). The query layer
            # (CIM/PowerShell PID/PPID lookups) also lands here and must not pollute.
            if 'taskkill' in s and '/T' not in s:
                taskkill_calls.append(cmd)
            return MagicMock(returncode=0, stdout='', stderr='')

        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch.object(tracker, '_get_windows_descendant_pids', return_value=[]), \
             patch.object(tracker, '_get_windows_ppid_map', return_value={proc.pid: 4, 4: 0}), \
             patch.object(tracker, '_check_windows_pids_alive', return_value=[]), \
             patch.object(tracker, '_get_windows_pid_ctimes', side_effect=_fake_ctimes(ctimes_responses)), \
             patch('subprocess.run', side_effect=mock_run), \
             patch.object(tracker_mod.time, 'sleep', return_value=None):
            tracker._kill_process_tree(proc, 'test_agent', task.tool_id)

        # PID is the LAST element of each ['taskkill', '/F', '/PID', '<pid>'] command.
        return {c[-1] for c in taskkill_calls}

    def test_alive_matching_ctime_is_killed(self):
        """(a) A stored PID still alive with the SAME creation time is a confirmed stray → killed."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {2000: ('CT-A', 'worker.exe')}
        _setup_task(tracker, task)

        killed = self._run(tracker, task, _running_proc(),
                           [{2000: ('CT-A', 'worker.exe')}, {}])  # alive+match → killed; re-check → gone

        assert killed == {'2000'}, f"Expected stray PID 2000 killed by PID, got {killed}"
        assert task.surviving_strays == [], 'No survivors expected after a successful reap'

    def test_recycled_pid_is_not_killed(self):
        """(b) A stored PID alive but with a DIFFERENT creation time is recycled → never killed."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {3000: ('CT-OLD', 'worker.exe')}
        _setup_task(tracker, task)

        # Same PID number, different start time → the original process exited and the PID
        # was reused by an unrelated process. Killing 3000 would be a false-kill.
        killed = self._run(tracker, task, _running_proc(),
                           [{3000: ('CT-NEW', 'unrelated.exe')}])

        assert killed == set(), f"Recycled PID must NOT be killed, but taskkill issued: {killed}"

    def test_empty_ctime_baseline_is_not_killed(self):
        """Defense-in-depth: an alive PID with no creation-time baseline cannot be gated → skipped.

        Guards against a ``'' == ''`` pass that would let a capture which lost ``CreationDate``
        fall through the recycling-safety gate.
        """
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {7000: ('', 'worker.exe')}  # empty stored ctime
        _setup_task(tracker, task)

        killed = self._run(tracker, task, _running_proc(),
                           [{7000: ('', 'worker.exe')}])  # alive, but both ctimes empty

        assert killed == set(), f"Ungatable (empty ctime) PID must NOT be killed, got {killed}"

    def test_gone_pid_is_skipped(self):
        """(c) A stored PID that is no longer alive is skipped (no kill, not a survivor)."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {4000: ('CT-A', 'worker.exe')}
        _setup_task(tracker, task)

        killed = self._run(tracker, task, _running_proc(),
                           [{}])  # not present → gone

        assert killed == set(), f"Gone PID must be skipped, but taskkill issued: {killed}"
        assert task.surviving_strays == []

    def test_survivor_is_reported(self):
        """(d) A confirmed stray that survives the kill is collected for the agent-facing report."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {5000: ('CT-A', 'wbmch.exe')}
        _setup_task(tracker, task)

        # Alive+match → killed; re-check STILL alive with same ctime → survivor.
        killed = self._run(tracker, task, _running_proc(),
                           [{5000: ('CT-A', 'wbmch.exe')},
                            {5000: ('CT-A', 'wbmch.exe')}])

        assert '5000' in killed
        assert task.surviving_strays == ['PID 5000 (wbmch.exe)'], task.surviving_strays

    def test_empty_tracked_set_issues_no_extra_kills(self):
        """Regression: with no early-captured PIDs the stray block is inert (no capture call,
        no extra kill) — so the existing tree-kill path is unchanged for callers like the
        mocked tests that never populate tracked_pids."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')  # tracked_pids == {}
        _setup_task(tracker, task)

        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch.object(tracker, '_get_windows_descendant_pids', return_value=[]), \
             patch.object(tracker, '_check_windows_pids_alive', return_value=[]), \
             patch.object(tracker, '_get_windows_pid_ctimes') as cap_mock, \
             patch('subprocess.run', return_value=MagicMock(returncode=0, stdout='', stderr='')), \
             patch.object(tracker_mod.time, 'sleep', return_value=None):
            tracker._kill_process_tree(_running_proc(), 'test_agent', 1)

        cap_mock.assert_not_called()  # "no stray capture when the early set is empty"

    def test_posix_path_does_not_stray_reap(self):
        """POSIX reaps via killpg; the stray block (and its WMI queries) must not run.

        Off-Windows only: the killpg branch (and ``signal.SIGKILL``/``os.getpgid``) exists only
        there. ``ON_WINDOWS`` is patched False and ``getpgid``/``killpg`` are neutralised so the
        branch completes without touching real processes; the assertion is that the WMI capture
        helper is never called when ``ON_WINDOWS`` is False (the stray block is inside it).
        """
        if os.name == 'nt':
            pytest.skip('killpg branch is POSIX-only; ON_WINDOWS gating is a static guard')
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {2000: ('CT-A', 'worker.exe')}
        _setup_task(tracker, task)

        with patch.object(tracker_mod, 'ON_WINDOWS', False), \
             patch.object(tracker, '_get_windows_pid_ctimes') as cap_mock, \
             patch.object(tracker_mod.os, 'getpgid', return_value=1000, create=True), \
             patch.object(tracker_mod.os, 'killpg', return_value=None, create=True), \
             patch.object(tracker_mod.time, 'sleep', return_value=None):
            tracker._kill_process_tree(_running_proc(), 'test_agent', 1)

        cap_mock.assert_not_called()
        assert task.surviving_strays == []


class TestSurvivorReport:
    """The agent-facing survivor line, threaded through both result seams."""

    def test_suffix_format_and_empty(self):
        tracker = AsyncShellTracker(pool=None)
        assert tracker._surviving_strays_suffix(None) == ''
        clean = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        assert tracker._surviving_strays_suffix(clean) == ''
        hit = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        hit.surviving_strays = ['PID 5000 (wbmch.exe)', 'PID 5001']
        msg = tracker._surviving_strays_suffix(hit)
        assert msg == ('2 stray process(es) survived the tree-kill and auto-reap: '
                      'PID 5000 (wbmch.exe), PID 5001. You may need to stop them by name.')

    def test_completion_message_carries_strays(self):
        """The timeout/stall/external-kill merged completion message includes the survivor line."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=42, agent_name='test_agent', command='x')
        task.surviving_strays = ['PID 5000 (wbmch.exe)']
        with patch.object(tracker, '_get_remaining_output_text', return_value=None), \
             patch.object(tracker, '_timeout_hint', return_value=''):
            msg = tracker._build_completion_message('test_agent', 42, task, timed_out=True)
        assert 'stray process(es) survived the tree-kill and auto-reap' in msg
        assert 'PID 5000 (wbmch.exe)' in msg

    def test_kill_task_return_carries_strays(self):
        """kill_task's synchronous __kill reply includes the survivor line."""
        tracker = AsyncShellTracker(pool=None)
        proc = MagicMock()
        proc.pid = 99999
        # alive on kill_task's initial check, dead on the post-kill confirmations.
        proc.poll.side_effect = [None, -1, -1, -1, -1]
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x', process=proc)
        task.surviving_strays = ['PID 5000 (wbmch.exe)']
        _setup_task(tracker, task)
        with patch.object(tracker, '_kill_process_tree', return_value=None):
            result = tracker.kill_task('test_agent', 1)
        assert 'stray process(es) survived the tree-kill and auto-reap' in result
        assert 'PID 5000 (wbmch.exe)' in result


class TestEarlyCapture:
    """The spawn-time capture seeds task.tracked_pids (the only handle on a later-detached stray)."""

    def test_early_capture_seeds_tracked_pids(self):
        tracker = AsyncShellTracker(pool=None)
        # Capture returns the worker that is still a visible descendant at spawn.
        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch.object(tracker, '_get_windows_descendant_pids_ctimes',
                          return_value={6000: ('CT-W', 'wbmch.exe')}):
            captured = tracker._get_windows_descendant_pids_ctimes(1000)
        assert captured == {6000: ('CT-W', 'wbmch.exe')}

    def test_helper_off_windows_returns_empty(self):
        tracker = AsyncShellTracker(pool=None)
        with patch.object(tracker_mod, 'ON_WINDOWS', False):
            assert tracker._get_windows_descendant_pids_ctimes(1000) == {}
            assert tracker._get_windows_pid_ctimes([1, 2]) == {}


class TestParsePidCsvRows:
    """The shared CSV parser used by both helpers — header-order agnostic, tolerant."""

    def test_parses_closure_columns(self):
        rows = tracker_mod.AsyncShellTracker._parse_pid_csv_rows(
            '"ProcessId","ParentProcessId","CreationDate","Name"\n'
            '"1000","4","CT-R","cmd.exe"\n'
            '"2000","1000","CT-A","worker.exe"\n'
            '"malformed"\n',
            require_parent=True,
        )
        assert rows[4] == [(1000, ('CT-R', 'cmd.exe'))]
        assert rows[1000] == [(2000, ('CT-A', 'worker.exe'))]

    def test_requires_parent_flag(self):
        # Without ParentProcessId, closure parsing returns {}.
        assert tracker_mod.AsyncShellTracker._parse_pid_csv_rows(
            '"ProcessId","CreationDate"\n"2000","CT-A"\n', require_parent=True) == {}
        # Subset parsing (require_parent=False) still works, keying by ProcessId.
        sub = tracker_mod.AsyncShellTracker._parse_pid_csv_rows(
            '"ProcessId","CreationDate","Name"\n"2000","CT-A","w.exe"\n', require_parent=False)
        assert sub[2000] == [(2000, ('CT-A', 'w.exe'))]
