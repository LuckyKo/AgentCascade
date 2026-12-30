"""Durable job registry: spawn records, boot kill sweep, default-off."""

import json
import os
import subprocess
import sys
import time

import pytest

from agent_cascade.async_shell_pkg import job_registry
from agent_cascade.async_shell_pkg.tracker import AsyncShellTracker


class _Pool:
    def __init__(self, enabled):
        self._enable_async_shell_durable_registry = enabled


def _wait(pred, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


def _alive(tracker, pid):
    if not pid:
        return False
    if os.name == 'nt':
        return pid in tracker._check_windows_pids_alive([pid])
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_quiet(tracker, pid):
    if pid and _alive(tracker, pid):
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/F', '/PID', str(pid)],
                               capture_output=True, timeout=5)
            else:
                os.kill(pid, 9)
        except Exception:
            pass


@pytest.mark.skipif(os.name != 'nt', reason='Windows process-tree kill sweep')
def test_boot_sweep_kills_live_matching_orphan(tmp_path):
    marker = tmp_path / 'marker.txt'
    script = tmp_path / 'sleeper.py'
    script.write_text(
        f"import pathlib, time\n"
        f"pathlib.Path(r'{marker}').write_text('alive')\n"
        f"time.sleep(60)\n", encoding='utf-8')
    pool = _Pool(True)
    tracker = AsyncShellTracker(pool=pool)
    tracker._job_registry_dir = str(tmp_path)
    pid = None
    try:
        tool_id, pid, *_ = tracker.launch(
            agent_name='reg_agent', command=f'"{sys.executable}" "{script}"',
            timeout=60, durable=True)
        assert _wait(lambda: marker.exists()), 'shell did not write marker'
        reg = tmp_path / 'async_shell_jobs' / 'reg_agent.jsonl'
        assert _wait(lambda: reg.exists() and reg.read_text(encoding='utf-8').strip()), \
            'no registry record written at spawn'
        rec = json.loads(reg.read_text(encoding='utf-8').strip().splitlines()[-1])
        assert rec['pid'] == pid and rec['creation_time']
        assert rec['agent'] == 'reg_agent' and rec['tool_id'] == tool_id
        assert rec['timeout'] == 60 and 'command' in rec and 'started_at' in rec

        # Simulate a crash: abandon tracker 1 (no atexit, no kill), boot a fresh one.
        tracker2 = AsyncShellTracker(pool=pool)
        tracker2._job_registry_dir = str(tmp_path)
        tracker2._start_job_sweep()
        assert tracker2._sweep_thread is not None
        tracker2._sweep_thread.join(timeout=15)
        assert not _alive(tracker2, pid), 'boot sweep did not kill the orphan'
        assert not reg.exists(), 'sweep did not reap the registry record'
    finally:
        _kill_quiet(tracker, pid)
        try:
            tracker.kill_task('reg_agent', 1)
        except Exception:
            pass


@pytest.mark.skipif(os.name != 'nt', reason='Windows fingerprint query')
def test_stale_fingerprint_record_dropped_without_kill(tmp_path):
    pool = _Pool(True)
    tracker = AsyncShellTracker(pool=pool)
    tracker._job_registry_dir = str(tmp_path)
    reg = tmp_path / 'async_shell_jobs' / 'stale_agent.jsonl'
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({
        'pid': os.getpid(), 'pgid': os.getpid(), 'creation_time': 'bogus-1999',
        'agent': 'stale_agent', 'tool_id': 1, 'command': 'x',
        'output_file': None, 'started_at': 0.0, 'timeout': 60,
    }) + '\n', encoding='utf-8')
    assert tracker.sweep_orphans() == 0
    assert not reg.exists(), 'stale record was not reaped'
    # This test process is still alive: the mismatched record was not killed.


def test_default_off_writes_no_registry(tmp_path):
    pool = _Pool(False)
    tracker = AsyncShellTracker(pool=pool)
    tracker._job_registry_dir = str(tmp_path)
    tool_id, pid, *_ = tracker.launch(
        agent_name='off_agent', command='echo durable-off', timeout=10)
    assert _wait(lambda: not (tmp_path / 'async_shell_jobs').exists(), timeout=2.0) or \
        not (tmp_path / 'async_shell_jobs').exists()
    assert not (tmp_path / 'async_shell_jobs').exists()
    _kill_quiet(tracker, pid)


def test_magicmock_pool_does_not_enable_gate():
    from unittest.mock import MagicMock
    assert AsyncShellTracker(pool=MagicMock())._durable_enabled() is False


def test_registry_sweep_unit(tmp_path):
    killed = []
    path = job_registry.registry_path(tmp_path, 'unit_agent')
    path.parent.mkdir(parents=True)
    for pid, ctime in ((111, 't1'), (222, 't2'), (333, 't3')):
        job_registry.append_record(tmp_path, {
            'pid': pid, 'pgid': pid, 'creation_time': ctime, 'agent': 'unit_agent',
            'tool_id': pid, 'command': 'x', 'output_file': None,
            'started_at': 0.0, 'timeout': 10,
        })
    live = {111: 't1', 222: 'OTHER'}  # 333 dead; 222 recycled
    n = job_registry.sweep(tmp_path, fingerprint_of=lambda p: live.get(p),
                           kill=lambda r: killed.append(r['pid']))
    assert n == 1 and killed == [111]
    assert not path.exists(), 'all records reaped (killed, recycled, dead)'
