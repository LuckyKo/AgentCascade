"""Tests for the log-corpus side of the SQLite FTS5 index (``log_index.indexer``).

Covers the incremental contract: the first build indexes every message entry and
skips wrapper/marker/blank/malformed lines; an unchanged re-run consumes nothing; an
append indexes ONLY the new line (proving the ``indexed_lines`` physical-line cursor
neither double- nor under-indexes when the consumed prefix contained non-entry
lines); and an inode change / shrink forces a full re-scan (compaction correctness).
Also the query surface: bm25 ordering, boolean + phrase MATCHes, instance / role
filters, and snippet highlighting.

No production config is touched — everything runs under ``tmp_path``.
"""

import json
import os
import sqlite3

import pytest

from agent_cascade.log_index import (
    DEFAULT_DB_NAME,
    index_path_for,
    search_logs,
    update_index,
)

METADATA = {'metadata': {'instance_name': 'orch', 'agent_class': 'orchestrator'}}


def _entry(role, content, ts='2026-01-01T00:00:00', **extra):
    line = {'role': role, 'content': content, 'timestamp': ts}
    line.update(extra)
    return json.dumps(line)


def _write_log(path, lines):
    """Write physical JSONL lines joined by newline, single trailing newline."""
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _append_log(path, lines):
    with path.open('a', encoding='utf-8') as f:
        for ln in lines:
            f.write(ln + '\n')


def _row_count(db, table='log_entries'):
    con = sqlite3.connect(str(db))
    try:
        return con.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
    finally:
        con.close()


@pytest.fixture
def log_dir(tmp_path):
    d = tmp_path / 'logs'
    d.mkdir()
    return d


class TestInitialBuild:

    def test_indexes_entries_skips_wrapper_marker_blank_malformed(self, log_dir):
        """First pass turns message dicts into rows and ignores everything else."""
        f = log_dir / 'orch.jsonl'
        _write_log(f, [
            json.dumps(METADATA),                       # wrapper (skip)
            json.dumps({'event': 'turn_start'}),         # marker (skip)
            '',                                         # blank (skip)
            'this is not json',                         # malformed (skip)
            _entry('user', 'deploy the alpha widget'),
            _entry('assistant', 'widget deploy complete', reasoning_content='planning'),
            _entry('tool', '{"ok": true}'),
        ])

        counts = update_index(log_dir, sync=True)
        assert counts['indexed'] == 3
        assert counts['rescanned'] == 0
        assert counts['errors'] == 0
        # Wrapper + marker + blank + malformed = 4 non-entry physical lines.
        assert counts['skipped'] == 4
        assert _row_count(index_path_for(log_dir)) == 3

    def test_instance_name_taken_from_metadata_wrapper(self, log_dir):
        """instance_name is the wrapper's value, not the file stem."""
        f = log_dir / 'some_other_stem.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'hello there')])
        update_index(log_dir, sync=True)
        hits = search_logs(index_path_for(log_dir), 'hello', instance='orch')
        assert len(hits) == 1
        assert hits[0].name == 'orch'

    def test_metadata_wrapper_without_instance_name_falls_back_to_stem(self, log_dir):
        """No ``instance_name`` in the wrapper -> file stem is used."""
        f = log_dir / 'fallback.jsonl'
        _write_log(f, [json.dumps({'metadata': {'agent_class': 'x'}}),
                       _entry('user', 'hello there')])
        update_index(log_dir, sync=True)
        hits = search_logs(index_path_for(log_dir), 'hello')
        assert hits[0].name == 'fallback'


