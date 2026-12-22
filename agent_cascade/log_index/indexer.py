"""SQLite FTS5 index builder for session logs and the knowledge corpus.

The index is a *derived* view over two independent corpora so that text can be
searched without paging raw JSONL / Markdown:

* **Log entries** — every ``*.jsonl`` session log under an instance-scoped log
  directory. JSONL stays the source of truth; there is no logger write-hook. The
  index is rebuilt incrementally on demand (a cheap ``stat`` pass skips unchanged
  files, appends only new lines, and full-re-scans on compaction / inode change).
* **Knowledge entries** — memory-vault Markdown (``*.agent_lessons/*.md``) and
  global skills (``<skill_root>/*/SKILL.md``).

Both are backed by regular (contentful) FTS5 tables so per-file ``DELETE`` works
for incremental re-indexing.

**Caller responsibility:** the call site builds ``vault_roots`` (via
``memory_hint.vault.discover_vaults``) and resolves ``skill_root`` (the
``agents/global/skills`` dir). The indexer does NOT discover either — it only
scans what it is given, keeping it testable and free of runtime wiring.

Thread-safety: no connection is shared across calls. Every public method opens
its own ``sqlite3`` connection (the default ``check_same_thread`` is fine because
the connection never outlives the call), so concurrent searches/indexes against
the same DB are serialized only by SQLite's own busy-timeout.
"""

from __future__ import annotations

import json
from agent_cascade.log import _AppLoggerProxy
import os
import sqlite3
import threading
import time
from functools import lru_cache
from pathlib import Path

logger = _AppLoggerProxy()

#: File name of the index database inside the instance-scoped log dir.
DEFAULT_DB_NAME = 'log_index.db'

#: SQLite busy timeout (ms). Long enough to ride out a concurrent indexer/search
#: on the same DB without erroring, short enough to fail fast under contention.
_BUSY_TIMEOUT_MS = 5000

#: Single-writer lock around index builds. WAL lets readers run during a write,
#: but two concurrent ``update()`` calls could each read a stale ``log_index_meta``
#: snapshot and make conflicting append/re-scan decisions for the same file. A
#: process-wide lock serializes builds; read-only searches never take it.
_INDEX_LOCK = threading.Lock()

# DDL for the log corpus. Regular (contentful) FTS5 so DELETE-by-file works for
# re-indexing. file_path / line_no are UNINDEXED (stored, not tokenized) so a
# hit can be located back to a file:line.
_LOG_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS log_entries USING fts5(
  instance_name, timestamp, role, content, reasoning_content,
  file_path UNINDEXED, line_no UNINDEXED,
  tokenize='unicode61'
);
"""

# ``indexed_lines`` is the number of newline-terminated PHYSICAL lines consumed by
# the last index pass (including blank / marker lines that were not turned into
# entries); it anchors the ``line_no`` numbering of appended rows. ``indexed_bytes``
# is the byte offset (in UTF-8 bytes) through the newline of that last complete
# line. On an append we seek straight to ``indexed_bytes`` and index only the tail,
# so reading the already-indexed prefix is O(0), not O(file). A trailing line
# without a terminator is an in-progress write, so it is left out of both cursors
# and re-read once the write completes. NULL ``indexed_bytes`` means "unknown"
# (a row written before this column existed) and forces a full re-scan that heals
# itself on the next pass.
_LOG_META_DDL = """
CREATE TABLE IF NOT EXISTS log_index_meta(
  file_path TEXT PRIMARY KEY,
  mtime_ns INTEGER,
  size INTEGER,
  inode INTEGER,
  indexed_lines INTEGER,
  indexed_bytes INTEGER
);
"""

# Rowid ranges of each indexed log file: a JSON array of ``[first, last]`` pairs
# covering the rows inserted from that file (one range per append pass, adjacent
# ranges merged). file_path is UNINDEXED in the FTS5 table, so deleting by it
# would scan every row; deleting by these rowid ranges is O(rows in the file).
# A missing row means a DB predating this table: deletes fall back to the
# scan-based file_path DELETE and an append is forced through a full rescan so
# the ranges get rebuilt.
_LOG_RANGES_DDL = """
CREATE TABLE IF NOT EXISTS log_file_ranges(
  file_path TEXT PRIMARY KEY,
  ranges TEXT NOT NULL
);
"""

# Small key/value store for indexer cursors. ``next_rowid`` is a strictly
# monotonic log_entries rowid allocator: explicit rowids ensure that even after
# size-cap eviction removes high rowids, a new insert never reuses a rowid that
# a stored range still references (which would make a later range delete hit an
# unrelated file's rows).
_LOG_STATE_DDL = """
CREATE TABLE IF NOT EXISTS log_index_state(
  key TEXT PRIMARY KEY,
  value TEXT
);
"""

#: State key for the monotonic log_entries rowid allocator.
_NEXT_ROWID_KEY = 'next_rowid'

#: State key holding the epoch seconds of the most recent COMMITTED index pass.
#: Written inside the append transaction (see ``update``) so it is atomic with the
#: rows it describes; a budget-truncated (partial) pass still commits, so it still
#: refreshes the stamp. Rendered as "last indexed" (never "last built").
_LAST_BUILD_TS_KEY = 'last_build_ts'

#: Bounded process-wide cache of resolved log pointers per session manifest,
#: keyed by (manifest path, mtime_ns, size, inode, log_dir). Avoids re-reading
#: and JSON-parsing every manifest (including its embedded ``stack_state``
#: snapshot) on each search/update pass while the manifest is unchanged.
_MANIFEST_CACHE_LOCK = threading.Lock()
_MANIFEST_CACHE: dict[tuple, tuple[str, ...]] = {}
_MANIFEST_CACHE_MAX = 1024

# Knowledge corpus (memories + skills). Regular FTS5 so DELETE-by-path works.
_KNOWLEDGE_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_entries USING fts5(
  name, type, description, content,
  path UNINDEXED,
  tokenize='unicode61'
);
"""

_KNOWLEDGE_META_DDL = """
CREATE TABLE IF NOT EXISTS knowledge_meta(
  path TEXT PRIMARY KEY,
  mtime_ns INTEGER,
  size INTEGER
);
"""


