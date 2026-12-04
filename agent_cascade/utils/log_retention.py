"""
Log/telemetry retention for AgentCascade.

Bounds the unbounded growth of two top-level log corpora under the workspace:
  - ``<workspace>/logs/*.jsonl``      — per-agent session logs
  - ``<workspace>/telemetry/*.jsonl`` — ``telemetry_<session>.jsonl`` (append-only,
    written by ``telemetry.py``; this is the bulk of the growth)

Mirrors the media-cleanup scheduler in ``utils/media_utils.py``: a background daemon
thread sweeps on an interval, either gzipping stale logs into that root's ``archive/``
subdir (archive-first, reversible) or deleting them outright.

The sweep never touches a file that is still in active use: recent mtime is treated as
"still being written", and a sibling ``<name>.jsonl.lock`` (the cross-process telemetry
lock written by ``telemetry.py``) means another writer may still hold the file open.
"""

import gzip
import os
import shutil
import threading
import time
from pathlib import Path

from agent_cascade.instance_id import make_instance_dir
from agent_cascade.log import logger
from agent_cascade.settings import DEFAULT_WORKSPACE


def _is_live_active_log(f: Path) -> bool:
    """True when ``f`` is referenced as a live session's ``active_log_path`` (BUG_0473 P5).

    The retention reaper is destructive (it gzips/packs/deletes ``*.jsonl``), so it must never
    remove a log a live session still points at, no matter how old that log's mtime is. This is
    the single guard both sweeps (:func:`_sweep_root` Z1 and :func:`_collect_root_candidates_7z`
    Z2) consult before processing a file.

    Conservative by construction — a false "live" only defers cleanup, whereas a false "dead"
    deletes referenced data:

    - ``SESSION_FILES_ENABLED`` OFF (default): returns ``False`` immediately and touches nothing,
      so the reaper behaves byte-for-byte as before (no manifest lookup, no skip).
    - ON: delegates to the single rotation-aware resolver
      :func:`agent_cascade.session_file.resolve_session_file`, which finds the manifest whose
      ``active_log_path`` names ``f``. Instance isolation is inherited: the resolver derives the
      ``sessions/`` dir from ``f``'s own parent (the instance-scoped log dir), never a hardcoded
      root, so a chapter in a subdir — whose ``<parent>/sessions/`` does not exist — is correctly
      NOT treated as a live active log and is left eligible for packing.
    - ``resolve_session_file`` never raises (it swallows a corrupt/unreadable manifest to ``None``),
      so a ``None`` is ambiguous. We probe the fast-path manifest ``<stem>.session.json`` with
      ``.stat()``: present (even unreadable) => LIVE; a clean ``FileNotFoundError`` => unreferenced,
      may age; any other ``OSError`` (can't tell) => conservative LIVE. Absent => unreferenced via
      the FAST PATH only; a corrupt manifest stored under a non-stem ``session_id`` (post-rotation)
      is not detected here — accepted residual. The outer ``except`` backstops faults in the probe
      itself as LIVE.
    """
    from agent_cascade import settings
    if not settings.SESSION_FILES_ENABLED:
        return False  # flag OFF -> byte-for-byte legacy behavior, no manifest lookup
    try:
        from agent_cascade.session_file import (
            resolve_session_file,
            session_file_path,
            session_files_dir_for_log_dir,
        )
        if resolve_session_file(f) is not None:
            return True  # a readable manifest names f as its active log -> live, do not age
        # resolve_session_file NEVER raises (it swallows a corrupt/unreadable manifest and
        # transient OSError to None), so a None is ambiguous: "no manifest" (age it) vs
        # "manifest present but failed to load" (must NOT age). Probe the fast-path manifest
        # the resolver would load for an unrotated log, <stem>.session.json. .stat() not
        # .exists() on purpose: .exists() swallows OSError and reads a transient I/O fault as
        # absent/dead; the conservative contract wants a fault to read LIVE. Only a clean
        # FileNotFoundError means unreferenced. Residual: a corrupt POST-ROTATION manifest keyed
        # by a different session_id than f.stem is not detected by this fast path.
        try:
            session_file_path(session_files_dir_for_log_dir(f.parent), f.stem).stat()
            return True       # present (maybe unreadable) -> live
        except FileNotFoundError:
            return False      # genuinely absent -> may age
        except OSError:
            return True       # cannot tell -> conservative live
    except Exception as e:  # backstop: any fault in the check itself -> treat as live (no delete)
        logger.debug(f"log_retention: live-active-log check failed for {f}, treating as live: {e}")
        return True


