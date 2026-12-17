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

#: Unescaped alphanumeric token characters (excluding ``_``, which unicode61
#: treats as a separator by default). A filter value with none of these would
#: tokenize to an empty FTS5 phrase, so pushdown falls back to SQL-only.
_FTS_TOKEN_CHAR_RE = re.compile(r'[^\W_]', re.UNICODE)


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


def _fts_column_filter(column: str, value: str) -> str | None:
    """Return an FTS5 column-filter phrase for ``value``, or None if unsafe.

    The value is quoted so FTS5 tokenizes it with the same unicode61 tokenizer as
    the indexed column. A value with no token characters would produce an empty
    phrase (matching nothing) and could exclude rows the exact SQL filter keeps,
    so callers fall back to SQL-only filtering for such values.
    """
    if not value or any(ord(ch) < 32 for ch in value):
        return None
    if not _FTS_TOKEN_CHAR_RE.search(value):
        return None
    return '{} : "{}"'.format(column, value.replace('"', '""'))


def _match_with_column_filter(base_query: str, column: str | None,
                              value: str | None) -> str:
    """Restrict an FTS5 MATCH to rows whose ``column`` equals ``value``.

    Uses ``q NOT (q NOT column : "value")`` instead of ``q AND column : "value"``:
    the AND form adds the filter phrase to the bm25 term list, so occurrences of
    the filter value in other columns shift scores and ranking. The double-NOT
    form filters to the same set while bm25 scores only the caller's query.
    """
    if not column or not value:
        return base_query
    clause = _fts_column_filter(column, value)
    if clause is None:
        return base_query
    return f'({base_query}) NOT (({base_query}) NOT {clause})'


def _connect_read(db_path: Path) -> sqlite3.Connection:
    """Open a read connection. Caller closes it. Raises ``sqlite3.Error`` on failure."""
    con = sqlite3.connect(str(db_path))
    try:
        con.execute('PRAGMA busy_timeout=5000')
        # WAL mode is persistent per-DB and set once by the writer's connection;
        # read connections do not issue the write-mode pragma on every query.
    except sqlite3.Error:
        con.close()
        raise
    return con


def _execute_rows(con: sqlite3.Connection, sql: str, params: tuple) -> list[tuple]:
    """Run one hit query, mapping ``no such table`` to empty and errors to SearchError."""
    try:
        return con.execute(sql, params).fetchall()
    except sqlite3.OperationalError as e:
        if 'no such table' in str(e).lower():
            return []
        raise SearchError(str(e)) from e
    except sqlite3.Error as e:
        raise SearchError(str(e)) from e


def _run(db_path: Path, sql: str, params: tuple) -> list[tuple]:
    """Execute a hit-query; translate SQLite errors into a SearchError.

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
        return _execute_rows(con, sql, params)
    except sqlite3.OperationalError as e:
        if 'no such table' in str(e).lower():
            return []
        raise SearchError(str(e)) from e
    except sqlite3.Error as e:
        raise SearchError(str(e)) from e
    finally:
        if con is not None:
            con.close()


def _log_query_parts(query: str, instance: str | None, role: str | None,
                     limit: int) -> tuple[str, tuple]:
    """Build the log-corpus SQL and params for one search."""
    base = _prepare_fts_query(query)
    match = _match_with_column_filter(base, 'instance_name', instance)
    sql = ('SELECT instance_name, timestamp, role, file_path, line_no, '
           'bm25(log_entries) AS score, '
           "snippet(log_entries, 3, '[', ']', ' … ', 16) "
           'FROM log_entries WHERE log_entries MATCH ?')
    params: list = [match]
    if instance:
        sql += ' AND instance_name = ?'
        params.append(instance)
    if role:
        sql += ' AND role = ?'
        params.append(role)
    sql += ' ORDER BY score LIMIT ?'
    params.append(limit)
    return sql, tuple(params)


def _knowledge_query_parts(query: str, source: str | None,
                           limit: int) -> tuple[str, tuple]:
    """Build the knowledge-corpus SQL and params for one search."""
    base = _prepare_fts_query(query)
    pushed_source = source if source in ('memory', 'skill') else None
    match = _match_with_column_filter(base, 'type', pushed_source)
    sql = ('SELECT name, type, path, bm25(knowledge_entries) AS score, '
           "snippet(knowledge_entries, 3, '[', ']', ' … ', 16) "
           'FROM knowledge_entries WHERE knowledge_entries MATCH ?')
    params: list = [match]
    if pushed_source:
        sql += ' AND type = ?'
        params.append(pushed_source)
    sql += ' ORDER BY score LIMIT ?'
    params.append(limit)
    return sql, tuple(params)


def _rows_to_log_hits(rows: list[tuple]) -> list[SearchHit]:
    return [SearchHit(source='log', name=r[0], file_path=r[3], line_no=int(r[4] or 0),
                      timestamp=r[1] or '', role=r[2] or '', snippet=r[6], score=float(r[5]))
            for r in rows]


def _rows_to_knowledge_hits(rows: list[tuple]) -> list[SearchHit]:
    return [SearchHit(source=r[1], name=r[0], file_path=r[2], line_no=0,
                      timestamp='', role='', snippet=r[4], score=float(r[3]))
            for r in rows]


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

    sql, params = _log_query_parts(query, instance, role, limit)
    return _rows_to_log_hits(_run(db_path, sql, params))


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

    sql, params = _knowledge_query_parts(query, source, limit)
    return _rows_to_knowledge_hits(_run(db_path, sql, params))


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
    if not want_logs and not want_knowledge:
        return []
    if not Path(db_path).exists():
        return []

    log_sql = log_params = know_sql = know_params = None
    if want_logs:
        log_sql, log_params = _log_query_parts(query, instance, role, limit)
    know_source = source if source in ('memory', 'skill') else None
    if want_knowledge:
        know_sql, know_params = _knowledge_query_parts(query, know_source, limit)

    # One read connection for both corpus queries instead of opening a fresh
    # connection per table (each open re-runs pragmas / schema lookup).
    con = None
    try:
        con = _connect_read(db_path)
        log_rows = _execute_rows(con, log_sql, log_params) if want_logs else []
        know_rows = _execute_rows(con, know_sql, know_params) if want_knowledge else []
    except sqlite3.OperationalError as e:
        if 'no such table' in str(e).lower():
            log_rows, know_rows = [], []
        else:
            raise SearchError(str(e)) from e
    except sqlite3.Error as e:
        raise SearchError(str(e)) from e
    finally:
        if con is not None:
            con.close()

    logs = _rows_to_log_hits(log_rows)
    knowledge = _rows_to_knowledge_hits(know_rows)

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
