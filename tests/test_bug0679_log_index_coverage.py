"""Tests for BUG_0679 — search-header index coverage + staleness.

The FTS5 search header previously could not distinguish "term absent from a
complete index" from "term not found because the corpus was never fully
indexed" (BUG_0678 hedged this as "partial negative"). These tests pin the fix:

* ``log_index.coverage`` — pure derivation of cumulative coverage / staleness
  from an ``update_index`` result, and the bounded ``index_fully`` drain.
* ``log_index.indexer`` — ``last_build_ts`` persisted atomically with each
  committed pass, and cumulative ``*_indexed_files`` counts (read from the
  per-file meta tables, NOT the UNINDEXED FTS5 ``file_path`` column).
* ``read_logs`` — the added ``[coverage]`` header line (never mutating the
  pinned first line), its ``never`` staleness fallback, and the empty-corpus
  drop rule.
* ``index_fully`` — default OFF (no drain), ON drains bounded, schema typed as
  boolean so a non-boolean is rejected before the search ever runs.

The pool is a lightweight duck-typed stub and everything runs under ``tmp_path``,
mirroring ``tests/test_read_logs_search.py``. Coverage-render tests monkeypatch
``update_index`` / ``search_all`` at the ``agent_cascade.log_index`` module so the
header text is fully deterministic and no real index is built.
"""

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cascade import log_index
from agent_cascade.exceptions import ToolArgumentValidationError
from agent_cascade.instance_id import get_session_log_dir
from agent_cascade.log_index import (
    INDEX_FULLY_MAX_EXTRA_PASSES,
    coverage_facts,
    format_last_indexed,
)
from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.tools.custom.read_logs import ReadLogs, _coverage_line


# ── Stub pool harness (mirrors tests/test_read_logs_search.py) ────────────────

class _StubOM:
    def __init__(self, base_dir):
        self.base_dir = Path(base_dir)


class _StubPool:
    def __init__(self, base_dir, *, enabled):
        self.operation_manager = _StubOM(base_dir)
        self.settings = SimpleNamespace(enable_log_index=enabled)


def _pool(tmp_path, enabled=True):
    return _StubPool(tmp_path, enabled=enabled)


def _tool(pool):
    return ReadLogs(agent_pool=pool)


def _log_dir(pool):
    d = get_session_log_dir(pool)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_jsonl(path, lines):
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    _mint_manifest(path.parent, path.stem)


def _mint_manifest(log_dir, stem):
    from agent_cascade.session_file import (
        SessionFile, session_files_dir_for_log_dir, write_session_file,
    )
    write_session_file(
        SessionFile(
            session_id=stem, agent_class='', instance_name='',
            active_log_path=str(log_dir / f'{stem}.jsonl'),
        ),
        session_files_dir_for_log_dir(log_dir),
    )


def _hit(snippet='match'):
    return SimpleNamespace(source='log', name='orch', timestamp='2026-01-01T00:00:00',
                           role='user', file_path='orch.jsonl', line_no=5, snippet=snippet)


def _stub_update(results, calls):
    """``update_index`` stand-in returning ``results`` popped one per call.

    The last entry repeats if the drain asks for more than provided (so a
    always-partial fixture keeps returning partial without an IndexError).
    """
    def _fake(log_dir, **kwargs):
        calls.append((log_dir, kwargs))
        return dict(results[min(len(calls) - 1, len(results) - 1)])
    return _fake


# ── Pure helpers: format_last_indexed ─────────────────────────────────────────

class TestFormatLastIndexed:

    def test_epoch_renders_utc_iso(self):
        # 2026-01-01T00:00:00Z
        assert format_last_indexed(1767225600.0) == '2026-01-01T00:00:00Z'

    def test_none_is_never(self):
        assert format_last_indexed(None) == 'never'

    def test_absent_from_dict_is_never(self):
        # The caller reads idx_result.get('last_build_ts') → None → 'never'.
        assert format_last_indexed({}.get('last_build_ts')) == 'never'

    def test_nonnumeric_is_never(self):
        assert format_last_indexed('not-a-number') == 'never'

    def test_zero_is_never(self):
        # 0.0 is a falsy "no timestamp we can trust", not a 1970 stamp.
        assert format_last_indexed(0) == 'never'


# ── Pure helpers: coverage_facts ──────────────────────────────────────────────

