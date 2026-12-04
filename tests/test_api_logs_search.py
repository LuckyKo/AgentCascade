"""Tests for the ``GET /api/logs/search`` REST endpoint.

Covers the flag gate (409 when disabled), the FTS5-support gate (503 when the
module is missing), a successful log search (200, ``hits`` serialized to plain
dicts), and a bad MATCH expression surfaced as 400. The pool is a duck-typed stub
(MagicMock with the real attrs the handler touches); auth is disabled by default
so the request reaches the handler. Everything runs under ``tmp_path``.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.api_server import create_app
from agent_cascade.instance_id import get_session_log_dir
from agent_cascade.log_index import DEFAULT_DB_NAME, FTS5_UNAVAILABLE_MSG, INDEX_DISABLED_MSG
from fastapi.testclient import TestClient


class _StubOM:
    """OperationManager stand-in exposing only what discovery + log-dir need."""

    def __init__(self, base_dir):
        self.base_dir = Path(base_dir)


def _pool(tmp_path, *, enabled):
    pool = MagicMock()
    pool.settings = SimpleNamespace(enable_log_index=enabled)
    pool.operation_manager = _StubOM(tmp_path)
    pool.agents_dir = tmp_path  # no skills subdir → skill scan skipped
    return pool


def _client(pool):
    app = create_app(agents=[], agent_pool=pool, config=None)
    return TestClient(app)


def _write_log(pool, name, lines):
    log_dir = get_session_log_dir(pool)
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / name).write_text('\n'.join(lines) + '\n', encoding='utf-8')
    _mint_manifest(log_dir, name[:-len('.jsonl')])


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


class TestFlagGate:

    def test_disabled_returns_409_with_pointer(self, tmp_path):
        client = _client(_pool(tmp_path, enabled=False))
        r = client.get('/api/logs/search', params={'q': 'anything'})
        assert r.status_code == 409
        assert r.json()['error'] == INDEX_DISABLED_MSG
        assert not (get_session_log_dir(_pool(tmp_path, enabled=False)) / DEFAULT_DB_NAME).exists()


class TestFTS5Gate:

    def test_fts5_unavailable_returns_503(self, tmp_path):
        """Enabled but the interpreter's SQLite lacks FTS5 -> 503, before any indexing."""
        pool = _pool(tmp_path, enabled=True)
        with patch('agent_cascade.log_index.is_fts5_available', return_value=False):
            r = _client(pool).get('/api/logs/search', params={'q': 'anything'})
        assert r.status_code == 503
        assert r.json()['error'] == FTS5_UNAVAILABLE_MSG
        # Short-circuits before update_index -> no index DB created.
        assert not (get_session_log_dir(pool) / DEFAULT_DB_NAME).exists()


class TestSearch:

    def test_log_search_returns_serialized_hits(self, tmp_path):
        pool = _pool(tmp_path, enabled=True)
        _write_log(pool, 'orch.jsonl', [
            '{"metadata": {"instance_name": "orch"}}',
            '{"role": "user", "content": "deploy the quantum widget", "timestamp": "2026-01-01T00:00:00"}',
        ])
        r = _client(pool).get('/api/logs/search', params={'q': 'quantum'})
        assert r.status_code == 200
        body = r.json()
        assert body['query'] == 'quantum'
        assert body['count'] == 1
        hit = body['hits'][0]
        assert hit['source'] == 'log'
        assert hit['name'] == 'orch'
        assert hit['role'] == 'user'
        assert '[quantum]' in hit['snippet']

    def test_prune_keeps_on_disk_log_searchable(self, tmp_path):
        """BUG_0470: the REST path returns correct hits for on-disk logs post-prune.

        Indexes two logs, rotates one away, re-queries (prune runs on the update
        before search) and confirms only the surviving log is returned.
        """
        pool = _pool(tmp_path, enabled=True)
        log_dir = get_session_log_dir(pool)
        _write_log(pool, 'keep.jsonl', [
            '{"metadata": {"instance_name": "keep"}}',
            '{"role": "user", "content": "quantum kept widget", "timestamp": "2026-01-01T00:00:00"}',
        ])
        _write_log(pool, 'gone.jsonl', [
            '{"metadata": {"instance_name": "gone"}}',
            '{"role": "user", "content": "quantum doomed widget", "timestamp": "2026-01-01T00:00:00"}',
        ])
        client = _client(pool)
        first = client.get('/api/logs/search', params={'q': 'quantum'})
        assert first.status_code == 200 and first.json()['count'] == 2  # both present
        (log_dir / 'gone.jsonl').unlink()                               # log rotated away
        r = client.get('/api/logs/search', params={'q': 'quantum'})     # prune + search
        assert r.status_code == 200
        body = r.json()
        assert body['count'] == 1
        hit = body['hits'][0]
        assert hit['name'] == 'keep'                    # on-disk log still returned
        assert 'doomed' not in hit['snippet']           # dead log's row is gone

    def test_source_filter_memory_only(self, tmp_path):
        pool = _pool(tmp_path, enabled=True)
        vault = pool.operation_manager.base_dir / '.agent_lessons'
        vault.mkdir(parents=True, exist_ok=True)
        (vault / 'test-memory.md').write_text('# Flux\nquantum widget memory.\n', encoding='utf-8')
        r = _client(pool).get('/api/logs/search', params={'q': 'quantum', 'source': 'memory'})
        assert r.status_code == 200
        hits = r.json()['hits']
        assert [h['source'] for h in hits] == ['memory']
        assert hits[0]['name'] == 'test-memory'

    def test_bad_match_expression_returns_400(self, tmp_path):
        pool = _pool(tmp_path, enabled=True)
        _write_log(pool, 'orch.jsonl', ['{"metadata": {"instance_name": "orch"}}'])
        r = _client(pool).get('/api/logs/search', params={'q': 'AND OR ('})
        assert r.status_code == 400
        assert 'search failed' in r.json()['message']


if __name__ == '__main__':
    pytest.main([__file__, '-q'])
