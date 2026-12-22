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
    search_all,
    search_knowledge,
    search_logs,
    update_index,
)
from agent_cascade.log_index.indexer import LogIndexer

METADATA = {'metadata': {'instance_name': 'orch', 'agent_class': 'orchestrator'}}


def _entry(role, content, ts='2026-01-01T00:00:00', **extra):
    line = {'role': role, 'content': content, 'timestamp': ts}
    line.update(extra)
    return json.dumps(line)


def _write_log(path, lines):
    """Write physical JSONL lines joined by newline, single trailing newline.

    BUG_0476: the FTS indexer is manifest-only, so also mint a sessions/ manifest
    referencing this log (the production path mints one at session creation).
    """
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    _mint_manifest(path.parent, path.stem)


def _append_log(path, lines):
    with path.open('a', encoding='utf-8') as f:
        for ln in lines:
            f.write(ln + '\n')
    _mint_manifest(path.parent, path.stem)


def _mint_manifest(log_dir, stem):
    """Mint a sessions/ manifest pointing at ``<log_dir>/<stem>.jsonl`` (BUG_0476).

    The FTS indexer enumerates logs via the session-file manifests, so a bare
    ``*.jsonl`` with no manifest is not indexed. The production path mints a
    manifest at session creation; these tests mint one directly so the
    manifest-only indexer picks up the log they write.
    """
    from agent_cascade.session_file import (
        SessionFile, session_files_dir_for_log_dir, write_session_file,
    )
    write_session_file(
        SessionFile(
            session_id=stem,
            agent_class='',
            instance_name='',
            active_log_path=str(log_dir / f'{stem}.jsonl'),
        ),
        session_files_dir_for_log_dir(log_dir),
    )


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


class TestUnicodeLineSeparators:
    """Regression for the M1 ``splitlines()`` bug: a raw U+2028/U+2029 inside a JSON
    string value must NOT split the physical JSONL line. The log writer emits these
    characters raw (``ensure_ascii=False``); ``splitlines()`` treated them as line
    breaks, which dropped the record from the index and corrupted the append cursor.
    """

    def _raw_2028_line(self, content):
        # ensure_ascii=False keeps U+2028 RAW in the serialized line — exactly what
        # the real agent logger writes to the JSONL file.
        return json.dumps({'role': 'user', 'content': content,
                           'timestamp': '2026-01-01T00:00:00'}, ensure_ascii=False)

    def test_raw_2028_in_content_is_a_single_indexed_row(self, log_dir):
        line = self._raw_2028_line('before\u2028after quantum')
        assert '\u2028' in line and '\n' not in line  # sanity: one physical line
        f = log_dir / 'orch.jsonl'
        f.write_text('\n'.join([json.dumps(METADATA), line]) + '\n', encoding='utf-8')
        _mint_manifest(f.parent, f.stem)
        counts = update_index(log_dir, sync=True)
        # One record line -> exactly one indexed row (not 0 dropped, not 2 fragments).
        assert counts['indexed'] == 1
        assert _row_count(index_path_for(log_dir)) == 1
        # The token AFTER the U+2028 is searchable, proving the line stayed whole.
        assert len(search_logs(index_path_for(log_dir), 'quantum')) == 1

    def test_raw_2028_does_not_double_index_on_append(self, log_dir):
        line = self._raw_2028_line('keep\u2028me alpha')
        f = log_dir / 'orch.jsonl'
        f.write_text('\n'.join([json.dumps(METADATA), line]) + '\n', encoding='utf-8')
        _mint_manifest(f.parent, f.stem)
        update_index(log_dir, sync=True)
        _append_log(f, [_entry('user', 'followup beta')])
        second = update_index(log_dir, sync=True)
        # Only the new line is indexed; the U+2028 line is not re-indexed (cursor ok).
        assert second['indexed'] == 1
        assert _row_count(index_path_for(log_dir)) == 2