def _default_sweep_roots() -> list[Path]:
    """Return the default top-level directories to sweep: session logs + telemetry.

    Agent session ``*.jsonl`` logs live under ``<workspace>/logs`` and
    ``telemetry_*.jsonl`` live under ``<workspace>/telemetry`` (``telemetry.py`` writes
    them there; see ``shared_init.py``). Both roots are made instance-aware to match how
    the writers isolate per-instance data — a no-op in single-instance mode.
    """
    base = Path(DEFAULT_WORKSPACE)
    return [
        Path(make_instance_dir(str(base / 'logs'))),
        Path(make_instance_dir(str(base / 'telemetry'))),
    ]


def _sweep_root(
    base: Path,
    result: dict,
    retention_days: int,
    archive: bool,
) -> None:
    """Archive/delete stale top-level ``*.jsonl`` files in one root, accumulating into result.

    Only the top level of ``base`` is scanned (no recursion), so previously archived
    files under ``base/archive/`` and unrelated subdirs (``backups/``, ``spillover/``,
    ``debug/``) are never re-processed. Per-file failures are collected into
    ``result['errors']`` and never abort the sweep.
    """
    cutoff = time.time() - retention_days * 86400
    archive_dir = base / 'archive'
    if archive:
        archive_dir.mkdir(parents=True, exist_ok=True)

    for f in sorted(base.glob('*.jsonl')):
        try:
            if not f.is_file():
                continue
            st = f.stat()
            if st.st_mtime >= cutoff:
                continue  # fresh file — likely still being written
            if Path(str(f) + '.lock').exists():
                continue  # a sibling lock implies a possibly active writer
            if _is_live_active_log(f):
                continue  # BUG_0473 P5: a live session's active log is never aged (flag OFF = no-op)

            bytes_freed = st.st_size
            if archive:
                dst = archive_dir / (f.name + '.gz')
                if dst.exists():  # a recurring id must not clobber an earlier archive
                    dst = archive_dir / (f.name + f".{int(time.time())}.gz")
                with gzip.open(dst, 'wb') as gz, open(f, 'rb') as src:
                    shutil.copyfileobj(src, gz)
                f.unlink()
                result['archived'] += 1
            else:
                f.unlink()
                result['deleted'] += 1
            result['bytes_freed'] += bytes_freed
        except OSError as e:
            result['errors'].append(f"Failed to process {f}: {e}")
            continue  # one bad file must never abort the whole sweep


def archive_old_logs(
    retention_days: int,
    archive: bool = True,
    log_dir: Path | str | None = None,
) -> dict:
    """Archive (or delete) top-level ``*.jsonl`` logs older than ``retention_days``.

    When ``log_dir`` is None the sweep covers both default roots — the session-logs
    directory and the telemetry directory (see :func:`_default_sweep_roots`). When an
    explicit ``log_dir`` is given it is swept as a single root (used by tests and
    ad-hoc callers). Only the top level of each root is scanned, so archives and
    unrelated subdirs are never re-processed.

    A file is skipped when any of:
      - its mtime is at/after the cutoff (fresh, likely still being written), or
      - a sibling ``<file>.lock`` exists (an active telemetry writer may still hold it), or
      - it is a live session's ``active_log_path`` referenced by a session-file manifest
        (BUG_0473 P5 — a referenced active log is never aged; a flag-gated no-op when
        ``SESSION_FILES_ENABLED`` is OFF, so the default path is byte-for-byte legacy).

    Args:
        retention_days: Logs modified more than this many days ago are archived/deleted.
            ``<= 0`` disables the sweep entirely (no-op).
        archive: True -> gzip the stale file into ``<root>/archive/<name>.jsonl.gz`` and
            remove the original; False -> delete the stale file outright.
        log_dir: Single directory to sweep. When None, the default logs + telemetry roots
            are swept; defaults derive from ``DEFAULT_WORKSPACE``.

    Returns:
        Dict with keys ``'archived'`` (int), ``'deleted'`` (int), ``'bytes_freed'``
        (int) and ``'errors'`` (list of str), aggregated across all swept roots. When
        disabled, also includes ``'disabled': True``. ``bytes_freed`` counts the
        original on-disk bytes removed from the root (gross, not the smaller .gz).
    """
    if retention_days <= 0:
        return {
            'archived': 0,
            'deleted': 0,
            'bytes_freed': 0,
            'errors': [],
            'disabled': True,
        }

    result = {'archived': 0, 'deleted': 0, 'bytes_freed': 0, 'errors': []}
    roots = [Path(log_dir)] if log_dir is not None else _default_sweep_roots()
    for base in roots:
        if base.exists():
            _sweep_root(base, result, retention_days, archive)

    return result


