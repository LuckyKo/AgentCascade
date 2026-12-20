"""BUG_0663: a healthy external backend must survive the sync completion-reap sweep.

Root cause: the sync WMIC descendant sweep in
``ShellMixin._terminate_process_tree_windows`` trusts the Windows
``ParentProcessId`` map recursively with no creation-time gate. A stale/reused
PPID value can report a long-lived EXTERNAL process (the LLM backend in the live
incident) as a child of a dead command wrapper, so the normal-completion reap
(``expect_root_exited=True``) taskkills it.

The fix is a creation-time gate: a discovered PID is killed only if its
``Win32_Process.CreationDate`` falls inside the command's lifetime window
``[exec_start − slack, now]``. A process older than the command launch is spared
regardless of what PPID claims.

Test strategy:
- The **load-bearing** tests are the ``subprocess.run``-mocked ones that drive
  ``_terminate_process_tree_windows`` directly on the ``expect_root_exited=True``
  (WMIC-sweep) path with an injected WMIC map placing a pre-launch "external
  service" PID under the wrapper cursor. They assert the service is spared + the
  command's own in-window child is reaped + the skip marker fires. These run on
  any OS because every OS call (WMIC child scan, CreationDate query, taskkill)
  is intercepted — no real process churn. They FAIL if the gate is removed.
- Helper unit tests pin the window/fail-safe decision logic (cross-platform).
- One real-process Windows test (``@pytest.mark.serial``) exercises the real WMIC
  sweep end-to-end via ``execute_shell_command``: it proves the gate does NOT
  stop the command's own detached grandchild from being reaped (no BUG_0384/0385
  regression) while an unrelated service survives.
"""

import logging
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.operation_manager import OperationManager
from agent_cascade.shell_utils import (
    killable_descendants_by_creation_time,
    parse_wmic_creation_date,
    query_windows_pid_creation_times,
)

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def wmic_ts(epoch: float) -> str:
    """Render a unix epoch as a WMIC ``CreationDate`` (UTC offset +000)."""
    dt = datetime.fromtimestamp(epoch, timezone.utc)
    return dt.strftime('%Y%m%d%H%M%S.000000') + '+000'


def _fake_run_factory(root_pid, child_map, ctime_table, killed_calls):
    """A ``subprocess.run`` stand-in that answers every WMIC/taskkill call.

    Routes by command signature:
      - ``taskkill ...``            → records the kill, returns success
      - ``... where 'ProcessId=N OR ...' get CreationDate,ProcessId`` → the
        CreationDate table in REAL wmic shape (header ``CreationDate ProcessId``,
        date-first data rows, blank-line padded)
      - ``... where ParentProcessId=<c> get ProcessId`` → children of cursor ``c``
      - ``... where ProcessId=<c> get ParentProcessId`` → ancestor walk, empty
    """
    def fake_run(cmd, *a, **k):
        s = ' '.join(str(x) for x in cmd)
        res = MagicMock()
        res.stderr = ''
        if 'taskkill' in s:
            killed_calls.append(' '.join(str(x) for x in cmd))
            res.returncode = 0
            res.stdout = ''
            return res
        if 'CreationDate' in s:
            # Real wmic query form: where 'ProcessId=N OR ProcessId=M' get
            # CreationDate,ProcessId. Extract the requested pids from the OR-equality
            # clause (ParentProcessId= would not match here, but the CreationDate
            # branch is checked first and only the gate query carries 'CreationDate').
            ids = [int(x) for x in re.findall(r'ProcessId=(\d+)', s)]
            # REAL wmic header is "CreationDate  ProcessId" (fixed order) and it pads
            # rows with blank lines; the production parser locates columns by header
            # name, so mimic that exact shape.
            lines = ['CreationDate               ProcessId']
            for pid in ids:
                if pid in ctime_table:
                    lines.append(f'{ctime_table[pid]}  {pid}')
            res.returncode = 0
            res.stdout = '\n\n'.join(lines)
            return res
        cursor_match = re.search(r'ParentProcessId=(\d+)', s)
        if cursor_match:
            cursor = int(cursor_match.group(1))
            lines = ['ProcessId'] + [str(p) for p in child_map.get(cursor, [])]
            res.returncode = 0
            res.stdout = '\n'.join(lines)
            return res
        # _get_parent_pid_windows ancestor walk: yield no usable parent so the
        # protected set reduces to {os.getpid(), root_pid}.
        res.returncode = 0
        res.stdout = 'ParentProcessId\n'
        return res

    return fake_run


