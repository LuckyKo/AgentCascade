"""Durable background-shell job registry (kill-only crash recovery).

One append-only JSONL record per background shell, written at spawn, so a
fresh tracker after a hard crash can identify its own orphaned shells and
kill them. No re-adoption: a record only ever proves ownership (live PID +
matching creation-time fingerprint); it never resurrects a task.

The module is deliberately I/O- and kill-agnostic: fingerprint probing and
killing are injected callables supplied by the tracker, which owns the
existing Windows creation-time queries and the guarded tree-kill path.
Every failure here is best-effort and logged, never raised into a spawn or
a boot.
"""

import json
import os
import re
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional

from agent_cascade.log import logger

_LOCKS: Dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def sanitize_instance(name: str) -> str:
    """Filesystem-safe registry file stem for an agent/instance name."""
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', str(name or 'unknown')) or 'unknown'


def registry_path(base_dir, instance: str) -> Path:
    """``<base_dir>/async_shell_jobs/<instance>.jsonl``."""
    return Path(base_dir) / 'async_shell_jobs' / f'{sanitize_instance(instance)}.jsonl'


def append_record(base_dir, record: dict) -> Optional[Path]:
    """Append one JSON record; return the path, or None on any failure.

    Registry failure must never break a shell spawn, so every error is
    swallowed (logged at debug) and reported via the None return.
    """
    try:
        path = registry_path(base_dir, record.get('agent', 'unknown'))
        with _lock_for(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a', encoding='utf-8') as f:
                f.write(json.dumps(record, default=str) + '\n')
        return path
    except Exception as e:  # best-effort: spawn proceeds regardless
        logger.debug(f'[AsyncShell] Durable registry append failed: {e}')
        return None


def read_records(path: Path) -> List[dict]:
    """Parse a registry file, skipping malformed lines. Missing file -> []."""
    records: List[dict] = []
    try:
        with path.open('r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and isinstance(rec.get('pid'), int):
                    records.append(rec)
    except FileNotFoundError:
        return []
    except Exception as e:
        logger.debug(f'[AsyncShell] Durable registry read failed for {path}: {e}')
    return records


def _rewrite(path: Path, records: List[dict]) -> None:
    """Replace a registry file with exactly ``records`` (atomic via rename)."""
    with _lock_for(path):
        if not records:
            try:
                path.unlink(missing_ok=True)
            except Exception as e:
                logger.debug(f'[AsyncShell] Durable registry reap failed for {path}: {e}')
            return
        tmp = path.with_suffix('.jsonl.tmp')
        with tmp.open('w', encoding='utf-8') as f:
            for rec in records:
                f.write(json.dumps(rec, default=str) + '\n')
        os.replace(tmp, path)


def sweep(base_dir, *, fingerprint_of: Callable[[int], Optional[str]],
          kill: Callable[[dict], None]) -> int:
    """Kill fingerprint-matching orphans in every registry file under ``base_dir``.

    ``fingerprint_of(pid)`` returns the live creation-time fingerprint, or
    None when the PID is dead/unanswerable. ``kill(record)`` kills the tree
    for a verified record. Every record is reaped (dead, mismatched, or
    killed) so the sweep is idempotent; a record whose kill raises is kept
    for the next boot. Returns the number of records killed.
    """
    killed = 0
    try:
        files = sorted((Path(base_dir) / 'async_shell_jobs').glob('*.jsonl'))
    except Exception as e:
        logger.debug(f'[AsyncShell] Durable registry sweep list failed: {e}')
        return 0
    for path in files:
        try:
            keep: List[dict] = []
            for rec in read_records(path):
                pid = rec['pid']
                try:
                    live = fingerprint_of(pid)
                except Exception as e:
                    logger.debug(f'[AsyncShell] Registry fingerprint probe failed '
                                 f'for pid={pid}: {e}')
                    live = None
                stored = rec.get('creation_time') or ''
                if live is not None and stored and live == stored:
                    try:
                        kill(rec)
                        killed += 1
                    except Exception as e:
                        logger.warning(f'[AsyncShell] Registry sweep kill failed '
                                       f'for pid={pid}: {e}')
                        keep.append(rec)
                # Dead, mismatched, or un-fingerprinted: drop silently.
            _rewrite(path, keep)
        except Exception as e:  # one bad file must not stop the rest
            logger.debug(f'[AsyncShell] Durable registry sweep failed for {path}: {e}')
    return killed
