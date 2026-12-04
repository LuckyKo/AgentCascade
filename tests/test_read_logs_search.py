"""Tests for ``read_logs`` search mode (the FTS5 index short-circuit).

Verifies the flag gate (off → one-line pointer, no disk touch), the search-only path
(no ``log_file`` → no ``KeyError``), log + knowledge hits, ``source`` filtering, bad
MATCH syntax surfaced as an error string, and that the original single-file read path
is preserved now that ``log_file`` is optional.

The pool is a lightweight duck-typed stub; everything runs under ``tmp_path``.
"""

from pathlib import Path
from types import SimpleNamespace

import json

import pytest

from agent_cascade.instance_id import get_session_log_dir
from agent_cascade.log_index import INDEX_DISABLED_MSG
from agent_cascade.tools.custom.read_logs import ReadLogs


class _StubOM:
    """Minimal OperationManager stand-in: discover_vaults only needs ``base_dir``."""

    def __init__(self, base_dir):
        self.base_dir = Path(base_dir)


class _StubPool:
    """Pool stand-in exposing exactly the attrs the search path reads."""

    def __init__(self, base_dir, *, enabled):
        self.operation_manager = _StubOM(base_dir)
        self.settings = SimpleNamespace(enable_log_index=enabled)
        # No ``agents_dir`` → resolve_skill_root() returns None → skill scan skipped.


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


def _rebuild(pool, **kwargs):
    """Build the index synchronously so a tool call takes the fast path."""
    from agent_cascade.log_index import (update_index, resolve_skill_root,
                                          resolve_vault_roots)
    update_index(_log_dir(pool), vault_roots=resolve_vault_roots(pool),
                 skill_root=resolve_skill_root(pool), sync=True, **kwargs)


class TestFlagGate:

    def test_disabled_returns_pointer_and_touches_no_disk(self, tmp_path):
        """Feature off: a search call returns the pointer, creates no index DB."""
        pool = _pool(tmp_path, enabled=False)
        result = _tool(pool).call({'search': 'anything'})
        assert result == INDEX_DISABLED_MSG
        assert not (get_session_log_dir(pool) / 'log_index.db').exists()

    def test_disabled_even_with_log_file(self, tmp_path):
        """The gate fires on search regardless of other params."""
        pool = _pool(tmp_path, enabled=False)
        result = _tool(pool).call({'search': 'anything', 'log_file': 'whatever.jsonl'})
        assert result == INDEX_DISABLED_MSG


class TestSchemaNoLongerRequiresLogFile:

    def test_search_and_knowledge_params_declared(self):
        """New search-mode params are present and log_file is no longer required."""
        props = ReadLogs.parameters['properties']
        for name in ('search', 'source', 'instance', 'role', 'limit'):
            assert name in props
        assert ReadLogs.parameters.get('required', []) == []

    def test_missing_log_file_without_search_is_guard_error_not_keyerror(self, tmp_path):
        """params['log_file'] was changed to .get(); an empty call must not KeyError."""
        pool = _pool(tmp_path, enabled=False)
        result = _tool(pool).call({})
        assert result == 'Error: log_file must be a non-empty string.'