SERVICE_PID = 53480   # long-lived "external backend" — pre-launch, spurious child of cursor
CMD_CHILD_PID = 20001  # command-spawned, in-window — must stay killable (BUG_0385)
UNRESOLVABLE_PID = 30002  # reported as a child but no CreationDate row (rule b)
TREE_ROOT = 12345     # the (dead) command wrapper PID the sweep is anchored on


def _child_map():
    """Both PIDs report the wrapper as parent — the injected 'tree jump'."""
    return {TREE_ROOT: [SERVICE_PID, CMD_CHILD_PID]}


def _make_om():
    """Minimal OperationManager instance — only ``self`` dispatch is used."""
    return OperationManager.__new__(OperationManager)


@pytest.mark.skipif(os.name != 'nt', reason='wmic is Windows-only')
def test_query_windows_pid_creation_times_real_substrate():
    """Real, UNMOCKED wmic round-trip. This single assertion is what would have
    caught the invalid-WQL query and the inverted column-parse blockers: a
    fabricated fake can only validate itself, never the actual WMIC argv + output
    parsing. Runs (not skips) on any Windows CI host.
    """
    our_pid = os.getpid()
    # PID 4 (the System process) is always present on Windows.
    ctimes = query_windows_pid_creation_times([our_pid, 4])
    assert ctimes is not None, 'real wmic query must not fail open on a working host'
    assert ctimes, 'real wmic query returned an empty table for live pids'
    assert our_pid in ctimes, f'own pid {our_pid} missing from real CreationDate table'
    ts = ctimes[our_pid]
    assert isinstance(ts, float), f'creation time for {our_pid} is not a float: {ts!r}'
    # We launched just now: the delta must be a small positive number.
    delta = time.time() - ts
    assert 0.0 < delta < 3600.0, f'implausible creation-time delta: {delta}'


# ─────────────────────────────────────────────────────────────────────────────
# Load-bearing: the sync WMIC sweep gate (drives the real kill path, mocked OS)
# ─────────────────────────────────────────────────────────────────────────────


def test_sweep_skips_preexisting_external_pid(caplog):
    """The decisive guard: a pre-launch external PID reported under the wrapper is
    spared, while the command's own in-window child is still reaped.

    Fails if the creation-time gate is removed (the service would be taskkilled).
    """
    caplog.set_level(logging.DEBUG)
    om = _make_om()
    exec_start = time.time()
    # Service predates exec_start by ~3h (the incident's autoloader server);
    # the command child was created just after launch.
    ctime_table = {SERVICE_PID: wmic_ts(exec_start - 3600),
                   CMD_CHILD_PID: wmic_ts(exec_start + 0.05)}
    killed = []
    fake_run = _fake_run_factory(TREE_ROOT, _child_map(), ctime_table, killed)
    with patch('subprocess.run', side_effect=fake_run):
        om._terminate_process_tree_windows(TREE_ROOT, expect_root_exited=True,
                                           exec_start=exec_start)

    killed_pids = {int(re.search(r'PID (\d+)', s).group(1)) for s in killed if re.search(r'PID (\d+)', s)}
    assert CMD_CHILD_PID in killed_pids, (
        f'in-window command child {CMD_CHILD_PID} was NOT reaped — BUG_0385 regression')
    assert SERVICE_PID not in killed_pids, (
        f'pre-launch external service {SERVICE_PID} was killed — creation-time gate not applied')
    skipped_lines = [r.message for r in caplog.records
                     if 'creation-time gate' in r.message and f'PID {SERVICE_PID}' in r.message]
    assert skipped_lines, (
        'expected a [ProcessKill] WMIC sweep creation-time-gate skip marker for the service PID')
    assert 'predates command launch' in skipped_lines[0]