class TestIncremental:

    def test_second_call_with_no_changes_indexes_zero(self, log_dir):
        """An unchanged file is skipped entirely (stat equality fast path)."""
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'one'), _entry('user', 'two')])
        update_index(log_dir, sync=True)
        counts = update_index(log_dir, sync=True)
        # last_build_ts is a wall-clock float stamped on every committed pass
        # (BUG_0679), so it can't be pinned by equality — assert it exists and is
        # positive, then compare the rest of the (now 3-key-wider) shape exactly.
        last_build_ts = counts.pop('last_build_ts')
        assert isinstance(last_build_ts, float) and last_build_ts > 0
        assert counts == {'indexed': 0, 'skipped': 0, 'rescanned': 0, 'errors': 0,
                          'log_partial': False,
                          'log_files_total': 1, 'log_files_done': 1,
                          'knowledge_indexed': 0, 'knowledge_skipped': 0,
                          'knowledge_partial': False,
                          'knowledge_files_total': 0, 'knowledge_files_done': 0,
                          'pruned_log_files': 0, 'pruned_knowledge_files': 0,
                          'evicted_log_rows': 0,
                          'log_indexed_files': 1, 'knowledge_indexed_files': 0}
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
        _mint_manifest(f.parent, f.stem)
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

    def test_append_ranges_multiple_passes_and_rescan_removes_all_old_rows(self, log_dir):
        """Rowid ranges across interleaved append passes are all deleted on rescan.

        Appending to ``a`` after ``b`` has rows gives ``a`` two disjoint rowid
        ranges; a later full rescan must delete both old ranges (not just the
        latest one) so stale entries never linger beside the new content.
        """
        a = log_dir / 'a.jsonl'
        b = log_dir / 'b.jsonl'
        _write_log(a, [json.dumps(METADATA), _entry('user', 'alpha one')])
        _write_log(b, [json.dumps(METADATA), _entry('user', 'beta one')])
        update_index(log_dir, sync=True)
        _append_log(a, [_entry('user', 'alpha two')])
        update_index(log_dir, sync=True)
        _append_log(a, [_entry('user', 'alpha three')])
        counts = update_index(log_dir, sync=True)
        assert counts['indexed'] == 1
        db = index_path_for(log_dir)
        assert _row_count(db) == 4
        # Rewrite ``a``: the old two-range row set must be removed completely.
        _write_log(a, [json.dumps(METADATA), _entry('user', 'alpha fresh')])
        update_index(log_dir, sync=True)
        assert _row_count(db) == 2                       # beta one + alpha fresh
        assert len(search_logs(db, 'alpha three')) == 0
        assert len(search_logs(db, 'alpha fresh')) == 1
        assert len(search_logs(db, 'beta one')) == 1

    def test_prune_removes_rows_from_multiple_append_ranges(self, log_dir):
        """Dead-file prune deletes every tracked range of an appended file."""
        a = log_dir / 'a.jsonl'
        b = log_dir / 'b.jsonl'
        _write_log(a, [json.dumps(METADATA), _entry('user', 'alpha one')])
        _write_log(b, [json.dumps(METADATA), _entry('user', 'beta one')])
        update_index(log_dir, sync=True)
        _append_log(a, [_entry('user', 'alpha two')])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        assert _row_count(db) == 3
        a.unlink()
        pruned = update_index(log_dir, sync=True, prune_dead_files=True)
        assert pruned['pruned_log_files'] == 1
        assert _row_count(db) == 1
        assert len(search_logs(db, 'alpha one')) == 0
        assert len(search_logs(db, 'alpha two')) == 0
        assert len(search_logs(db, 'beta one')) == 1

    def test_legacy_db_without_range_tracking_falls_back_and_rebuilds(self, log_dir):
        """A DB predating ``log_file_ranges``/``log_index_state`` still appends correctly.

        Missing ranges force a full rescan (delete via the scan-based file_path
        fallback, not a partial append) and then record fresh ranges; no duplicate
        or missing rows result.
        """
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'alpha')])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        con = sqlite3.connect(str(db))
        try:
            con.execute('DELETE FROM log_file_ranges')
            con.execute('DELETE FROM log_index_state')
            con.commit()
        finally:
            con.close()
        _append_log(f, [_entry('user', 'beta')])
        counts = update_index(log_dir, sync=True)
        assert counts['rescanned'] == 1
        assert counts['indexed'] == 2                    # full rescan: alpha + beta
        assert _row_count(db) == 2
        assert len(search_logs(db, 'alpha')) == 1
        assert len(search_logs(db, 'beta')) == 1
        # Ranges rebuilt: pruning the now-dead file removes every row.
        f.unlink()
        pruned = update_index(log_dir, sync=True, prune_dead_files=True)
        assert pruned['pruned_log_files'] == 1
        assert _row_count(db) == 0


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

    def test_missing_knowledge_table_returns_empty(self, db):
        """M2: a partially built index (knowledge table absent) yields [], not an error.

        ``_run`` maps a 'no such table' OperationalError to an empty result so a
        log-only search (or a half-built index) is not 400'd. A genuine bad MATCH
        still raises SearchError, so this must not be confused with swallowing.
        """
        con = sqlite3.connect(str(db))
        try:
            con.execute('DROP TABLE knowledge_entries')
            con.commit()
        finally:
            con.close()
        assert search_knowledge(db, 'anything') == []
        assert search_all(db, 'anything', source='memory') == []
        # The log corpus is untouched by the drop and still queries.
        assert len(search_logs(db, 'deploy')) >= 1