class TestSearchMode:

    @pytest.fixture
    def pool(self, tmp_path):
        return _pool(tmp_path, enabled=True)

    def _prebuild(self, pool, **kwargs):
        """Build the index synchronously so the tool takes the fast path."""
        _rebuild(pool, **kwargs)

    def test_log_hit_formats_header_and_body(self, pool):
        log_dir = _log_dir(pool)
        _write_jsonl(log_dir / 'orch.jsonl', [
            '{"metadata": {"instance_name": "orch"}}',
            '{"role": "user", "content": "deploy the quantum widget", "timestamp": "2026-01-01T00:00:00"}',
        ])
        self._prebuild(pool)
        result = _tool(pool).call({'search': 'quantum'})
        assert result.startswith('OK: Search')
        assert 'hits 1' in result.splitlines()[0]
        assert '[log]' in result
        assert 'orch' in result          # instance name
        assert 'USER' in result          # role upper-cased
        assert '[quantum]' in result     # snippet brackets the match

    def test_prune_keeps_on_disk_log_searchable(self, pool):
        """BUG_0470: after a dead-file prune pass, on-disk logs still hit correctly.

        Indexes two logs, rotates one away, re-runs the index (prune is ON by
        default), and confirms the surviving on-disk log is still the only hit.
        """
        log_dir = _log_dir(pool)
        _write_jsonl(log_dir / 'keep.jsonl', [
            '{"metadata": {"instance_name": "keep"}}',
            '{"role": "user", "content": "quantum kept widget", "timestamp": "2026-01-01T00:00:00"}',
        ])
        _write_jsonl(log_dir / 'gone.jsonl', [
            '{"metadata": {"instance_name": "gone"}}',
            '{"role": "user", "content": "quantum doomed widget", "timestamp": "2026-01-01T00:00:00"}',
        ])
        self._prebuild(pool)                     # both logs indexed
        (log_dir / 'gone.jsonl').unlink()        # log rotated away
        self._prebuild(pool)                     # prune pass drops the dead log
        result = _tool(pool).call({'search': 'quantum'})
        assert 'hits 1' in result.splitlines()[0]  # only the present log remains
        assert 'keep' in result                    # on-disk log still searchable
        assert 'doomed' not in result              # dead log's row is gone

    def test_source_memory_hit(self, pool):
        vault = pool.operation_manager.base_dir / '.agent_lessons'
        vault.mkdir(parents=True, exist_ok=True)
        (vault / 'test-memory.md').write_text(
            '# Flux Notes\n\nquantum widget research in memory.\n', encoding='utf-8')
        self._prebuild(pool)
        result = _tool(pool).call({'search': 'quantum', 'source': 'memory'})
        assert 'hits 1' in result.splitlines()[0]
        assert '[memory] test-memory' in result

    def test_source_skill_absent_is_empty(self, pool):
        """No skills dir on the stub pool → skill-only search returns the clean
        no-match line, not an empty code fence (fix #1 empty-result shape)."""
        self._prebuild(pool)
        result = _tool(pool).call({'search': 'quantum', 'source': 'skill'})
        assert result == "No matches for 'quantum' across skill."

    def test_bad_syntax_surfaced_as_error(self, pool):
        _log_dir(pool)  # ensure the dir exists so the run reaches the query
        self._prebuild(pool)
        result = _tool(pool).call({'search': 'AND OR ('})
        # A bad MATCH is a SearchError from the query step, not an index-build
        # failure — the tool now names the failing stage explicitly.
        assert result.startswith('Error: search query failed:')
        assert 'fts5: syntax error' in result

    def test_limit_clamped_in_output(self, pool):
        log_dir = _log_dir(pool)
        lines = ['{"metadata": {"instance_name": "orch"}}']
        lines += [json.dumps({'role': 'user', 'content': f'quantum item {i}',
                              'timestamp': f'2026-01-01T00:00:0{i}'}) for i in range(10)]
        _write_jsonl(log_dir / 'orch.jsonl', lines)
        self._prebuild(pool)
        result = _tool(pool).call({'search': 'quantum', 'limit': 3})
        hit_lines = [l for l in result.splitlines() if l.startswith('[log]')]
        assert len(hit_lines) == 3


class TestEmptyQueryGuard:
    """Fix #2: a present-but-blank search is a clear error, never the log_file guard."""

    @pytest.mark.parametrize('blank', ['', '   ', '\t\n'])
    def test_blank_search_returns_query_error(self, tmp_path, blank):
        pool = _pool(tmp_path, enabled=True)
        assert _tool(pool).call({'search': blank}) == \
            'Error: search query must be a non-empty string.'

    def test_blank_search_does_not_fall_through_to_log_file(self, tmp_path):
        """Even with a log_file present, a blank search is rejected as a query error."""
        pool = _pool(tmp_path, enabled=True)
        result = _tool(pool).call({'search': ' ', 'log_file': 'whatever.jsonl'})
        assert result == 'Error: search query must be a non-empty string.'

    def test_blank_search_rejected_before_index_gate(self, tmp_path):
        """The guard lives in call(), so a blank query is caught even when disabled."""
        pool = _pool(tmp_path, enabled=False)
        assert _tool(pool).call({'search': ''}) == \
            'Error: search query must be a non-empty string.'


