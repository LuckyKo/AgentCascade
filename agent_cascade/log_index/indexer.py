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
import logging
import os
import sqlite3
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

#: File name of the index database inside the instance-scoped log dir.
DEFAULT_DB_NAME = 'log_index.db'

#: SQLite busy timeout (ms). Long enough to ride out a concurrent indexer/search
#: on the same DB without erroring, short enough to fail fast under contention.
_BUSY_TIMEOUT_MS = 5000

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

# ``indexed_lines`` is a cursor: the number of newline-terminated PHYSICAL lines
# consumed by the last index pass (including blank / marker lines that were not
# turned into entries). On an append we skip exactly this many physical lines
# before indexing the tail. A trailing line without a terminator is an in-progress
# write, so it is left out of the cursor and re-read once the write completes.
_LOG_META_DDL = """
CREATE TABLE IF NOT EXISTS log_index_meta(
  file_path TEXT PRIMARY KEY,
  mtime_ns INTEGER,
  size INTEGER,
  inode INTEGER,
  indexed_lines INTEGER
);
"""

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
            body = text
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
                 sync: bool = False) -> dict[str, int]:
    """Build/update the FTS5 index for ``log_dir`` plus the knowledge corpus.

    First-time build (no DB file yet) is deferred to a background daemon
    thread so the calling tool returns immediately. Subsequent calls take
    the fast incremental path. Pass ``sync=True`` to force a synchronous
    build (used by tests and the REST endpoint which runs in a thread).

    Args:
        log_dir: Instance-scoped directory holding ``*.jsonl`` session logs.
        full: When True, discard all index metadata and rebuild from scratch.
        vault_roots: Memory-vault directories (``.agent_lessons`` dirs) to index.
            None/empty skips memory scanning.
        skill_root: The resolved ``agents/global/skills`` directory. None or a
            non-existent path skips skill scanning.
        include_knowledge: When False, skip the knowledge scan entirely (fast
            path for log-only searches). Default True.
        sync: When True, always build synchronously (no background thread).

    Returns:
        Counts: ``indexed``, ``skipped``, ``rescanned``, ``errors``,
        ``knowledge_indexed``, ``knowledge_skipped``, ``knowledge_partial``.
        On a first-time background build, returns ``{'background': True}``
        immediately.
    """
    indexer = LogIndexer(log_dir, vault_roots=vault_roots, skill_root=skill_root)

    # Fast path: DB already exists → incremental update (typically < 1 s).
    if indexer.db_path.exists() and not full:
        return indexer.update(include_knowledge=include_knowledge)

    # Synchronous build (tests, REST, or forced).
    if sync:
        return indexer.update(full=full, include_knowledge=include_knowledge)

    # Slow path: first build (or forced full rebuild) → background thread.
    import threading

    def _build():
        try:
            indexer.update(full=full, include_knowledge=include_knowledge)
            logger.info('[LOG_INDEX] Background index build complete: %s', indexer.db_path)
        except Exception:
            logger.exception('[LOG_INDEX] Background index build failed')

    t = threading.Thread(target=_build, daemon=True, name='log-index-build')
    t.start()
    return {'background': True}