class TestCoverageFacts:

    def test_empty_corpus_returns_none(self):
        # Every corpus total is 0 → nothing worth stating; caller drops the line.
        assert coverage_facts({'log_files_total': 0, 'knowledge_files_total': 0,
                               'log_indexed_files': 0, 'knowledge_indexed_files': 0}) is None

    def test_log_only_coverage(self):
        facts = coverage_facts({'log_files_total': 100, 'log_indexed_files': 63,
                                'knowledge_files_total': 0, 'last_build_ts': 1767225600.0})
        assert facts['log'] == {'indexed': 63, 'total': 100, 'pct': 63}
        assert 'knowledge' not in facts          # zero-total corpus omitted
        assert facts['last_indexed'] == '2026-01-01T00:00:00Z'

    def test_both_corpora_coverage(self):
        facts = coverage_facts({'log_files_total': 2, 'log_indexed_files': 2,
                                'knowledge_files_total': 8, 'knowledge_indexed_files': 2,
                                'last_build_ts': 1767225600.0})
        assert facts['log'] == {'indexed': 2, 'total': 2, 'pct': 100}
        assert facts['knowledge'] == {'indexed': 2, 'total': 8, 'pct': 25}

    def test_absent_last_build_ts_is_never(self):
        facts = coverage_facts({'log_files_total': 4, 'log_indexed_files': 4})
        assert facts['last_indexed'] == 'never'

    def test_indexed_above_total_is_clamped(self):
        # Meta rows outlive vanished files when _prune_stale is off; the
        # coverage number must never render above 100%.
        facts = coverage_facts({'log_files_total': 1, 'log_indexed_files': 2,
                                'knowledge_files_total': 3, 'knowledge_indexed_files': 9})
        assert facts['log'] == {'indexed': 1, 'total': 1, 'pct': 100}
        assert facts['knowledge'] == {'indexed': 3, 'total': 3, 'pct': 100}


# ── _coverage_line renderer ───────────────────────────────────────────────────

class TestCoverageLine:

    def test_absent_key_renders_never(self):
        # Override 6: tolerate a dict with no last_build_ts (old/hand-built, or a
        # DB predating the timestamp) and render 'never', never crash.
        line = _coverage_line({'log_files_total': 2, 'log_indexed_files': 1})
        assert line == '[coverage] log: indexed 1/2 files (50%); last indexed never'

    def test_empty_corpus_returns_empty_string(self):
        # Override 5: the caller drops the line when coverage_facts is None.
        assert _coverage_line({'log_files_total': 0, 'knowledge_files_total': 0}) == ''

    def test_never_wording_constraints(self):
        # Override 5: no "(limit)", no "[warning", never the contiguous phrase
        # "files indexed" (the partial note owns that ordering).
        line = _coverage_line({'log_files_total': 2, 'log_indexed_files': 1,
                               'knowledge_files_total': 4, 'knowledge_indexed_files': 3})
        assert '(limit)' not in line
        assert '[warning' not in line
        assert 'files indexed' not in line
        assert 'indexed 1/2 files' in line and 'indexed 3/4 files' in line


# ── Indexer: last_build_ts persisted + cumulative counts ──────────────────────

class TestIndexerCoverageAndStaleness:

    def _build(self, pool, text):
        _write_jsonl(_log_dir(pool) / 'orch.jsonl', [
            '{"metadata": {"instance_name": "orch"}}',
            json.dumps({'role': 'user', 'content': text, 'timestamp': '2026-01-01T00:00:00'}),
        ])
        from agent_cascade.log_index import (resolve_skill_root, resolve_vault_roots,
                                             update_index)
        return update_index(_log_dir(pool), vault_roots=resolve_vault_roots(pool),
                            skill_root=resolve_skill_root(pool), sync=True)

    def test_last_build_ts_persisted_and_counted(self, tmp_path):
        pool = _pool(tmp_path)
        res = self._build(pool, 'quantum widget alpha')
        # Committed-pass timestamp persisted as a positive float.
        assert isinstance(res['last_build_ts'], float) and res['last_build_ts'] > 0
        # Cumulative file count from log_index_meta (one row per indexed file).
        assert res['log_indexed_files'] == 1
        assert res['knowledge_indexed_files'] == 0

    def test_last_build_ts_round_trips_to_db(self, tmp_path):
        pool = _pool(tmp_path)
        res = self._build(pool, 'quantum widget beta')
        db = log_index.index_path_for(_log_dir(pool))
        with sqlite3.connect(db) as con:
            stored = con.execute(
                "SELECT value FROM log_index_state WHERE key = 'last_build_ts'").fetchone()
        assert stored is not None and float(stored[0]) == res['last_build_ts']

    def test_last_build_ts_stamped_on_partial_pass(self, tmp_path, monkeypatch):
        # A budget-truncated pass still commits (update() commits regardless
        # of partial), so the stamp must advance — it means "most recent
        # committed pass", not "complete build".
        from agent_cascade.log_index.indexer import LogIndexer
        pool = _pool(tmp_path)
        first = self._build(pool, 'partial one')
        assert first['last_build_ts'] > 0
        monkeypatch.setattr(LogIndexer, '_LOG_TIME_BUDGET_S', -1.0)
        second = self._build(pool, 'partial two')
        assert second['log_partial'] is True
        assert isinstance(second['last_build_ts'], float)
        assert second['last_build_ts'] >= first['last_build_ts']

    def test_last_build_ts_advances_on_reindex(self, tmp_path):
        pool = _pool(tmp_path)
        first = self._build(pool, 'quantum one')
        # Touch the file (append) so the second pass commits new rows.
        log_file = _log_dir(pool) / 'orch.jsonl'
        extra = log_file.read_text(encoding='utf-8') + json.dumps(
            {'role': 'user', 'content': 'quantum two', 'timestamp': '2026-01-02T00:00:00'}) + '\n'
        log_file.write_text(extra, encoding='utf-8')
        second = self._build(pool, 'quantum two')
        assert second['last_build_ts'] >= first['last_build_ts']