class TestEmptyResultShape:
    """Fix #1: a zero-hit search returns one clean line, not an empty code fence."""

    @pytest.fixture
    def pool(self, tmp_path):
        p = _pool(tmp_path, enabled=True)
        _log_dir(p)   # ensure dir exists so the run reaches the query
        _rebuild(p)
        return p

    def test_default_sources_no_fence(self, pool):
        result = _tool(pool).call({'search': 'nothingmatches'})
        assert result == "No matches for 'nothingmatches' across log, memory, skill."
        assert '```' not in result
        assert 'hits' not in result

    def test_log_only_wording(self, pool):
        result = _tool(pool).call({'search': 'nothingmatches', 'source': 'log'})
        assert result == "No matches for 'nothingmatches' across log."


class TestInstanceHint:
    """Fix #3: an instance filter naming no indexed log lists the real instance names."""

    @pytest.fixture
    def pool(self, tmp_path):
        p = _pool(tmp_path, enabled=True)
        _write_jsonl(_log_dir(p) / 'main.jsonl', [
            '{"metadata": {"instance_name": "ACMainDev"}}',
            json.dumps({'role': 'user', 'content': 'quantum widget',
                        'timestamp': '2026-01-01T00:00:00'}),
        ])
        _rebuild(p)
        return p

    def test_bad_instance_name_lists_known(self, pool):
        # 'orchestrator' is a class prefix, not an instance → the hint names the real one.
        result = _tool(pool).call({'search': 'quantum', 'instance': 'orchestrator'})
        assert "No log instances named 'orchestrator'" in result
        assert 'ACMainDev' in result
        assert 'show up to 10' in result

    def test_valid_instance_with_no_match_suppresses_hint(self, pool):
        """ACMainDev is indexed but the query misses its logs: not a naming error,
        so the footgun hint must NOT mislead the caller."""
        result = _tool(pool).call({'search': 'zzznomatch', 'instance': 'ACMainDev'})
        assert 'No log instances named' not in result
        assert result.startswith("No matches for 'zzznomatch'")


class TestSearchNotes:
    """The capped-results and short-query notes (additional UX improvements)."""

    @pytest.fixture
    def pool(self, tmp_path):
        p = _pool(tmp_path, enabled=True)
        lines = ['{"metadata": {"instance_name": "orch"}}']
        lines += [json.dumps({'role': 'user', 'content': f'quantum item {i} ab',
                              'timestamp': f'2026-01-01T00:00:0{i}'}) for i in range(5)]
        _write_jsonl(_log_dir(p) / 'orch.jsonl', lines)
        _rebuild(p)
        return p

    def test_capped_note_when_hits_fill_limit(self, pool):
        result = _tool(pool).call({'search': 'quantum', 'limit': 3})
        assert '[note] 3 results shown (limit)' in result

    def test_no_capped_note_below_limit(self, pool):
        result = _tool(pool).call({'search': 'quantum', 'limit': 20})
        assert '(limit)' not in result

    def test_short_query_warning(self, pool):
        # 'ab' is a real 2-char token present in the corpus, so it returns hits.
        result = _tool(pool).call({'search': 'ab'})
        assert result.startswith('[warning: short queries may be noisy]')

    def test_quoted_query_no_warning(self, pool):
        result = _tool(pool).call({'search': '"item 1"'})
        assert '[warning' not in result