@lru_cache(maxsize=1)
def is_fts5_available() -> bool:
    """True if this interpreter's SQLite supports the FTS5 module.

    Cached: the probe result is process-wide and constant. Done against a memory
    DB so it never touches the on-disk index.
    """
    try:
        con = sqlite3.connect(':memory:')
    except sqlite3.Error:
        return False
    try:
        con.execute('CREATE VIRTUAL TABLE t USING fts5(x)')
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()


def index_path_for(log_dir: Path) -> Path:
    """Return the index DB path for ``log_dir`` (the DB lives inside the log dir)."""
    return Path(log_dir) / DEFAULT_DB_NAME


def _manifest_log_pointers(manifest_path: Path, log_dir: Path) -> tuple[str, ...]:
    """Resolved log pointers from one session manifest, cached by stat identity.

    Returns the manifest's ``active_log_path`` plus every ``chapter_log_paths``
    entry, resolved against ``log_dir`` (empty pointers dropped). The cache key
    includes the manifest's stat identity so an atomic manifest rewrite (new
    inode/mtime) misses the cache immediately; unreadable/corrupt manifests are
    not cached so a transient failure is retried next pass.
    """
    try:
        st = os.stat(manifest_path)
    except OSError:
        return ()
    key = (os.path.normcase(str(manifest_path)), st.st_mtime_ns, st.st_size,
           st.st_ino, os.path.normcase(str(log_dir)))
    with _MANIFEST_CACHE_LOCK:
        cached = _MANIFEST_CACHE.get(key)
    if cached is not None:
        return cached

    from agent_cascade.session_file import (
        load_session_file, resolve_active_log_path, resolve_log_pointer,
    )
    sf = load_session_file(manifest_path)
    if sf is None:
        return ()
    pointers = [resolve_active_log_path(sf, log_dir)]
    pointers += [resolve_log_pointer(cp, log_dir)
                 for cp in (sf.chapter_log_paths or [])]
    result = tuple(p for p in pointers if p)
    with _MANIFEST_CACHE_LOCK:
        if len(_MANIFEST_CACHE) >= _MANIFEST_CACHE_MAX:
            _MANIFEST_CACHE.pop(next(iter(_MANIFEST_CACHE)), None)
        _MANIFEST_CACHE[key] = result
    return result


