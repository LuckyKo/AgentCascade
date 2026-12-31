"""BUG_0606: re-parented (detached) grandchild stray detection + auto-reap.

A grandchild a shell wrapper backgrounds (e.g. a ``start /b`` worker) leaves the wrapper's
live descendant closure once it detaches, so at __kill time ``taskkill /T`` and the
survivor sweep cannot see or kill it. The fix captures the descendant ``(pid,
creation_time)`` set EARLY (at spawn, while it is still a visible descendant) and, at kill
time, reaps any stored PID that is STILL ALIVE with a MATCHING creation time. The creation
time is the recycling-safety gate: a PID reused by an unrelated process has a different
start time and is never killed.

These tests drive the public ``kill_task`` entry point with only the true external seams
faked: ``subprocess.run`` (PowerShell CIM queries + ``taskkill``), ``ON_WINDOWS``, and
``time.sleep``. Stray kills and survivors are observed through the ``taskkill`` commands
issued and the public ``AsyncShellTask`` fields (``tracked_pids`` / ``surviving_strays``)
and the ``kill_task`` result text, never through private helpers.
"""

import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from agent_cascade.async_shell import AsyncShellTask, AsyncShellTracker  # noqa: E402
from agent_cascade.async_shell_pkg import tracker as tracker_mod  # noqa: E402


def _setup_task(tracker, task):
    """Register a task under ``test_agent`` so the public ``kill_task`` finds it."""
    with tracker._lock:
        tracker._tasks.setdefault('test_agent', {})[task.tool_id] = task


def _ctimes_csv(responses):
    """Render a ``{pid: (creation_time, name)}`` snapshot as a CIM CSV dump."""
    lines = ['"ProcessId","CreationDate","Name"']
    for pid, (ctime, name) in responses.items():
        lines.append(f'"{pid}","{ctime}","{name}"')
    return '\n'.join(lines) + '\n'


def _running_proc(pid=1000):
    """A proc mock that reads as running until ``kill_task`` confirms it dead.

    Poll sequence: alive for the ``kill_task`` check and the tree-kill liveness gate,
    then dead for the post-kill confirmation loop.
    """
    proc = MagicMock()
    proc.pid = pid
    proc.poll.side_effect = [None, None, -1, -1, -1, -1]
    return proc