def test_list_instances_helper(tmp_path):
    """The distinct-instance helper backing the hint: sorted, deduped, limit-aware,
    and safe on a missing DB (fix #3 primitive)."""
    from agent_cascade.log_index import index_path_for, list_instances
    p = _pool(tmp_path, enabled=True)
    log_dir = _log_dir(p)
    _write_jsonl(log_dir / 'b.jsonl', [
        '{"metadata": {"instance_name": "beta"}}',
        json.dumps({'role': 'user', 'content': 'x', 'timestamp': '2026-01-01T00:00:00'}),
    ])
    _write_jsonl(log_dir / 'a.jsonl', [
        '{"metadata": {"instance_name": "alpha"}}',
        json.dumps({'role': 'user', 'content': 'y', 'timestamp': '2026-01-01T00:00:01'}),
    ])
    _rebuild(p)
    db = index_path_for(log_dir)
    names = list_instances(db, limit=10)
    assert set(names) >= {'alpha', 'beta'}
    assert names == sorted(names)               # alphabetical, distinct
    assert list_instances(db, limit=1) == names[:1]
    assert list_instances(db.parent / 'missing.db') == []   # missing DB, never raises


class TestPartialIndexProgressNote:
    """When a corpus's index build hits its time budget, the search output reports
    how far that build got (files indexed + percent) instead of a vague note.

    The real index is built once via ``_rebuild`` so ``search_all`` still returns
    hits; only the per-corpus ``*_partial`` / ``*_files_*`` counts are overridden so
    the rendering is asserted without forcing a genuinely slow build."""

    @pytest.fixture
    def pool(self, tmp_path):
        p = _pool(tmp_path, enabled=True)
        lines = ['{"metadata": {"instance_name": "orch"}}']
        lines += [json.dumps({'role': 'user', 'content': f'quantum item {i}',
                              'timestamp': f'2026-01-01T00:00:0{i}'}) for i in range(3)]
        _write_jsonl(_log_dir(p) / 'orch.jsonl', lines)
        _rebuild(p)        # real DB exists, so search_all returns hits regardless
        return p

    def test_log_partial_note_reports_file_progress(self, pool, monkeypatch):
        from agent_cascade.log_index import update_index as _real
        monkeypatch.setattr(
            'agent_cascade.log_index.update_index',
            lambda *a, **k: {**_real(*a, **k), 'log_partial': True,
                             'log_files_done': 45, 'log_files_total': 128})
        result = _tool(pool).call({'search': 'quantum', 'source': 'log'})
        assert ('[note] Log index: 45/128 files indexed (35%). '
                'Re-run next turn for full coverage.') in result

    def test_knowledge_partial_note_reports_file_progress(self, pool, monkeypatch):
        from agent_cascade.log_index import update_index as _real
        monkeypatch.setattr(
            'agent_cascade.log_index.update_index',
            lambda *a, **k: {**_real(*a, **k), 'knowledge_partial': True,
                             'knowledge_files_done': 12, 'knowledge_files_total': 45})
        result = _tool(pool).call({'search': 'quantum'})
        assert ('[note] Knowledge index: 12/45 files indexed (27%). '
                'Re-run next turn for full coverage.') in result

    def test_zero_total_falls_back_to_generic_note(self, pool, monkeypatch):
        """files_total==0 would render a misleading '0/0 (0%)', so the generic
        'still building' wording is used instead."""
        monkeypatch.setattr(
            'agent_cascade.log_index.update_index',
            lambda *a, **k: {'indexed': 0, 'skipped': 0, 'rescanned': 0, 'errors': 0,
                             'log_partial': True, 'log_files_done': 0, 'log_files_total': 0,
                             'knowledge_indexed': 0, 'knowledge_skipped': 0,
                             'knowledge_partial': False,
                             'knowledge_files_total': 0, 'knowledge_files_done': 0})
        result = _tool(pool).call({'search': 'notherequantumxyz'})
        assert '[note] Log index is still building (time budget hit).' in result
        assert 'files indexed' not in result