class TestInstanceFilterPushdown:
    """The instance filter runs as an FTS5 column filter plus the exact SQL filter.

    Regression guards: pushing it into MATCH must not alter bm25 scores/ranking
    (the double-NOT form excludes the filter term from scoring), must compose with
    raw FTS5 expressions, and must fall back to SQL-only for values that tokenize
    to an empty FTS5 phrase (e.g. punctuation-only instance names).
    """

    @pytest.fixture
    def db(self, log_dir):
        _write_log(log_dir / 'alpha.jsonl', [
            json.dumps({'metadata': {'instance_name': 'alpha'}}),
            _entry('user', 'quantum alpha alpha', ts='2026-01-01T00:00:00'),
            _entry('user', 'quantum', ts='2026-01-01T00:00:01'),
        ])
        _write_log(log_dir / 'beta.jsonl', [
            json.dumps({'metadata': {'instance_name': 'beta'}}),
            _entry('user', 'quantum beta', ts='2026-01-01T00:00:00'),
        ])
        update_index(log_dir, sync=True)
        return index_path_for(log_dir)

    def test_instance_filter_preserves_bm25_scores(self, db):
        all_hits = search_logs(db, 'quantum')
        unfiltered_scores = {(h.file_path, h.line_no): h.score
                             for h in all_hits if h.name == 'alpha'}
        filtered = search_logs(db, 'quantum', instance='alpha')
        assert len(filtered) == 2
        assert all(h.name == 'alpha' for h in filtered)
        for h in filtered:
            assert h.score == pytest.approx(unfiltered_scores[(h.file_path, h.line_no)])

    def test_instance_filter_composes_with_raw_or_query(self, db):
        hits = search_logs(db, 'quantum OR beta', instance='beta')
        assert len(hits) == 1 and hits[0].name == 'beta'
        alpha_hits = search_logs(db, 'quantum OR beta', instance='alpha')
        assert len(alpha_hits) == 2
        assert all(h.name == 'alpha' for h in alpha_hits)

    def test_punctuation_only_instance_falls_back_to_sql_filter(self, log_dir):
        _write_log(log_dir / 'dash.jsonl', [
            json.dumps({'metadata': {'instance_name': '---'}}),
            _entry('user', 'needle in haystack'),
        ])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        hits = search_logs(db, 'needle', instance='---')
        assert len(hits) == 1 and hits[0].name == '---'

    def test_instance_names_with_punctuation_and_quotes_filter_exactly(self, log_dir):
        names = ['ACMainDev', 'a-b', 'a_b', 'x"y']
        for i, name in enumerate(names):
            _write_log(log_dir / f'inst{i}.jsonl', [
                json.dumps({'metadata': {'instance_name': name}}),
                _entry('user', f'needle for {name}'),
            ])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        for name in names:
            hits = search_logs(db, 'needle', instance=name)
            assert [h.name for h in hits] == [name]

    def test_instance_filter_composes_with_raw_not_query(self, db):
        # 'beta' appears only in the beta instance's row (+ its instance_name).
        hits = search_logs(db, 'quantum NOT beta', instance='alpha')
        assert len(hits) == 2 and all(h.name == 'alpha' for h in hits)
        assert search_logs(db, 'quantum NOT beta', instance='beta') == []


