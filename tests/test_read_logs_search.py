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
        from agent_cascade.log_index import update_index, resolve_skill_root, resolve_vault_roots
        log_dir = _log_dir(pool)
        update_index(log_dir, vault_roots=resolve_vault_roots(pool),
                     skill_root=resolve_skill_root(pool), sync=True, **kwargs)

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
        """No skills dir on the stub pool → skill-only search returns zero hits."""
        self._prebuild(pool)
        result = _tool(pool).call({'search': 'quantum', 'source': 'skill'})
        assert 'hits 0' in result.splitlines()[0]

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
