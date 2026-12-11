"""Read-side queries over the SQLite FTS5 log + knowledge index.

Three entry points, all returning :class:`SearchHit` ranked by bm25 (lower score =
better match). bm25 values are NOT comparable across the two independent FTS
tables, so :func:`search_all` merges by *within-source rank* (round-robin), never
by raw cross-table score.
"""

from __future__ import annotations

import itertools
import re
import sqlite3
from dataclasses import dataclass, asdict  # noqa: F401 — re-exported for API serialization
from pathlib import Path

from .indexer import is_fts5_available

#: Shown to a caller when the feature flag is off.
INDEX_DISABLED_MSG = 'FTS5 log index disabled. Enable enable_log_index to use search.'

#: Shown when the interpreter's SQLite lacks the FTS5 module (probe failed).
FTS5_UNAVAILABLE_MSG = ('SQLite FTS5 is unavailable in this interpreter; the log '
                        'index cannot be queried.')

#: Hard bounds applied to any caller-supplied ``limit``.
_MIN_LIMIT = 1
_MAX_LIMIT = 200

#: FTS5 syntax markers whose presence means the caller is writing a raw FTS5 query,
#: which ``_prepare_fts_query`` passes through verbatim instead of literal-escaping.
#: ``-`` and ``:`` are deliberately absent: they are the everyday false positives
#: (hyphenated skill/memory names, ``a:b`` fragments) a plain term must survive, not
#: signals of intended FTS5 syntax. Lowercase ``and``/``or``/``not`` are ordinary terms
#: to FTS5, so only the uppercase keywords are treated as operators.
_RAW_QUERY_RE = re.compile(r'[\(\)\*"]|\b(?:AND|OR|NOT)\b')


class SearchError(Exception):
    """Raised when an index query fails (bad MATCH syntax, missing FTS5, etc.)."""


@dataclass(frozen=True)
class SearchHit:
    """One ranked match. Field meaning varies by ``source``.

    * ``source``: ``'log'`` | ``'memory'`` | ``'skill'``.
    * ``name``: instance name (log) / skill-or-memory name.
    * ``file_path``: absolute path to the log file or knowledge document.
    * ``line_no``: physical line number in the log; 0 for knowledge entries.
    * ``timestamp``: log timestamp; empty string for knowledge entries.
    * ``role``: log role; empty string for knowledge entries.
    * ``snippet``: FTS5 snippet with matches bracketed.
    * ``score``: bm25 (lower = better), exposed as-is.
    """
    source: str
    name: str
    file_path: str
    line_no: int
    timestamp: str
    role: str
    snippet: str
    score: float


def _clamp_limit(limit) -> int:
    """Coerce ``limit`` to an int in ``[1, 200]``; fall back to 20 on garbage."""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 20
    return max(_MIN_LIMIT, min(value, _MAX_LIMIT))


def _prepare_fts_query(query: str) -> str:
    """Escape FTS5 metacharacters so a plain term matches as literal text.

    A caller searching for an ordinary string — e.g. a hyphenated skill/memory name or
    an ``a:b`` fragment — is not using FTS5 syntax, yet FTS5 reserves ``-`` as NOT and
    ``:`` as a column filter, so a raw ``reload-apply`` parses as ``reload NOT apply``
    and the bare operand is read as a column name ("no such column: apply"). By default
    each whitespace-separated token is quoted as a string literal, which turns those
    metacharacters into ordinary text while keeping multi-word terms as an
    order-independent implicit AND — the semantics a plain query already has.

    If the query already carries real FTS5 syntax markers (see :data:`_RAW_QUERY_RE`)
    it is returned unchanged so power users keep the operators the tool advertises.
    """
    if _RAW_QUERY_RE.search(query):
        return query
    return ' '.join('"{}"'.format(tok.replace('"', '""')) for tok in query.split())


def _connect_read(db_path: Path) -> sqlite3.Connection:
    """Open a read connection. Caller closes it. Raises ``sqlite3.Error`` on failure."""
    con = sqlite3.connect(str(db_path))
    try:
        con.execute('PRAGMA busy_timeout=5000')
        # WAL lets readers run concurrently with a writer. Persistent per-DB, so
        # setting it here is idempotent and matches the writer.
        con.execute('PRAGMA journal_mode=WAL')
    except sqlite3.Error:
        con.close()
        raise
    return con


def _run(db_path: Path, sql: str, params: tuple) -> list[tuple]:
    """Execute a hit-query; translate an OperationalError into a SearchError.

    Returns raw ``fetchall()`` tuples; callers convert them to :class:`SearchHit`.

    Empty results are a normal ``[]`` (an index with no matching rows), NOT an
    error. A missing table / bad MATCH raises ``sqlite3.OperationalError``, which
    is surfaced as :class:`SearchError` with the FTS5 parser message so the caller
    can report it as a 400.

    A ``no such table`` error is treated as an empty result, not a failure: a
    partially built index (or one where only the other corpus was scanned) may be
    missing this table; querying it should yield nothing rather than 400 the caller.
    """
    con = None
    try:
        con = _connect_read(db_path)
        rows = con.execute(sql, params).fetchall()
        return rows
    except sqlite3.OperationalError as e:
        if 'no such table' in str(e).lower():
            return []
        raise SearchError(str(e)) from e
    except sqlite3.Error as e:
        raise SearchError(str(e)) from e
    finally:
        if con is not None:
            con.close()