class TestMetacharQueries:
    """BUG_0536: plain hyphenated / colonized search terms must match literally.

    ``_prepare_fts_query`` neutralizes FTS5 operators (``-``, ``:``, ``*``) by
    default — quoting each whitespace-separated token as a string literal — so a
    hyphenated skill/memory name no longer parses as ``reload NOT apply`` ("no such
    column: apply"), while a genuine raw-FTS5 query passes through unchanged.
    """

    @pytest.fixture
    def db(self, log_dir):
        f = log_dir / 'meta.jsonl'
        _write_log(f, [
            json.dumps(METADATA),
            _entry('user', 'reload apply gate on item staleness'),
            _entry('tool', 'a b colon separated fragment'),
            _entry('assistant', 'alpha beta gamma quick brown fox'),
            _entry('user', 'deploy the widget now'),
        ])
        update_index(log_dir, sync=True)
        return index_path_for(log_dir)

    def test_hyphenated_term_matches_literally(self, db):
        # The everyday skill/memory-name case: a literal phrase, NOT ``reload NOT
        # apply``. Returns hits instead of raising ``SearchError``.
        assert len(search_logs(db, 'reload-apply-gate-on-item-staleness')) == 1

    def test_hyphenated_term_absent_is_clean_empty(self, db):
        # Still no parse error when the term is simply absent from the corpus.
        assert search_logs(db, 'no-such-widget-name') == []

    def test_colonized_term_matches_literally(self, db):
        # ``a:b`` is not a column filter; escaped, it matches the ``a b`` token pair.
        assert len(search_logs(db, 'a:b')) == 1

    def test_metachar_term_on_knowledge_does_not_raise(self, db):
        # FTS5 parses MATCH even on an empty corpus, so an unescaped hyphenated term
        # would raise "no such column" here too; escaped it is a clean empty result.
        assert search_knowledge(db, 'reload-apply-gate-on-item-staleness') == []
        # search_all inherits the escape: the log hit survives, the (empty) knowledge
        # side contributes nothing -> exactly 1, not a vacuous "is not None".
        assert len(search_all(db, 'reload-apply-gate-on-item-staleness')) == 1

    def test_power_user_operators_pass_through(self, db):
        assert len(search_logs(db, 'alpha AND beta')) == 1
        assert len(search_logs(db, 'alpha OR reload')) == 2

    def test_power_user_quoted_phrase_passes_through(self, db):
        assert len(search_logs(db, '"quick brown"')) == 1
        assert search_logs(db, '"brown quick"') == []  # order-sensitive phrase survives

    def test_plain_literal_still_matches(self, db):
        assert len(search_logs(db, 'deploy')) == 1

    def test_prepare_fts_query_escapes_or_passes_through(self):
        """Single source of truth: default literal-escape, raw pass-through on markers."""
        from agent_cascade.log_index.search import _prepare_fts_query
        assert _prepare_fts_query('reload-apply') == '"reload-apply"'
        assert _prepare_fts_query('a:b') == '"a:b"'
        assert _prepare_fts_query('widget alpha') == '"widget" "alpha"'
        # Uppercase operators / wildcard / parens / quotes are raw FTS5 -> unchanged.
        assert _prepare_fts_query('alpha AND beta') == 'alpha AND beta'
        assert _prepare_fts_query('"quick brown"') == '"quick brown"'
        assert _prepare_fts_query('x*y') == 'x*y'
        assert _prepare_fts_query('paren (x)') == 'paren (x)'


class TestDbLocation:

    def test_index_db_lives_in_log_dir(self, log_dir):
        """The DB path is ``<log_dir>/log_index.db`` (inherits instance-dir isolation)."""
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'hi')])
        update_index(log_dir, sync=True)
        expected = log_dir / DEFAULT_DB_NAME
        assert index_path_for(log_dir) == expected
        assert expected.exists()


