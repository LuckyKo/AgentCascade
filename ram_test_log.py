"""Pytest plugin: log test name + free RAM after each test.

Usage: python -m pytest tests/ -n 7 -p ram_test_log --tb=no -q
Output: logs/ram_test_log.csv (t_sec, free_ram_mb, test_name)
"""
import csv
import os
import subprocess
import time

_t0 = time.time()
_log_path = os.path.join('logs', 'ram_test_log.csv')


def _free_ram_mb() -> int:
    try:
        r = subprocess.run(
            ['powershell', '-NoProfile', '-Command',
             '[math]::Floor((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory/1024)'],
            capture_output=True, text=True, timeout=8,
        )
        return int(r.stdout.strip())
    except (ValueError, OSError, subprocess.SubprocessError):
        return -1


def pytest_runtest_logreport(report):
    if report.when != 'call':
        return
    # Only log from the main worker (gw0) to avoid 7x duplicate lines
    import os as _os
    if _os.environ.get('PYTEST_XDIST_WORKER', '').startswith('gw') and not _os.environ.get('PYTEST_XDIST_WORKER').startswith('gw0'):
        return
    ram = _free_ram_mb()
    t = time.time() - _t0
    os.makedirs('logs', exist_ok=True)
    with open(_log_path, 'a', newline='') as f:
        w = csv.writer(f)
        if t < 1:  # first write: header
            w.writerow(['t_sec', 'free_ram_mb', 'test_name'])
        w.writerow([f'{t:.0f}', ram, report.nodeid])