def test_sweep_without_exec_start_is_ungated():
    """Default (``exec_start=None``) preserves current behavior: no gate, the
    reported child is killed. Guards that the gate is opt-in and the load-bearing
    test above distinguishes gated from ungated, not just a fixed PID quirk."""
    om = _make_om()
    exec_start = time.time()
    ctime_table = {SERVICE_PID: wmic_ts(exec_start - 3600),
                   CMD_CHILD_PID: wmic_ts(exec_start + 0.05)}
    killed = []
    fake_run = _fake_run_factory(TREE_ROOT, _child_map(), ctime_table, killed)
    with patch('subprocess.run', side_effect=fake_run):
        om._terminate_process_tree_windows(TREE_ROOT, expect_root_exited=True,
                                           exec_start=None)
    killed_pids = {int(re.search(r'PID (\d+)', s).group(1)) for s in killed if re.search(r'PID (\d+)', s)}
    assert SERVICE_PID in killed_pids, 'ungated default must kill everything the sweep finds'
    assert CMD_CHILD_PID in killed_pids


def test_sweep_spares_unresolvable_creation_time(caplog):
    """Rule (b): a reported child with no resolvable CreationDate is treated as
    ungatatable and skipped (never 'unknown = kill').

    Also covers the co-existence of both skip reasons (predates + unresolvable)
    alongside a killable in-window child, so the three-way decision is exercised
    in one pass.
    """
    caplog.set_level(logging.DEBUG)
    om = _make_om()
    exec_start = time.time()
    # UNRESOLVABLE_PID is deliberately absent from the table (no CreationDate row);
    # SERVICE_PID predates launch; CMD_CHILD_PID is in-window (killable).
    ctime_table = {SERVICE_PID: wmic_ts(exec_start - 3600),
                   CMD_CHILD_PID: wmic_ts(exec_start + 0.05)}
    child_map = {TREE_ROOT: [SERVICE_PID, CMD_CHILD_PID, UNRESOLVABLE_PID]}
    killed = []
    fake_run = _fake_run_factory(TREE_ROOT, child_map, ctime_table, killed)
    with patch('subprocess.run', side_effect=fake_run):
        om._terminate_process_tree_windows(TREE_ROOT, expect_root_exited=True,
                                           exec_start=exec_start)
    killed_pids = {int(re.search(r'PID (\d+)', s).group(1)) for s in killed if re.search(r'PID (\d+)', s)}
    assert CMD_CHILD_PID in killed_pids
    assert UNRESOLVABLE_PID not in killed_pids, (
        'unresolvable-ctime PID was killed — must fail safe to SKIP (never unknown=kill)')
    assert SERVICE_PID not in killed_pids
    assert any('unresolvable creation time' in r.message and f'PID {UNRESOLVABLE_PID}' in r.message
               for r in caplog.records)
    assert any('predates command launch' in r.message and f'PID {SERVICE_PID}' in r.message
               for r in caplog.records)


def test_sweep_fail_open_on_query_failure():
    """Rule (a): if the CreationDate query is wholly unusable, the sweep fails OPEN
    (keeps killing everything it found) so a broken query never under-reaps the
    command's real descendants. Modeled by an empty CreationDate table."""
    om = _make_om()
    exec_start = time.time()
    ctime_table = {}  # query returns no rows -> rule (a) fail-open
    killed = []
    fake_run = _fake_run_factory(TREE_ROOT, _child_map(), ctime_table, killed)
    with patch('subprocess.run', side_effect=fake_run):
        om._terminate_process_tree_windows(TREE_ROOT, expect_root_exited=True,
                                           exec_start=exec_start)
    killed_pids = {int(re.search(r'PID (\d+)', s).group(1)) for s in killed if re.search(r'PID (\d+)', s)}
    assert SERVICE_PID in killed_pids and CMD_CHILD_PID in killed_pids, \
        'total query failure must fail open (ungated), never under-reap'