def _log_retention_worker(
    retention_days: int,
    interval_hours: float,
    archive: bool,
) -> None:
    """Background thread loop that periodically runs :func:`archive_old_logs`.

    Sleeps first (so a server boot does not sweep immediately), then sweeps on every
    tick. A failing tick is logged and swallowed; it never raises out of the thread.
    """
    interval_seconds = max(60.0, interval_hours * 3600)  # floor at 1 min: a 0/negative env must not busy-loop
    while True:
        time.sleep(interval_seconds)
        try:
            result = archive_old_logs(retention_days=retention_days, archive=archive)
            if result['archived'] + result['deleted'] > 0:
                logger.info(f"Log retention: archived {result['archived']} files, "
                            f"deleted {result['deleted']} files, "
                            f"freed {result['bytes_freed'] / (1024 * 1024):.1f} MB")
            if result['errors']:
                for err in result['errors']:
                    logger.warning(f"Log retention error: {err}")
        except Exception as e:
            logger.error(f"Log retention failed: {e}")


def start_log_retention_scheduler(
    retention_days: int,
    interval_hours: float,
    archive: bool,
) -> threading.Thread:
    """Start a background daemon thread that periodically sweeps old logs.

    Args:
        retention_days: Logs older than this many days are archived/deleted.
        interval_hours: How often to run the sweep.
        archive: True -> gzip stale logs into ``<root>/archive/``; False -> delete them.

    Returns:
        The started Thread object (daemon=True).

    Raises:
        RuntimeError: If the thread cannot be started. The caller treats this as
            non-critical (a failed scheduler must never take the server down).
    """
    try:
        thread = threading.Thread(
            target=_log_retention_worker,
            args=(retention_days, interval_hours, archive),
            name='log-retention-scheduler',
            daemon=True,
        )
        thread.start()
        return thread
    except Exception as e:
        raise RuntimeError(f"Failed to start log retention scheduler: {e}") from e


# ── 7z additive log + L2-spine archive (runs alongside the gzip path above) ──────────
# The gzip path keeps a per-file <root>/archive/<name>.jsonl.gz; this path instead packs
# everything into ONE rolling <workspace>/logs/logs_archive.7z and removes the sources.
# 7z has no safe in-place append, so a pack = copy the live archive to a temp file, append
# the new entries into the temp, then atomically rename over the target — a crash mid-write
# leaves the prior archive untouched. Two sweeps (e.g. startup + a future interval caller)
# are serialized by _7Z_PACK_LOCK.


_7Z_PACK_LOCK = threading.Lock()


def _default_archive_7z_path() -> Path:
    """Default 7z target: ``<instance-aware workspace logs root>/logs_archive.7z``.

    Colocated with the swept files (next to ``<workspace>/logs/*.jsonl``). A single-instance
    deployment gets the plain ``logs/`` root; named instances get ``logs_<id>/``, matching how
    the writers and :func:`_default_sweep_roots` isolate per-instance data.
    """
    base = Path(DEFAULT_WORKSPACE)
    return Path(make_instance_dir(str(base / 'logs'))) / 'logs_archive.7z'


def _7z_arcname(f: Path, root: Path) -> str:
    """Stable, collision-free archive name for one file: root name + path relative to that root.

    Deterministic across runs (root.name is fixed for a given deployment), and distinct across the
    separate sweep roots, so the by-arcname dedup guard in :func:`archive_old_logs_7z` is sound.
    Spine files keep their ``.../spine/`` structure, preserving the drill-in link between a
    packed L2 spine and the session log it belongs to.
    A reused log basename could collide and be (conservatively) left un-archived rather than
    double-packed — log basenames carry instance + timestamp and are effectively unique in practice.
    """
    return str(Path(root.name) / f.relative_to(root)).replace('\\', '/')