class TestIncremental:

    def test_second_call_with_no_changes_indexes_zero(self, log_dir):
        """An unchanged file is skipped entirely (stat equality fast path)."""
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'one'), _entry('user', 'two')])
        update_index(log_dir, sync=True)
        counts = update_index(log_dir, sync=True)
        assert counts == {'indexed': 0, 'skipped': 0, 'rescanned': 0, 'errors': 0,
                          'knowledge_indexed': 0, 'knowledge_skipped': 0,
                          'knowledge_partial': False}
        assert _row_count(index_path_for(log_dir)) == 2

    def test_append_indexes_only_the_new_line(self, log_dir):
        """Appending appends exactly one row; earlier entries are never re-indexed."""
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'alpha'), _entry('user', 'beta')])
        update_index(log_dir, sync=True)
        _append_log(f, [_entry('user', 'gamma')])
        counts = update_index(log_dir, sync=True)
        assert counts['indexed'] == 1
        assert counts['rescanned'] == 0
        assert _row_count(index_path_for(log_dir)) == 3
        assert len(search_logs(index_path_for(log_dir), 'gamma')) == 1

    def test_incomplete_trailing_line_deferred_then_indexed(self, log_dir):
        """A trailing line without a newline is an in-progress write.

        It must NOT be counted into the ``indexed_lines`` cursor (else the completed
        line is skipped as already-seen on the next pass), and must be indexed
        exactly once after its newline lands. Guards the partial-line cursor bug.
        """
        f = log_dir / 'orch.jsonl'
        # Two newline-terminated lines + a third WITHOUT a trailing newline.
        f.write_text(
            json.dumps(METADATA) + '\n' + _entry('user', 'completealpha') + '\n'
            + _entry('user', 'partialbeta'),   # in-progress: no terminator
            encoding='utf-8')
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        # Only the two terminated lines are consumed; the partial beta is deferred.
        assert len(search_logs(db, 'completealpha')) == 1
        assert len(search_logs(db, 'partialbeta')) == 0

        # The write completes: beta gets its newline and a new gamma line follows.
        with f.open('a', encoding='utf-8') as fh:
            fh.write('\n' + _entry('user', 'followupgamma') + '\n')
        second = update_index(log_dir, sync=True)
        # beta is now indexed exactly once (not skipped, not doubled), gamma too.
        assert len(search_logs(db, 'partialbeta')) == 1
        assert len(search_logs(db, 'followupgamma')) == 1
        assert len(search_logs(db, 'completealpha')) == 1
        assert _row_count(db) == 3
        assert second['rescanned'] == 0  # same inode, append path

    def test_cursor_survives_mixed_content_prefix_no_double_indexing(self, log_dir):
        """The ``indexed_lines`` cursor counts PHYSICAL lines (incl. skipped ones).

        The pre-append content mixes wrapper + marker + blank + malformed + entries,
        so a byte/entry-only cursor would misalign. Appending after that must index
        only the new line and leave the row count consistent (no double, no under).
        """
        f = log_dir / 'orch.jsonl'
        _write_log(f, [
            json.dumps(METADATA),
            json.dumps({'event': 'x'}),
            '',
            'nope',
            _entry('user', 'keepme one'),
            json.dumps({'event': 'y'}),
            _entry('user', 'keepme two'),
        ])  # 7 physical lines, 2 entries
        first = update_index(log_dir, sync=True)
        assert first['indexed'] == 2
        assert first['skipped'] == 5
        _append_log(f, [_entry('user', 'brand new')])
        second = update_index(log_dir, sync=True)
        assert second['indexed'] == 1
        assert second['skipped'] == 0
        total = _row_count(index_path_for(log_dir))
        assert total == 3  # 2 + 1, no double-indexing
        # Both keepme entries still present exactly once each (no duplication).
        assert sum(h.line_no for h in search_logs(index_path_for(log_dir), 'keepme')) == 5 + 7

    def test_inode_change_or_shrink_triggers_rescan(self, log_dir):
        """A re-written file (different inode, or shrunk) forces a full re-index.

        Simulates ``rewrite_log_with_history`` (atomic temp + ``os.replace``): old
        content is gone from the index, only the rewritten lines remain.
        """
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'obsolete apple'),
                       _entry('user', 'obsolete pear')])
        update_index(log_dir, sync=True)
        # Rewrite with fewer, different lines (new inode + shrink).
        _write_log(f, [json.dumps(METADATA), _entry('user', 'fresh grape')])
        counts = update_index(log_dir, sync=True)
        assert counts['rescanned'] >= 1
        assert counts['indexed'] == 1
        assert len(search_logs(index_path_for(log_dir), 'apple')) == 0
        assert len(search_logs(index_path_for(log_dir), 'grape')) == 1
        assert _row_count(index_path_for(log_dir)) == 1


class TestQuery:

    @pytest.fixture
    def db(self, log_dir):
        f = log_dir / 'orch.jsonl'
        _write_log(f, [
            json.dumps(METADATA),
            _entry('user', 'deploy the alpha widget now'),
            _entry('assistant', 'widget deploy complete'),
            _entry('tool', '{"status": "ok", "detail": "apple banana cherry"}'),
        ])
        update_index(log_dir, sync=True)
        return index_path_for(log_dir)

    def test_snippet_brackets_the_match(self, db):
        hits = search_logs(db, 'deploy')
        assert hits and all('[deploy]' in h.snippet for h in hits)

    def test_role_and_instance_filters(self, db):
        assert len(search_logs(db, 'deploy', role='user')) == 1
        assert len(search_logs(db, 'deploy', role='assistant')) == 1
        assert len(search_logs(db, 'deploy', role='tool')) == 0
        assert len(search_logs(db, 'deploy', instance='orch')) == 2
        assert len(search_logs(db, 'deploy', instance='nope')) == 0

    def test_boolean_or_query(self, db):
        hits = search_logs(db, 'apple OR banana')
        assert len(hits) == 1  # only the tool line contains either token

    def test_phrase_query(self, db):
        """A quoted phrase matches only the doc with that exact word sequence."""
        hits = search_logs(db, '"alpha widget"')
        assert len(hits) == 1
        assert hits[0].role == 'user'  # only the user line has "alpha widget" together
        # Reversed order does NOT match; a bare (unquoted) query is implicit AND.
        assert search_logs(db, '"widget alpha"') == []
        assert len(search_logs(db, 'widget alpha')) == 1

    def test_bm25_orders_by_relevance(self, log_dir):
        """Higher term-frequency doc ranks before a dilute one for the same token."""
        f = log_dir / 'bm25.jsonl'
        _write_log(f, [
            json.dumps(METADATA),
            _entry('user', 'quantum'),
            _entry('assistant', 'quantum and many filler words that dilute the signal here'),
        ])
        update_index(log_dir, sync=True)
        hits = search_logs(index_path_for(log_dir), 'quantum')
        assert len(hits) == 2
        # bm25 is lower (better) for the terse doc; line 2 is the terse one.
        assert hits[0].line_no == 2
        assert hits[0].score <= hits[1].score

    def test_limit_clamped_at_both_ends(self, db):
        assert len(search_logs(db, 'deploy', limit=0)) >= 1     # clamp up to 1
        assert len(search_logs(db, 'deploy', limit=100000)) <= 200  # clamp down to 200

    def test_empty_query_returns_empty(self, db):
        assert search_logs(db, '   ') == []


class TestDbLocation:

    def test_index_db_lives_in_log_dir(self, log_dir):
        """The DB path is ``<log_dir>/log_index.db`` (inherits instance-dir isolation)."""
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'hi')])
        update_index(log_dir, sync=True)
        expected = log_dir / DEFAULT_DB_NAME
        assert index_path_for(log_dir) == expected
        assert expected.exists()