class TestByteCursorMigration:

    def test_null_byte_cursor_falls_back_to_full_rescan(self, log_dir):
        """A meta row with a NULL ``indexed_bytes`` (a DB that predates the column)
        must still index an append correctly via full re-scan — no under/over-index.

        Guard: without the ``indexed_bytes is not None`` check, the grew path would
        treat a NULL offset as "seek to 0 / skip N lines", re-indexing the already-
        stored prefix under shifted line numbers (duplicates). The assertion on the
        exact row count and per-token count catches that.
        """
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'alpha'), _entry('user', 'beta')])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        # Simulate a pre-migration row: blank the byte cursor but keep mtime/size/
        # inode, so the next append still enters the grew branch and must NOT trust
        # the missing offset.
        con = sqlite3.connect(str(db))
        try:
            con.execute('UPDATE log_index_meta SET indexed_bytes = NULL')
            con.commit()
        finally:
            con.close()
        _append_log(f, [_entry('user', 'gamma')])
        update_index(log_dir, sync=True)
        assert _row_count(db) == 3                       # alpha, beta, gamma — no dup, none missed
        assert len(search_logs(db, 'alpha')) == 1
        assert len(search_logs(db, 'beta')) == 1
        assert len(search_logs(db, 'gamma')) == 1

    def test_zero_byte_cursor_grow_append_indexes_at_correct_line(self, log_dir):
        """Regression: a file first indexed WHILE EMPTY persists a
        (indexed_lines=0, indexed_bytes=0) cursor. The next append must seek to
        byte 0 — not skip the seek. The old ``if base_bytes:`` guard skipped the
        seek on a zero cursor, but ``readline()`` had already consumed line 1, so
        the first content line was dropped and every line number shifted by one.

        Asserting the EXACT line_no of the first content entry catches both the
        drop and the off-by-one. (Buggy: the entry lands at line_no 1; correct: 2,
        because the metadata wrapper is line 1.)
        """
        f = log_dir / 'orch.jsonl'
        f.write_text('', encoding='utf-8')               # logger-created empty file
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        assert _row_count(db) == 0                       # nothing indexable yet
        # Cursor is (lines=0, bytes=0); grow the file and re-index.
        _append_log(f, [json.dumps(METADATA), _entry('user', 'firstline')])
        update_index(log_dir, sync=True)
        con = sqlite3.connect(str(db))
        try:
            line_nos = [r[0] for r in con.execute(
                'SELECT line_no FROM log_entries WHERE content LIKE ?',
                ('%firstline%',)).fetchall()]
        finally:
            con.close()
        assert line_nos == [2]                           # present, at line 2 — no drop, no shift


class TestPerFileRollback:

    def test_failed_rescan_restores_old_rows_without_leak(self, log_dir, monkeypatch):
        """A re-scan that fails AFTER the old rows are DELETEd must roll back only
        that file (savepoint) — the old rows survive, nothing half-written, and a
        healthy sibling stays committed.

        Guard: remove the ROLLBACK TO/RELEASE on the failure path and the open
        savepoint is folded into the pass-level commit, so the bad file's DELETE
        lands and its rows silently vanish. This test asserts they are still there.
        """
        from agent_cascade.log_index import indexer as _ix

        good = log_dir / 'good.jsonl'
        bad = log_dir / 'bad.jsonl'
        _write_log(good, [json.dumps(METADATA), _entry('user', 'keep goodline')])
        _write_log(bad, [json.dumps(METADATA), _entry('user', 'keep badline')])
        db = index_path_for(log_dir)
        update_index(log_dir, sync=True)
        assert _row_count(db) == 2

        # Rewrite the bad file SHORTER (a shrink, same inode) with content whose
        # message line carries a marker the patched parser turns into a hard error.
        # Shrink forces the non-append full-rescan path: the old rows are DELETEd,
        # then the re-index dies on the marker line before inserting anything new.
        _write_log(bad, [json.dumps(METADATA), _entry('user', 'BOOM')])
        orig = _ix.LogIndexer._parse_entry_line

        def boom(self, line, instance_default):
            if 'BOOM' in line:
                raise RuntimeError('injected parse failure')
            return orig(self, line, instance_default)

        monkeypatch.setattr(_ix.LogIndexer, '_parse_entry_line', boom)
        counts = update_index(log_dir, sync=True)

        # Failed re-scan rolled back: old rows restored, new content never committed,
        # the healthy file unaffected. errors == 1 proves the bad file was attempted.
        assert counts['errors'] == 1
        assert len(search_logs(db, 'keep badline')) == 1   # restored by the savepoint
        assert len(search_logs(db, 'BOOM')) == 0           # never committed
        assert len(search_logs(db, 'keep goodline')) == 1