def _to_text(value) -> str:
    """Coerce a message-field value into searchable text without raising.

    ``content`` may be a plain string, ``None``, or a list/dict (multimodal parts);
    non-strings are JSON-encoded so their text remains searchable.
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ''
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _describe_markdown(text: str) -> str:
    """Derive a one-line description from Markdown text.

    Prefers a frontmatter ``description:`` value; otherwise the first non-empty,
    non-heading line after the first ``#`` heading. Falls back to the first
    non-empty body line. Returns '' if nothing usable.
    """
    # Frontmatter description first (YAML block delimited by leading '---' lines).
    if text.startswith('---'):
        end = text.find('\n---', 3)
        if end != -1:
            block = text[3:end]
            for line in block.splitlines():
                stripped = line.strip()
                if stripped.startswith('description:'):
                    val = stripped[len('description:'):].strip().strip('"').strip("'")
                    if val:
                        return val
            body = text[end + 4:]
        else:
            # No closing '---': not real frontmatter. Drop the stray '---' header
            # line so it is not mistaken for the first body line. The only caller
            # reads files via ``read_text`` (text mode = universal newlines), so
            # line endings are already '\n' — a '---\r\n' branch would be dead.
            body = text[4:] if text.startswith('---\n') else text
    else:
        body = text

    lines = [ln.strip() for ln in body.splitlines()]
    seen_heading = False
    first_nonempty = ''
    for ln in lines:
        if not ln:
            continue
        if ln.startswith('#'):
            seen_heading = True
            continue
        if not first_nonempty:
            first_nonempty = ln
        if seen_heading:
            return ln
    return first_nonempty


def update_index(log_dir: Path, *, full: bool = False,
                 vault_roots: list[Path] | None = None,
                 skill_root: Path | None = None,
                 include_knowledge: bool = True,
                 sync: bool = False,
                 prune_dead_files: bool = True,
                 max_db_mb: int = 0) -> dict[str, int]:
    """Build/update the FTS5 index for ``log_dir`` plus the knowledge corpus.

    First-time build creates the DB and FTS5 tables; subsequent calls are
    incremental (typically < 1 s). Each corpus scan is capped by a time budget
    (logs 30 s, knowledge 5 s), so a single pass stays responsive and defers the
    remaining files to the next call rather than blocking the caller.

    Args:
        log_dir: Instance-scoped directory holding ``*.jsonl`` session logs.
        full: When True, discard all index metadata and rebuild from scratch.
        vault_roots: Memory-vault directories (``.agent_lessons`` dirs) to index.
            None/empty skips memory scanning.
        skill_root: The resolved ``agents/global/skills`` directory. None or a
            non-existent path skips skill scanning.
        include_knowledge: When False, skip the knowledge scan entirely (fast
            path for log-only searches). Default True.
        sync: Accepted for API compatibility; builds are always synchronous.
        prune_dead_files: Retention (BUG_0470): drop index rows whose source
            ``.jsonl`` / knowledge file no longer exists on disk, and reset their
            incremental cursor. Default True.
        max_db_mb: DB size cap in MB for the log corpus (BUG_0470). 0 (default)
            disables eviction; when > 0 evict oldest-by-timestamp log entries
            (bounded per pass) and fold the WAL so freed rows and the ``-wal``
            side-car are reclaimed. This bounds growth but is not a hard cap —
            returning the main DB's free pages to the OS needs an offline
            ``VACUUM`` (separate follow-up).

    Returns:
        Counts: ``indexed``, ``skipped``, ``rescanned``, ``errors``,
        ``log_partial``, ``knowledge_indexed``, ``knowledge_skipped``,
        ``knowledge_partial``. The ``*_partial`` flags are True when that corpus's
        time budget was hit and the remaining work is deferred to the next call.
        ``log_files_total`` / ``log_files_done`` and ``knowledge_files_total`` /
        ``knowledge_files_done`` report how many files that corpus found and how
        many were reached this pass, so a partial build can show progress.
        ``log_indexed_files`` / ``knowledge_indexed_files`` report how many files
        the index actually carries now (cumulative, from the per-file meta tables)
        against those ``*_files_total`` corpus counts, and ``last_build_ts`` is the
        epoch seconds of the most recent committed pass ("last indexed"), for the
        search header's coverage / staleness line.
        ``pruned_log_files`` / ``pruned_knowledge_files`` / ``evicted_log_rows``
        report the best-effort retention pass (BUG_0470); a prune failure is
        swallowed so the append/search are unaffected and these stay 0.
    """
    indexer = LogIndexer(log_dir, vault_roots=vault_roots, skill_root=skill_root,
                         prune_dead_files=prune_dead_files, max_db_mb=max_db_mb)
    return indexer.update(full=full, include_knowledge=include_knowledge)


class LogIndexer:
    """Incremental FTS5 indexer over one log directory + the knowledge corpus.

    Holds only configuration (paths); each public method opens its own SQLite
    connection, so instances are safe to share across threads.
    """

    def __init__(self, log_dir: Path, vault_roots: list[Path] | None = None,
                 skill_root: Path | None = None, prune_dead_files: bool = True,
                 max_db_mb: int = 0):
        self.log_dir = Path(log_dir)
        self.db_path = index_path_for(self.log_dir)
        self.vault_roots = [Path(v) for v in (vault_roots or [])]
        self.skill_root = Path(skill_root) if skill_root is not None else None
        self.prune_dead_files = prune_dead_files
        self.max_db_mb = max_db_mb

    def _connect(self) -> sqlite3.Connection:
        """Open a fresh connection with the busy timeout and schema ensured.

        Schema is created on every connection (idempotent ``IF NOT EXISTS``) so a
        caller that opens the DB for the first time from either the indexer or the
        search side always finds a usable schema.
        """
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.db_path))
        try:
            # Manual transaction control: a build does an explicit BEGIN, nests a
            # SAVEPOINT per file, and does one COMMIT at the end, so a bulk pass is
            # a single fsync and a bad file rolls back its own rows without undoing
            # the good ones. This write-side connection only; the read side keeps
            # sqlite3's default (implicit) transaction handling.
            con.isolation_level = None
            con.execute(f'PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}')
            # WAL lets readers query while a writer commits; persistent per-DB, so
            # re-setting it on every connection is idempotent and safe.
            con.execute('PRAGMA journal_mode=WAL')
            con.executescript(_LOG_DDL + _LOG_META_DDL + _LOG_RANGES_DDL
                              + _LOG_STATE_DDL + _KNOWLEDGE_DDL + _KNOWLEDGE_META_DDL)
            # Backfill indexed_bytes on DBs created before the column existed
            # (CREATE TABLE IF NOT EXISTS leaves an existing table untouched). A
            # NULL value means the byte cursor is unknown and forces a full
            # re-scan that rewrites a correct offset. Idempotent: re-running raises
            # "duplicate column" on a DB that already has it, which we swallow.
            try:
                con.execute('ALTER TABLE log_index_meta ADD COLUMN indexed_bytes INTEGER')
            except sqlite3.OperationalError:
                pass
        except sqlite3.Error:
            con.close()
            raise
        return con

    def update(self, *, full: bool = False,
               include_knowledge: bool = True) -> dict[str, int]:
        """Index logs then knowledge. See :func:`update_index`."""
        if not is_fts5_available():
            # No FTS5 module: an honest empty result rather than a partial/missing table.
            logger.debug('[LOG_INDEX] FTS5 unavailable; skipping index build')
            return {'indexed': 0, 'skipped': 0, 'rescanned': 0, 'errors': 0,
                    'log_partial': False,
                    'log_files_total': 0, 'log_files_done': 0,
                    'log_indexed_files': 0,
                    'knowledge_indexed': 0, 'knowledge_skipped': 0,
                    'knowledge_partial': False,
                    'knowledge_files_total': 0, 'knowledge_files_done': 0,
                    'knowledge_indexed_files': 0,
                    'pruned_log_files': 0, 'pruned_knowledge_files': 0,
                    'evicted_log_rows': 0,
                    'last_build_ts': None}

        con = self._connect()
        try:
            # Single-writer: serialize meta-snapshot reads and mutations so two
            # concurrent builds can't both see stale meta and double/miss rows.
            with _INDEX_LOCK:
                # One explicit transaction per pass: all inserts/meta-writes from
                # both corpora are persisted by a single COMMIT at the end, so a
                # bulk build pays one fsync rather than one per file. Bad files are
                # rolled back individually (savepoint) inside _index_one_log so a
                # swallowed per-file error never lands partial rows in the commit.
                con.execute('BEGIN')
                try:
                    if full:
                        con.execute('DELETE FROM log_index_meta')
                        con.execute('DELETE FROM knowledge_meta')
                    log_counts, live_log_paths = self._index_logs(con)
                    if include_knowledge:
                        knowledge_counts, live_knowledge_paths = self._index_knowledge(con)
                    else:
                        knowledge_counts = {'indexed': 0, 'skipped': 0, 'partial': False,
                                            'files_total': 0, 'files_done': 0}
                        live_knowledge_paths = None
                    # Staleness stamp (BUG_0679): the epoch of THIS committed pass.
                    # Written inside the same transaction as the rows, so a reader
                    # never sees rows older than the stamp or vice versa. A budget-
                    # truncated (partial) pass commits what it reached, so it too
                    # refreshes the stamp — "last indexed" means "last time we
                    # touched the index", not "index is complete" (that is the
                    # *_partial flag's job). Same upsert idiom as _allocate_log_rowids.
                    last_build_ts = time.time()
                    con.execute(
                        'INSERT INTO log_index_state (key, value) VALUES (?, ?) '
                        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                        (_LAST_BUILD_TS_KEY, str(last_build_ts)))
                    con.commit()
                except Exception:
                    # Derived index: dropping the whole (uncommitted) pass loses
                    # nothing — the next call rebuilds the skipped work.
                    con.rollback()
                    raise

                # Retention pass (BUG_0470): a SEPARATE best-effort transaction
                # AFTER the append commit, still inside _INDEX_LOCK. Its own
                # try/except is the load-bearing guarantee: a prune failure can
                # never roll back the just-committed append, and never propagates
                # past update() — both consumers run update_index BEFORE
                # search_all, so a leak would abort a search that could succeed.
                pstats = {'pruned_log_files': 0, 'pruned_knowledge_files': 0,
                          'evicted_log_rows': 0}
                try:
                    con.execute('BEGIN')
                    pstats = self._prune_stale(
                        con,
                        prune_dead_files=self.prune_dead_files,
                        max_db_mb=self.max_db_mb,
                        scanned_knowledge=include_knowledge,
                        live_log_paths=live_log_paths,
                        live_knowledge_paths=live_knowledge_paths,
                    )
                    con.commit()
                except Exception as e:  # noqa: BLE001 — best-effort; never undo the append
                    try:
                        con.rollback()
                    except sqlite3.Error:
                        pass
                    # The rollback above undid every prune DELETE, so re-zero the
                    # stats: the prune took no effect, and reporting the pre-rollback
                    # counts would mislead log-triage (phantom "freed" rows).
                    pstats = {'pruned_log_files': 0, 'pruned_knowledge_files': 0,
                              'evicted_log_rows': 0}
                    # WARNING, not DEBUG: the app logger's default level is INFO, so
                    # a DEBUG line would hide a *permanent* prune failure — i.e. the
                    # silent DB growth this ticket exists to prevent. Prune only
                    # raises on real DB corruption/lock (Path.exists OSError and the
                    # WAL checkpoint are individually guarded), so this never spams.
                    logger.warning('[LOG_INDEX] prune skipped this pass: %s', e)

                # Cumulative coverage (BUG_0679): number of files actually carried
                # by the index right now, for the search header's "indexed X/Y".
                # Read the per-file meta tables, NOT the FTS5 table: a
                # COUNT(DISTINCT file_path) over the UNINDEXED column is a full
                # table scan (measured ~3 s on a 2.7 GB DB), while these meta rows
                # are one-per-file and track the live corpus (_prune_stale deletes
                # a file's meta row when its source is gone). Done after the
                # retention pass so pruned dead files are already excluded. Computed
                # once, here, with the connection still open, and returned so no
                # surface re-queries.
                log_indexed_files = con.execute(
                    'SELECT COUNT(*) FROM log_index_meta').fetchone()[0]
                if include_knowledge:
                    knowledge_indexed_files = con.execute(
                        'SELECT COUNT(*) FROM knowledge_meta').fetchone()[0]
                else:
                    # Knowledge scan skipped this pass → report 0 rather than stale
                    # rows from a prior knowledge-bearing pass.
                    knowledge_indexed_files = 0
        finally:
            con.close()

        return {
            'indexed': log_counts['indexed'],
            'skipped': log_counts['skipped'],
            'rescanned': log_counts['rescanned'],
            'errors': log_counts['errors'],
            'log_partial': log_counts.get('partial', False),
            'log_files_total': log_counts['files_total'],
            'log_files_done': log_counts['files_done'],
            'knowledge_indexed': knowledge_counts['indexed'],
            'knowledge_skipped': knowledge_counts['skipped'],
            'knowledge_partial': knowledge_counts.get('partial', False),
            'knowledge_files_total': knowledge_counts['files_total'],
            'knowledge_files_done': knowledge_counts['files_done'],
            'pruned_log_files': pstats['pruned_log_files'],
            'pruned_knowledge_files': pstats['pruned_knowledge_files'],
            'evicted_log_rows': pstats['evicted_log_rows'],
            # Coverage/staleness (BUG_0679). *_indexed_files = files the index
            # actually carries now (meta-table counts, cumulative); *_files_total
            # (above) is the corpus denominator. last_build_ts = epoch seconds of
            # the most recent committed pass (None only on the FTS5-unavailable
            # path), rendered as "last indexed".
            'log_indexed_files': log_indexed_files,
            'knowledge_indexed_files': knowledge_indexed_files,
            'last_build_ts': last_build_ts,
        }

    # ── Retention (BUG_0470) ──────────────────────────────────────────────────

    #: Rows deleted per size-cap eviction batch. Bounding the DELETE keeps each
    #: transaction small and lets the loop stop cleanly.
    _PRUNE_EVICT_BATCH = 1000
    #: Upper bound on size-cap eviction passes. With free pages + WAL growth the
    #: on-disk file may not shrink (no VACUUM), so this bounds the work rather
    #: than trusting the size test alone to terminate the loop.
    _PRUNE_MAX_ITER = 20
    #: Files per batched DELETE statement during dead-file prune. Keeps bind
    #: variables well under SQLite's default 999-parameter limit while turning
    #: N scans of the UNINDEXED file_path column into one scan per chunk.
    _PRUNE_DELETE_CHUNK = 500

    def _prune_stale(self, con: sqlite3.Connection, *, prune_dead_files: bool,
                     max_db_mb: int, scanned_knowledge: bool,
                     live_log_paths: set[str] | None = None,
                     live_knowledge_paths: set[str] | None = None) -> dict[str, int]:
        """One best-effort retention pass. Returns counts of removed rows/files.

        Two independent behaviours, both opt-in via arguments (the indexer stays
        config-agnostic):

        * **(A) dead-file prune** — drop ``log_entries`` / ``knowledge_entries``
          rows whose source file no longer exists on disk, and delete the pruned
          file's meta cursor row so a reappearing file re-scans from scratch.
          Operates on the ``*_meta`` tables (the single source of truth for what
          is indexed), NOT a re-glob of the filesystem — a glob would miss exactly
          the deleted files we want to drop. ``live_*_paths`` are the paths the
          index pass already confirmed present; meta entries in those sets skip
          the duplicate ``Path.exists()`` stat, while every other entry still
          gets the filesystem check (so a still-on-disk file whose manifest was
          removed is conservatively kept). Knowledge is pruned only when this
          pass actually scanned it, so a log-only search never drops coverage it
          could not re-index.
        * **(C) size cap** — when ``max_db_mb > 0``, evict oldest-by-timestamp
          log rows (rowid tie-break), bounded to ``_PRUNE_MAX_ITER`` passes of
          ``_PRUNE_EVICT_BATCH`` rows each, committing each batch and folding the
          WAL (``wal_checkpoint(TRUNCATE)``) afterward so freed rows and the
          ``-wal`` side-car are reclaimed. This bounds growth but is NOT a hard
          cap: the main DB's free pages only return to the OS via an offline
          ``VACUUM``, so the on-disk file can still exceed ``max_db_mb`` after a
          pass. Never touches the meta tables, so eviction is permanent (a
          capped-away row is not re-added by the append cursor). Callers treat
          any raise as 'skip pruning this pass'; the append and search are
          unaffected.
        """
        stats = {'pruned_log_files': 0, 'pruned_knowledge_files': 0,
                 'evicted_log_rows': 0}

        # (A) dead-file prune — meta tables are the source of truth.
        if prune_dead_files:
            dead_logs: list[str] = []
            for (fp,) in con.execute('SELECT file_path FROM log_index_meta'):
                if live_log_paths is not None and fp in live_log_paths:
                    continue
                try:
                    gone = not Path(fp).exists()
                except OSError:
                    gone = False  # cannot confirm → conservatively KEEP (transient FS)
                if gone:
                    dead_logs.append(fp)
            if dead_logs:
                self._delete_log_files(con, dead_logs)
                stats['pruned_log_files'] += len(dead_logs)
            if scanned_knowledge:
                dead_knowledge: list[str] = []
                for (kp,) in con.execute('SELECT path FROM knowledge_meta'):
                    if live_knowledge_paths is not None and kp in live_knowledge_paths:
                        continue
                    try:
                        gone = not Path(kp).exists()
                    except OSError:
                        gone = False
                    if gone:
                        dead_knowledge.append(kp)
                if dead_knowledge:
                    self._delete_knowledge_files(con, dead_knowledge)
                    stats['pruned_knowledge_files'] += len(dead_knowledge)

        # (C) size cap (opt-in; 0 = disabled). NEVER touches meta → permanent.
        if max_db_mb and max_db_mb > 0:
            target = max_db_mb * 1024 * 1024
            reached_target = False
            for _ in range(self._PRUNE_MAX_ITER):
                if self._db_size_bytes() <= target:
                    reached_target = True
                    break
                cur = con.execute(
                    'DELETE FROM log_entries WHERE rowid IN ('
                    '  SELECT rowid FROM log_entries ORDER BY timestamp ASC, rowid ASC LIMIT ?)',
                    (self._PRUNE_EVICT_BATCH,))
                evicted = cur.rowcount or 0
                if evicted == 0:  # nothing left to evict
                    break
                stats['evicted_log_rows'] += evicted
                # Commit the batch FIRST to release this connection's write lock,
                # THEN fold the WAL outside the transaction. wal_checkpoint(TRUNCATE)
                # run inside an open write transaction (the uncommitted DELETEs hold
                # the lock) raises "database table is locked" and never folds, so the
                # -wal side-car never shrinks and the size test above can never pass
                # (verified). Committing first makes the fold effective; still guarded
                # so a fold failure never aborts the pass — the eviction is already
                # committed. The loop is bounded to _PRUNE_MAX_ITER passes x
                # _PRUNE_EVICT_BATCH rows per pass.
                con.commit()
                try:
                    con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                except sqlite3.Error:
                    pass
            if not reached_target:
                logger.warning(
                    '[LOG_INDEX] size-cap target %d MB not reached this pass: '
                    'evicted %d oldest log rows (bounded to %d passes x %d rows) '
                    'but the index still exceeds the cap — a hard on-disk cap '
                    'requires an offline VACUUM',
                    max_db_mb, stats['evicted_log_rows'],
                    self._PRUNE_MAX_ITER, self._PRUNE_EVICT_BATCH)

        return stats

    @staticmethod
    def _parse_ranges(raw: str | None) -> list[tuple[int, int]] | None:
        """Decode a stored ``log_file_ranges.ranges`` JSON value; None if absent/corrupt."""
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, list):
            return None
        ranges: list[tuple[int, int]] = []
        for item in data:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                return None
            try:
                first, last = int(item[0]), int(item[1])
            except (TypeError, ValueError):
                return None
            if last < first:
                return None
            ranges.append((first, last))
        return ranges

    @staticmethod
    def _encode_ranges(ranges: list[tuple[int, int]]) -> str:
        """Encode rowid ranges as the JSON array stored in ``log_file_ranges``."""
        return json.dumps([[int(first), int(last)] for first, last in ranges])

    @staticmethod
    def _delete_log_rows_by_ranges(con: sqlite3.Connection,
                                   ranges: list[tuple[int, int]]) -> None:
        """Delete indexed log rows by rowid range (fast despite UNINDEXED file_path)."""
        for first, last in ranges:
            con.execute('DELETE FROM log_entries WHERE rowid BETWEEN ? AND ?',
                        (first, last))

    def _set_log_ranges(self, con: sqlite3.Connection, file_path: str,
                        ranges: list[tuple[int, int]]) -> None:
        """Persist the rowid ranges tracked for one log file."""
        con.execute(
            'INSERT INTO log_file_ranges (file_path, ranges) VALUES (?, ?) '
            'ON CONFLICT(file_path) DO UPDATE SET ranges=excluded.ranges',
            (file_path, self._encode_ranges(ranges)))

    def _initial_next_rowid(self, con: sqlite3.Connection) -> int:
        """Compute a safe first rowid when the allocator state row is absent.

        Takes the max of the live table's MAX(rowid) and every stored range end,
        so an evicted high rowid still referenced by a range is never reused.
        """
        max_rowid = con.execute(
            'SELECT COALESCE(MAX(rowid), 0) FROM log_entries').fetchone()[0] or 0
        for (raw,) in con.execute('SELECT ranges FROM log_file_ranges'):
            for _, last in (self._parse_ranges(raw) or ()):
                if last > max_rowid:
                    max_rowid = last
        return int(max_rowid) + 1

    def _allocate_log_rowids(self, con: sqlite3.Connection, count: int) -> int:
        """Reserve ``count`` contiguous explicit rowids; returns the first one."""
        row = con.execute('SELECT value FROM log_index_state WHERE key = ?',
                          (_NEXT_ROWID_KEY,)).fetchone()
        try:
            start = int(row[0]) if row is not None and row[0] is not None else None
        except (TypeError, ValueError):
            start = None
        if start is None:
            start = self._initial_next_rowid(con)
        con.execute(
            'INSERT INTO log_index_state (key, value) VALUES (?, ?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (_NEXT_ROWID_KEY, str(start + count)))
        return start

    def _delete_log_files(self, con: sqlite3.Connection, paths: list[str]) -> None:
        """Delete complete log files (rows, ranges, meta), batched by chunk.

        Files with tracked rowid ranges delete by range; untracked/legacy files
        fall back to a chunked ``WHERE file_path IN (...)`` scan.
        """
        for offset in range(0, len(paths), self._PRUNE_DELETE_CHUNK):
            chunk = paths[offset:offset + self._PRUNE_DELETE_CHUNK]
            placeholders = ','.join('?' * len(chunk))
            tracked = dict(con.execute(
                f'SELECT file_path, ranges FROM log_file_ranges '
                f'WHERE file_path IN ({placeholders})', chunk).fetchall())
            fallback: list[str] = []
            for fp in chunk:
                if fp not in tracked:
                    fallback.append(fp)
                    continue
                ranges = self._parse_ranges(tracked[fp])
                if ranges is None:
                    fallback.append(fp)
                elif ranges:
                    self._delete_log_rows_by_ranges(con, ranges)
            if fallback:
                fph = ','.join('?' * len(fallback))
                con.execute(f'DELETE FROM log_entries WHERE file_path IN ({fph})',
                            fallback)
            con.execute(f'DELETE FROM log_file_ranges WHERE file_path IN ({placeholders})',
                        chunk)
            con.execute(f'DELETE FROM log_index_meta WHERE file_path IN ({placeholders})',
                        chunk)

    def _delete_knowledge_files(self, con: sqlite3.Connection,
                                paths: list[str]) -> None:
        """Delete complete knowledge files (rows + meta), batched by chunk."""
        for offset in range(0, len(paths), self._PRUNE_DELETE_CHUNK):
            chunk = paths[offset:offset + self._PRUNE_DELETE_CHUNK]
            placeholders = ','.join('?' * len(chunk))
            con.execute(f'DELETE FROM knowledge_entries WHERE path IN ({placeholders})',
                        chunk)
            con.execute(f'DELETE FROM knowledge_meta WHERE path IN ({placeholders})',
                        chunk)

    def _db_size_bytes(self) -> int:
        """On-disk footprint = main DB + WAL.

        Between checkpoints the DB grows mostly in the ``-wal`` side-car, so the
        main file's ``st_size`` alone under-measures the real footprint.
        """
        total = 0
        for suffix in ('', '-wal'):
            p = Path(str(self.db_path) + suffix)
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    # ── Log corpus ──────────────────────────────────────────────────────────

    #: Time budget (seconds) for the log scan per pass. A first-time build over a
    #: large log dir must not freeze the caller; remaining files are picked up on
    #: the next pass. Generous vs. the knowledge budget because the log corpus is
    #: the larger, append-heavy one.
    _LOG_TIME_BUDGET_S = 30.0

    def _index_logs(self, con: sqlite3.Connection) -> tuple[dict[str, int | bool], set[str]]:
        """Index the session logs and update ``log_entries``.

        Returns ``(counts, live_paths)``. ``live_paths`` are the log files this
        pass confirmed present on disk; ``_prune_stale`` uses them to skip its
        duplicate per-meta ``Path.exists()`` check for those files (meta entries
        outside the set still get the filesystem check).

        The file set comes from ``_enumerate_log_files``: the session-file manifests'
        ``active_log_path`` + ``chapter_log_paths``, resolved against ``log_dir``. A
        manifest-free tree enumerates nothing.
        ``partial`` is True when the time budget was hit and the remaining files
        are deferred to the next pass.
        """
        import time as _time
        counts: dict[str, int | bool] = {'indexed': 0, 'skipped': 0,
                                         'rescanned': 0, 'errors': 0, 'partial': False,
                                         'files_total': 0, 'files_done': 0}
        live_paths: set[str] = set()
        if not self.log_dir.is_dir():
            return counts, live_paths

        meta = {row[0]: (row[1], row[2], row[3], row[4], row[5]) for row in
                con.execute('SELECT file_path, mtime_ns, size, inode, indexed_lines, '
                            'indexed_bytes FROM log_index_meta')}
        ranges_raw = {row[0]: row[1] for row in
                      con.execute('SELECT file_path, ranges FROM log_file_ranges')}

        # Materialize once so files_total and files_done are derived from the same
        # enumerated set: files_done counts every file the loop reached (before a
        # budget break), so it equals files_total whenever the pass is not partial.
        # Session-pointer files from manifests; a manifest-free tree enumerates nothing (BUG_0476).
        files = self._enumerate_log_files()
        counts['files_total'] = len(files)
        deadline = _time.monotonic() + self._LOG_TIME_BUDGET_S
        for file_path in files:
            if _time.monotonic() > deadline:
                counts['partial'] = True
                break  # defer remaining files to the next pass
            counts['files_done'] += 1
            if not file_path.is_file():
                continue
            key = str(file_path)
            live_paths.add(key)
            try:
                counts_per_file = self._index_one_log(
                    con, key, file_path, meta.get(key), ranges_raw.get(key))
            except Exception as e:  # noqa: BLE001 — a single bad file must not abort the pass
                counts['errors'] += 1
                logger.debug('[LOG_INDEX] Failed to index %s: %s', file_path, e)
                continue
            counts['indexed'] += counts_per_file['indexed']
            counts['skipped'] += counts_per_file['skipped']
            counts['rescanned'] += counts_per_file['rescanned']

        return counts, live_paths

    def _enumerate_log_files(self) -> list[Path]:
        """Enumerate the log files to index for one pass (BUG_0473 P4, manifest-only per BUG_0476).

        The files enumerated are the ones the session-file manifests reference: each manifest's
        ``active_log_path`` plus every ``chapter_log_paths`` entry, resolved against ``log_dir``.
        Because chapters are enumerated *by the session file*, a chapter in a subdir is indexed
        by construction, and a sealed chapter packed away simply stops appearing so
        ``_prune_stale`` reaps its rows. There is no ``*.jsonl`` glob fallback (removed in
        BUG_0476): a tree with no manifests enumerates **nothing** (``[]``), and indexing such
        a tree is a no-op, not an error.

        ``self.log_dir`` is the instance-scoped log dir handed in by the caller
        (``instance_id.get_session_log_dir``); the ``sessions/`` subdir hangs off it, so
        per-instance isolation is inherited, never hardcoded. Pointers that do not
        resolve to a present file are still returned (the caller's ``is_file`` check
        skips them) — a missing referenced log is a no-op, not an error.
        """
        from agent_cascade.session_file import session_files_dir_for_log_dir
        sessions_dir = session_files_dir_for_log_dir(self.log_dir)
        manifests = sorted(sessions_dir.glob('*.session.json')) if sessions_dir.is_dir() else []
        if not manifests:
            return []

        files: list[Path] = []
        seen: set[str] = set()
        for manifest_path in manifests:
            for ptr in _manifest_log_pointers(manifest_path, self.log_dir):
                norm = os.path.normcase(ptr)
                if norm in seen:               # active also listed as a chapter, etc.
                    continue
                seen.add(norm)
                files.append(Path(ptr))
        return files

    def _index_one_log(self, con: sqlite3.Connection, key: str, file_path: Path,
                       old, old_ranges_raw: str | None = None) -> dict[str, int]:
        """Index one log file. ``old`` is the stored meta tuple or None.

        Fast path (unchanged mtime/size/inode) consumes zero work. Append path
        (same inode, strictly larger size, known byte cursor, tracked rowid
        ranges) seeks straight to the stored ``indexed_bytes`` offset and indexes
        only the new tail, so the already-indexed prefix is never read, decoded,
        split, or looped again. Otherwise (first sight / shrink / inode change /
        full / a NULL cursor from a DB that predates ``indexed_bytes`` / a file
        without tracked rowid ranges) the file is DELETEd and fully re-indexed —
        this is what makes compaction (atomic temp + ``os.replace`` → new inode)
        correct. Deletes go by stored rowid ranges when available, else fall back
        to scanning the UNINDEXED ``file_path`` column. All writes run inside a
        SAVEPOINT so a mid-file failure rolls back just this file (the caller
        swallows the error and the next pass retries it); the enclosing pass does
        the single COMMIT.

        ``old`` layout: (mtime_ns, size, inode, indexed_lines, indexed_bytes).
        """
        st = os.stat(file_path)
        mtime_ns, size, inode = st.st_mtime_ns, st.st_size, st.st_ino

        if old is not None and (old[0], old[1], old[2]) == (mtime_ns, size, inode):
            return {'indexed': 0, 'skipped': 0, 'rescanned': 0}

        old_ranges = self._parse_ranges(old_ranges_raw)
        # Append is only safe when the file grew at the same inode, we have a
        # known byte cursor, and the existing rows' rowid ranges are tracked.
        # Missing cursor/ranges fall through to the full re-scan below so the
        # cursors/ranges get rebuilt from scratch.
        can_append = (old is not None and size > old[1] and inode == old[2]
                      and old[4] is not None and old_ranges is not None)

        con.execute('SAVEPOINT fp')
        try:
            if can_append:
                rescanned = 0
                base_lines, base_bytes = old[3], old[4]
                with file_path.open('rb') as fh:
                    head = fh.readline()          # line 1: instance_name (tiny read)
                    # Seek unconditionally. base_bytes == 0 (a file first indexed
                    # while empty) must still rewind to byte 0 here: readline() has
                    # already consumed line 1, so skipping the seek would drop it and
                    # shift every line number by one.
                    fh.seek(base_bytes)
                    tail = fh.read()
            else:
                rescanned = 1 if old is not None else 0
                base_lines, base_bytes = 0, 0
                if old_ranges is not None:
                    self._delete_log_rows_by_ranges(con, old_ranges)
                else:
                    con.execute('DELETE FROM log_entries WHERE file_path = ?', (key,))
                raw = file_path.read_bytes()
                head = raw.split(b'\n', 1)[0] if raw else b''
                tail = raw

            # Split on b'\n' ONLY (not splitlines(), which also breaks on
            # U+2028/U+2029 that legitimately appear inside JSON string values and
            # would corrupt both the line count and the JSON object they sit in).
            # ``parts[-1]`` is the text after the last newline: either b'' (file
            # ended on a newline) or an in-progress line whose terminator has not
            # landed yet. Either way the COMPLETE, safe-to-index lines are
            # parts[:-1], the byte cursor advances only through their newlines, and
            # the incomplete tail is re-read whole on the next pass. (A Windows
            # '\r\n' log leaves a trailing '\r' in each chunk, which the downstream
            # .strip() / json tolerance removes, matching the old text-mode read.)
            parts = tail.split(b'\n')
            complete = parts[:-1]
            new_bytes = base_bytes + (len(tail) - len(parts[-1]))
            new_lines = base_lines + len(complete)

            instance_default = self._instance_name_from_head(
                [head.decode('utf-8', 'replace')], file_path)

            indexed = 0
            skipped = 0
            rows = []
            for line_no, chunk in enumerate(complete, start=base_lines + 1):
                entry = self._parse_entry_line(
                    chunk.decode('utf-8', 'replace'), instance_default)
                if entry is None:
                    skipped += 1
                    continue
                inst, ts, role, content, reasoning = entry
                rows.append((inst, ts, role, content, reasoning, key, line_no))
                indexed += 1

            new_ranges: list[tuple[int, int]] = []
            if rows:
                first_rowid = self._allocate_log_rowids(con, len(rows))
                last_rowid = first_rowid + len(rows) - 1
                con.executemany(
                    'INSERT INTO log_entries '
                    '(rowid, instance_name, timestamp, role, content, reasoning_content, '
                    'file_path, line_no) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                    ((first_rowid + i, *row) for i, row in enumerate(rows)))
                if can_append and old_ranges and old_ranges[-1][1] + 1 == first_rowid:
                    new_ranges = list(old_ranges)
                    new_ranges[-1] = (old_ranges[-1][0], last_rowid)
                elif can_append:
                    new_ranges = list(old_ranges) + [(first_rowid, last_rowid)]
                else:
                    new_ranges = [(first_rowid, last_rowid)]
            elif can_append:
                new_ranges = list(old_ranges)
            self._set_log_ranges(con, key, new_ranges)
            con.execute(
                'INSERT INTO log_index_meta (file_path, mtime_ns, size, inode, '
                'indexed_lines, indexed_bytes) VALUES (?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(file_path) DO UPDATE SET mtime_ns=excluded.mtime_ns, '
                'size=excluded.size, inode=excluded.inode, '
                'indexed_lines=excluded.indexed_lines, '
                'indexed_bytes=excluded.indexed_bytes',
                (key, mtime_ns, size, inode, new_lines, new_bytes))
            con.execute('RELEASE fp')
        except Exception:
            # Undo only this file's rows/meta so the pass-level COMMIT never
            # persists a half-indexed file; the next pass re-scans it from scratch.
            con.execute('ROLLBACK TO fp')
            con.execute('RELEASE fp')
            raise

        return {'indexed': indexed, 'skipped': skipped, 'rescanned': rescanned}

    @staticmethod
    def _instance_name_from_head(lines: list[str], file_path: Path) -> str:
        """Derive the file-level instance_name from the leading metadata wrapper.

        Logs start with a single ``{"metadata": {...}}`` line carrying
        ``instance_name``; read line 1 regardless of the cursor so an incremental
        append still resolves the correct name. Falls back to the file stem.
        """
        fallback = Path(file_path).stem
        if not lines:
            return fallback
        try:
            obj = json.loads(lines[0])
        except (json.JSONDecodeError, ValueError):
            return fallback
        if isinstance(obj, dict):
            metadata = obj.get('metadata')
            if isinstance(metadata, dict):
                name = metadata.get('instance_name')
                if isinstance(name, str) and name:
                    return name
        return fallback

    def _parse_entry_line(self, line: str, instance_default: str):
        """Turn a physical JSONL line into an index row tuple, or None to skip it.

        Skips blank / non-JSON lines, the leading ``{"metadata": ...}`` wrapper, and
        marker lines carrying a top-level ``event`` key. Only message dicts are kept;
        ``instance_name`` is the file-level default (per-line override honored if a
        future log emits one). Returns ``(instance, timestamp, role, content,
        reasoning)``.
        """
        stripped = line.strip()
        if not stripped:
            return None
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(obj, dict):
            return None
        if 'metadata' in obj and obj.get('metadata') is not None and not any(
                k in obj for k in ('role', 'content', 'reasoning_content')):
            return None  # wrapper line
        if 'event' in obj:
            return None  # marker line
        if not any(k in obj for k in ('role', 'content', 'reasoning_content')):
            return None

        instance = instance_default
        ts = obj.get('timestamp')
        role = obj.get('role')
        content = _to_text(obj.get('content'))
        reasoning = _to_text(obj.get('reasoning_content'))
        return (instance, str(ts) if ts is not None else '', str(role) if role is not None else '',
                content, reasoning)

    # ── Knowledge corpus ────────────────────────────────────────────────────

    #: Time budget (seconds) for the knowledge scan per pass. Keeps any single
    #: tool call responsive; remaining files are picked up on the next search.
    _KNOWLEDGE_TIME_BUDGET_S = 5.0

    def _index_knowledge(self, con: sqlite3.Connection) -> tuple[dict[str, int | bool], set[str]]:
        """Index memory-vault Markdown and global SKILL.md files.

        Returns ``(counts, live_paths)`` where ``live_paths`` are the files this
        pass confirmed present on disk (used by ``_prune_stale`` to skip its
        duplicate ``Path.exists()`` checks). ``partial`` is True when the time
        budget was hit and remaining files are deferred to the next pass.
        """
        import time as _time
        # Materialize the lazy generator once so files_total and files_done are
        # derived from the same enumerated set: files_done counts every file the
        # loop reached, so it equals files_total whenever the pass is not partial.
        files = list(self._knowledge_files())
        counts: dict[str, int | bool] = {'indexed': 0, 'skipped': 0, 'partial': False,
                                         'files_total': len(files), 'files_done': 0}
        live_paths: set[str] = set()
        meta = {row[0]: (row[1], row[2]) for row in
                con.execute('SELECT path, mtime_ns, size FROM knowledge_meta')}
        deadline = _time.monotonic() + self._KNOWLEDGE_TIME_BUDGET_S

        for file_path, kind, name in files:
            if _time.monotonic() > deadline:
                counts['partial'] = True
                break  # defer remaining files to the next pass
            counts['files_done'] += 1
            key = str(file_path)
            try:
                st = os.stat(file_path)
            except OSError:
                counts['skipped'] += 1
                continue
            live_paths.add(key)
            old = meta.get(key)
            if old is not None and (old[0], old[1]) == (st.st_mtime_ns, st.st_size):
                continue  # unchanged
            try:
                text = file_path.read_text(encoding='utf-8', errors='replace')
            except Exception as e:  # noqa: BLE001 — unreadable file must not abort the pass
                counts['skipped'] += 1
                logger.debug('[LOG_INDEX] Could not read knowledge file %s: %s', file_path, e)
                continue
            description = _describe_markdown(text)
            con.execute('DELETE FROM knowledge_entries WHERE path = ?', (key,))
            con.execute(
                'INSERT INTO knowledge_entries (name, type, description, content, path) '
                'VALUES (?, ?, ?, ?, ?)',
                (name, kind, description, text, key))
            con.execute(
                'INSERT INTO knowledge_meta (path, mtime_ns, size) VALUES (?, ?, ?) '
                'ON CONFLICT(path) DO UPDATE SET mtime_ns=excluded.mtime_ns, '
                'size=excluded.size',
                (key, st.st_mtime_ns, st.st_size))
            counts['indexed'] += 1

        return counts, live_paths

    def _knowledge_files(self):
        """Yield ``(path, kind, name)`` for every knowledge file to scan.

        Memories: ``*.md`` under each ``vault_root``. Skills: ``*/SKILL.md`` under
        ``skill_root`` (name = the skill directory name). A missing vault/skill dir
        is skipped, not an error.
        """
        for root in self.vault_roots:
            if root.is_dir():
                for md in sorted(root.rglob('*.md')):
                    if md.is_file():
                        yield md, 'memory', md.stem
        if self.skill_root is not None and self.skill_root.is_dir():
            for skill_md in sorted(self.skill_root.glob('*/SKILL.md')):
                if skill_md.is_file():
                    yield skill_md, 'skill', skill_md.parent.name
