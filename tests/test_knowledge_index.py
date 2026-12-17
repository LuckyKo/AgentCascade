"""Tests for the knowledge-corpus side of the FTS5 index (memories + skills).

The indexer scans ONLY the paths it is given: memory Markdown under explicit
``vault_roots`` and ``<skill_root>/*/SKILL.md``. It never discovers vaults itself, so
a missing ``vault_roots`` / ``skill_root`` cleanly skips that corpus (no crash). The
``(mtime_ns, size)`` stat gate makes an unchanged re-run index nothing. Query tests
cover the ``type`` column, per-``source`` filtering, and ``search_all``'s
within-source-rank interleave across logs and knowledge.

Runs entirely under ``tmp_path``; no production vault or skill tree is touched.
"""

import json
import sqlite3

import pytest

from agent_cascade.log_index import index_path_for, search_knowledge, search_all, update_index


def _memory(tmp_path, name, body):
    vault = tmp_path / '.agent_lessons'
    vault.mkdir(parents=True, exist_ok=True)
    p = vault / f'{name}.md'
    p.write_text(body, encoding='utf-8')
    return vault


def _skill(tmp_path, name, body):
    skill_root = tmp_path / 'agents' / 'global' / 'skills'
    d = skill_root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / 'SKILL.md').write_text(body, encoding='utf-8')
    return skill_root


def _row_count(db, table, path):
    con = sqlite3.connect(str(db))
    try:
        return con.execute(f'SELECT count(*) FROM {table} WHERE path = ?', (str(path),)).fetchone()[0]
    finally:
        con.close()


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


def _log(tmp_path, term):
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(exist_ok=True)
    (log_dir / 'orch.jsonl').write_text(
        '\n'.join([json.dumps({'metadata': {'instance_name': 'orch'}}),
                   json.dumps({'role': 'user', 'content': term, 'timestamp': 't'})]) + '\n',
        encoding='utf-8')
    _mint_manifest(log_dir, 'orch')
    return log_dir


class TestCorpusSelection:

    def test_none_vault_roots_skips_memories(self, tmp_path):
        vault = _memory(tmp_path, 'm1', '# M\nquantum note')
        skill_root = _skill(tmp_path, 's1', '---\ndescription: d\n---\nquantum body')
        log_dir = _log(tmp_path, 'hi')
        counts = update_index(log_dir, vault_roots=None, skill_root=skill_root, sync=True)
        assert counts['knowledge_indexed'] == 1  # skill only
        db = index_path_for(log_dir)
        assert search_knowledge(db, 'quantum', source='memory') == []

    def test_empty_vault_roots_skips_memories(self, tmp_path):
        _memory(tmp_path, 'm1', '# M\nquantum note')
        log_dir = _log(tmp_path, 'hi')
        counts = update_index(log_dir, vault_roots=[], skill_root=None, sync=True)
        assert counts['knowledge_indexed'] == 0

    def test_missing_skill_root_skips_skills(self, tmp_path):
        vault = _memory(tmp_path, 'm1', '# M\nquantum note')
        log_dir = _log(tmp_path, 'hi')
        counts = update_index(log_dir, vault_roots=[vault], skill_root=tmp_path / 'nope', sync=True)
        assert counts['knowledge_indexed'] == 1  # memory only
        db = index_path_for(log_dir)
        assert search_knowledge(db, 'quantum', source='skill') == []


class TestContentAndType:

    def test_populates_type_column_and_name(self, tmp_path):
        vault = _memory(tmp_path, 'test-memory', '# Memory Title\n\nA searchable flux note.')
        skill_root = _skill(
            tmp_path, 'test-skill',
            '---\nname: test-skill\ndescription: A skill about flux.\n---\n# Body\nflux body.')
        log_dir = _log(tmp_path, 'hi')
        update_index(log_dir, vault_roots=[vault], skill_root=skill_root, sync=True)
        db = index_path_for(log_dir)
        by_src = {h.source: h for h in search_knowledge(db, 'flux')}
        assert set(by_src) == {'memory', 'skill'}
        assert by_src['memory'].name == 'test-memory'
        assert by_src['skill'].name == 'test-skill'

    def test_description_from_skill_frontmatter(self, tmp_path):
        skill_root = _skill(tmp_path, 's', '---\ndescription: exact skill blurb\n---\nbody')
        log_dir = _log(tmp_path, 'hi')
        update_index(log_dir, vault_roots=None, skill_root=skill_root, sync=True)
        db = index_path_for(log_dir)
        con = sqlite3.connect(str(db))
        try:
            desc = con.execute('SELECT description FROM knowledge_entries').fetchone()[0]
        finally:
            con.close()
        assert desc == 'exact skill blurb'

    def test_memory_description_from_line_after_header(self, tmp_path):
        vault = _memory(tmp_path, 'm', '# Heading\n\n  first descriptive line here\nsecond line')
        log_dir = _log(tmp_path, 'hi')
        update_index(log_dir, vault_roots=[vault], skill_root=None, sync=True)
        db = index_path_for(log_dir)
        con = sqlite3.connect(str(db))
        try:
            desc = con.execute('SELECT description FROM knowledge_entries').fetchone()[0]
        finally:
            con.close()
        assert desc == 'first descriptive line here'

    def test_multiple_memories_recursed_under_vault(self, tmp_path):
        vault = tmp_path / '.agent_lessons'
        (vault / 'sub').mkdir(parents=True)
        (vault / 'a.md').write_text('# A\nquantum alpha', encoding='utf-8')
        (vault / 'sub' / 'b.md').write_text('# B\nquantum beta', encoding='utf-8')
        log_dir = _log(tmp_path, 'hi')
        counts = update_index(log_dir, vault_roots=[vault], skill_root=None, sync=True)
        assert counts['knowledge_indexed'] == 2