class TestFileProgressCounts:
    """The ``*_files_total`` / ``*_files_done`` counters that let a partial build
    report progress. ``done`` counts every file the scan reached, so it equals
    ``total`` whenever the pass is not partial."""

    def test_log_files_count_only_jsonl_files(self, log_dir):
        """files_total counts only ``*.jsonl`` files; done==total on a full pass."""
        _write_log(log_dir / 'a.jsonl', [json.dumps(METADATA), _entry('user', 'one')])
        _write_log(log_dir / 'b.jsonl', [json.dumps(METADATA), _entry('user', 'two')])
        (log_dir / 'ignore.txt').write_text('not a log', encoding='utf-8')  # distractor
        counts = update_index(log_dir, sync=True)
        assert counts['log_files_total'] == 2      # the .txt is not counted
        assert counts['log_partial'] is False
        # Not partial: every file found was reached this pass.
        assert counts['log_files_done'] == counts['log_files_total']

    def test_knowledge_files_count_memories_and_skills(self, log_dir, tmp_path):
        """knowledge_files_total spans vault ``*.md`` plus ``*/SKILL.md`` files."""
        vault = tmp_path / 'vault'
        vault.mkdir()
        (vault / 'm1.md').write_text('quantum memory one', encoding='utf-8')
        (vault / 'm2.md').write_text('quantum memory two', encoding='utf-8')
        skill = tmp_path / 'skills' / 'skl'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('a skill body', encoding='utf-8')
        counts = update_index(log_dir, vault_roots=[vault],
                              skill_root=tmp_path / 'skills', sync=True)
        assert counts['knowledge_files_total'] == 3   # 2 memories + 1 skill
        assert counts['knowledge_files_done'] == 3
        assert counts['knowledge_partial'] is False

    def test_empty_corpora_report_zero_counts(self, log_dir):
        """No log files and no vault/skill: totals and done are 0, not an error."""
        counts = update_index(log_dir, sync=True)
        assert (counts['log_files_total'], counts['log_files_done']) == (0, 0)
        assert (counts['knowledge_files_total'], counts['knowledge_files_done']) == (0, 0)


def _meta_count(db, table='log_index_meta'):
    con = sqlite3.connect(str(db))
    try:
        return con.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
    finally:
        con.close()