# ── read_logs header: coverage line additive + distinguishable ────────────────

class TestReadLogsHeaderCoverage:

    @pytest.fixture
    def pool(self, tmp_path):
        return _pool(tmp_path, enabled=True)

    def _patch_index(self, monkeypatch, idx_result, hits):
        calls = []
        monkeypatch.setattr(log_index, 'update_index', _stub_update([idx_result], calls))
        monkeypatch.setattr(log_index, 'search_all', lambda db, q, **kw: list(hits))
        return calls

    def test_complete_hit_header_has_coverage_and_line0_intact(self, pool, monkeypatch):
        idx = {'log_files_total': 2, 'log_indexed_files': 2,
               'knowledge_files_total': 0, 'last_build_ts': 1767225600.0}
        self._patch_index(monkeypatch, idx, [_hit()])
        result = _tool(pool).call({'search': 'quantum'})
        first = result.splitlines()[0]
        assert first.startswith('OK: Search') and 'hits 1' in first   # pinned line 0
        assert '[coverage]' in result
        assert 'indexed 2/2 files (100%)' in result
        assert 'last indexed 2026-01-01T00:00:00Z' in result

    def test_zero_hit_truncated_pass_reports_incomplete(self, pool, monkeypatch):
        """The BUG_0678 hedge: a zero-hit on a budget-truncated pass must show
        cumulative coverage < 100% so it is distinguishable from a complete
        negative."""
        idx = {'log_files_total': 5, 'log_indexed_files': 2, 'log_partial': True,
               'log_files_done': 2, 'knowledge_files_total': 0}
        self._patch_index(monkeypatch, idx, [])
        result = _tool(pool).call({'search': 'quantum'})
        assert result.startswith('No matches')
        assert '[coverage]' in result
        assert 'indexed 2/5 files (40%)' in result   # incomplete → distinguishable
        # The partial note (this-pass truncation) and the coverage line (cumulative)
        # coexist — different facts, per override 2.
        assert 'files indexed' in result and '[coverage]' in result

    def test_zero_hit_complete_pass_is_clean_negative(self, pool, monkeypatch):
        """Twin of the truncated case: a complete index with no hits shows 100%
        coverage and no partial note, bracketing override 3."""
        idx = {'log_files_total': 5, 'log_indexed_files': 5, 'log_partial': False,
               'log_files_done': 5, 'knowledge_files_total': 0,
               'last_build_ts': 1767225600.0}
        self._patch_index(monkeypatch, idx, [])
        result = _tool(pool).call({'search': 'quantum'})
        assert 'indexed 5/5 files (100%)' in result
        assert 'files indexed' not in result       # no partial note present

    def test_empty_corpus_drops_coverage_line_with_hits(self, pool, monkeypatch):
        """Override 5: when every corpus total is 0, the coverage line is dropped
        entirely even when hits are present — no misleading 0/0 line."""
        idx = {'log_files_total': 0, 'knowledge_files_total': 0,
               'log_indexed_files': 0, 'knowledge_indexed_files': 0,
               'last_build_ts': 1767225600.0}
        self._patch_index(monkeypatch, idx, [_hit()])
        result = _tool(pool).call({'search': 'quantum'})
        assert result.startswith('OK: Search')   # real hits still render
        assert '[coverage]' not in result        # line dropped

    def test_absent_last_build_ts_header_renders_never(self, pool, monkeypatch):
        """Override 6: an old/hand-built result dict lacking last_build_ts still
        renders a coverage line with 'never', not a crash."""
        idx = {'log_files_total': 1, 'log_indexed_files': 1, 'knowledge_files_total': 0}
        self._patch_index(monkeypatch, idx, [_hit()])
        result = _tool(pool).call({'search': 'quantum'})
        assert 'last indexed never' in result