def _collect_root_candidates_7z(root: Path, cutoff: float, min_keep: int, result: dict) -> list:
    """Collect this root's files that are safe AND old enough to pack, applying the min-keep floor.

    Scans the top level ``*.jsonl`` plus every ``*/spine/*.jsonl`` under the root (recursive, so
    L2 spines at any depth are covered while ``archive/``/``backups/``/etc. — which contain no
    ``spine/`` dir — are never matched). A file is skipped when its mtime is at/after ``cutoff``
    (likely still being written), a sibling ``<name>.jsonl.lock`` exists (an active writer may
    still hold it), or it is a live session's ``active_log_path`` (BUG_0473 P5 — a referenced
    active log is never packed, flag-gated no-op when SESSION_FILES_ENABLED is OFF). Per-file
    ``OSError``s are collected into ``result['errors']`` and never abort.

    After the guards, the survivors (candidates) are the only files age-eligible to pack. The
    floor keeps the ``min_keep`` most-recent of them (hard floor, regardless of age) and packs the
    rest oldest-first; ``min_keep == 0`` disables the floor. Accumulates ``skipped_min_keep`` (the
    number of age-eligible files protected by the floor) into result.

    Returns:
        List of ``(path, size_bytes)`` pairs in newest-first order (the floor keeps the newest
        ``min_keep``; the returned tail is the oldest survivors, which is the batch to pack).
    """
    candidates = []  # (path, st_mtime, st_size)
    # Chapters reuse the existing */spine/*.jsonl pattern (no new dir); a chapter is never a live
    # active log — see _is_live_active_log.
    for f in list(root.glob('*.jsonl')) + list(root.rglob('spine/*.jsonl')):
        try:
            if not f.is_file():
                continue
            st = f.stat()
            if st.st_mtime >= cutoff:
                continue  # fresh file — likely still being written
            if Path(str(f) + '.lock').exists():
                continue  # a sibling lock implies a possibly active writer
            if _is_live_active_log(f):
                continue  # BUG_0473 P5: never pack a live session's active log (flag OFF = no-op)
            candidates.append((f, st.st_mtime, st.st_size))
        except OSError as e:
            result['errors'].append(f"Failed to process {f}: {e}")
            continue  # one bad file must never abort the whole sweep

    if not candidates:
        return []

    # Hard floor: never pack the N most-recent survivors, so a long absence can't wipe a root.
    candidates.sort(key=lambda c: c[1], reverse=True)  # newest first
    if min_keep > 0:
        result['skipped_min_keep'] += min(min_keep, len(candidates))
        candidates = candidates[min_keep:]  # keep the newest N; the tail is oldest
    return [(f, size) for (f, _mtime, size) in candidates]