class TestRetentionPrune:
    """BUG_0470 bounded retention: dead-file prune (default ON) + opt-in size cap.

    Mirrors the incremental fixtures above; every case runs under ``tmp_path``.
    """

    def test_prune_removes_rows_for_absent_file(self, log_dir):
        """(A-on) A rotated-away log's rows and meta cursor are both dropped."""
        f = log_dir / 'gone.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'one'),
                       _entry('user', 'two'), _entry('user', 'three')])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        assert _row_count(db) == 3
        assert _meta_count(db) == 1
        f.unlink()
        counts = update_index(log_dir, sync=True, prune_dead_files=True)
        assert counts['pruned_log_files'] == 1
        assert _row_count(db) == 0          # dead file's rows gone
        assert _meta_count(db) == 0         # its cursor reset (reappear → full scan)

    def test_prune_keeps_rows_for_present_file(self, log_dir):
        """(A-on) Only the dead file's rows/meta go; the present file stays searchable."""
        keep = log_dir / 'keep.jsonl'
        gone = log_dir / 'gone.jsonl'
        _write_log(keep, [json.dumps(METADATA), _entry('user', 'keeper quantum')])
        _write_log(gone, [json.dumps(METADATA), _entry('user', 'doomed quantum')])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        assert _row_count(db) == 2
        gone.unlink()
        update_index(log_dir, sync=True, prune_dead_files=True)
        assert _row_count(db) == 1
        assert _meta_count(db) == 1
        hits = search_logs(db, 'quantum')
        assert len(hits) == 1 and 'keeper' in hits[0].snippet  # present hit intact

    def test_prune_noop_when_prune_disabled(self, log_dir):
        """(A-off) With pruning disabled, a dead file's rows/meta survive unchanged."""
        f = log_dir / 'gone.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'one')])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        f.unlink()
        counts = update_index(log_dir, sync=True, prune_dead_files=False)
        assert counts['pruned_log_files'] == 0
        assert _row_count(db) == 1
        assert _meta_count(db) == 1

    def test_dead_file_reappearing_reindexes_from_scratch(self, log_dir):
        """Prune's meta-cursor reset heals a file that reappears (no stale cursor)."""
        f = log_dir / 'a.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'one')])
        update_index(log_dir, sync=True)
        f.unlink()
        update_index(log_dir, sync=True, prune_dead_files=True)   # meta reset
        assert _meta_count(index_path_for(log_dir)) == 0
        # Reappear with the SAME first entry plus an extra one → full re-scan.
        _write_log(f, [json.dumps(METADATA), _entry('user', 'one'), _entry('user', 'two')])
        counts = update_index(log_dir, sync=True, prune_dead_files=True)
        db = index_path_for(log_dir)
        assert _row_count(db) == 2          # both lines re-indexed
        assert counts['pruned_log_files'] == 0

    def test_prune_does_not_drop_knowledge_on_log_only_pass(self, log_dir, tmp_path):
        """Scope guard: a log-only pass (include_knowledge=False) never prunes knowledge."""
        vault = tmp_path / 'vault'
        vault.mkdir()
        mem = vault / 'm1.md'
        mem.write_text('# M\nquantum note\n', encoding='utf-8')
        update_index(log_dir, vault_roots=[vault], sync=True)
        db = index_path_for(log_dir)
        assert _row_count(db, 'knowledge_entries') == 1
        assert _meta_count(db, 'knowledge_meta') == 1
        mem.unlink()
        # include_knowledge=False → scanned_knowledge False → knowledge left intact.
        counts = update_index(log_dir, vault_roots=[vault], include_knowledge=False,
                              sync=True, prune_dead_files=True)
        assert counts['pruned_knowledge_files'] == 0
        assert _row_count(db, 'knowledge_entries') == 1
        assert _meta_count(db, 'knowledge_meta') == 1
        # A knowledge-scanning pass DOES drop the now-dead knowledge row.
        counts = update_index(log_dir, vault_roots=[vault], sync=True,
                              prune_dead_files=True)
        assert counts['pruned_knowledge_files'] == 1
        assert _row_count(db, 'knowledge_entries') == 0

    def test_size_cap_off_by_default(self, log_dir):
        """(C-off) max_db_mb=0 performs no eviction — rows survive untouched."""
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'one'), _entry('user', 'two')])
        update_index(log_dir, sync=True)
        db = index_path_for(log_dir)
        counts = update_index(log_dir, sync=True, max_db_mb=0)
        assert counts['evicted_log_rows'] == 0
        assert _row_count(db) == 2

    def test_size_cap_evicts_oldest_first(self, log_dir, monkeypatch):
        """(C-on) Oldest-by-timestamp rows go first; the loop is bounded and stops."""
        # Shrink the batch/iteration bounds so eviction is deterministic and small.
        monkeypatch.setattr(LogIndexer, '_PRUNE_EVICT_BATCH', 200)
        monkeypatch.setattr(LogIndexer, '_PRUNE_MAX_ITER', 5)   # evict <= 1000 rows
        f = log_dir / 'big.jsonl'
        # Distinct ascending timestamps; padded content pushes the DB over the 1 MB floor.
        lines = [json.dumps(METADATA)]
        for i in range(2500):
            ts = f'2026-01-01T00:00:{i:04d}'
            lines.append(_entry('user', 'filler ' + ('x' * 400), ts=ts))
        _write_log(f, lines)
        update_index(log_dir, sync=True)                 # build (cap off)
        db = index_path_for(log_dir)
        baseline = _row_count(db)
        counts = update_index(log_dir, sync=True, max_db_mb=1)
        assert counts['evicted_log_rows'] > 0
        assert counts['evicted_log_rows'] <= 1000        # bounded by MAX_ITER × BATCH
        assert _row_count(db) < baseline                 # something was evicted
        assert _row_count(db) > 0                        # did NOT delete everything
        # Survivors must be the NEWEST rows (highest timestamps), oldest evicted first.
        con = sqlite3.connect(str(db))
        try:
            survived_ts = con.execute(
                'SELECT min(timestamp) FROM log_entries').fetchone()[0]
        finally:
            con.close()
        # The earliest timestamp written is '2026-01-01T00:00:0000' — it must be gone.
        assert survived_ts > '2026-01-01T00:00:0000'
        assert _meta_count(db) == 1                      # size cap never touches meta

    def test_size_cap_folds_wal_via_commit_then_checkpoint(self, log_dir):
        """(C-on) Each eviction batch commits BEFORE folding the WAL, so
        wal_checkpoint(TRUNCATE) runs OUTSIDE the write transaction and actually
        truncates the -wal side-car. Driven through _prune_stale directly so the
        WAL can be read at loop exit while con is open — update()'s close-time
        auto-checkpoint would otherwise mask a still-unfolded WAL. Before the fix
        the checkpoint ran inside the open BEGIN, always raised 'database table is
        locked', and the -wal stayed full of uncommitted DELETE frames."""
        f = log_dir / 'big.jsonl'
        lines = [json.dumps(METADATA)]
        for i in range(6000):
            lines.append(_entry('user', 'filler ' + ('x' * 400),
                                ts=f'2026-01-01T00:00:{i:06d}'))
        _write_log(f, lines)
        update_index(log_dir, sync=True)                 # build (cap off)
        db = index_path_for(log_dir)

        idx = LogIndexer(log_dir)
        con = idx._connect()
        con.execute('BEGIN')                             # mirror update()'s prune txn
        pstats = idx._prune_stale(con, prune_dead_files=False,
                                  max_db_mb=1, scanned_knowledge=False)
        wal_path = str(db) + '-wal'
        wal = os.path.getsize(wal_path) if os.path.exists(wal_path) else 0
        con.close()

        assert pstats['evicted_log_rows'] > 0
        assert _meta_count(db) == 1                      # size cap never touches meta
        # Effective fold = the -wal is truncated to 0 with the connection still open.
        assert wal == 0

    def test_size_cap_warns_when_target_not_reached(self, log_dir, monkeypatch):
        """(C-on, finding 2) If bounded eviction cannot bring the DB under the cap,
        emit exactly ONE WARNING naming the target MB, rows evicted, and the offline
        VACUUM caveat. The size probe is pinned just above the target so 'not
        reached' is deterministic, isolating the warning branch from filesystem state."""
        from unittest.mock import MagicMock
        from agent_cascade import log as ac_log

        fake = MagicMock()                               # _AppLoggerProxy re-resolves this
        monkeypatch.setattr(ac_log, 'logger', fake)
        monkeypatch.setattr(LogIndexer, '_db_size_bytes',
                            lambda self: 1024 * 1024 + 1)   # always 1 byte over target
        monkeypatch.setattr(LogIndexer, '_PRUNE_MAX_ITER', 3)
        monkeypatch.setattr(LogIndexer, '_PRUNE_EVICT_BATCH', 100)

        f = log_dir / 'orch.jsonl'
        lines = [json.dumps(METADATA)]
        for i in range(500):
            lines.append(_entry('user', 'filler ' + ('x' * 200),
                                ts=f'2026-01-01T00:00:{i:04d}'))
        _write_log(f, lines)
        update_index(log_dir, sync=True)                 # build (cap off)
        db = index_path_for(log_dir)
        baseline = _row_count(db)

        counts = update_index(log_dir, sync=True, max_db_mb=1)
        assert counts['evicted_log_rows'] > 0
        assert counts['evicted_log_rows'] <= 300         # bounded: MAX_ITER x BATCH
        assert _row_count(db) < baseline

        warns = [c.args[0] for c in fake.warning.call_args_list
                 if 'not reached this pass' in str(c.args[0])]
        assert len(warns) == 1
        assert 'VACUUM' in warns[0] and 'MB' in warns[0]

    def test_prune_failure_is_best_effort(self, log_dir, monkeypatch):
        """A prune that raises must not undo the append or propagate past update()."""
        f = log_dir / 'orch.jsonl'
        _write_log(f, [json.dumps(METADATA), _entry('user', 'alpha')])
        update_index(log_dir, sync=True)

        def boom(*args, **kwargs):
            raise RuntimeError('forced prune failure')
        monkeypatch.setattr(LogIndexer, '_prune_stale', boom)

        _append_log(f, [_entry('user', 'beta')])         # new row to append this pass
        counts = update_index(log_dir, sync=True)
        # Append committed despite the prune blowing up; prune stats report no-op.
        assert counts['indexed'] == 1
        assert counts['pruned_log_files'] == 0
        assert counts['pruned_knowledge_files'] == 0
        assert counts['evicted_log_rows'] == 0
        db = index_path_for(log_dir)
        assert _row_count(db) == 2                        # both rows intact
        assert len(search_logs(db, 'beta')) == 1          # append searchable