# ─────────────────────────────────────────────────────────────────────────────
# Shared-helper unit tests (cross-platform; decision logic only)
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize('raw', [
    '20261220072637.950000+060',   # with offset
    '20261220072637.000000+000',   # zero offset
    '20261220031347.327155+120',   # live host sample (UTC-minutes offset, not HHMM)
    '20261220072637',              # no fraction, no offset
])
def test_parse_wmic_creation_date_accepts(raw):
    ts = parse_wmic_creation_date(raw)
    assert ts is not None and ts > 0


def test_parse_wmic_creation_date_exact_epoch_offset():
    """Pin the offset semantics: it is UTC MINUTES (not HHMM). '19700101013000+060'
    is 01:30 local at UTC+60min = 00:30 UTC = epoch 1800.0. A misread as HHMM/other
    would shift every window bound and is the one gate input no other test pins."""
    assert parse_wmic_creation_date('19700101013000+060') == 1800.0
    assert parse_wmic_creation_date('19700101003000+000') == 1800.0
    assert parse_wmic_creation_date('19700101003000-000') == 1800.0


@pytest.mark.parametrize('raw', ['', '   ', 'not-a-date', '20261320072637', None])
def test_parse_wmic_creation_date_rejects(raw):
    assert parse_wmic_creation_date(raw) is None


def test_gate_window_and_unresolvable_decision():
    now = time.time()

    def q(pids):
        return {53480: now - 3600, 20001: now + 0.05, 30002: None}

    killable, skipped = killable_descendants_by_creation_time(
        {53480, 20001, 30002}, now, query_func=q)
    assert killable == {20001}
    assert skipped[53480] == 'predates command launch'
    assert skipped[30002] == 'unresolvable creation time'


def test_gate_slack_keeps_just_after_launch_killable():
    """A child created slightly before exec_start (within slack) is command-spawned."""
    now = time.time()

    def q(pids):
        return {20001: now - 1.0}  # 1s before exec_start, within 2s slack

    killable, skipped = killable_descendants_by_creation_time(
        {20001}, now, slack_s=2.0, query_func=q)
    assert killable == {20001}
    assert skipped == {}


def test_gate_fail_open_on_query_none():
    now = time.time()
    killable, skipped = killable_descendants_by_creation_time(
        {53480, 20001}, now, query_func=lambda pids: None)
    assert killable == {53480, 20001}  # gate not applied
    assert skipped == {}


def test_gate_fail_open_on_empty_result():
    now = time.time()
    killable, skipped = killable_descendants_by_creation_time(
        {53480}, now, query_func=lambda pids: {})
    assert killable == {53480}  # rule (a): empty result -> do not gate
    assert skipped == {}


def test_gate_empty_candidates():
    killable, skipped = killable_descendants_by_creation_time(
        set(), time.time(), query_func=lambda pids: {9: 0.0})
    assert killable == set() and skipped == {}


# ─────────────────────────────────────────────────────────────────────────────
# Real-process Windows integration (no-regression on the live WMIC sweep)
# ─────────────────────────────────────────────────────────────────────────────


class _NoStopPool:
    stopped = False
    _run_generation = 1

    def register_foreground_process(self, *a, **k):
        pass

    def unregister_foreground_process(self, *a, **k):
        pass


def _make_real_om(monkeypatch):
    """OperationManager wired for a REAL subprocess run (mirrors test_bug0384)."""
    from agent_cascade.operation_manager.shell import ShellMixin
    om = OperationManager.__new__(OperationManager)
    om.base_dir = os.getcwd()
    om.agent_pool = _NoStopPool()
    monkeypatch.setattr(
        ShellMixin, 'evaluate_shell_command_safety', lambda self, *a, **k: (True, []))
    monkeypatch.setattr(
        'agent_cascade.utils.tool_path_resolver.resolve_tool_path',
        lambda *a, **k: os.getcwd())
    return om