def archive_old_logs_7z(
    retention_days: int | None = None,
    min_keep: int | None = None,
    archive_path: Path | str | None = None,
    roots: list[Path | str] | None = None,
) -> dict:
    """Additively pack old, inactive ``*.jsonl`` logs + L2 spines into one 7z, then remove sources.

    Sweeps each root (default: workspace logs + telemetry, see :func:`_default_sweep_roots`) for
    top-level ``*.jsonl`` plus every ``*/spine/*.jsonl``, applying the same active-file guards as
    the gzip path (mtime cutoff + ``.lock`` sibling) and the ``LOGS_MIN_KEEP`` hard floor per root,
    then appends the survivors into ``archive_path`` and unlinks them. The archive grows
    monotonically; files already present (by arcname) are never re-added, so re-running with
    nothing new is a no-op. The write is atomic (copy live -> append into temp -> rename over),
    and the whole operation is serialized by :data:`_7Z_PACK_LOCK`.

    Inert by default: if ``LOGS_ARCHIVE_7Z`` is False or ``retention_days <= 0`` it returns a
    zeroed result without touching py7zr; if ``py7zr`` is not importable it logs a warning and
    returns a no-op. A failed pack never raises and never corrupts the existing archive — the
    sources are only removed after the rename has committed.

    Args:
        retention_days: Days-ago cutoff; files modified older than this are eligible. Defaults to
            ``settings.LOGS_ARCHIVE_RETENTION_DAYS``. ``<= 0`` disables the sweep (no-op).
        min_keep: Per-root floor of most-recent files to always keep. Defaults to
            ``settings.LOGS_MIN_KEEP``. ``0`` disables the floor.
        archive_path: Target ``.7z``. Defaults to ``settings.LOGS_ARCHIVE_PATH`` if set, else
            :func:`_default_archive_7z_path`.
        roots: Directories to sweep. Defaults to :func:`_default_sweep_roots`. A single root can
            be passed for tests/ad-hoc callers (its top level + its ``spine/`` subtree are swept).

    Returns:
        Dict with ``'packed'`` (files newly added + removed this call, int), ``'bytes_freed'``
        (their gross on-disk bytes, int), ``'errors'`` (list of str), and ``'skipped_min_keep'``
        (age-eligible files protected by the floor, int).
    """
    result = {'packed': 0, 'bytes_freed': 0, 'errors': [], 'skipped_min_keep': 0}

    from agent_cascade import settings
    if not settings.LOGS_ARCHIVE_7Z:
        return result  # feature disabled — don't even attempt the sweep
    if retention_days is None:
        retention_days = settings.LOGS_ARCHIVE_RETENTION_DAYS
    if retention_days <= 0:
        return result  # off-state
    if min_keep is None:
        min_keep = settings.LOGS_MIN_KEEP
    if archive_path is None:
        configured = settings.LOGS_ARCHIVE_PATH
        archive_path = Path(configured) if configured else _default_archive_7z_path()
    else:
        archive_path = Path(archive_path)

    # Inert by default: a missing py7zr must not raise — degrade to a logged no-op.
    try:
        import py7zr
    except ImportError as e:
        logger.warning(f"logs_archive_7z skipped: py7zr not installed ({e})")
        result['errors'].append(f"py7zr unavailable, sweep skipped: {e}")
        return result

    roots = [Path(r) for r in roots] if roots is not None else _default_sweep_roots()
    cutoff = time.time() - retention_days * 86400

    # Phase 1 — collect age-eligible survivors across all roots (guards + floor). No archive write.
    to_pack = []  # (path, size, arcname)
    for root in roots:
        if not root.exists():
            continue
        for f, size in _collect_root_candidates_7z(root, cutoff, min_keep, result):
            to_pack.append((f, size, _7z_arcname(f, root)))
    if not to_pack:
        return result

    added = []  # (path, size) actually committed into the archive this call
    with _7Z_PACK_LOCK:
        tmp = archive_path.with_name(archive_path.name + f'.tmp{os.getpid()}')
        try:
            existing = set()
            if archive_path.exists():
                with py7zr.SevenZipFile(str(archive_path), 'r') as zf:
                    existing = set(zf.getnames())  # arcnames already in the live archive
                shutil.copy2(archive_path, tmp)  # work on a copy: the live file is never written
            with py7zr.SevenZipFile(str(tmp), 'a') as zf:  # mode 'a' creates if tmp is new
                for f, size, arc in to_pack:
                    if arc in existing:
                        continue  # already safely archived — never double-add
                    zf.write(str(f), arcname=arc)
                    existing.add(arc)
                    added.append((f, size))
            if not added:
                # Every candidate was already archived — discard the temp, archive untouched.
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return result
            os.replace(str(tmp), str(archive_path))  # atomic swap only after the full write
        except Exception as e:  # noqa: BLE001 — must never raise out; keep the live archive intact
            logger.warning(f"logs_archive_7z failed to write {archive_path}: {e}")
            result['errors'].append(f"Failed to write {archive_path}: {e}")
            try:
                tmp.unlink()  # discard the half-written temp; the prior archive is untouched
            except OSError:
                pass
            added = []
            return result

    # Phase 2 — the rename committed; now it is safe to remove the archived sources (best effort).
    for f, size in added:
        try:
            f.unlink()
            result['packed'] += 1
            result['bytes_freed'] += size
        except OSError as e:
            result['errors'].append(f"Archived but failed to remove {f}: {e}")

    return result


def _logs_archive_7z_worker() -> None:
    """One-shot background body for :func:`start_logs_archive_7z_thread`.

    Runs the sweep immediately (no sleep-first, unlike the interval scheduler). A failure is
    logged and swallowed — this never raises out of the thread and never blocks server boot.
    """
    try:
        result = archive_old_logs_7z()
        if result['packed'] > 0:
            logger.info(f"logs_archive_7z: packed {result['packed']} files, "
                        f"freed {result['bytes_freed'] / (1024 * 1024):.1f} MB, "
                        f"kept {result['skipped_min_keep']} under the min-keep floor")
        for err in result['errors']:
            logger.warning(f"logs_archive_7z error: {err}")
    except Exception as e:
        logger.error(f"logs_archive_7z startup sweep failed (non-critical): {e}")


def start_logs_archive_7z_thread() -> threading.Thread:
    """Launch a one-shot daemon thread that runs :func:`archive_old_logs_7z` immediately.

    Runs in parallel with server startup (non-blocking — the thread does not delay boot). A
    failure is logged and swallowed inside the thread; a failed sweep is non-critical.

    Returns:
        The started Thread object (daemon=True).

    Raises:
        RuntimeError: If the thread cannot be started. The caller treats this as non-critical
            (a failed archive must never take the server down).
    """
    try:
        thread = threading.Thread(
            target=_logs_archive_7z_worker,
            name='logs-archive-7z',
            daemon=True,
        )
        thread.start()
        return thread
    except Exception as e:
        raise RuntimeError(f"Failed to start logs_archive_7z thread: {e}") from e