class TestStrayReapGate:
    """The ctime-gated kill decision — the recycling-safety core of BUG_0606."""

    def _run(self, tracker, task, proc, ctimes_responses):
        """Run the public ``kill_task`` with the CIM/taskkill subprocess seam faked.

        Returns ``(killed_pids, result)``: the PIDs killed by non-``/T`` ``taskkill``
        commands (kill-by-PID calls, excluding the root ``taskkill /F /T``) and the
        ``kill_task`` result text. The first liveness snapshot and the post-kill
        re-check pop distinct canned ``CreationDate`` snapshots from ``ctimes_responses``.
        """
        task.process = proc
        task.pid = proc.pid
        _setup_task(tracker, task)
        taskkill_calls = []
        queue = list(ctimes_responses)

        def mock_run(cmd, **kwargs):
            text = ' '.join(str(c) for c in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
            if 'taskkill' in text:
                if '/T' not in text:
                    taskkill_calls.append(cmd)
                return MagicMock(returncode=0, stdout='', stderr='')
            if 'powershell' in text:
                if 'ExpandProperty ProcessId' in text:
                    return MagicMock(returncode=0, stdout='', stderr='')  # alive check: none
                if 'CreationDate' in text and 'ParentProcessId' not in text:
                    return MagicMock(returncode=0,
                                     stdout=_ctimes_csv(queue.pop(0) if queue else {}),
                                     stderr='')
                # PPID-map / descendant closure: root 1000 under parent 4, no descendants.
                return MagicMock(returncode=0,
                                 stdout='"ProcessId","ParentProcessId"\n"1000","4"\n"4","0"\n',
                                 stderr='')
            return MagicMock(returncode=0, stdout='', stderr='')

        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch('subprocess.run', side_effect=mock_run), \
             patch.object(tracker_mod.time, 'sleep', return_value=None):
            result = tracker.kill_task('test_agent', task.tool_id)

        return {c[-1] for c in taskkill_calls}, result

    def test_alive_matching_ctime_is_killed(self):
        """(a) A stored PID still alive with the SAME creation time is a confirmed stray → killed."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {2000: ('CT-A', 'worker.exe')}

        killed, _result = self._run(tracker, task, _running_proc(),
                                    [{2000: ('CT-A', 'worker.exe')}, {}])

        assert killed == {'2000'}, f"Expected stray PID 2000 killed by PID, got {killed}"
        assert task.surviving_strays == [], 'No survivors expected after a successful reap'

    def test_recycled_pid_is_not_killed(self):
        """(b) A stored PID alive but with a DIFFERENT creation time is recycled → never killed."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {3000: ('CT-OLD', 'worker.exe')}

        # Same PID number, different start time → the original process exited and the PID
        # was reused by an unrelated process. Killing 3000 would be a false-kill.
        killed, _result = self._run(tracker, task, _running_proc(),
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

        killed, _result = self._run(tracker, task, _running_proc(),
                                    [{7000: ('', 'worker.exe')}])

        assert killed == set(), f"Ungatable (empty ctime) PID must NOT be killed, got {killed}"

    def test_gone_pid_is_skipped(self):
        """(c) A stored PID that is no longer alive is skipped (no kill, not a survivor)."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {4000: ('CT-A', 'worker.exe')}

        killed, _result = self._run(tracker, task, _running_proc(), [{}])

        assert killed == set(), f"Gone PID must be skipped, but taskkill issued: {killed}"
        assert task.surviving_strays == []

    def test_survivor_is_reported(self):
        """(d) A confirmed stray that survives the kill is collected for the agent-facing report."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {5000: ('CT-A', 'wbmch.exe')}

        # Alive+match → killed; re-check STILL alive with same ctime → survivor.
        killed, result = self._run(tracker, task, _running_proc(),
                                   [{5000: ('CT-A', 'wbmch.exe')},
                                    {5000: ('CT-A', 'wbmch.exe')}])

        assert '5000' in killed
        assert task.surviving_strays == ['PID 5000 (wbmch.exe)'], task.surviving_strays
        assert 'stray process(es) survived the tree-kill and auto-reap' in result
        assert 'PID 5000 (wbmch.exe)' in result

    def test_empty_tracked_set_issues_no_extra_kills(self):
        """Regression: with no early-captured PIDs the stray block is inert (no creation-time
        query, no extra kill) — the existing tree-kill path is unchanged."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')  # tracked_pids == {}
        proc = _running_proc()
        task.process = proc
        task.pid = proc.pid
        _setup_task(tracker, task)
        ctime_queries = []

        def mock_run(cmd, **kwargs):
            text = ' '.join(str(c) for c in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
            if 'powershell' in text and 'CreationDate' in text and 'ParentProcessId' not in text:
                ctime_queries.append(text)
            return MagicMock(returncode=0, stdout='', stderr='')

        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch('subprocess.run', side_effect=mock_run), \
             patch.object(tracker_mod.time, 'sleep', return_value=None):
            result = tracker.kill_task('test_agent', 1)

        assert ctime_queries == [], 'No stray capture when the early set is empty'
        assert 'killed' in result
        assert task.surviving_strays == []

    def test_posix_path_does_not_stray_reap(self):
        """POSIX reaps via killpg; the stray block (and its WMI queries) must not run.

        Off-Windows only: the killpg branch exists only there. ``ON_WINDOWS`` is patched
        False and ``getpgid``/``killpg`` are neutralised so the branch completes without
        touching real processes; the observable is the ``kill_task`` result and the
        absence of any creation-time query.
        """
        if os.name == 'nt':
            pytest.skip('killpg branch is POSIX-only; ON_WINDOWS gating is a static guard')
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.tracked_pids = {2000: ('CT-A', 'worker.exe')}
        proc = _running_proc()
        task.process = proc
        task.pid = proc.pid
        _setup_task(tracker, task)
        ctime_queries = []

        def mock_run(cmd, **kwargs):
            text = ' '.join(str(c) for c in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
            if 'CreationDate' in text:
                ctime_queries.append(text)
            return MagicMock(returncode=0, stdout='', stderr='')

        with patch.object(tracker_mod, 'ON_WINDOWS', False), \
             patch.object(tracker_mod.os, 'getpgid', return_value=1000, create=True), \
             patch.object(tracker_mod.os, 'killpg', return_value=None, create=True), \
             patch('subprocess.run', side_effect=mock_run), \
             patch.object(tracker_mod.time, 'sleep', return_value=None):
            result = tracker.kill_task('test_agent', 1)

        assert ctime_queries == []
        assert 'killed' in result
        assert task.surviving_strays == []


class TestSurvivorReport:
    """The agent-facing survivor line, threaded through the ``kill_task`` reply."""

    def test_kill_task_result_carries_strays(self):
        """``kill_task``'s synchronous __kill reply includes the survivor line."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        task.surviving_strays = ['PID 5000 (wbmch.exe)']
        _killed, result = TestStrayReapGate()._run(tracker, task, _running_proc(), [{}])
        assert 'stray process(es) survived the tree-kill and auto-reap' in result
        assert 'PID 5000 (wbmch.exe)' in result

    def test_kill_task_result_clean_when_no_strays(self):
        """A task with no survivors gets a plain killed reply — no stray line appended."""
        tracker = AsyncShellTracker(pool=None)
        task = AsyncShellTask(tool_id=1, agent_name='test_agent', command='x')
        _killed, result = TestStrayReapGate()._run(tracker, task, _running_proc(), [{}])
        assert 'killed' in result
        assert 'stray' not in result

    @pytest.mark.blackbox_exempt('JWB: _build_completion_message has no public caller short of the async poll loop; its returned text (user-facing) is the only observable')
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


class TestEarlyCapture:
    """The spawn-time capture seeds ``tracked_pids`` (the only handle on a later-detached stray)."""

    @pytest.mark.blackbox_exempt('JWB: no public API returns the captured dict; parse-tolerance pinned at helper boundary (kill-path observability already covered via public kill_task in TestStrayReapGate)')
    def test_early_capture_seeds_tracked_pids(self):
        tracker = AsyncShellTracker(pool=None)
        # Capture returns the worker that is still a visible descendant at spawn.
        csv = ('"ProcessId","ParentProcessId","CreationDate","Name"\n'
               '"1000","4","CT-R","cmd.exe"\n'
               '"6000","1000","CT-W","wbmch.exe"\n')

        def mock_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout=csv, stderr='')

        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch('subprocess.run', side_effect=mock_run):
            captured = tracker._get_windows_descendant_pids_ctimes(1000)
        assert captured == {6000: ('CT-W', 'wbmch.exe')}

    @pytest.mark.blackbox_exempt('JWB: no public API returns the captured dict; parse-tolerance pinned at helper boundary (kill-path observability already covered via public kill_task in TestStrayReapGate)')
    def test_helper_off_windows_returns_empty(self):
        tracker = AsyncShellTracker(pool=None)
        with patch.object(tracker_mod, 'ON_WINDOWS', False):
            assert tracker._get_windows_descendant_pids_ctimes(1000) == {}
            assert tracker._get_windows_pid_ctimes([1, 2]) == {}

    @pytest.mark.blackbox_exempt('JWB: no public API returns the captured dict; parse-tolerance pinned at helper boundary (kill-path observability already covered via public kill_task in TestStrayReapGate)')
    def test_closure_parsing_header_order_and_malformed_rows(self):
        """Header-order agnostic, tolerant of malformed rows (via the capture return)."""
        tracker = AsyncShellTracker(pool=None)
        csv = ('"Name","CreationDate","ParentProcessId","ProcessId"\n'
               '"cmd.exe","CT-R","4","1000"\n'
               '"worker.exe","CT-A","1000","2000"\n'
               '"malformed"\n')

        def mock_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout=csv, stderr='')

        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch('subprocess.run', side_effect=mock_run):
            assert tracker._get_windows_descendant_pids_ctimes(1000) == {2000: ('CT-A', 'worker.exe')}

    @pytest.mark.blackbox_exempt('JWB: no public API returns the captured dict; parse-tolerance pinned at helper boundary (kill-path observability already covered via public kill_task in TestStrayReapGate)')
    def test_subset_capture_needs_no_parent_column(self):
        """The per-PID snapshot keys by ProcessId and needs no ParentProcessId column."""
        tracker = AsyncShellTracker(pool=None)
        csv = ('"ProcessId","CreationDate","Name"\n"2000","CT-A","w.exe"\n')

        def mock_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout=csv, stderr='')

        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch('subprocess.run', side_effect=mock_run):
            assert tracker._get_windows_pid_ctimes([2000]) == {2000: ('CT-A', 'w.exe')}

    @pytest.mark.blackbox_exempt('JWB: no public API returns the captured dict; parse-tolerance pinned at helper boundary (kill-path observability already covered via public kill_task in TestStrayReapGate)')
    def test_closure_capture_without_parent_column_returns_empty(self):
        """Without ParentProcessId the closure walk cannot run and returns ``{}``."""
        tracker = AsyncShellTracker(pool=None)
        csv = '"ProcessId","CreationDate"\n"2000","CT-A"\n'

        def mock_run(cmd, **kwargs):
            return MagicMock(returncode=0, stdout=csv, stderr='')

        with patch.object(tracker_mod, 'ON_WINDOWS', True), \
             patch('subprocess.run', side_effect=mock_run):
            assert tracker._get_windows_descendant_pids_ctimes(1000) == {}