class TestIncremental:

    def test_unchanged_files_reindex_nothing(self, tmp_path):
        vault = _memory(tmp_path, 'm1', '# M\nquantum note')
        skill_root = _skill(tmp_path, 's1', '---\ndescription: d\n---\nquantum body')
        log_dir = _log(tmp_path, 'hi')
        update_index(log_dir, vault_roots=[vault], skill_root=skill_root, sync=True)
        counts = update_index(log_dir, vault_roots=[vault], skill_root=skill_root, sync=True)
        assert counts['knowledge_indexed'] == 0

    def test_changed_file_reindexes_without_duplication(self, tmp_path):
        vault = _memory(tmp_path, 'm1', '# M\nquantum old')
        log_dir = _log(tmp_path, 'hi')
        update_index(log_dir, vault_roots=[vault], skill_root=None, sync=True)
        db = index_path_for(log_dir)
        # Mutate the file (new size/mtime).
        (vault / 'm1.md').write_text('# M\nquantum new revision', encoding='utf-8')
        counts = update_index(log_dir, vault_roots=[vault], skill_root=None, sync=True)
        assert counts['knowledge_indexed'] == 1
        # Exactly one row for that path (DELETE-before-insert, no duplicate).
        assert _row_count(db, 'knowledge_entries', vault / 'm1.md') == 1
        assert any('new revision' in h.snippet for h in search_knowledge(db, 'quantum'))


class TestSourceFilterAndInterleave:

    @pytest.fixture
    def db(self, tmp_path):
        vault = _memory(tmp_path, 'flux-memory', '# Flux Memory\nquantum flux in memory text')
        skill_root = _skill(tmp_path, 'flux-skill',
                            '---\ndescription: d\n---\nquantum flux in skill text')
        log_dir = _log(tmp_path, 'quantum flux in log text')
        update_index(log_dir, vault_roots=[vault], skill_root=skill_root, sync=True)
        return index_path_for(log_dir)

    def test_source_memory(self, db):
        assert [h.source for h in search_knowledge(db, 'flux', source='memory')] == ['memory']

    def test_source_filter_preserves_bm25_scores(self, db):
        all_hits = search_knowledge(db, 'flux')
        memory_scores = {h.file_path: h.score for h in all_hits if h.source == 'memory'}
        filtered = search_knowledge(db, 'flux', source='memory')
        assert filtered and all(h.source == 'memory' for h in filtered)
        for h in filtered:
            assert h.score == pytest.approx(memory_scores[h.file_path])

    def test_search_all_reuses_one_read_connection(self, db, monkeypatch):
        import agent_cascade.log_index.search as search_mod
        calls = []
        orig = search_mod._connect_read

        def counted(path):
            calls.append(path)
            return orig(path)

        monkeypatch.setattr(search_mod, '_connect_read', counted)
        search_all(db, 'flux')
        assert len(calls) == 1

    def test_source_skill(self, db):
        assert [h.source for h in search_knowledge(db, 'flux', source='skill')] == ['skill']

    def test_source_none_returns_both(self, db):
        assert {h.source for h in search_knowledge(db, 'flux')} == {'memory', 'skill'}

    def test_search_all_interleaves_by_within_source_rank(self, db):
        """logs-first round-robin: log#1, knowledge#1, ... regardless of raw bm25."""
        hits = search_all(db, 'flux')
        sources = [h.source for h in hits]
        # One log hit + two knowledge hits -> log, knowledge, knowledge.
        assert sources[0] == 'log'
        assert set(sources[1:]) == {'memory', 'skill'}

    def test_search_all_round_robin_exact_source_sequence(self, tmp_path):
        """Two log hits + two knowledge hits must interleave as
        ``[log, knowledge, log, knowledge]`` — true round-robin, NOT all-logs-first
        then all-knowledge. Uses two memories (same source) so the exact ``source``
        sequence is deterministic and proves the merge alternates per within-source
        rank (bm25 scores across the two tables are not comparable).
        """
        log_dir = tmp_path / 'logs'
        log_dir.mkdir()
        (log_dir / 'orch.jsonl').write_text('\n'.join([
            json.dumps({'metadata': {'instance_name': 'orch'}}),
            json.dumps({'role': 'user', 'content': 'flux in log one', 'timestamp': 't'}),
            json.dumps({'role': 'assistant', 'content': 'flux in log two', 'timestamp': 't'}),
        ]) + '\n', encoding='utf-8')
        _mint_manifest(log_dir, 'orch')
        vault = tmp_path / '.agent_lessons'
        vault.mkdir()
        (vault / 'm1.md').write_text('# M1\nflux in memory one', encoding='utf-8')
        (vault / 'm2.md').write_text('# M2\nflux in memory two', encoding='utf-8')

        update_index(log_dir, vault_roots=[vault], skill_root=None, sync=True)
        db = index_path_for(log_dir)

        sources = [h.source for h in search_all(db, 'flux')]
        assert sources == ['log', 'memory', 'log', 'memory']

    def test_search_all_source_filters(self, db):
        assert [h.source for h in search_all(db, 'flux', source='log')] == ['log']
        assert [h.source for h in search_all(db, 'flux', source='skill')] == ['skill']

    def test_skill_only_when_skill_dir_absent_is_empty_no_crash(self, tmp_path):
        log_dir = _log(tmp_path, 'flux')
        update_index(log_dir, vault_roots=None, skill_root=tmp_path / 'missing', sync=True)
        assert search_knowledge(index_path_for(log_dir), 'flux', source='skill') == []
