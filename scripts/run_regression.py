"""Standard test runner: run pytest and save a SHA-stamped log of the run.

Usage:
    python scripts/run_regression.py [--keep N] [--] [pytest args...]

With no pytest args this is the basic run (the ``pytest.ini`` addopts
apply as usual). All arguments are forwarded verbatim to
``python -m pytest``, except the wrapper's own ``--keep N`` / ``--keep=N``
flag, which is parsed only before an optional ``--`` separator (so a
pytest ``--keep`` after ``--`` would pass through untouched). ``-h`` /
``--help`` (before ``--``) prints this help and exits 0 without running
pytest.

Every run writes a log to ``<repo-root-parent>/AgentWorkspace/logs/
regression/<YYYYMMDD_HHMMSS>_<short-sha>.log`` (the repo root is the
parent of ``scripts/``), containing a header (timestamp, git HEAD SHA,
dirty-tree flag, exact command), pytest's stdout/stderr teed to both
the console and the file, and a trailer (exit code, wall-clock seconds).
The wrapper exits with pytest's exit code. After each run, logs matching
the wrapper's own naming pattern are pruned to the newest ``--keep``
(default 20); other files in the directory are never touched.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_KEEP = 20
LOG_PATTERN = re.compile(r'^\d{8}_\d{6}_([0-9a-f]{7,40}|unknown)(-\d+)?\.log$')


def resolve_repo_root(script_path: Path | None = None) -> Path:
    """Repo root is the parent of ``scripts/`` (the directory of this file)."""
    return (script_path or Path(__file__)).resolve().parent.parent


def resolve_log_dir(repo_root: Path) -> Path:
    """Sibling workspace log dir, resolved from the repo root's parent."""
    return repo_root.resolve().parent / 'AgentWorkspace' / 'logs' / 'regression'


def _default_run_git(args: list[str], cwd: Path) -> tuple[int, str]:
    result = subprocess.run(
        args, cwd=cwd, capture_output=True, text=True, check=False
    )
    return result.returncode, result.stdout


def git_info(repo_root: Path, run_git=None) -> dict[str, str]:
    """Return ``{"sha": full, "short_sha": short, "dirty": ...}``.

    Fail-soft: any git absence/error yields ``sha=unknown`` /
    ``dirty=unknown`` so the run still proceeds.
    """
    run = run_git or _default_run_git
    try:
        rc, out = run(['git', 'rev-parse', 'HEAD'], repo_root)
        sha = out.strip() if rc == 0 and out.strip() else 'unknown'
    except Exception:
        sha = 'unknown'
    try:
        rc, out = run(['git', 'status', '--porcelain'], repo_root)
        dirty = 'unknown' if rc != 0 else ('True' if out.strip() else 'False')
    except Exception:
        dirty = 'unknown'
    return {
        'sha': sha,
        'short_sha': sha[:8] if sha != 'unknown' else 'unknown',
        'dirty': dirty,
    }


def build_header(
    *,
    now: datetime,
    info: dict[str, str],
    command: list[str],
    repo_root: Path,
    log_path: Path,
) -> str:
    lines = [
        '=== regression run ===',
        f"timestamp: {now.isoformat()}",
        f"git_head: {info['sha']}",
        f"git_head_short: {info['short_sha']}",
        f"dirty: {info['dirty']}",
        f"repo_root: {repo_root}",
        f"log_file: {log_path}",
        f"command: {' '.join(command)}",
        '--- pytest output ---',
    ]
    return '\n'.join(lines) + '\n'


def unique_log_path(log_dir: Path, now: datetime, short_sha: str) -> Path:
    """``<YYYYMMDD_HHMMSS>_<short-sha>.log``, suffixing -2, -3... on collision."""
    base = f"{now.strftime('%Y%m%d_%H%M%S')}_{short_sha}"
    candidate = log_dir / f"{base}.log"
    suffix = 2
    while candidate.exists():
        candidate = log_dir / f"{base}-{suffix}.log"
        suffix += 1
    return candidate


def prune_logs(log_dir: Path, keep: int) -> list[Path]:
    """Delete oldest wrapper-pattern logs beyond ``keep`` newest; return deleted."""
    if keep < 0:
        raise ValueError(f"keep must be >= 0, got {keep}")
    if not log_dir.is_dir():
        return []
    matches = sorted(
        (p for p in log_dir.iterdir() if p.is_file() and LOG_PATTERN.match(p.name)),
        key=lambda p: p.name,
    )
    excess = matches[: max(0, len(matches) - keep)]
    for path in excess:
        path.unlink()
    return excess


def parse_args(argv: list[str]) -> tuple[int, list[str], bool]:
    """Return ``(keep, pytest_args, help_requested)``.

    ``--keep``/``--keep=N`` and ``-h``/``--help`` are consumed only
    before an optional ``--``; everything else (before or after ``--``)
    is forwarded to pytest verbatim, in order.
    """
    keep = DEFAULT_KEEP
    pytest_args: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == '--':
            pytest_args.extend(argv[i + 1:])
            break
        if arg in ('-h', '--help'):
            return keep, pytest_args, True
        if arg == '--keep':
            if i + 1 >= len(argv):
                raise ValueError('--keep requires a value')
            try:
                keep = int(argv[i + 1])
            except ValueError:
                raise ValueError(f"--keep requires an integer, got {argv[i + 1]!r}") from None
            if keep < 0:
                raise ValueError(f"--keep must be >= 0, got {keep}")
            i += 2
            continue
        if arg.startswith('--keep='):
            try:
                keep = int(arg.split('=', 1)[1])
            except ValueError:
                raise ValueError(f"--keep requires an integer, got {arg!r}") from None
            if keep < 0:
                raise ValueError(f"--keep must be >= 0, got {keep}")
            i += 1
            continue
        pytest_args.append(arg)
        i += 1
    return keep, pytest_args, False


def _tee_run(command: list[str], log_handle) -> int:
    """Run ``command`` streaming stdout+stderr to console and log, flush per line."""
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        log_handle.write(line)
        log_handle.flush()
    return proc.wait()


def main(
    argv: list[str] | None = None,
    *,
    repo_root: Path | None = None,
    log_dir: Path | None = None,
    run_git=None,
) -> int:
    try:
        keep, pytest_args, help_requested = parse_args(sys.argv[1:] if argv is None else argv)
    except ValueError as exc:
        print(f"run_regression: {exc}", file=sys.stderr)
        return 2
    if help_requested:
        print(__doc__)
        return 0

    root = repo_root or resolve_repo_root()
    logs_dir = log_dir or resolve_log_dir(root)
    logs_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc)
    info = git_info(root, run_git=run_git)
    log_path = unique_log_path(logs_dir, now, info['short_sha'])
    command = [sys.executable, '-m', 'pytest', *pytest_args]

    started = time.monotonic()
    with log_path.open('w', encoding='utf-8') as log_handle:
        log_handle.write(build_header(now=now, info=info, command=command,
                                      repo_root=root, log_path=log_path))
        log_handle.flush()
        try:
            exit_code = _tee_run(command, log_handle)
        except OSError as exc:
            print(f"run_regression: failed to start pytest: {exc}", file=sys.stderr)
            exit_code = 1
        elapsed = time.monotonic() - started
        log_handle.write(
            f"--- pytest output end ---\nexit_code: {exit_code}\n"
            f"wall_clock_seconds: {elapsed:.2f}\n"
        )
    prune_logs(logs_dir, keep)
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