class LogIndexer:
    """Incremental FTS5 indexer over one log directory + the knowledge corpus.

    Holds only configuration (paths); each public method opens its own SQLite
    connection, so instances are safe to share across threads.
    """

    def __init__(self, log_dir: Path, vault_roots: list[Path] | None = None,
                 skill_root: Path | None = None):
        self.log_dir = Path(log_dir)
        self.db_path = index_path_for(self.log_dir)
        self.vault_roots = [Path(v) for v in (vault_roots or [])]
        self.skill_root = Path(skill_root) if skill_root is not None else None

    def _connect(self) -> sqlite3.Connection:
        """Open a fresh connection with the busy timeout and schema ensured.

        Schema is created on every connection (idempotent ``IF NOT EXISTS``) so a
        caller that opens the DB for the first time from either the indexer or the
        search side always finds a usable schema.
        """
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.db_path))
        try:
            con.execute(f'PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}')
            con.executescript(_LOG_DDL + _LOG_META_DDL + _KNOWLEDGE_DDL + _KNOWLEDGE_META_DDL)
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
                    'knowledge_indexed': 0, 'knowledge_skipped': 0}

        con = self._connect()
        try:
            if full:
                con.execute('DELETE FROM log_index_meta')
                con.execute('DELETE FROM knowledge_meta')
                con.commit()
            log_counts = self._index_logs(con)
            if include_knowledge:
                knowledge_counts = self._index_knowledge(con)
            else:
                knowledge_counts = {'indexed': 0, 'skipped': 0, 'partial': False}
        finally:
            con.close()

        return {
            'indexed': log_counts['indexed'],
            'skipped': log_counts['skipped'],
            'rescanned': log_counts['rescanned'],
            'errors': log_counts['errors'],
            'knowledge_indexed': knowledge_counts['indexed'],
            'knowledge_skipped': knowledge_counts['skipped'],
            'knowledge_partial': knowledge_counts.get('partial', False),
        }

    # ── Log corpus ──────────────────────────────────────────────────────────

    def _index_logs(self, con: sqlite3.Connection) -> dict[str, int]:
        """Scan ``log_dir/*.jsonl`` and update ``log_entries``. Returns log counts."""
        counts = {'indexed': 0, 'skipped': 0, 'rescanned': 0, 'errors': 0}
        if not self.log_dir.is_dir():
            return counts

        meta = {row[0]: (row[1], row[2], row[3], row[4]) for row in
                con.execute('SELECT file_path, mtime_ns, size, inode, indexed_lines '
                            'FROM log_index_meta')}

        for file_path in sorted(self.log_dir.glob('*.jsonl')):
            if not file_path.is_file():
                continue
            key = str(file_path)
            try:
                counts_per_file = self._index_one_log(con, key, file_path, meta.get(key))
            except Exception as e:  # noqa: BLE001 — a single bad file must not abort the pass
                counts['errors'] += 1
                logger.debug('[LOG_INDEX] Failed to index %s: %s', file_path, e)
                continue
            counts['indexed'] += counts_per_file['indexed']
            counts['skipped'] += counts_per_file['skipped']
            counts['rescanned'] += counts_per_file['rescanned']

        return counts

    def _index_one_log(self, con: sqlite3.Connection, key: str, file_path: Path,
                       old) -> dict[str, int]:
        """Index one log file. ``old`` is the stored meta tuple or None.

        The fast path (unchanged) consumes zero lines. The append path reuses the
        ``indexed_lines`` cursor. Otherwise (first sight / shrink / inode change /
        full) the file is DELETEd and fully re-indexed — this is what makes
        compaction (atomic temp + ``os.replace`` → new inode) correct.
        """
        st = os.stat(file_path)
        mtime_ns, size, inode = st.st_mtime_ns, st.st_size, st.st_ino

        if old is not None and (old[0], old[1], old[2]) == (mtime_ns, size, inode):
            return {'indexed': 0, 'skipped': 0, 'rescanned': 0}

        grew = old is not None and size > old[1] and inode == old[2]
        if grew:
            cursor = old[3]
            rescanned = 0
        else:
            cursor = 0
            rescanned = 1 if old is not None else 0
            con.execute('DELETE FROM log_entries WHERE file_path = ?', (key,))

        text = file_path.read_text(encoding='utf-8', errors='replace')
        lines = text.splitlines()
        instance_default = self._instance_name_from_head(lines, file_path)

        # A trailing line without a newline is an in-progress write (the writer
        # has not flushed its terminator yet). Do NOT index it and do NOT count it
        # in the cursor: store only the newline-terminated line count so the
        # completed line is re-read (and correctly indexed) on the next pass.
        consumed = len(lines) if text.endswith('\n') else max(len(lines) - 1, 0)

        indexed = 0
        skipped = 0
        rows = []
        for line_no, line in enumerate(lines, start=1):
            if line_no > consumed:
                break  # remainder is the incomplete trailing line — defer it.
            if line_no <= cursor:
                continue
            entry = self._parse_entry_line(line, instance_default)
            if entry is None:
                skipped += 1
                continue
            inst, ts, role, content, reasoning = entry
            rows.append((inst, ts, role, content, reasoning, key, line_no))
            indexed += 1

        if rows:
            con.executemany(
                'INSERT INTO log_entries '
                '(instance_name, timestamp, role, content, reasoning_content, '
                'file_path, line_no) VALUES (?, ?, ?, ?, ?, ?, ?)',
                rows)
        con.execute(
            'INSERT INTO log_index_meta (file_path, mtime_ns, size, inode, indexed_lines) '
            'VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(file_path) DO UPDATE SET mtime_ns=excluded.mtime_ns, '
            'size=excluded.size, inode=excluded.inode, indexed_lines=excluded.indexed_lines',
            (key, mtime_ns, size, inode, consumed))
        con.commit()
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

    def _index_knowledge(self, con: sqlite3.Connection) -> dict[str, int | bool]:
        """Index memory-vault Markdown and global SKILL.md files. Returns counts.

        ``partial`` is True when the time budget was hit and remaining files
        are deferred to the next pass.
        """
        import time as _time
        counts: dict[str, int | bool] = {'indexed': 0, 'skipped': 0, 'partial': False}
        meta = {row[0]: (row[1], row[2]) for row in
                con.execute('SELECT path, mtime_ns, size FROM knowledge_meta')}
        deadline = _time.monotonic() + self._KNOWLEDGE_TIME_BUDGET_S

        for file_path, kind, name in self._knowledge_files():
            if _time.monotonic() > deadline:
                counts['partial'] = True
                break  # defer remaining files to the next pass
            key = str(file_path)
            try:
                st = os.stat(file_path)
            except OSError:
                counts['skipped'] += 1
                continue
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

        con.commit()
        return counts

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