# ── index_fully drain semantics (bounded) ─────────────────────────────────────

class TestIndexFullyDrain:

    @pytest.fixture
    def pool(self, tmp_path):
        return _pool(tmp_path, enabled=True)

    def _patch(self, monkeypatch, results):
        calls = []
        monkeypatch.setattr(log_index, 'update_index', _stub_update(results, calls))
        monkeypatch.setattr(log_index, 'search_all', lambda db, q, **kw: [])
        return calls

    def _complete(self):
        return {'log_files_total': 1, 'log_indexed_files': 1, 'log_partial': False,
                'knowledge_files_total': 0, 'last_build_ts': 1767225600.0}

    def _partial(self):
        return {'log_files_total': 10, 'log_indexed_files': 3, 'log_partial': True,
                'log_files_done': 3, 'knowledge_files_total': 0}

    def test_default_off_runs_single_pass(self, pool, monkeypatch):
        calls = self._patch(monkeypatch, [self._partial()])
        _tool(pool).call({'search': 'quantum'})
        assert len(calls) == 1              # no drain without index_fully

    def test_on_drains_partial_to_completion(self, pool, monkeypatch):
        calls = self._patch(monkeypatch, [self._partial(), self._complete()])
        result = _tool(pool).call({'search': 'quantum', 'index_fully': True})
        assert len(calls) == 2              # initial + one drain to complete
        assert 'indexed 1/1 files (100%)' in result

    def test_on_is_bounded_by_pass_cap(self, pool, monkeypatch):
        # Always-partial: the drain must stop after INDEX_FULLY_MAX_EXTRA_PASSES
        # extra passes, so total calls == 1 + cap (no unbounded loop).
        calls = self._patch(monkeypatch, [self._partial()])
        _tool(pool).call({'search': 'quantum', 'index_fully': True})
        assert len(calls) == 1 + INDEX_FULLY_MAX_EXTRA_PASSES

    def test_drain_forwards_include_knowledge(self, pool, monkeypatch):
        # The drain must widen exactly the corpora the query asked for: a
        # source='log' search keeps include_knowledge False through every pass.
        calls = self._patch(monkeypatch, [self._partial(), self._complete()])
        _tool(pool).call({'search': 'quantum', 'source': 'log', 'index_fully': True})
        assert len(calls) == 2
        assert all(kwargs.get('include_knowledge') is False for _log, kwargs in calls)


# ── index_fully schema: typed boolean, rejected non-boolean, metadata parity ──

class TestIndexFullySchema:

    def test_declared_boolean_default_false(self):
        p = ReadLogs.parameters['properties']['index_fully']
        assert p['type'] == 'boolean'
        assert p['default'] is False

    def test_description_sourced_from_metadata(self):
        # _MIGRATED_TOOLS hardening pair: schema text must equal TOOL_METADATA.
        assert (ReadLogs.parameters['properties']['index_fully']['description']
                == TOOL_METADATA['read_logs']['parameters']['index_fully'])

    def test_nonboolean_rejected_before_search(self, tmp_path, monkeypatch):
        # Override 7: jsonschema validates against {'type': 'boolean'} and raises
        # before _run_search, so a string never reaches the drain handler. The
        # project surfaces a type-mismatch as the raw jsonschema.ValidationError
        # (base.py wraps only additionalProperties/required into
        # ToolArgumentValidationError); accept either shape — the invariant under
        # test is that _run_search is NOT reached.
        import jsonschema
        tool = _tool(_pool(tmp_path, enabled=True))
        ran = []
        monkeypatch.setattr(tool, '_run_search', lambda *a, **k: ran.append(a))
        with pytest.raises((ToolArgumentValidationError, jsonschema.ValidationError)):
            tool.call({'search': 'quantum', 'index_fully': 'true'})
        assert ran == [], 'non-boolean must be rejected by the schema, not run'