def _pid_alive(pid):
    if pid <= 0:
        return False
    try:
        res = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/NH'],
                             capture_output=True, text=True, timeout=10)
    except Exception:
        return False
    out = res.stdout.strip()
    return (str(pid) in out) and ('no tasks' not in out.lower())


@pytest.mark.serial
@pytest.mark.skipif(os.name != 'nt', reason='real Windows WMIC completion-reap path')
def test_real_completion_reap_spares_service_reaps_command_child(tmp_path, monkeypatch):
    """On Windows, drive the real execute_shell_command completion reap.

    - A detached long-lived 'service' (parent = this test process, NOT a child of
      the command) starts BEFORE the command runs.
    - The command spawns a real detached grandchild then exits cleanly, so the
      completion reap (expect_root_exited=True, gate enabled) runs the WMIC sweep.

    Coverage caveat (important, do not mistake this for gate coverage): the service
    is launched with CREATE_NEW_CONSOLE, so it is a genuine process-tree SIBLING of
    the command — the real WMIC ``ParentProcessId`` sweep never reports it under the
    command wrapper. It therefore survives whether the creation-time gate works or
    is inert, so this test can ONLY prove the no-under-reap invariant (BUG_0384/0385:
    the command's own in-window grandchild is still reaped) via the real WMIC path.
    A real PPID "tree jump" onto the wrapper cannot be fabricated for a live process,
    so the gate-spares-external logic is covered by the MOCKED sweep tests; the real
    WMIC argv/parse is covered by ``test_query_windows_pid_creation_times_real_substrate``.

    NOTE: ``@pytest.mark.serial`` is excluded by the default pytest.ini addopts, so
    this test is DESELECTED in the normal CI run — it is a manual/local real-path
    smoke check, not part of the automated gate proof.
    """
    # 1) long-lived service with its own launcher parent (predates the command).
    svc = subprocess.Popen(
        ['python', '-c', 'import time; time.sleep(180)'],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )
    service_pid = svc.pid
    time.sleep(1.5)
    assert _pid_alive(service_pid), 'service failed to start'

    # 2) blocking command that detaches a real grandchild then exits cleanly.
    pid_file = str(tmp_path / 'child.pid')
    script = tmp_path / 'spawn.ps1'
    script.write_text(
        "$p = Start-Process -PassThru python -ArgumentList '-c','import time;time.sleep(180)'; "
        "$p.Id | Out-File -Encoding ascii '" + pid_file + "'\n")
    command = (f'powershell -NoProfile -ExecutionPolicy Bypass -File "{script}"')

    om = _make_real_om(monkeypatch)
    child_pid = -1
    try:
        om.execute_shell_command(
            command=command, justification='bug0663 service survival', agent_name='bug0663',
            timeout=30)
        for _ in range(50):
            try:
                val = open(pid_file).read().strip()
                if val.isdigit():
                    child_pid = int(val)
                    break
            except FileNotFoundError:
                pass
            time.sleep(0.1)
        assert _pid_alive(service_pid), (
            f'external service {service_pid} was killed by the command completion reap')
        assert child_pid > 0, (
            'spawn script never wrote pid file — harness broken, cannot assert under-reap')
        deadline = time.time() + 6.0
        while time.time() < deadline and _pid_alive(child_pid):
            time.sleep(0.2)
        assert not _pid_alive(child_pid), (
            f'command grandchild {child_pid} survived the gated reap — under-kill regression')
    finally:
        for pid in (service_pid, child_pid):
            if pid > 0:
                try:
                    subprocess.run(['taskkill', '/F', '/PID', str(pid)],
                                   capture_output=True, timeout=5)
                except Exception:
                    pass