def search_logs(db_path: Path, query: str, *, instance: str | None = None,
                role: str | None = None, limit: int = 20) -> list[SearchHit]:
    """Full-text search the log corpus, optionally filtered by instance / role."""
    query = (query or '').strip()
    if not query:
        return []
    if not is_fts5_available():
        raise SearchError(FTS5_UNAVAILABLE_MSG)
    if not Path(db_path).exists():
        return []
    limit = _clamp_limit(limit)

    sql = ('SELECT instance_name, timestamp, role, file_path, line_no, '
           'bm25(log_entries) AS score, '
           "snippet(log_entries, 3, '[', ']', ' … ', 16) "
           'FROM log_entries WHERE log_entries MATCH ?')
    params: list = [_prepare_fts_query(query)]
    if instance:
        sql += ' AND instance_name = ?'
        params.append(instance)
    if role:
        sql += ' AND role = ?'
        params.append(role)
    sql += ' ORDER BY score LIMIT ?'
    params.append(limit)

    rows = _run(db_path, sql, tuple(params))
    return [SearchHit(source='log', name=r[0], file_path=r[3], line_no=int(r[4] or 0),
                      timestamp=r[1] or '', role=r[2] or '', snippet=r[6], score=float(r[5]))
            for r in rows]


def search_knowledge(db_path: Path, query: str, *, source: str | None = None,
                     limit: int = 20) -> list[SearchHit]:
    """Full-text search the knowledge corpus, optionally by ``source`` ('memory'|'skill')."""
    query = (query or '').strip()
    if not query:
        return []
    if not is_fts5_available():
        raise SearchError(FTS5_UNAVAILABLE_MSG)
    if not Path(db_path).exists():
        return []
    limit = _clamp_limit(limit)

    sql = ('SELECT name, type, path, bm25(knowledge_entries) AS score, '
           "snippet(knowledge_entries, 3, '[', ']', ' … ', 16) "
           'FROM knowledge_entries WHERE knowledge_entries MATCH ?')
    params: list = [_prepare_fts_query(query)]
    if source in ('memory', 'skill'):
        sql += ' AND type = ?'
        params.append(source)
    sql += ' ORDER BY score LIMIT ?'
    params.append(limit)

    rows = _run(db_path, sql, tuple(params))
    return [SearchHit(source=r[1], name=r[0], file_path=r[2], line_no=0,
                      timestamp='', role='', snippet=r[4], score=float(r[3]))
            for r in rows]


def search_all(db_path: Path, query: str, *, source: str | None = None,
               instance: str | None = None, role: str | None = None,
               limit: int = 20) -> list[SearchHit]:
    """Unified search across logs and knowledge.

    ``source``: ``'log'`` (logs only), ``'memory'``/``'skill'`` (knowledge only, that
    type), or ``None`` (logs + knowledge). With both corpora, results interleave by
    within-source rank (log#1, knowledge#1, log#2, knowledge#2, …) because bm25
    scores from the two tables are not comparable; the merged list is then clamped
    to ``limit``.
    """
    query = (query or '').strip()
    if not query:
        return []
    if not is_fts5_available():
        raise SearchError(FTS5_UNAVAILABLE_MSG)
    limit = _clamp_limit(limit)

    want_logs = source in (None, 'log')
    want_knowledge = source in (None, 'memory', 'skill')

    logs = (search_logs(db_path, query, instance=instance, role=role, limit=limit)
            if want_logs else [])
    know_source = source if source in ('memory', 'skill') else None
    knowledge = (search_knowledge(db_path, query, source=know_source, limit=limit)
                 if want_knowledge else [])

    if not want_knowledge:
        return logs[:limit]
    if not want_logs:
        return knowledge[:limit]

    merged: list[SearchHit] = []
    for a, b in itertools.zip_longest(logs, knowledge):
        if a is not None:
            merged.append(a)
        if b is not None:
            merged.append(b)
        if len(merged) >= limit:
            break
    return merged[:limit]


def list_instances(db_path: Path, limit: int = 10) -> list[str]:
    """Distinct ``instance_name`` values in the log index, alphabetically, capped at ``limit``.

    A caller hinting at the class-prefix-vs-instance-name footgun (e.g. filtering on
    ``'orchestrator'`` when the indexed names are ``'ACMainDev'``) uses this to show what
    is actually indexed. Returns ``[]`` on a missing / not-yet-built log table (``_run``
    already maps ``no such table`` to empty). Never raises for a missing DB.
    """
    if not Path(db_path).exists():
        return []
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 10
    rows = _run(db_path, 'SELECT DISTINCT instance_name FROM log_entries '
                         'ORDER BY instance_name LIMIT ?', (limit,))
    return [r[0] for r in rows if r[0]]
