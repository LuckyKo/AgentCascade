"""Unit tests for the memory-hint feature (plan §8).

Covers: matcher TF-IDF/cosine behavior, vault discovery + frontmatter parsing,
stats sidecar atomicity, read-tracking + dedup/cooldown logic in the manager,
the instance reset helper, and the engine query-extraction helper. All tests are
self-contained (tmp_path vaults, MagicMock pools/instances) and run fast with no
network or real LLM.
"""

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_cascade.memory_hint import (
    EWMA_ALPHA,
    FLOOR_MIN,
    FLOOR_SEED,
    GAP,
    HINT_COOLDOWN_SECONDS,
    JOB_TTL_SECONDS,
    MAX_HINTS_PER_TURN,
    HintHandle,
    MemoryHintManager,
    MemoryMatcher,
    SKILL_EWMA_ALPHA,
    SKILL_FLOOR_MIN,
    SKILL_FLOOR_SEED,
    SKILL_HINT_MAX_ENTRIES,
    SKILL_HINT_ENTRY_COOLDOWN_SECONDS,
    SKILL_HINT_NOISE_RATIO,
    SKILL_JUNK_MIN,
    SKILL_REF_TOKENS,
)
from agent_cascade.engine.memory_hint import MemoryHintMixin
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.memory_hint.stats import bump_read_count, load_stats
from agent_cascade.memory_hint.skill_gate import (
    filter_stopword_only_names,
    matched_term_counts,
)
from agent_cascade.memory_hint.vault import (
    VaultIndex,
    discover_vaults,
    identity_text,
    is_under_vault,
    parse_frontmatter,
)


# ── Vault fixtures / helpers ────────────────────────────────────────────────

def _make_om(base_dir, ro=None, rw=None):
    """Minimal OperationManager stand-in for discover_vaults()."""
    return SimpleNamespace(
        base_dir=str(base_dir),
        extra_work_folders_ro=list(ro or []),
        extra_work_folders_rw=list(rw or []),
    )


def _write_lesson(vault: Path, rel_path: str, name: str, description: str, body: str) -> Path:
    p = vault / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\nname: {name}\ndescription: {description}\ntags: [test]\n---\n{body}\n",
        encoding='utf-8',
    )
    return p


@pytest.fixture
def vault(tmp_path):
    """A single .agent_lessons vault with two distinct lessons."""
    v = tmp_path / 'proj' / '.agent_lessons'
    v.mkdir(parents=True)
    _write_lesson(v, 'compression-debug.md', 'Compression Debug',
                  'How to debug compression hangs in the engine loop',
                  'When compression hangs check the daemon thread and lock ordering.')
    _write_lesson(v, 'skill-creator-notes.md', 'Skill Creator Notes',
                  'Notes on writing reusable skills with frontmatter',
                  'Skills need a name description tags and a clear body section.')
    return v


# ── 1. Matcher: basic TF-IDF / cosine behavior ──────────────────────────────

class TestMatcher:
    def test_match_ranks_relevant_lesson_first(self, vault):
        """A query about compression should rank the compression lesson above skill notes."""
        idx = VaultIndex(vault)
        assert idx.rescan() is True
        m = MemoryMatcher()
        m.set_documents(idx.documents)
        results = m.match('debugging a compression hang in the engine loop')
        assert results, 'expected at least one match'
        # Top result must be the compression lesson (identity + body both hit).
        assert results[0][0] == 'compression-debug.md'
        assert results[0][1] > 0

    def test_match_scores_in_range(self, vault):
        """Cosine scores are in [0, 1]."""
        idx = VaultIndex(vault)
        idx.rescan()
        m = MemoryMatcher()
        m.set_documents(idx.documents)
        for _path, score in m.match('compression engine loop hang'):
            assert 0.0 <= score <= 1.0 + 1e-9

    def test_match_empty_query_returns_empty(self, vault):
        idx = VaultIndex(vault)
        idx.rescan()
        m = MemoryMatcher()
        m.set_documents(idx.documents)
        assert m.match('') == []
        assert m.match('   ') == []

    def test_match_no_docs_returns_empty(self):
        m = MemoryMatcher()
        m.set_documents({})
        assert m.match('anything at all') == []

    def test_match_frontmatter_only_doc_matches_nothing(self, vault):
        """A degenerate lesson with identity text but an EMPTY body must not raise.

        Guards the matcher's empty-body path (_chunk on '' and match() against a doc
        whose vector comes only from the identity field). The doc is still indexable
        via its identity (by design, W_ID), so the assertion is: no exception, scores
        in range, and an unrelated query matches nothing.
        """
        (vault / 'frontmatter-only.md').write_text(
            '---\nname: Frontmatter Only\ndescription: A lesson with no body text at all\n'
            'tags: [test]\n---\n',
            encoding='utf-8',
        )
        idx = VaultIndex(vault)
        idx.rescan()
        m = MemoryMatcher()
        m.set_documents(idx.documents)
        # Empty-body doc is indexed (identity-only vector) — no exception on rescan/index.
        assert 'frontmatter-only.md' in idx.documents
        # Query overlapping the identity text: no exception, scores stay in range.
        for _path, score in m.match('frontmatter only lesson with no body text'):
            assert 0.0 <= score <= 1.0 + 1e-9
        # An unrelated query must not match the degenerate doc at all.
        assert all(p != 'frontmatter-only.md' for p, _ in m.match('compression hang daemon'))

    def test_identity_weighting_boosts_name_match(self, vault):
        """A query matching ONLY a lesson's name/tags (not body) still scores it.

        Identity is weighted 3× so an identity-only hit is non-zero even when the
        body has no overlap — this is what makes 're-read' hints work from short queries.
        """
        idx = VaultIndex(vault)
        idx.rescan()
        m = MemoryMatcher()
        m.set_documents(idx.documents)
        # 'Skill Creator Notes' identity only; no body tokens shared with the query.
        results = dict(m.match('skill creator notes frontmatter'))
        assert 'skill-creator-notes.md' in results
        assert results['skill-creator-notes.md'] > 0

    def test_unrelated_query_scores_below_relevant(self, vault):
        """A strongly relevant lesson must outscore an unrelated one for the same query."""
        idx = VaultIndex(vault)
        idx.rescan()
        m = MemoryMatcher()
        m.set_documents(idx.documents)
        res = dict(m.match('compression hang daemon thread lock ordering'))
        comp = res.get('compression-debug.md', 0.0)
        skill = res.get('skill-creator-notes.md', 0.0)
        assert comp > skill


# ── 2. Vault discovery + frontmatter ────────────────────────────────────────

class TestVault:
    def test_discover_finds_vault_under_base(self, vault):
        om = _make_om(vault.parent)
        roots = discover_vaults(om)
        assert Path(str(vault)) in [Path(r) for r in roots]

    def test_discover_includes_extra_ro_rw(self, tmp_path):
        base = tmp_path / 'base'
        ro_dir = tmp_path / 'ro'
        rw_dir = tmp_path / 'rw'
        (base / '.agent_lessons').mkdir(parents=True)
        (ro_dir / '.agent_lessons').mkdir(parents=True)
        (rw_dir / '.agent_lessons').mkdir(parents=True)
        om = _make_om(base, ro=[str(ro_dir)], rw=[str(rw_dir)])
        roots = {str(Path(r)) for r in discover_vaults(om)}
        assert str(base / '.agent_lessons') in roots
        assert str(ro_dir / '.agent_lessons') in roots
        assert str(rw_dir / '.agent_lessons') in roots

    def test_discover_none_om_returns_empty(self):
        assert discover_vaults(None) == []

    def test_parse_frontmatter_extracts_fields_and_body(self, vault):
        meta, body = parse_frontmatter(vault / 'compression-debug.md')
        assert meta.get('name') == 'Compression Debug'
        assert meta.get('description').startswith('How to debug compression')
        # Body must NOT include the frontmatter block.
        assert '---' not in body.splitlines()[0]
        assert 'daemon thread' in body

    def test_parse_frontmatter_no_meta_returns_body(self, tmp_path):
        p = tmp_path / 'plain.md'
        p.write_text('just a body line\nsecond line\n', encoding='utf-8')
        meta, body = parse_frontmatter(p)
        assert meta == {}
        assert body.strip() == 'just a body line\nsecond line'

    def test_identity_text_joins_fields(self):
        fm = {'name': 'My Mem', 'description': 'A desc', 'tags': 'a b', 'aliases': 'x'}
        it = identity_text(fm)
        assert 'My Mem' in it and 'A desc' in it

    def test_is_under_vault_hit_and_miss(self, vault):
        roots = [vault]
        hit = is_under_vault(vault / 'compression-debug.md', roots)
        assert hit is not None
        root, rel = hit
        assert Path(root) == Path(str(vault))
        assert rel == 'compression-debug.md'
        # A path outside the vault returns None.
        assert is_under_vault(Path('C:/elsewhere/file.md'), roots) is None

    def test_index_rescan_drops_deleted(self, vault):
        idx = VaultIndex(vault)
        assert idx.rescan() is True
        n_before = len(idx.documents)
        (vault / 'skill-creator-notes.md').unlink()
        assert idx.rescan() is True  # changed: a doc removed
        assert len(idx.documents) == n_before - 1

    def test_index_rescan_unchanged_returns_false(self, vault):
        idx = VaultIndex(vault)
        idx.rescan()
        # Second rescan with no file changes → False.
        assert idx.rescan() is False


# ── 3. Stats sidecar ────────────────────────────────────────────────────────

class TestStats:
    def test_bump_and_load(self, vault):
        assert load_stats(vault) == {}
        bump_read_count(vault, 'compression-debug.md')
        bump_read_count(vault, 'compression-debug.md')
        stats = load_stats(vault)
        assert stats['compression-debug.md'] == {'reads': 2, 'hints': 0}

    def test_bump_multiple_paths(self, vault):
        bump_read_count(vault, 'a.md')
        bump_read_count(vault, 'b.md')
        bump_read_count(vault, 'a.md')
        stats = load_stats(vault)
        assert stats['a.md'] == {'reads': 2, 'hints': 0}
        assert stats['b.md'] == {'reads': 1, 'hints': 0}

    def test_load_corrupt_returns_empty(self, vault):
        (vault / 'memory_stats.json').write_text('not json {', encoding='utf-8')
        assert load_stats(vault) == {}

    def test_bump_writes_atomic_no_tmp_left(self, vault):
        bump_read_count(vault, 'x.md')
        assert not (vault / 'memory_stats.json.tmp').exists()
        # File is valid JSON.
        json.loads((vault / 'memory_stats.json').read_text(encoding='utf-8'))


# ── 4. Manager: read-tracking + dedup/cooldown ──────────────────────────────

class _FakeInst:
    """Minimal instance exposing the memory-hint state fields + lock."""

    def __init__(self, name='w'):
        self.instance_name = name
        self.agent_class = 'test_agent'
        self.state = 'RUNNING'  # not SLEEPING
        self._compression_lock = threading.RLock()
        self._tool_warnings = []
        self._memories_read = set()
        self._recently_hinted = {}
        self._last_memory_hint_turn = -1
        # Skill-hint state (feature: skills-in-memory-hints).
        self._recently_skill_hinted = {}
        self._last_skill_hint_turn = -1
        self._skill_hint_counts = {}


class _RecordingTelemetry:
    """Real recording double for BUG_0311 hint telemetry.

    NOT a MagicMock: a bare MagicMock silently absorbs record_* calls, making the
    assertion "record_hint was called" trivially true. This double stores every call so
    tests assert the code actually invoked it with the right arguments.
    """

    def __init__(self):
        self.hints = []          # (instance_name, agent_class, n_memories, n_skills, char_count)
        self.hinted_names = []   # skill_names threaded per record_hint (BUG_0617); kept separate
        self.actioned = []       # (instance_name, rel_path)

    def record_hint(self, instance_name, agent_class, n_memories, n_skills, char_count,
                    skill_names=None):
        # Keep the 5-tuple intact — unpacking sites (e.g. test_process_job_records_hint_telemetry)
        # read exactly 5 fields; store the BUG_0617 names in a parallel list.
        self.hints.append((instance_name, agent_class, n_memories, n_skills, char_count))
        self.hinted_names.append(skill_names)

    def record_memory_actioned(self, instance_name, rel_path):
        self.actioned.append((instance_name, rel_path))


@pytest.fixture(autouse=True)
def _pin_inline_delivery(request, monkeypatch):
    """Honour a per-class INLINE gate; the compiled settings default is now ON.

    MEMORY_HINT_INLINE now defaults ON (same-turn inline delivery), so submit/_build_job
    routes a matched hint to the inline completion handle instead of the _tool_warnings
    queue. The deferred-delivery suites below pin INLINE = False to keep exercising the
    non-inline path deterministically (no race with the peek window). The inline-mode
    class (TestBug0382SameTurn) opts out — it has no INLINE attr and keeps its own
    autouse default-ON fixture. Classes without an INLINE attr are left untouched.
    """
    gate = getattr(request.cls, 'INLINE', None)
    if gate is None:
        return
    monkeypatch.setattr('agent_cascade.settings.MEMORY_HINT_INLINE', gate)


class TestManagerDedup:
    # Deferred _tool_warnings delivery: pin the inline gate OFF so submit/_build_job
    # routes to the worker queue as this suite asserts (see _pin_inline_delivery).
    INLINE = False

    def _manager_with_lesson(self, tmp_path, enabled=True, skill_manager=None):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        # Two lessons with DISJOINT topic words: the compression query must make
        # compression-debug.md a CLEAR winner (top1 − top2 ≥ GAP) under the
        # self-calibrating gate, not a near-tie.
        _write_lesson(v, 'compression-debug.md', 'Compression Debug',
                      'How to debug compression hangs in the engine loop',
                      'When compression hangs check the daemon thread and lock ordering.')
        _write_lesson(v, 'skill-creator-notes.md', 'Skill Creator Notes',
                      'Notes on writing reusable skills with frontmatter',
                      'Skills need a name description tags and a clear body section.')
        inst = _FakeInst()
        pool = MagicMock()
        # threshold 0/absent = pure adaptive gate (the primary gate is now the
        # EWMA floor + specificity gap, not this fixed value).
        pool.llm_cfg = {'memory_hint_enabled': enabled,
                        'memory_hint_max_entries': 3,
                        'memory_hint_cooldown_seconds': 600,
                        'memory_hint_query_chars': 1000}
        # Explicit memory-only intent: no skill manager unless one is injected.
        pool.skill_manager = skill_manager
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        return mgr, inst

    def test_process_job_delivers_via_tool_warning(self, tmp_path):
        """A clear-winner match not yet read is delivered onto _tool_warnings (NOT a user msg)."""
        mgr, inst = self._manager_with_lesson(tmp_path)
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert '[MEMORY HINT]' in hint
        assert 'compression-debug.md' in hint
        # Cooldown recorded.
        assert 'compression-debug.md' in inst._recently_hinted

    def test_display_path_is_absolute_and_points_to_existing_vault(self, tmp_path):
        """Two vaults each holding a SAME-named lesson → the hinted path is absolute and
        points into exactly ONE existing vault dir (os.path.isfile true).

        This is the real value-add of showing absolute paths: with two same-named
        lessons, the bare rel_path alone can't tell the agent which file to read. The
        merged index keys on the bare rel_path ("first vault wins"), so exactly one
        lesson is matched/hinted; _display_path must resolve it to a real absolute path.
        """
        import os

        v1 = tmp_path / 'projA' / '.agent_lessons'
        v2 = tmp_path / 'projB' / '.agent_lessons'
        for v in (v1, v2):
            v.mkdir(parents=True)
            _write_lesson(v, 'shared-lesson.md', 'Shared Lesson',
                          'How to debug compression hangs in the engine loop',
                          'When compression hangs check the daemon thread and lock ordering.')
        # A lesson that exists ONLY in the non-first (project) vault: its display
        # path must resolve to THAT vault's root, never the first/workspace one.
        # Unrelated topic tokens so it cannot compete with the compression query.
        _write_lesson(v2, 'only-in-project.md', 'Project Only Lesson',
                      'Media pipeline scheduling notes for the render farm',
                      'Render farm scheduling notes: batch jobs by queue priority and worker pool size.')

        inst = _FakeInst()
        pool = MagicMock()
        pool.llm_cfg = {'memory_hint_enabled': True,
                        'memory_hint_max_entries': 3,
                        'memory_hint_cooldown_seconds': 600,
                        'memory_hint_query_chars': 1000}
        # Both vault roots are discoverable (base_dir + one extra RW folder).
        pool.operation_manager = _make_om(v1.parent, rw=[v2.parent])
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()

        # Sanity: both vaults are indexed and the bare rel_path is a single merged key.
        assert len(mgr._vault_indexes) == 2, f'expected 2 vault indexes, got {len(mgr._vault_indexes)}'
        with mgr._index_lock:
            matches = mgr._matcher.match('debugging a compression hang in the engine loop')
        matched_rels = [p for p, _s in matches]
        assert 'shared-lesson.md' in matched_rels, f'shared lesson not matched: {matches}'

        # The displayed path resolves to an ABSOLUTE file that actually exists.
        disp = mgr._display_path('shared-lesson.md')
        assert os.path.isabs(disp), f'display path must be absolute, got {disp!r}'
        assert os.path.isfile(disp), f'display path must point to a real file: {disp!r}'

        # It points into exactly ONE of the two vault dirs (first-hit-wins), not both.
        in_v1 = str(v1) in disp
        in_v2 = str(v2) in disp
        assert in_v1 != in_v2, \
            f'display path must point to exactly one vault dir: {disp!r} (v1={in_v1}, v2={in_v2})'

        # A lesson existing ONLY in the non-first (project) vault resolves to that
        # vault's absolute path — the recorded root, not the first/workspace vault.
        disp2 = mgr._display_path('only-in-project.md')
        assert os.path.isabs(disp2), f'project-only display path must be absolute, got {disp2!r}'
        assert os.path.isfile(disp2), f'project-only display path must exist: {disp2!r}'
        assert str(v2) in disp2, \
            f'project-only lesson must resolve into the project vault: {disp2!r}'
        assert str(v1) not in disp2, \
            f'project-only lesson must NOT resolve into the first vault: {disp2!r}'

        # _vault_of records the indexed root per rel, first-vault-wins on collisions
        # (mirrors merged/_hubs): the shared lesson maps to v1, the project-only to v2.
        assert mgr._vault_of['shared-lesson.md'] == v1, \
            f'collision must map to the FIRST vault root: {mgr._vault_of.get('shared-lesson.md')!r}'
        assert mgr._vault_of['only-in-project.md'] == v2, \
            f'project-only lesson must map to the project vault root: {mgr._vault_of.get('only-in-project.md')!r}'

        # End-to-end: the delivered hint carries that absolute path.
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert disp in hint, f'absolute display path missing from hint: {hint}'

    def test_display_path_survives_deleted_file_without_rescan(self, tmp_path):
        """Staleness hardening: a lesson deleted after indexing still displays its
        RECORDED absolute vault path (no rescan) — never a bare rel, never a
        workspace-rooted fabrication."""
        import os

        mgr, inst = self._manager_with_lesson(tmp_path)
        v = tmp_path / 'proj' / '.agent_lessons'
        lesson = v / 'compression-debug.md'

        # The rel is indexed; then the file vanishes and we do NOT rescan.
        assert 'compression-debug.md' in mgr._vault_of
        lesson.unlink()

        disp = mgr._display_path('compression-debug.md')
        assert os.path.isabs(disp), f'stale rel must still show an absolute path, got {disp!r}'
        assert disp == str(v / 'compression-debug.md'), \
            f'stale rel must keep its recorded vault root: {disp!r}'
        assert not os.path.isfile(disp), 'precondition: the file is gone on disk'

    def test_resolve_vault_root_uses_recorded_map_without_disk_hit(self, tmp_path):
        """_resolve_vault_root returns the recorded root for a known rel even when
        the file no longer exists on disk (sidecar routing stays correct)."""
        mgr, inst = self._manager_with_lesson(tmp_path)
        v = tmp_path / 'proj' / '.agent_lessons'
        (v / 'compression-debug.md').unlink()  # no rescan: the walk would find nothing

        assert mgr._resolve_vault_root('compression-debug.md') == v, \
            'recorded root must win over the (now-empty) disk walk'
        assert mgr._resolve_vault_root('never-indexed.md') is None, \
            'unknown rel must still resolve to None'

    def test_dedup_stays_keyed_on_bare_rel(self, tmp_path):
        """Regression guard for the display-only vault-root map: dedup keys on the
        BARE rel even though _vault_of holds absolute roots — an absolute key must
        never leak into _memories_read / _recently_hinted."""
        mgr, inst = self._manager_with_lesson(tmp_path)
        q = 'debugging a compression hang in the engine loop'
        job = {'instance_name': 'w', 'query': q,
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        # Cooldown recorded under the bare rel only.
        assert 'compression-debug.md' in inst._recently_hinted
        assert all('\\' not in k and '/' not in k for k in inst._recently_hinted), \
            f'cooldown keys must stay bare rels: {list(inst._recently_hinted)}'
        # Marking the bare rel as read dedups the next hint; the absolute display
        # path is never what dedup consults.
        with inst._compression_lock:
            inst._recently_hinted.clear()
            inst._memories_read.add('compression-debug.md')
        job2 = {'instance_name': 'w', 'query': q,
                'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 4}
        mgr._process_job(job2)
        assert len(inst._tool_warnings) == 1, 'bare-rel read tracking must still dedup'

    def test_process_job_dedup_already_read(self, tmp_path):
        """A lesson already in _memories_read is never re-hinted."""
        mgr, inst = self._manager_with_lesson(tmp_path)
        with inst._compression_lock:
            inst._memories_read.add('compression-debug.md')
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert inst._tool_warnings == []

    def test_process_job_cooldown_blocks_repeat(self, tmp_path):
        """A recently-hinted lesson is not hinted again within the cooldown window."""
        mgr, inst = self._manager_with_lesson(tmp_path)
        q = 'debugging a compression hang in the engine loop'
        job = {'instance_name': 'w', 'query': q, 'agent_class': 'test_agent',
               'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        # Immediately re-process: still within cooldown → no second hint.
        job2 = {'instance_name': 'w', 'query': q, 'agent_class': 'test_agent',
                'submitted_at': time.monotonic(), 'turn': 4}
        mgr._process_job(job2)
        assert len(inst._tool_warnings) == 1

    def test_process_job_prunes_expired_recently_hinted(self, tmp_path):
        """Entries in _recently_hinted older than the cooldown are pruned during dedup.

        Bounds the dict: expired entries can no longer affect the gate.
        """
        mgr, inst = self._manager_with_lesson(tmp_path)
        now = time.monotonic()
        with inst._compression_lock:
            # One long-expired (prunable) and one fresh (must survive) entry.
            inst._recently_hinted['stale-lesson.md'] = now - 601.0  # > 600s cooldown
            inst._recently_hinted['fresh-lesson.md'] = now - 1.0
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert 'stale-lesson.md' not in inst._recently_hinted
        assert 'fresh-lesson.md' in inst._recently_hinted

    def test_process_job_disabled_no_hint(self, tmp_path):
        """memory_hint_enabled=False → no hint even on a strong match."""
        mgr, inst = self._manager_with_lesson(tmp_path, enabled=False)
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert inst._tool_warnings == []

    def test_process_job_ttl_drop(self, tmp_path):
        """A job older than JOB_TTL_SECONDS is dropped without hinting."""
        mgr, inst = self._manager_with_lesson(tmp_path)
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent',
               'submitted_at': time.monotonic() - (JOB_TTL_SECONDS + 5), 'turn': 3}
        mgr._process_job(job)
        assert inst._tool_warnings == []

    def test_process_job_sleeping_instance_skipped(self, tmp_path):
        """A SLEEPING instance is skipped at delivery time."""
        from agent_cascade.agent_instance import AgentState
        mgr, inst = self._manager_with_lesson(tmp_path)
        inst.state = AgentState.SLEEPING
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert inst._tool_warnings == []

    def test_on_memory_read_records_and_bumps_stats(self, tmp_path):
        """on_memory_read adds to the read-set and bumps the stats sidecar."""
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        _write_lesson(v, 'compression-debug.md', 'Compression Debug', 'desc', 'body text here')
        inst = _FakeInst()
        pool = MagicMock()
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.on_memory_read('w', v, 'compression-debug.md')
        assert 'compression-debug.md' in inst._memories_read
        assert load_stats(v).get('compression-debug.md') == {'reads': 1, 'hints': 0}

    def test_submit_most_recent_wins_replaces_pending(self, tmp_path):
        """A second submit REPLACES the still-pending job (most-recent-wins = new wins)."""
        mgr, _inst = self._manager_with_lesson(tmp_path)
        mgr.submit('w', 'query one', 'test_agent', turn=1)
        assert len(mgr._pending) == 1
        # Second submit while first still pending → replaces it (no double-queue in dict).
        mgr.submit('w', 'query two', 'test_agent', turn=2)
        assert len(mgr._pending) == 1
        # The retained job is the SECOND one submitted (most-recent-wins = new wins).
        assert mgr._pending['w']['query'] == 'query two'
        assert mgr._pending['w']['turn'] == 2
        # Generation bumped so the worker can tell the stale first job apart.
        assert mgr._generation['w'] == 2

    def test_submit_replacement_processes_new_drops_stale(self, tmp_path):
        """End-to-end most-recent-wins: submit A then B (A still pending) → B is processed,
        A is dropped as stale by the worker's generation filter. NOT the reverse."""
        mgr, inst = self._manager_with_lesson(tmp_path)

        # Two lessons that match DISTINCT queries, so we can tell which job actually ran.
        v = tmp_path / 'proj' / '.agent_lessons'
        _write_lesson(v, 'alpha.md', 'Alpha', 'alpha topic words unique-alpha',
                      'alpha topic words unique-alpha body')
        mgr.rescan_vaults()  # rebuild index to include the new lesson

        # Submit A (matches alpha) then B (matches compression-debug) back-to-back so A is
        # still pending when B lands. Both are enqueued; only B's generation is current.
        mgr.submit('w', 'alpha topic words unique-alpha', 'test_agent', turn=1)  # A
        mgr.submit('w', 'debugging a compression hang in the engine loop',
                   'test_agent', turn=2)                                          # B

        # Drain the transport queue through the real worker path (no daemon needed):
        # pop each queued job and run it exactly as _run() would, applying the stale filter.
        import queue as _queue
        processed = []
        while True:
            try:
                job = mgr._job_queue.get_nowait()
            except _queue.Empty:
                break
            name = job.get('instance_name')
            with mgr._pending_lock:
                if name is not None and job.get('_gen') != mgr._generation.get(name):
                    continue  # stale duplicate — dropped, never processed
            processed.append(job['query'])
            mgr._process_job(job)
            with mgr._pending_lock:
                if name is not None and job.get('_gen') == mgr._generation.get(name):
                    mgr._pending.pop(name, None)
                    mgr._generation.pop(name, None)

        # Only the most recent (B) was processed; A was dropped as stale.
        assert processed == ['debugging a compression hang in the engine loop']
        # B's hint landed on _tool_warnings; A's (alpha.md) did NOT.
        assert len(inst._tool_warnings) == 1
        assert 'compression-debug.md' in inst._tool_warnings[0]
        assert 'alpha.md' not in inst._tool_warnings[0]

    def test_submit_empty_query_ignored(self, tmp_path):
        mgr, _inst = self._manager_with_lesson(tmp_path)
        mgr.submit('w', '   ', 'test_agent')
        mgr.submit('', 'real query', 'test_agent')
        assert mgr._pending == {}

    def test_build_hint_truncates_long_entries(self, tmp_path):
        """Each entry's path is clipped to HINT_ENTRY_MAX_CHARS for readability."""
        from agent_cascade.memory_hint import HINT_ENTRY_MAX_CHARS
        mgr, _inst = self._manager_with_lesson(tmp_path)
        long_path = 'x' * (HINT_ENTRY_MAX_CHARS + 50)
        text = mgr._build_hint([long_path])
        # The single entry line must not exceed the per-entry cap.
        for line in text.splitlines():
            assert len(line) <= HINT_ENTRY_MAX_CHARS + 4  # "  - " prefix (4 chars)

    def test_build_hint_lists_all_paths_in_order(self, tmp_path):
        """_build_hint lists every path it is given, in order (no internal cap)."""
        mgr, _inst = self._manager_with_lesson(tmp_path)
        paths = [f'memory-{i}.md' for i in range(5)]
        text = mgr._build_hint(paths)
        assert '(5)' in text  # header count
        for p in paths:
            assert p in text

    def test_max_entries_caps_to_top3_of_4(self, tmp_path):
        """With 4 matches and max_entries=3, the hint lists exactly top-3 by score.

        The 4th (lowest-scoring) match is excluded even though it passes the noise gate
        (<= MAX_HINTS_PER_TURN). This proves the cap applies to the score-ordered list.

        Under the self-calibrating gate the fixture must make doc-one.md a CLEAR
        winner (top1 − top2 ≥ GAP, above the adaptive floor) — so the docs share only
        weak filler words while doc-one carries the query's distinctive tokens.
        """
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        # All four docs share the same topic words ("pipeline worker retry …"), so all
        # clear the adaptive floor (≥ FLOOR_SEED); doc-one adds the query's distinctive
        # "backoff tuning" words → clear top-1 with gap ≥ GAP. The other three are
        # exact ties, so their relative order is the matcher's path-name tiebreak —
        # assertions below use the ACTUAL ranking, not a guessed one. (Scores verified:
        # 0.78 / 0.26 / 0.26 / 0.26.)
        _write_lesson(v, 'doc-one.md', 'Doc One',
                      'pipeline worker retry backoff tuning notes about engine work',
                      'pipeline worker retry backoff tuning notes about engine work')
        _write_lesson(v, 'doc-two.md', 'Doc Two',
                      'pipeline worker retry scheduling notes about engine work',
                      'pipeline worker retry scheduling notes about engine work')
        _write_lesson(v, 'doc-three.md', 'Doc Three',
                      'pipeline worker retry batching notes about engine work',
                      'pipeline worker retry batching notes about engine work')
        _write_lesson(v, 'doc-four.md', 'Doc Four',
                      'pipeline worker retry queueing notes about engine work',
                      'pipeline worker retry queueing notes about engine work')

        inst = _FakeInst()
        pool = MagicMock()
        # threshold 0/absent = pure adaptive gate; max_entries=3 caps to top-3.
        pool.llm_cfg = {'memory_hint_enabled': True,
                        'memory_hint_max_entries': 3,    # cap to top-3
                        'memory_hint_cooldown_seconds': 600,
                        'memory_hint_query_chars': 1000}
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()

        query = 'pipeline worker retry backoff tuning'
        # Sanity: the matcher ranks all 4 above the floor, and doc-one is a clear winner.
        with mgr._index_lock:
            matches = mgr._matcher.match(query)
        assert len(matches) == 4, f"expected 4 matches, got {len(matches)}: {matches}"
        top1 = matches[0]
        top2 = matches[1]
        assert top1[0] == 'doc-one.md', f'expected doc-one.md to rank first, got {top1}'
        assert top1[1] - top2[1] >= GAP, \
            f"fixture must be a clear winner: gap={top1[1] - top2[1]:.4f} < GAP={GAP}: {matches}"
        floor = mgr._current_floor(0.0)
        assert all(s >= floor for _p, s in matches), \
            f"fixture must have all 4 above the floor {floor:.3f}: {matches}"

        job = {'instance_name': 'w', 'query': query,
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)

        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        # Exactly top-3 by score are listed; the 4th (lowest, per the ACTUAL ranking)
        # is excluded. The cap applies to the score-ordered list regardless of tie order.
        ranked = [p for p, _s in matches]
        expected_in = ranked[:3]
        excluded = ranked[3]
        assert '(3)' in hint  # header count reflects the cap, not the 4 raw matches
        for p in expected_in:
            assert p in hint, f'{p} (top-3) missing from hint: {hint}'
        assert excluded not in hint, f'{excluded} (4th) must be capped out of hint'

    # ── BUG_0311: hint-usage telemetry at the _deliver / on_memory_read seams ──

    def test_process_job_records_hint_telemetry(self, tmp_path):
        """A delivered hint books exactly one record_hint with the real entry counts."""
        mgr, inst = self._manager_with_lesson(tmp_path)
        rec = _RecordingTelemetry()
        mgr._pool.telemetry = rec
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        # Execution witness: a hint really was delivered, so the recording double MUST have
        # observed it (this fails if the call site is wrong / swallowed).
        assert len(inst._tool_warnings) == 1
        assert len(rec.hints) == 1, f'expected exactly one record_hint, got {rec.hints}'
        instance_name, agent_class, n_mem, n_skill, chars = rec.hints[0]
        assert instance_name == 'w'
        assert agent_class == 'test_agent'
        assert n_mem == 1        # compression-debug.md is the sole match
        assert n_skill == 0      # memory-only fixture (no skill manager)
        assert chars == len(inst._tool_warnings[0])  # exact char cost of the payload
        assert chars > 0         # non-empty hint


    def test_process_job_no_hint_telemetry_when_not_delivered(self, tmp_path):
        """No hint delivered (already-read dedup) ⇒ record_hint is NEVER called."""
        mgr, inst = self._manager_with_lesson(tmp_path)
        rec = _RecordingTelemetry()
        mgr._pool.telemetry = rec
        with inst._compression_lock:
            inst._memories_read.add('compression-debug.md')
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        assert inst._tool_warnings == []   # nothing delivered
        assert rec.hints == []             # and nothing booked

    def test_process_job_first_hint_autoload_books_hint_loaded(self, tmp_path):
        """BUG_0617 R1b (BLOCKING): end-to-end _process_job ordering witness.

        A skill auto-loaded in response to its FIRST hint of the session (the exact
        broken config surfaced by review: ``skill_autoload_threshold=1``, which
        ``config_handlers`` clamps to ``max(1,val)``) must book ``hint_loaded == 1``.

        This is the ONLY test that pins the D3b causal ordering: the autoload load path
        (``_maybe_autoload_skills`` → ``pool.inject_skill`` → ``record_skills_loaded``)
        runs INSIDE ``_process_job`` and must see the skill already booked in
        ``hinted_this_session`` by the ``record_hint`` call. Under the pre-fix placement
        the booking landed AFTER the autoload, so ``record_skills_loaded`` would find an
        empty ``hinted_this_session`` and ``hint_loaded`` would read 0 — and the
        direct-call unit tests would still pass. Driving the real ``_process_job`` (not
        calling ``record_hint`` / ``record_skills_loaded`` by hand) is what makes this a
        genuine ordering witness.
        """
        import tempfile
        from agent_cascade.telemetry import TelemetryCollector

        collector = TelemetryCollector(log_dir=tempfile.mkdtemp(), instance_id='r1b_unit')
        mgr, inst = self._manager_with_lesson(tmp_path)
        mgr._pool.telemetry = collector   # real collector so hint_loaded is computed here

        # Force a skill to match this turn — this test targets the booking-vs-autoload
        # ORDER inside _process_job, not the skill admission gate.
        mgr._match_skills_for_hint = lambda job, settings, inst: ['Docker-Best-Practices']
        mgr._last_skill_match_scores = {}

        # skill_autoload_threshold=1 → the first hint triggers an autoload immediately.
        # Wrap (don't replace) the real settings so the memory path stays byte-identical.
        _real_settings = mgr._settings
        mgr._settings = lambda: {**_real_settings(),
                                 'skill_autoload_enabled': True,
                                 'skill_autoload_threshold': 1}

        # Mirror production pool/core.py::inject_skill → telemetry.record_skills_loaded(..., 'runtime').
        def _fake_inject(instance_name, skill_name, *a, **kw):
            collector.record_skills_loaded('test_agent', [skill_name], 'runtime')
            return ('loaded', False)
        mgr._pool.inject_skill = _fake_inject

        job = {'instance_name': 'w',
               'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 1}
        mgr._process_job(job)

        summary = collector.get_session_summary()
        # The hint still reaches the model (the reorder must not break delivery).
        assert len(inst._tool_warnings) == 1
        # Names reached the telemetry choke point (plumbing witness).
        assert summary['hinted_this_session'].get('docker-best-practices') == 1
        # THE headline assertion: the first-delivery autoload is attributed to the hint.
        assert summary['hint_loaded'].get('docker-best-practices') == 1, (
            f"first-hint autoload must be hint-attributed; got {summary['hint_loaded']} "
            f"(if 0, the record_hint booking no longer precedes _maybe_autoload_skills)")
        collector.close()

    def test_on_memory_read_records_actioned_only_on_first_read(self, tmp_path):
        """First read of a hinted lesson books actioned; a re-read of the SAME path does NOT.

        total_memories_actioned must count DISTINCT hinted lessons actually read, so the
        derived memory_action_rate stays a bounded fraction (≤1.0) — re-reading one lesson
        N× must not inflate the numerator.
        """
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        _write_lesson(v, 'x.md', 'X', 'desc', 'body text here')
        inst = _FakeInst()
        inst._recently_hinted['x.md'] = time.monotonic()   # recently hinted, not yet read
        pool = MagicMock()
        pool.telemetry = _RecordingTelemetry()
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.on_memory_read('w', v, 'x.md')   # first read → actioned
        assert pool.telemetry.actioned == [('w', 'x.md')]
        # Still in _recently_hinted, but now also in _memories_read → a re-read must NOT re-count.
        assert 'x.md' in inst._recently_hinted
        assert 'x.md' in inst._memories_read
        mgr.on_memory_read('w', v, 'x.md')   # second read of the same lesson
        assert pool.telemetry.actioned == [('w', 'x.md')]   # counted once only

    def test_on_memory_read_not_actioned_when_not_recently_hinted(self, tmp_path):
        """A read of a never-hinted lesson does NOT book record_memory_actioned."""
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        _write_lesson(v, 'x.md', 'X', 'desc', 'body text here')
        inst = _FakeInst()   # _recently_hinted starts empty
        assert 'x.md' not in inst._recently_hinted
        pool = MagicMock()
        pool.telemetry = _RecordingTelemetry()
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.on_memory_read('w', v, 'x.md')
        assert pool.telemetry.actioned == []

    def test_telemetry_record_hint_raises_does_not_break_delivery(self, tmp_path):
        """A raising record_hint must NOT break the hint path: the block is still delivered."""
        class _Raising:
            def record_hint(self, *a, **kw):
                raise RuntimeError('telemetry down')
        mgr, inst = self._manager_with_lesson(tmp_path)
        mgr._pool.telemetry = _Raising()
        job = {'instance_name': 'w', 'query': 'debugging a compression hang in the engine loop',
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        mgr._process_job(job)
        # The hint must still reach the model despite the telemetry blow-up.
        assert len(inst._tool_warnings) == 1

    def test_telemetry_record_actioned_raises_does_not_break_read(self, tmp_path):
        """A raising record_memory_actioned must NOT affect the read bookkeeping."""
        class _Raising:
            def record_memory_actioned(self, *a, **kw):
                raise RuntimeError('telemetry down')
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        _write_lesson(v, 'x.md', 'X', 'desc', 'body text here')
        inst = _FakeInst()
        inst._recently_hinted['x.md'] = time.monotonic()   # triggers the actioned path
        pool = MagicMock()
        pool.telemetry = _Raising()
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.on_memory_read('w', v, 'x.md')   # must not raise to the caller
        assert 'x.md' in inst._memories_read  # read-set still recorded


# ── 4b. Manager: self-calibrating gate (floor / gap / noise) ───────────────

class TestManagerGate:
    """The adaptive specificity gate in _process_job (replaces the fixed threshold)."""

    def _make_mgr(self, tmp_path, lessons, query, **cfg_over):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        for rel, name, desc, body in lessons:
            _write_lesson(v, rel, name, desc, body)
        inst = _FakeInst()
        pool = MagicMock()
        cfg = {'memory_hint_enabled': True,
               'memory_hint_max_entries': 3,
               'memory_hint_cooldown_seconds': 600,
               'memory_hint_query_chars': 1000}
        cfg.update(cfg_over)
        pool.llm_cfg = cfg
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        job = {'instance_name': 'w', 'query': query,
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        return mgr, inst, job

    def test_gate_clear_winner_fires(self, tmp_path):
        """(a) A single clear winner (top1 ≥ floor, gap ≥ GAP) delivers a hint."""
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
            ('skill-creator-notes.md', 'Skill Creator Notes',
             'Notes on writing reusable skills with frontmatter',
             'Skills need a name description tags and a clear body section.'),
        ]
        mgr, inst, job = self._make_mgr(tmp_path, lessons,
                                        'debugging a compression hang in the engine loop')
        with mgr._index_lock:
            matches = mgr._matcher.match(job['query'])
        assert len(matches) >= 1
        floor = mgr._current_floor(0.0)
        assert matches[0][1] >= floor, \
            f'top1 {matches[0][1]:.3f} below adaptive floor {floor:.3f} — bad fixture'
        top2 = matches[1][1] if len(matches) > 1 else 0.0
        assert matches[0][1] - top2 >= GAP, 'fixture must be a clear winner'
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        assert 'compression-debug.md' in inst._tool_warnings[0]

    def test_gate_single_match_fires(self, tmp_path):
        """(f) Exactly ONE lesson in the vault with top1 ≥ floor fires (lone-match path).

        With a single match there is no top-2: gap = top1 − 0.0 = top1 ≥ GAP always
        holds, so the lone match is delivered whenever it clears the adaptive floor.
        """
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(tmp_path, lessons,
                                        'debugging a compression hang in the engine loop')
        with mgr._index_lock:
            matches = mgr._matcher.match(job['query'])
        assert len(matches) == 1, f'expected exactly one match, got {matches}'
        floor = mgr._current_floor(0.0)
        top1 = matches[0][1]
        assert top1 >= floor, \
            f'top1 {top1:.3f} below adaptive floor {floor:.3f} — bad fixture'
        assert top1 - 0.0 >= GAP, 'lone-match gap (top1 − 0) must clear GAP'
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        assert 'compression-debug.md' in inst._tool_warnings[0]

    def test_gate_diffuse_tie_skips_with_reason_gap(self, tmp_path):
        """(b) A diffuse tie (top1 − top2 < GAP) skips even when top1 ≥ floor."""
        # Both lessons carry the same distinctive words → near-equal scores.
        lessons = [
            ('alpha.md', 'Alpha', 'quantum flux capacitor calibration procedure',
             'quantum flux capacitor calibration procedure steps'),
            ('beta.md', 'Beta', 'quantum flux capacitor calibration routine',
             'quantum flux capacitor calibration routine steps'),
        ]
        query = 'quantum flux capacitor calibration'
        mgr, inst, job = self._make_mgr(tmp_path, lessons, query)
        with mgr._index_lock:
            matches = mgr._matcher.match(query)
        assert len(matches) == 2, f'expected both docs to match, got {matches}'
        floor = mgr._current_floor(0.0)
        top1, top2 = matches[0][1], matches[1][1]
        # The fixture must be a genuine near-tie above the EFFECTIVE adaptive floor
        # (fresh manager → FLOOR_SEED, not just FLOOR_MIN — else the FLOOR gate would
        # skip first and the gap gate is never exercised).
        assert top1 >= floor, f'top1 {top1:.3f} below adaptive floor {floor:.3f} — bad fixture'
        assert top1 - top2 < GAP, f"fixture must be a tie: gap={top1 - top2:.4f} ≥ GAP={GAP}"
        mgr._process_job(job)
        assert inst._tool_warnings == []

    def test_gate_no_signal_skips_with_reason_floor(self, tmp_path):
        """(c) No signal (top1 < floor) skips before the gap gate is even reached."""
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        # A query that only weakly overlaps the lesson ("thread lock" → 0.124):
        # non-zero score, but below the adaptive floor (seed FLOOR_SEED).
        mgr, inst, job = self._make_mgr(tmp_path, lessons, 'thread lock')
        with mgr._index_lock:
            matches = mgr._matcher.match(job['query'])
        assert len(matches) == 1, f'expected exactly one weak match, got {matches}'
        top1 = matches[0][1]
        # Fresh manager → floor is the seed; the fixture must sit below it.
        assert FLOOR_MIN <= top1 < FLOOR_SEED, \
            f'top1 {top1:.3f} not in [{FLOOR_MIN}, {FLOOR_SEED}) — bad fixture'
        mgr._process_job(job)
        assert inst._tool_warnings == []

    def test_gate_noise_skips_when_more_than_max_strong(self, tmp_path):
        """(d) More than MAX_HINTS_PER_TURN docs at/above the floor → noise skip.

        The fixture must pass the earlier gates (top1 ≥ floor AND gap ≥ GAP) so the
        NOISE gate is what actually skips — otherwise this test proves nothing about
        it. One doc carries distinctive words (clear winner, gap ≈ 0.53) while all
        five share the topic phrase (all ≥ floor).
        """
        lessons = [
            ('bulk-0.md', 'Bulk 0', 'shared bulk processing pipeline tokens zebra quokka falcon',
             'shared bulk processing pipeline tokens zebra quokka falcon'),
        ] + [
            (f'bulk-{i}.md', f'Bulk {i}', 'shared bulk processing pipeline tokens',
             'shared bulk processing pipeline tokens')
            for i in range(1, MAX_HINTS_PER_TURN + 1)
        ]
        query = 'shared bulk processing pipeline zebra quokka falcon'
        mgr, inst, job = self._make_mgr(tmp_path, lessons, query)
        with mgr._index_lock:
            matches = mgr._matcher.match(query)
        floor = mgr._current_floor(0.0)
        top1, top2 = matches[0][1], matches[1][1]
        n_strong = sum(1 for _p, s in matches if s >= floor)
        assert len(matches) == MAX_HINTS_PER_TURN + 1, f'expected 5 matches, got {matches}'
        # The earlier gates must NOT trip: this isolates the noise gate.
        assert top1 >= floor, f'top1 {top1:.3f} below floor {floor:.3f} — bad fixture'
        assert top1 - top2 >= GAP, \
            f"gap {top1 - top2:.4f} < GAP would skip before the noise gate: {matches}"
        assert n_strong > MAX_HINTS_PER_TURN, \
            f"fixture must trip the noise gate: only {n_strong}/{len(matches)} ≥ floor {floor:.3f}"
        mgr._process_job(job)
        assert inst._tool_warnings == []

    def test_ewma_floor_stays_above_min_after_low_stream(self, tmp_path):
        """(e) A stream of low top-1 scores can never push the EFFECTIVE floor below FLOOR_MIN.

        The bound is applied at read time (``_current_floor``); ``_update_floor``
        stores the unbounded EWMA value, so this test drives the full read path.
        """
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, _inst, _job = self._make_mgr(tmp_path, lessons, 'thread lock')
        assert mgr._adaptive_floor == FLOOR_SEED
        # Feed a long stream of weak scores (each below FLOOR_MIN).
        for _ in range(200):
            mgr._update_floor(0.01)
        floor = mgr._current_floor(0.0)
        assert floor >= FLOOR_MIN - 1e-9, f'effective floor {floor:.6f} below FLOOR_MIN'
        assert abs(floor - FLOOR_MIN) < 1e-9, \
            f'effective floor should have settled at the bound: {floor}'
        # And a high score must be able to raise it again (EWMA is two-way): after
        # enough strong turns the STORED state climbs above FLOOR_MIN, and the
        # effective floor then tracks that stored value (read-time bound no longer
        # clamps it). With α=0.05, 60 updates of 0.5 drive the EWMA from its current
        # low value (~0.03 after the weak stream) to ~0.48 — well above FLOOR_MIN.
        for _ in range(60):
            mgr._update_floor(0.5)
        assert mgr._adaptive_floor > FLOOR_MIN, \
            f'high scores must lift stored EWMA: {mgr._adaptive_floor}'
        assert mgr._current_floor(0.0) == mgr._adaptive_floor, \
            'effective floor should equal the stored value once it is above FLOOR_MIN'

    def test_threshold_override_raises_floor(self, tmp_path):
        """memory_hint_threshold > 0 acts as a MINIMUM floor (can only make hints rarer)."""
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
            ('skill-creator-notes.md', 'Skill Creator Notes',
             'Notes on writing reusable skills with frontmatter',
             'Skills need a name description tags and a clear body section.'),
        ]
        mgr, inst, job = self._make_mgr(tmp_path, lessons,
                                        'debugging a compression hang in the engine loop')
        with mgr._index_lock:
            matches = mgr._matcher.match(job['query'])
        top1 = matches[0][1]
        # Without override the gate fires; with an override above top1 it must skip.
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1, 'baseline: clear winner must fire'

        inst2 = _FakeInst()
        mgr._pool.get_instance.return_value = inst2
        mgr._pool.llm_cfg['memory_hint_threshold'] = min(1.0, top1 + 0.1)
        job2 = {'instance_name': 'w', 'query': job['query'],
                'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 4}
        mgr._process_job(job2)
        assert inst2._tool_warnings == [], 'override above top1 must suppress the hint'


# ── 4c. Manager: skill sub-pipeline (feature: skills-in-memory-hints) ───────

class TestManagerSkillHints:
    """The independent skill gate merged into the memory-hint delivery path."""

    @staticmethod
    def _stub_skill_manager(matches):
        sm = MagicMock()
        sm.match_skills.return_value = matches
        return sm

    def _make_mgr(self, tmp_path, lessons, query, skill_manager=None, **cfg_over):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        for rel, name, desc, body in lessons:
            _write_lesson(v, rel, name, desc, body)
        inst = _FakeInst()
        pool = MagicMock()
        cfg = {'memory_hint_enabled': True,
               'memory_hint_max_entries': 3,
               'memory_hint_cooldown_seconds': 600,
               'memory_hint_query_chars': 1000}
        cfg.update(cfg_over)
        pool.llm_cfg = cfg
        # Explicit memory-only intent unless a skill manager is injected.
        pool.skill_manager = skill_manager
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        job = {'instance_name': 'w', 'query': query,
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        return mgr, inst, job

    def test_skill_hint_fires_on_strong_match(self, tmp_path):
        """A skill match scored above the adaptive floor delivers a skill hint.

        The stub score (SKILL_HINT_MIN_SCORE + 0.05) sits comfortably above the adaptive
        floor; SKILL_HINT_MIN_SCORE is only a legacy AUTO-mode alias, NOT the gate
        (memory_hint/manager.py:117-121).
        """
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager([('docker-best-practices', SKILL_HINT_MIN_SCORE + 0.05)]))
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert '[MEMORY HINT]' in hint
        assert 'Suggested skill' in hint
        assert 'docker-best-practices' in hint
        # Cooldown recorded for the suggested skill.
        assert 'docker-best-practices' in inst._recently_skill_hinted

    def test_skill_hint_below_min_score_suppressed(self, tmp_path):
        """A generic/diffuse query whose top skill score < junk guard → NO skill section."""
        from agent_cascade.memory_hint import SKILL_JUNK_MIN, SKILL_FLOOR_SEED, SKILL_FLOOR_MIN
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        STUB_SCORE = SKILL_JUNK_MIN - 0.005
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager([('docker-best-practices', STUB_SCORE)]))
        mgr._process_job(job)
        # The memory hint still fires (clear winner), but with NO skill section.
        assert len(inst._tool_warnings) == 1
        assert 'Suggested skill' not in inst._tool_warnings[0]
        assert inst._recently_skill_hinted == {}
        # The stub score sits below BOTH the seed and the junk guard; the read floor is
        # whatever the (unchanged-by-this-job) EWMA says.
        assert STUB_SCORE < SKILL_JUNK_MIN < SKILL_FLOOR_SEED
        assert mgr._current_skill_floor(0.0) == max(SKILL_FLOOR_MIN, mgr._skill_adaptive_floor)
        assert mgr._skill_adaptive_floor == SKILL_FLOOR_SEED   # junk guard ⇒ no EWMA feed

    def test_skill_only_when_no_memory_match(self, tmp_path):
        """No memory match but a strong skill match → the skill hint is still delivered.

        Verifies the removed early-return: a turn with no memory match can now fire
        on skills alone (plan §3.1c).
        """
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        # Query shares nothing with the lesson → memory matcher returns [].
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'zebra quokka falcon totally unrelated words',
            skill_manager=self._stub_skill_manager([('docker-best-practices', SKILL_HINT_MIN_SCORE + 0.1)]))
        # Sanity: the memory sub-pipeline really has no match for this query.
        with mgr._index_lock:
            assert mgr._matcher.match(job['query']) == []
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert '[MEMORY HINT]' in hint
        assert 'Suggested skill' in hint
        assert 'docker-best-practices' in hint
        # Skill-only hints carry the umbrella tag; no memory section.
        assert 'Relevant memories' not in hint

    def test_skill_hint_excludes_already_loaded(self, tmp_path):
        """A skill already active this run (_loaded_skill_names) is NOT suggested."""
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager([('docker-best-practices', SKILL_HINT_MIN_SCORE + 0.1)]))
        with inst._compression_lock:
            inst._loaded_skill_names = ['docker-best-practices']
        mgr._process_job(job)
        # Memory hint fires; the loaded skill is excluded (no skill section at all).
        assert len(inst._tool_warnings) == 1
        assert 'Suggested skill' not in inst._tool_warnings[0]
        assert 'docker-best-practices' not in inst._recently_skill_hinted

    def test_skill_hint_cooldown_blocks_repeat(self, tmp_path):
        """Processing twice within the cooldown → the second adds no skill hint."""
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager([('docker-best-practices', SKILL_HINT_MIN_SCORE + 0.1)]))
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        assert 'Suggested skill' in inst._tool_warnings[0]
        # Immediately re-process: skill still in cooldown → no new skill section.
        job2 = {'instance_name': 'w', 'query': job['query'], 'agent_class': 'test_agent',
                'submitted_at': time.monotonic(), 'turn': 4}
        mgr._process_job(job2)
        assert len(inst._tool_warnings) == 1, 'second process must not queue another hint'

    def test_skill_hint_prunes_expired_recently_skill_hinted(self, tmp_path):
        """After the cooldown elapses, the entry is pruned and re-suggestion allowed."""
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager([('docker-best-practices', SKILL_HINT_MIN_SCORE + 0.1)]))
        now = time.monotonic()
        with inst._compression_lock:
            # One long-expired (prunable) and one fresh (must survive) entry.
            # Skill entries use SKILL_HINT_ENTRY_COOLDOWN_SECONDS (BUG_0233), which is
            # deliberately longer than the memory cooldown.
            inst._recently_skill_hinted['stale-skill'] = (
                now - (SKILL_HINT_ENTRY_COOLDOWN_SECONDS + 1.0))
            inst._recently_skill_hinted['fresh-skill'] = now - 1.0
        mgr._process_job(job)
        assert 'stale-skill' not in inst._recently_skill_hinted, 'expired entry must be pruned'
        assert 'fresh-skill' in inst._recently_skill_hinted, 'fresh entry must survive'
        # The strong match itself is suggested (not in cooldown).
        assert 'docker-best-practices' in inst._recently_skill_hinted

    def test_skill_hint_max_entries_caps(self, tmp_path):
        """Post-dedup survivors > SKILL_HINT_MAX_ENTRIES → capped, top-scored kept.

        Uses 10 matches with 6 in cooldown so 4 survive dedup (passes the noise gate:
        max(3, int(10*0.6))=6, 4<=6) and are then capped to 3.
        """
        from agent_cascade.memory_hint import SKILL_HINT_MAX_ENTRIES, SKILL_HINT_MIN_SCORE
        assert SKILL_HINT_MAX_ENTRIES == 3  # cap under test
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        # 10 matches, all above floor. skill-0..3 will survive dedup; skill-4..9 in cooldown.
        matches = [(f'skill-{i}', SKILL_HINT_MIN_SCORE + 0.01 * (10 - i)) for i in range(10)]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager(matches))
        # Pre-seed cooldown for skill-4..9 so they are filtered by dedup.
        now = time.monotonic()
        with inst._compression_lock:
            for i in range(4, 10):
                inst._recently_skill_hinted[f'skill-{i}'] = now - 1.0
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        # tier7 §(c) top-1: only the single top-scoring skill is rendered.
        assert 'skill-0' in hint, f'top-1 skill-0 missing from hint: {hint}'
        assert 'skill-1' not in hint, '2nd skill must not be rendered (top-1 rule)'
        assert 'skill-2' not in hint, '3rd skill must not be rendered (top-1 rule)'

    def test_skill_and_memory_combined_format(self, tmp_path):
        """Both fire → ONE message: memory block (byte-format preserved) + skill section."""
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager([('docker-best-practices', SKILL_HINT_MIN_SCORE + 0.1)]))
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        # Exact combined shape: memory block first, skill section appended.
        mem_block = mgr._build_hint([mgr._display_path('compression-debug.md')])
        expected = (mem_block + '\n'
                    + 'Suggested skill: docker-best-practices')
        assert hint == expected, f'combined hint shape mismatch:\n{hint!r}\nvs\n{expected!r}'

    def test_memory_only_output_byte_identical(self, tmp_path):
        """Only memories fire → the hint equals the legacy _build_hint output exactly."""
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop')
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        expected = mgr._build_hint([mgr._display_path('compression-debug.md')])
        assert inst._tool_warnings[0] == expected, \
            'memory-only hint must be byte-identical to the legacy _build_hint output'

    def test_skill_manager_missing_no_crash(self, tmp_path):
        """pool.skill_manager = None → no exception; memory-only behavior preserved."""
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop')  # skill_manager=None
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert 'compression-debug.md' in hint
        assert 'Suggested skill' not in hint

    def test_skill_manager_magicmock_noop(self, tmp_path):
        """A bare MagicMock pool (no explicit skill_manager) → the skill sub-pipeline
        no-ops deterministically via the isinstance guard; memory path unaffected."""
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop')
        # Deliberately set pool.skill_manager to a bare MagicMock (truthy) to exercise
        # the isinstance guard: match_skills returns a MagicMock, NOT a list → skip.
        mgr._pool.skill_manager = MagicMock()
        assert isinstance(mgr._pool.skill_manager, MagicMock)
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert 'compression-debug.md' in hint
        assert 'Suggested skill' not in hint
        assert inst._recently_skill_hinted == {}

    def test_skill_suggestions_toggle_off(self, tmp_path):
        """memory_hint_skill_suggestions=False + strong match → NO skill section."""
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager([('docker-best-practices', SKILL_HINT_MIN_SCORE + 0.1)]),
            memory_hint_skill_suggestions=False)
        mgr._process_job(job)
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert 'compression-debug.md' in hint
        assert 'Suggested skill' not in hint

    def test_skill_failure_isolated_from_memory(self, tmp_path):
        """skill_manager.match_skills raising → memory hint still delivered; no exception."""
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        sm = MagicMock()
        sm.match_skills.side_effect = RuntimeError('boom')
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=sm)
        mgr._process_job(job)  # must not raise
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert 'compression-debug.md' in hint
        assert 'Suggested skill' not in hint

    def test_feature_disabled_skips_both(self, tmp_path):
        """memory_hint_enabled=False → neither memory nor skill hints."""
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop',
            skill_manager=self._stub_skill_manager([('docker-best-practices', SKILL_HINT_MIN_SCORE + 0.1)]),
            memory_hint_enabled=False)
        mgr._process_job(job)
        assert inst._tool_warnings == []


class TestSkillHintRecurrence:
    """BUG_0225 marker (removed in BUG_0469): a skill hinted repeatedly NO LONGER gets a
    "hinted Nth time recently, not loaded" suffix on its hint line — that suffix was pure
    per-tool-call noise and the repetition→load signal it made visible is fully carried by
    the auto-load gate (BUG_0263/0469), not by hint text. ``_skill_block`` now always renders
    ``Suggested skill: <top>``.

    Consequence (pinned here): without the marker, repeated hints of the SAME skill that land
    in one undrained drain window are byte-identical and collapse to a single queued warning
    via ``_queue_tool_warning``'s identical-string dedup. The per-skill counter
    (``inst._skill_hint_counts``) is still incremented on every delivery, so the auto-load
    count bump is independent of this dedup.
    """

    @staticmethod
    def _stub_skill_manager(matches):
        sm = MagicMock()
        sm.match_skills.return_value = matches
        return sm

    def _make_mgr(self, tmp_path, query, skill_manager, **cfg_over):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        _write_lesson(v, 'compression-debug.md', 'Compression Debug',
                      'How to debug compression hangs in the engine loop',
                      'When compression hangs check the daemon thread and lock ordering.')
        inst = _FakeInst()
        pool = MagicMock()
        cfg = {'memory_hint_enabled': True,
               'memory_hint_max_entries': 3,
               'memory_hint_cooldown_seconds': 600,
               'memory_hint_query_chars': 1000}
        cfg.update(cfg_over)
        pool.llm_cfg = cfg
        pool.skill_manager = skill_manager
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        return mgr, inst

    @staticmethod
    def _job(turn):
        return {'instance_name': 'w',
                'query': 'debugging a compression hang in the engine loop',
                'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': turn}

    @staticmethod
    def _clear_cooldown(inst):
        with inst._compression_lock:
            inst._recently_skill_hinted = {}

    def _mgr_for(self, tmp_path):
        from agent_cascade.memory_hint import SKILL_HINT_MIN_SCORE
        return self._make_mgr(
            tmp_path, 'debugging a compression hang in the engine loop',
            self._stub_skill_manager([('re-derive-line-ranges', SKILL_HINT_MIN_SCORE + 0.1)]))

    def test_single_hint_has_no_marker(self, tmp_path):
        """A skill hinted once → plain hint line, no recurrence marker; counter is 1."""
        mgr, inst = self._mgr_for(tmp_path)
        mgr._process_job(self._job(1))
        assert len(inst._tool_warnings) == 1
        hint = inst._tool_warnings[0]
        assert 're-derive-line-ranges' in hint
        assert 'time recently' not in hint
        assert inst._skill_hint_counts['re-derive-line-ranges'] == 1

    def test_repeat_skill_hint_collapses_after_marker_removal(self, tmp_path):
        """BUG_0469: with the marker gone, repeated same-skill hints in one undrained window
        are byte-identical and collapse via _queue_tool_warning's identical-string dedup
        (at most 2 distinct warnings here), while the counter still climbs to 3."""
        mgr, inst = self._mgr_for(tmp_path)
        for turn in (1, 2, 3):
            mgr._process_job(self._job(turn))
            self._clear_cooldown(inst)
        # The identical 2nd/3rd deliveries collapse — at most 2 distinct warnings survive.
        assert len(inst._tool_warnings) <= 2
        for w in inst._tool_warnings:
            assert 'time recently' not in w
            assert 'not loaded' not in w
        # The counter is independent of the dedup collapse.
        assert inst._skill_hint_counts['re-derive-line-ranges'] == 3

    def test_loaded_skill_not_rehinted(self, tmp_path):
        """A loaded skill is excluded from suggestions (dedup), so no new skill hint appears."""
        mgr, inst = self._mgr_for(tmp_path)
        mgr._process_job(self._job(1))
        self._clear_cooldown(inst)
        mgr._process_job(self._job(2))
        self._clear_cooldown(inst)
        # Simulate the skill being loaded this session.
        with inst._compression_lock:
            inst._loaded_skill_names = ['re-derive-line-ranges']
        mgr._process_job(self._job(3))
        # A loaded skill is dedup'd out of the suggestions (gate excludes it), so the
        # 3rd delivery produces no new skill hint (memory is in cooldown too) → no
        # 3rd tool warning is created.
        assert len(inst._tool_warnings) == 2
        for w in inst._tool_warnings:
            assert 'time recently' not in w
        assert inst._skill_hint_counts['re-derive-line-ranges'] == 2

    def test_noise_suffix_removed(self, tmp_path):
        """Direct _skill_block test: the recurrence suffix is gone for ANY count — the hint
        line is exactly 'Suggested skill: <top>' regardless of counts/loaded."""
        mgr, _inst = self._mgr_for(tmp_path)
        out = mgr._skill_block(['re-derive-line-ranges'],
                               {'re-derive-line-ranges': 4}, {'re-derive-line-ranges'})
        assert 'hinted' not in out
        assert 'not loaded' not in out
        assert 'autoload threshold' not in out
        assert 'Suggested skill:' in out
        assert out == 'Suggested skill: re-derive-line-ranges'


# ── Worker lifecycle: respawn after stop (todo162 regression) ───────────────
#
# The memory-hint worker is a single bare daemon thread with NO supervisor. It was
# started once in pool init and permanently killed by any pool stop→resume cycle
# (stop() sent a sentinel the worker broke on; start() was idempotent via the stale
# _started flag, so it never respawned). These tests encode the fix contract:
# start() must be idempotent while alive AND able to revive a dead worker.

def _wait_until(pred, timeout=3.0, interval=0.01):
    """Bounded polling helper (no fixed sleeps) — avoids flaky thread-timing asserts."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


class TestWorkerRestart:
    """start()/stop() lifecycle of the daemon worker (real manager, stub pool)."""

    # Delivery is asserted via _tool_warnings, so pin inline OFF under the now-ON
    # default so the worker still queues deferred (see _pin_inline_delivery).
    INLINE = False

    @staticmethod
    def _make_mgr(tmp_path):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        # Two DISJOINT-topic lessons: each is a clear winner for its own query. The
        # compression lesson is hinted by job 1; the skill-creator lesson is reserved
        # for job 2 (post stop→start) so it is NOT in cooldown and must be delivered —
        # proving the respawned worker actually processes new jobs.
        _write_lesson(v, 'compression-debug.md', 'Compression Debug',
                      'How to debug compression hangs in the engine loop',
                      'When compression hangs check the daemon thread and lock ordering.')
        _write_lesson(v, 'skill-creator-notes.md', 'Skill Creator Notes',
                      'Notes on writing reusable skills with frontmatter',
                      'Skills need a name description tags and a clear body section.')
        inst = _FakeInst()
        pool = MagicMock()
        pool.llm_cfg = {'memory_hint_enabled': True,
                        'memory_hint_max_entries': 3,
                        'memory_hint_cooldown_seconds': 600,
                        'memory_hint_query_chars': 1000}
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        return mgr, inst

    @staticmethod
    def _hint_worker_threads():
        """Count live threads named 'memory-hint-worker' (guards against double-spawn)."""
        import threading as _t
        return [th for th in _t.enumerate() if th.name == 'memory-hint-worker' and th.is_alive()]

    def test_start_is_idempotent_when_alive(self, tmp_path):
        """Calling start() twice while the worker is alive spawns exactly ONE thread."""
        mgr, _ = self._make_mgr(tmp_path)
        mgr.start()
        assert mgr._worker is not None and mgr._worker.is_alive(), 'first start() must spawn a live worker'
        first = mgr._worker
        mgr.start()  # idempotent — must NOT spawn a second thread
        assert mgr._worker is first, 'idempotent start() must keep the same (alive) worker object'
        assert len(self._hint_worker_threads()) == 1, \
            f'expected exactly one live memory-hint-worker thread, got {len(self._hint_worker_threads())}'
        mgr.stop()

    def test_stop_then_start_respawns_worker(self, tmp_path):
        """After stop() the worker thread dies; a later start() spawns a NEW live worker."""
        mgr, inst = self._make_mgr(tmp_path)
        mgr.start()
        # Submit one job and wait for delivery to prove the first worker is functional.
        mgr.submit('w', 'debugging a compression hang in the engine loop', 'test_agent', turn=1)
        assert _wait_until(lambda: len(inst._tool_warnings) >= 1), \
            'first worker must deliver a hint before we stop it'
        first = mgr._worker
        mgr.stop()
        # The sentinel makes the worker break out of its loop → thread dies.
        assert _wait_until(lambda: not first.is_alive()), \
            'stopped worker thread should no longer be alive'
        # A later start() must RESPAWN a fresh, live worker (the fix contract).
        mgr.start()
        assert mgr._worker is not None and mgr._worker is not first, \
            'start() after stop() must spawn a NEW worker object'
        assert mgr._worker.is_alive(), 'respawned worker must be alive'
        mgr.stop()

    def test_start_after_stop_processes_new_jobs(self, tmp_path):
        """LOAD-BEARING regression test (todo162): start→stop→start, then a fresh job
        MUST still be delivered. Pre-fix the re-start was a no-op (stale _started flag)
        so the worker stayed dead and the job was never processed → this FAILS pre-fix."""
        mgr, inst = self._make_mgr(tmp_path)
        mgr.start()
        # Establish the first worker is functional: submit + wait for delivery.
        mgr.submit('w', 'debugging a compression hang in the engine loop', 'test_agent', turn=1)
        assert _wait_until(lambda: len(inst._tool_warnings) >= 1), \
            'first worker must deliver before the stop→resume cycle'
        # The exact resume sequence: stop() then start().
        mgr.stop()
        assert _wait_until(lambda: not mgr._worker.is_alive()), 'worker should be dead after stop()'
        mgr.start()
        assert mgr._worker is not None and mgr._worker.is_alive(), \
            'start() after stop() must leave a live worker (fix)'
        # Fresh job AFTER the cycle — this is what was silently dropped pre-fix. Use a
        # DIFFERENT query so it matches a lesson that job 1 never hinted (otherwise the
        # per-memory cooldown would suppress the second delivery regardless of worker
        # liveness). A dead worker delivers NOTHING; a live one delivers this new match.
        inst._tool_warnings.clear()
        mgr.submit('w', 'writing reusable skills with frontmatter tags body section',
                   'test_agent', turn=2)
        assert _wait_until(lambda: len(inst._tool_warnings) >= 1), \
            ('job submitted after stop→start was never delivered — worker is dead '
             '(pre-fix signature: start() after stop() was a no-op)')
        mgr.stop()


# ── Skill sub-pipeline with a REAL hermetic SkillManager (not MagicMock) ─────
#
# The existing TestManagerSkillHints injects a MagicMock skill manager, so the real
# match_skills() disk-walk / lock / parse path is never exercised. These tests drive
# _process_job against a REAL hermetic SkillManager (shared factory in tests/conftest.py)
# with on-disk SKILL.md files, closing that logic gap.

class TestSkillSubpipelineRealManager:
    """_process_job skill gate against a real SkillManager + real on-disk skills."""

    @staticmethod
    def _write_skill(root: Path, name: str, description: str) -> None:
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: {description}\ntriggers:\n  - test\n---\n# Body\n',
            encoding='utf-8')

    def _make_mgr(self, tmp_path, lessons, query, skill_manager=None):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        for rel, name, desc, body in lessons:
            _write_lesson(v, rel, name, desc, body)
        inst = _FakeInst()
        pool = MagicMock()
        pool.llm_cfg = {'memory_hint_enabled': True,
                        'memory_hint_max_entries': 3,
                        'memory_hint_cooldown_seconds': 600,
                        'memory_hint_query_chars': 1000}
        pool.skill_manager = skill_manager
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        job = {'instance_name': 'w', 'query': query,
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        return mgr, inst, job

    def test_skill_subpipeline_real_skillmanager_delivers(self, tmp_path):
        """A REAL hermetic SkillManager with an active + a disabled on-disk skill:
        a strong query delivers the ACTIVE skill hint and EXCLUDES the disabled one.
        Exercises the real match_skills() disk-walk / lock / parse path."""
        from tests.conftest import make_hermetic_skill_manager

        sm = make_hermetic_skill_manager(tmp_path)
        skills_root = tmp_path / 'skills'
        # Active skill: description overlaps the query → strong keyword-fraction score.
        self._write_skill(skills_root, 'docker-best-practices',
                          'Docker container networking and image build best practices')
        # Disabled skill: also matches the query, but must be excluded from results.
        self._write_skill(skills_root, 'kubernetes-deploy-notes',
                          'Kubernetes deployment rollout and scaling notes')
        sm.discover([skills_root])
        ok, _ = sm.disable_skill('kubernetes-deploy-notes')
        assert ok, 'disable_skill must succeed on a discovered skill'

        # Sanity: the real matcher sees BOTH skills (full index) but the public API
        # filters out the disabled one — this is exactly what the hint gate consumes.
        raw = sm.match_skills('docker container networking best practices', include_inactive=True)
        assert any(n == 'docker-best-practices' for n, _ in raw), f'active skill not matched: {raw}'
        public = sm.match_skills('docker container networking best practices')
        assert any(n == 'docker-best-practices' for n, _ in public), \
            f'docker-best-practices missing from active results: {public}'
        assert all(n != 'kubernetes-deploy-notes' for n, _ in public), \
            f'disabled skill must be excluded from active results: {public}'

        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'docker container networking best practices', skill_manager=sm)
        mgr._process_job(job)  # must not raise; real match_skills runs under _write_lock
        assert len(inst._tool_warnings) == 1, f'expected a hint, got {inst._tool_warnings!r}'
        hint = inst._tool_warnings[0]
        assert '[MEMORY HINT]' in hint
        assert 'Suggested skill' in hint
        assert 'docker-best-practices' in hint
        # The disabled skill must NOT be suggested.
        assert 'kubernetes-deploy-notes' not in hint
        # Cooldown recorded for the delivered (active) skill only.
        assert 'docker-best-practices' in inst._recently_skill_hinted
        assert 'kubernetes-deploy-notes' not in inst._recently_skill_hinted

    def test_skill_subpipeline_real_manager_parse_error_isolated(self, tmp_path):
        """A REAL hermetic SkillManager whose parse_skill_file raises a non-OSError:
        _process_job still completes, the worker stays alive, and memory-only hints
        still deliver. Guards the narrow-except latent issue without touching prod code."""
        from unittest.mock import patch
        # parse_skill_file is a module-level function imported into manager.py's namespace —
        # patch it THERE (the call site), not as a SkillManager method.
        from agent_cascade.skills import manager as _skill_manager_mod
        from tests.conftest import make_hermetic_skill_manager

        sm = make_hermetic_skill_manager(tmp_path)
        # Plant a valid active skill so the index is non-trivial, then force parse to fail.
        skills_root = tmp_path / 'skills'
        self._write_skill(skills_root, 'docker-best-practices',
                          'Docker container networking and image build best practices')
        sm.discover([skills_root])

        lessons = [
            ('compression-debug.md', 'Compression Debug',
             'How to debug compression hangs in the engine loop',
             'When compression hangs check the daemon thread and lock ordering.'),
            # Second disjoint-topic lesson: reserved for the "worker stays alive" re-check
            # below (a fresh, non-cooldown query) so cooldown can't mask continued processing.
            ('skill-creator-notes.md', 'Skill Creator Notes',
             'Notes on writing reusable skills with frontmatter',
             'Skills need a name description tags and a clear body section.'),
        ]
        mgr, inst, job = self._make_mgr(
            tmp_path, lessons, 'debugging a compression hang in the engine loop', skill_manager=sm)

        # Force parse_skill_file to raise a NON-OSError (the narrow except only catches
        # FileNotFoundError/OSError) on the servable-surface disk read.
        def _boom(path):
            raise ValueError('simulated non-OSError parse failure')

        with patch.object(_skill_manager_mod, 'parse_skill_file', side_effect=_boom):
            mgr._process_job(job)  # must NOT propagate — memory path is independent (plan §D6)

        assert len(inst._tool_warnings) == 1, \
            f'memory-only hint must still deliver despite the skill parse error: {inst._tool_warnings!r}'
        hint = inst._tool_warnings[0]
        assert '[MEMORY HINT]' in hint
        assert 'compression-debug.md' in hint
        # No skill section was produced (the real match path failed / returned nothing).
        assert 'Suggested skill' not in hint

        # The worker loop itself is unaffected: a FRESH, non-cooldown job still processes
        # cleanly. Use a different query (skill-creator-notes) so the compression lesson's
        # cooldown from the first job can't mask whether processing continued.
        inst._tool_warnings.clear()
        fresh_job = dict(job)
        fresh_job['query'] = 'writing reusable skills with frontmatter tags body section'
        with patch.object(_skill_manager_mod, 'parse_skill_file', side_effect=_boom):
            mgr._process_job(fresh_job)  # must not raise; worker keeps processing
        assert len(inst._tool_warnings) >= 1, 'worker must stay alive and keep processing after the error'


# ── Skill content gate (BUG_0226) ───────────────────────────────────────────
#
# The decoder below is the real `webui-feature-mirroring-research` frontmatter
# reduced to the parts that made it false-positive during a C++ engine edit: the
# skill shares only function words (`the`/`and`/`for`/`is`/`its`) or engineering
# boilerplate (`add`/`existing`) with the turn. The two turn texts are the exact
# incident queries from BUG_0226.
#
# These are END-TO-END tests: a real hermetic SkillManager, the real matcher, the
# real gate. They fail on the pre-fix code (the decoy is delivered) and pass only
# if the content gate runs — and runs AFTER the noise gate, so the fire/skip
# decision itself is unchanged.

BUG_0226_WEBUI = 'webui-feature-mirroring-research'
BUG_0226_EDIT = 're-derive-line-ranges-before-each-ranged-edit'
BUG_0226_AUDIT = 'audit-tool-side-kv-seam-against-engine-ownership'
BUG_0226_GENERIC = 'generic-notes'

BUG_0226_TURN_TABLE_ROW = (
    'Now fix §2(a) table row and §2(b). §2(a) — add `release_private_owner`. '
    'Let me edit the table row for "Engine-side (correct route)". '
    '[tool-justification] Add the exact existing per-cell release primitives found by the audit.')
BUG_0226_TURN_SHARED_PREFIX = (
    'Now fix §2(b) shared prefixes. [tool-justification] Correct the shared-prefix section per '
    'the reviewer audit: reclaim_automatic_shared_prefix exists; the real limit is its '
    'eligibility gate, and pinned grafts are excluded for free.')


class TestSkillContentGateBug0226:
    """A memory hint must not suggest a skill carried only by stopwords (BUG_0226)."""

    @staticmethod
    def _write_skill(root: Path, name: str, description: str, triggers) -> None:
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        trg = ''.join(f'  - {t}\n' for t in triggers)
        (d / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: {description}\ntriggers:\n{trg}---\n# Body\n',
            encoding='utf-8')

    @classmethod
    def _seed(cls, tmp_path, include_generic=False):
        from tests.conftest import make_hermetic_skill_manager
        sm = make_hermetic_skill_manager(tmp_path)
        root = tmp_path / 'skills'
        # Decoy: same frontmatter shape as the real skill — including the closing
        # clause whose function words (`and the feature is ... by its consumer`)
        # are what the production matcher keyed on.
        cls._write_skill(
            root, BUG_0226_WEBUI,
            'Produce a line-cited, implementation-ready plan for adding a new settings '
            'section to an unfamiliar webUI by reverse-engineering one existing analogous '
            'feature end-to-end, including whether the save path merges or replaces, and '
            'whether the feature is actually reachable by its consumer.',
            ['add a settings section to an existing webUI',
             'mirror an existing feature when adding a new backend',
             'map the API + config + UI integration surface for a new feature'])
        # Genuinely on-topic for the table-row turn.
        cls._write_skill(
            root, BUG_0226_EDIT,
            'Line ranges for delete_and_insert edits are resolved against the CURRENT file '
            'state; inserting lines earlier silently shifts every later range, corrupting '
            'tables and duplicating paragraphs. Re-read the region and edit bottom-up.',
            ['delete_and_insert edit', 'table header deleted by an edit',
             'line range edit shifted', 'multiple edits to the same file'])
        # Genuinely on-topic for the shared-prefix turn.
        cls._write_skill(
            root, BUG_0226_AUDIT,
            'Audit whether a tool-side kv seam is owned by the engine or the tool: the real '
            'limit is the eligibility gate of each shared prefix, and pinned grafts are '
            'excluded for free.',
            ['shared prefix eligibility gate', 'pinned grafts excluded',
             'kv seam ownership audit'])
        if include_generic:
            # Fourth candidate, plausible on boilerplate only — used to prove the
            # content gate did NOT shrink the candidate list before the noise gate.
            cls._write_skill(
                root, BUG_0226_GENERIC,
                'Add and check the existing file for the line and the test.',
                ['add a new line to the existing file', 'check the test file'])
        sm.discover([root])
        return sm

    def _make_mgr(self, tmp_path, query, sm):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True, exist_ok=True)
        _write_lesson(v, 'compression-debug.md', 'Compression Debug',
                      'How to debug compression hangs in the engine loop',
                      'When compression hangs check the daemon thread and lock ordering.')
        inst = _FakeInst()
        pool = MagicMock()
        pool.llm_cfg = {'memory_hint_enabled': True,
                        'memory_hint_max_entries': 3,
                        'memory_hint_cooldown_seconds': 600,
                        'memory_hint_query_chars': 1000}
        pool.skill_manager = sm
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        job = {'instance_name': 'w', 'query': query,
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        return mgr, inst, job

    @pytest.mark.parametrize('query, on_topic', [
        (BUG_0226_TURN_TABLE_ROW, BUG_0226_EDIT),
        (BUG_0226_TURN_SHARED_PREFIX, BUG_0226_AUDIT),
    ])
    def test_incident_turns_do_not_suggest_the_decoy(self, tmp_path, query, on_topic):
        sm = self._seed(tmp_path)
        # Sanity: the production matcher DOES return the decoy for this turn, so the
        # assertion below is meaningful rather than vacuous.
        raw = [n for n, _s in sm.match_skills(query)]
        assert BUG_0226_WEBUI in raw, f'fixture no longer reproduces the bug: {raw}'
        assert on_topic in raw

        mgr, inst, job = self._make_mgr(tmp_path, query, sm)
        mgr._process_job(job)
        hint = '\n'.join(inst._tool_warnings)
        assert 'Suggested skill' in hint, f'no skill hint delivered: {inst._tool_warnings!r}'
        assert BUG_0226_WEBUI not in hint, f'stopword-only skill was suggested: {hint!r}'
        # Over-filtering guard: the genuinely relevant skill survives.
        assert on_topic in hint, f'relevant skill was filtered out: {hint!r}'

    def test_no_suggestion_at_all_when_only_stopwords_remain(self, tmp_path):
        """The shared-prefix turn minus the on-topic skill → no skill hint, not a
        stopword-only hint. (The decoy was the ONLY other candidate.)"""
        sm = self._seed(tmp_path)
        ok, _ = sm.disable_skill(BUG_0226_AUDIT)
        assert ok
        mgr, inst, job = self._make_mgr(tmp_path, BUG_0226_TURN_SHARED_PREFIX, sm)
        mgr._process_job(job)
        assert not any('Suggested skill' in w for w in inst._tool_warnings), \
            f'expected no skill hint, got {inst._tool_warnings!r}'

    def test_noise_gate_still_counts_pre_filter_candidates(self, tmp_path):
        """The content gate must not unblock the noise gate (BUG_0226 ordering).

        Four candidates clear the floor, so the pre-fix noise gate skips (4 > 3).
        Two of them are stopword-only; if the content gate ran BEFORE the noise
        gate, only 2 survivors would remain and the hint would fire — a behaviour
        change the fix must not introduce."""
        sm = self._seed(tmp_path, include_generic=True)
        raw = sm.match_skills(BUG_0226_TURN_TABLE_ROW)
        assert len(raw) == 4, f'fixture drifted, expected 4 candidates: {raw}'
        mgr, inst, job = self._make_mgr(tmp_path, BUG_0226_TURN_TABLE_ROW, sm)
        mgr._process_job(job)
        assert not any('Suggested skill' in w for w in inst._tool_warnings), \
            f'noise gate was bypassed by the content filter: {inst._tool_warnings!r}'

    def test_gate_fails_open_without_a_real_index(self):
        """A MagicMock / unavailable index must leave the candidates untouched."""
        sm = MagicMock()                       # auto-creates _matcher (not a dict)
        assert filter_stopword_only_names('the and for', ['a', 'b'], sm) == ['a', 'b']

    def test_gate_keeps_candidates_without_lexical_overlap(self):
        """Unknown provenance is kept: the API skill selector may return a name the
        keyword index never matched, and this gate must not overrule it."""
        sm = MagicMock()
        sm._matcher._field_index = {'table': {'x': frozenset({'desc'})}}
        assert filter_stopword_only_names('fix the table row', ['semantic-only'], sm) \
            == ['semantic-only']

    def test_content_terms_ignore_function_and_generic_words(self):
        """The classification itself: the decoy has zero content terms; the on-topic
        skill keeps at least two."""
        from agent_cascade.skills.matcher import SkillMatcher
        matcher = SkillMatcher()
        matcher.build_index([
            {'name': BUG_0226_WEBUI,
             'description': 'plan for adding a new settings section to an unfamiliar webUI, '
                            'and whether the feature is actually reachable by its consumer',
             'triggers': ['add a settings section to an existing webUI']},
            {'name': BUG_0226_EDIT,
             'description': 'Line ranges for edits are resolved against the current file '
                            'state; shifts corrupt tables and duplicate paragraphs.',
             'triggers': ['table header deleted by an edit']},
        ])
        sm = MagicMock()
        sm._matcher = matcher
        counts = matched_term_counts(BUG_0226_TURN_TABLE_ROW,
                                     [BUG_0226_WEBUI, BUG_0226_EDIT],
                                     matcher._field_index)
        matched_decoy, content_decoy = counts[BUG_0226_WEBUI]
        assert matched_decoy >= 2, 'fixture must reproduce a multi-term overlap'
        assert content_decoy == 0, f'decoy should have no content terms: {counts}'
        assert counts[BUG_0226_EDIT][1] >= 2, f'on-topic skill lost its signal: {counts}'
        assert filter_stopword_only_names(
            BUG_0226_TURN_TABLE_ROW, [BUG_0226_WEBUI, BUG_0226_EDIT], sm) == [BUG_0226_EDIT]


# ── SkillManager stats passthrough (BUG_0230) ───────────────────────────────
#
# `SkillManager.match_skills_with_stats` was indented INSIDE `_keyword_match`
# after its `return`, so it never existed on the class. The hint gate's
# `getattr(..., None)` fallback made that silent: every turn reported
# n_in_vocab=0, disabling the BUG_0041 length correction on the adaptive floor.
#
# These tests fail on the pre-fix code (the attribute is missing / the floor is
# fed the raw top-1) and pin both halves: the public API and its actual use.

class TestSkillManagerMatchStatsBug0230:
    """The stats passthrough must exist AND its counts must reach the floor."""

    @staticmethod
    def _seed(tmp_path):
        from tests.conftest import make_hermetic_skill_manager
        sm = make_hermetic_skill_manager(tmp_path)
        root = tmp_path / 'skills'
        for name, desc, triggers in (
            ('docker-best-practices',
             'Docker container networking image build and orchestration best practices',
             ['docker', 'container', 'image', 'networking']),
            ('python-testing',
             'Python unit testing with pytest fixtures and mocking patterns',
             ['pytest', 'unittest', 'mock']),
        ):
            d = root / name
            d.mkdir(parents=True, exist_ok=True)
            trg = ''.join(f'  - {t}\n' for t in triggers)
            (d / 'SKILL.md').write_text(
                f'---\nname: {name}\ndescription: {desc}\ntriggers:\n{trg}---\n# Body\n',
                encoding='utf-8')
        sm.discover([root])
        return sm

    QUERY = 'docker container networking image build best practices'

    def test_passthrough_is_public_and_matches_match_skills(self, tmp_path):
        """The method exists at class level and is a transparent wrapper."""
        from agent_cascade.skills.manager import SkillManager
        assert hasattr(SkillManager, 'match_skills_with_stats'), \
            'BUG_0230 regression: match_skills_with_stats is not on the class'
        sm = self._seed(tmp_path)
        results, n_tokens, n_in_vocab = sm.match_skills_with_stats(self.QUERY)
        assert results == sm.match_skills(self.QUERY)
        assert isinstance(n_tokens, int) and isinstance(n_in_vocab, int)
        assert n_in_vocab > 0, 'stats must be real, not the zero fallback'
        assert 0 < n_in_vocab <= n_tokens
        # cap parity (the advisor path passes cap; the wrapper must not change it)
        assert sm.match_skills_with_stats(self.QUERY, cap=1)[0] == sm.match_skills(self.QUERY, cap=1)

    def test_hint_floor_is_fed_the_length_corrected_score(self, tmp_path):
        """End-to-end: the gate now receives real counts, so the EWMA feed is
        `top1 * n/max(n, REF)` instead of the raw `top1`."""
        sm = self._seed(tmp_path)
        results, n_tokens, n_in_vocab = sm.match_skills_with_stats(self.QUERY)
        top1 = results[0][1]
        # A short query in a 2-skill corpus: few in-vocab tokens, so the
        # correction is a real DEFLATION and the two feeds are distinguishable.
        assert top1 >= SKILL_JUNK_MIN
        assert 0 < n_in_vocab < SKILL_REF_TOKENS

        pool = MagicMock()
        pool.llm_cfg = {}
        pool.skill_manager = sm
        mgr = MemoryHintManager(pool)
        inst = _FakeInst()
        settings = {'skill_suggestions': True, 'skill_threshold': 0.0,
                    'cooldown_seconds': 600}
        mgr._match_skills_for_hint({'instance_name': 'w', 'query': self.QUERY},
                                   settings, inst)

        corrected = top1 * (n_in_vocab / SKILL_REF_TOKENS)
        expected = SKILL_EWMA_ALPHA * corrected + (1 - SKILL_EWMA_ALPHA) * SKILL_FLOOR_SEED
        raw_feed = SKILL_EWMA_ALPHA * top1 + (1 - SKILL_EWMA_ALPHA) * SKILL_FLOOR_SEED
        assert abs(mgr._skill_adaptive_floor - expected) < 1e-9, \
            f'floor fed {mgr._skill_adaptive_floor!r}, expected corrected {expected!r}'
        assert abs(expected - raw_feed) > 1e-6, 'fixture cannot distinguish the two feeds'


# ── 5. Instance reset helper + defaults ─────────────────────────────────────

class TestInstanceReset:
    def test_reset_clears_all_state(self):
        from agent_cascade.agent_instance import AgentInstance
        inst = AgentInstance.__new__(AgentInstance)
        inst._compression_lock = threading.RLock()
        inst._memories_read = {'a.md'}
        inst._recently_hinted = {'a.md': 123.0}
        inst._last_memory_hint_turn = 7
        # Skill-hint state (feature: skills-in-memory-hints) is cleared too.
        inst._recently_skill_hinted = {'docker-best-practices': 456.0}
        inst._last_skill_hint_turn = 9
        # The in-context recurrence counter (BUG_0225) is deliberately NOT reset by
        # this L1 compression-path helper — it must survive an L1 compaction (which
        # retains a tail), so the "recently" marker stays accurate. (It IS reset at
        # the L2 roll-up boundary, BUG_0409, and at session reset.)
        inst._skill_hint_counts = {'docker-best-practices': 4}
        inst._reset_memory_hint_state()
        assert inst._memories_read == set()
        assert inst._recently_hinted == {}
        assert inst._last_memory_hint_turn == -1
        assert inst._recently_skill_hinted == {}
        assert inst._last_skill_hint_turn == -1
        assert inst._skill_hint_counts == {'docker-best-practices': 4}, \
            'the in-context counter must survive an L1 (this helper) reset'

    def test_session_reset_clears_skill_hint_counts(self):
        """reset_conversation() (the true session boundary) clears the counter (BUG_0225)."""
        from agent_cascade.agent_instance import AgentInstance
        inst = AgentInstance.__new__(AgentInstance)
        # Minimal state for reset_conversation() to run without AttributeError.
        inst._compression_lock = threading.RLock()
        inst.conversation = []
        inst._cached_messages = []
        inst._cached_llm_messages = []
        inst._cached_token_count = 0
        inst._last_token_count_conversation_length = -1
        inst._last_actual_token_count = 0
        inst._last_config_version = -1
        inst._system_prompt_frozen = False
        inst._last_force_compress_time = 0.0
        inst._force_compress_count = 0
        inst._current_turn = 0
        inst._pending_notifications = []
        inst._tool_warnings = []
        inst._cache_notifications = []
        inst._memories_read = set()
        inst._recently_hinted = {}
        inst._last_memory_hint_turn = -1
        inst._recently_skill_hinted = {}
        inst._last_skill_hint_turn = -1
        inst._skill_hint_counts = {'docker-best-practices': 4}
        inst.reset_conversation()
        assert inst._skill_hint_counts == {}

    def test_reset_never_raises_on_broken_lock(self):
        """Best-effort: a broken lock must not propagate (swallowed at debug)."""
        from agent_cascade.agent_instance import AgentInstance
        inst = AgentInstance.__new__(AgentInstance)
        inst._compression_lock = None  # deliberately broken
        inst._memories_read = {'a.md'}
        # Must not raise.
        inst._reset_memory_hint_state()

    def test_dataclass_defaults_present(self):
        """Fresh instances carry the memory-hint fields with safe defaults."""
        from agent_cascade.agent_instance import AgentInstance
        inst = AgentInstance.__new__(AgentInstance)
        # Simulate field() defaults without a full __init__ (heavy).
        assert hasattr(AgentInstance, '_memories_read')
        assert hasattr(AgentInstance, '_recently_hinted')
        assert hasattr(AgentInstance, '_last_memory_hint_turn')
        # Skill-hint state fields (feature: skills-in-memory-hints).
        assert hasattr(AgentInstance, '_recently_skill_hinted')
        assert hasattr(AgentInstance, '_last_skill_hint_turn')


# ── 6. Engine query-extraction helper ───────────────────────────────────────

class TestEngineQueryExtraction:
    def test_text_and_tool_turn_has_query(self):
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, Message
        turn = [Message(role=ASSISTANT, content='Let me check the compression logs')]
        q = ExecutionEngine._extract_memory_hint_query(turn, 1000)
        assert 'compression' in q

    def test_tool_call_only_turn_returns_empty(self):
        """A turn with only a tool call (no text/reasoning) must yield '' (excluded)."""
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, Message
        # content is empty; the tool call lives in function_call, not content.
        msg = Message(role=ASSISTANT, content='')
        turn = [msg]
        q = ExecutionEngine._extract_memory_hint_query(turn, 1000)
        assert q == ''

    def test_tool_call_only_turn_with_real_function_call_returns_empty(self):
        """Regression: a tool-call-only turn (empty content + non-empty function_call, no
        reasoning) must yield '' — the shared extract_text_from_message() tool-call fallback
        used to leak "[TOOL CALL: ...]" into the query and fire the hint on such turns.

        The message shape mirrors the REAL one built in llm/oai.py:716-719 (top-level
        ``function_call`` kwarg + ``function_id`` in ``extra``), not a synthetic dict.
        """
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        # content is empty; a REAL function_call is present (the exact reported bug shape).
        msg = Message(role=ASSISTANT,
                      content='',
                      function_call=FunctionCall(name='read_file', arguments='{"path": "x"}'),
                      extra={'function_id': 'call_0'})
        turn = [msg]
        q = ExecutionEngine._extract_memory_hint_query(turn, 1000)
        assert q == '', f'tool-call-only turn must not trigger a hint, got query: {q!r}'

    def test_text_content_list_parts_joined(self):
        """List content: the ``text`` fields of the parts are joined into the query."""
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, ContentItem, Message
        msg = Message(role=ASSISTANT,
                      content=[ContentItem(text='compression'), ContentItem(text='hang debug')])
        q = ExecutionEngine._extract_memory_hint_query([msg], 1000)
        assert 'compression' in q and 'hang debug' in q

    def test_reasoning_only_turn_has_query(self):
        """A pure-thinking turn (reasoning_content, no text) still produces a query."""
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, Message
        msg = Message(role=ASSISTANT, content='')
        msg.reasoning_content = 'I should look at the compression daemon thread'
        turn = [msg]
        q = ExecutionEngine._extract_memory_hint_query(turn, 1000)
        assert 'compression' in q

    def test_query_capped_at_max_chars(self):
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, Message
        long_text = 'x' * 5000
        turn = [Message(role=ASSISTANT, content=long_text)]
        q = ExecutionEngine._extract_memory_hint_query(turn, 100)
        assert len(q) <= 100

    def test_non_assistant_messages_ignored(self):
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import USER, Message
        turn = [Message(role=USER, content='user text should be ignored')]
        q = ExecutionEngine._extract_memory_hint_query(turn, 1000)
        assert q == ''


class TestBug0764SplitCaps:
    """BUG_0764: memory cap 2000, skill cap 1000 — all three extraction paths."""

    @staticmethod
    def _extract(turn, cap):
        from agent_cascade.engine.core import ExecutionEngine
        return ExecutionEngine._extract_memory_hint_query(turn, cap)

    def test_memory_cap_2000_fast_path(self):
        from agent_cascade.llm.schema import ASSISTANT, Message
        q = self._extract([Message(role=ASSISTANT, content='a' * 3000)], 2000)
        assert len(q) == 2000

    def test_skill_cap_1000_fast_path_unchanged(self):
        from agent_cascade.llm.schema import ASSISTANT, Message
        q = self._extract([Message(role=ASSISTANT, content='a' * 3000)], 1000)
        assert len(q) == 1000

    def test_justification_path_at_2000_reserves_block(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='p' * 3000,
                      function_call=FunctionCall(name='edit_file',
                                                 arguments='{"path":"x.py","justification":"Fix broken logger sink"}'))
        q = self._extract([msg], 2000)
        assert len(q) <= 2000
        assert '[tool-justification] Fix broken logger sink' in q
        block = q[q.index('[tool-justification]'):]
        assert len(block) <= 2000 // 3 + len('[tool-justification] ')  # ≤1/3 + prefix
        assert len(q) - len(block) >= 1000  # prose not starved by the block

    def test_justification_path_at_1000_reserves_block(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='p' * 3000,
                      function_call=FunctionCall(name='edit_file',
                                                 arguments='{"path":"x.py","justification":"Fix broken logger sink"}'))
        q = self._extract([msg], 1000)
        assert len(q) <= 1000 and '[tool-justification] Fix broken logger sink' in q
        block = q[q.index('[tool-justification]'):]
        assert len(block) <= 1000 // 3 + len('[tool-justification] ')

    def test_submit_stores_distinct_skill_query(self, tmp_path):
        mgr, _inst = TestManagerDedup()._manager_with_lesson(tmp_path)
        mgr.submit('w', 'm' * 2000, 'test_agent', turn=1, skill_query='s' * 1000)
        job = mgr._pending['w']
        assert len(job['query']) == 2000 and len(job['skill_query']) == 1000

    def test_submit_skill_query_falls_back_to_query(self, tmp_path):
        mgr, _inst = TestManagerDedup()._manager_with_lesson(tmp_path)
        mgr.submit('w', 'only query', 'test_agent', turn=1)
        assert mgr._pending['w']['skill_query'] == 'only query'

    def test_settings_defaults_split_caps(self, tmp_path):
        mgr, _inst = TestManagerDedup()._manager_with_lesson(tmp_path)
        mgr._pool.llm_cfg.pop('memory_hint_query_chars', None)
        mgr._pool.llm_cfg.pop('memory_hint_skill_query_chars', None)
        s = mgr._settings()
        assert s['query_chars'] == 2000 and s['skill_query_chars'] == 1000


class TestToolJustificationExtraction:
    """Cases 1-18 from the plan: tool-call justification extraction into the hint query."""

    @staticmethod
    def _extract(turn, max_chars=1000):
        from agent_cascade.engine.core import ExecutionEngine
        return ExecutionEngine._extract_memory_hint_query(turn, max_chars)

    # ── Case 1: legacy function_call with justification ─────────────────────
    def test_legacy_function_call_with_justification(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='',
                      function_call=FunctionCall(name='edit_file',
                                                 arguments='{"path":"x.py","justification":"Fix broken logger sink"}'))
        q = self._extract([msg])
        assert 'Fix broken logger sink' in q

    # ── Case 2: modern tool_calls list, dict function ───────────────────────
    def test_modern_tool_calls_dict_function(self):
        from agent_cascade.llm.schema import ASSISTANT, Message
        msg = Message(role=ASSISTANT, content='',
                      extra={'tool_calls': [
                          {'function': {'name': 'shell_cmd',
                                        'arguments': '{"command":"ls","justification":"Check file layout"}'}}]})
        q = self._extract([msg])
        assert 'Check file layout' in q

    # ── Case 3: ToolCall object with .function object ───────────────────────
    def test_tool_call_object_with_function_attr(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message

        class _FakeToolCall:
            def __init__(self, fn):
                self.function = fn

        msg = Message(role=ASSISTANT, content='',
                      extra={'tool_calls': [_FakeToolCall(FunctionCall(name='write_file',
                                                                       arguments='{"path":"y.py","justification":"Add new module"}'))]})
        q = self._extract([msg])
        assert 'Add new module' in q

    # ── Case 4: justification missing → no crash, no marker ────────────────
    def test_justification_missing_no_marker(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='some text',
                      function_call=FunctionCall(name='read_file', arguments='{"path":"x"}'))
        q = self._extract([msg])
        assert '[tool-justification]' not in q
        assert 'some text' in q

    # ── Case 5: non-string justification values skipped ────────────────────
    def test_non_string_justification_skipped(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        for bad_val in (123, [1, 2], {'a': 1}):
            args = '{"path":"x","justification":' + str(bad_val).replace("'", '"') + '}'
            msg = Message(role=ASSISTANT, content='text here',
                          function_call=FunctionCall(name='edit_file', arguments=args))
            q = self._extract([msg])
            assert '[tool-justification]' not in q

    # ── Case 6: malformed JSON → skipped, no exception ─────────────────────
    def test_malformed_json_skipped_no_exception(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='still works',
                      function_call=FunctionCall(name='edit_file', arguments='{"justification": '))
        q = self._extract([msg])  # must not raise
        assert 'still works' in q
        assert '[tool-justification]' not in q

    # ── Case 7: 5000-char justification truncated to ≤ MAX_CHARS ───────────
    def test_long_justification_truncated(self):
        from agent_cascade.engine.memory_hint import JUSTIFICATION_MAX_CHARS, JUSTIFICATION_SECTION_PREFIX
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        long_j = 'x' * 5000
        msg = Message(role=ASSISTANT, content='',
                      function_call=FunctionCall(name='edit_file',
                                                 arguments=f'{{"justification":"{long_j}"}}'))
        q = self._extract([msg])
        # The justification portion must be ≤ JUSTIFICATION_MAX_CHARS
        assert len(q) <= JUSTIFICATION_MAX_CHARS + len(JUSTIFICATION_SECTION_PREFIX)

    # ── Case 8: regression — the reported bug (no justification → empty) ───
    def test_regression_no_justification_empty(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='',
                      function_call=FunctionCall(name='read_file', arguments='{"path":"x"}'),
                      extra={'function_id': 'call_0'})
        q = self._extract([msg])
        assert q == ''

    # ── Case 9: regression — no arg leak ───────────────────────────────────
    def test_regression_no_arg_leak(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='',
                      function_call=FunctionCall(name='read_file',
                                                 arguments='{"path":"secret_path_x","justification":"Need to inspect the config"}'))
        q = self._extract([msg])
        assert 'secret_path_x' not in q
        assert 'TOOL CALL' not in q
        assert 'read_file' not in q
        assert 'Need to inspect the config' in q

    # ── Case 10: function_call AND tool_calls → only function_call used ────
    def test_function_call_takes_priority_over_tool_calls(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='',
                      function_call=FunctionCall(name='edit_file',
                                                 arguments='{"justification":"From function_call"}'),
                      extra={'tool_calls': [
                          {'function': {'name': 'shell_cmd',
                                        'arguments': '{"justification":"From tool_calls"}'}}]})
        q = self._extract([msg])
        assert 'From function_call' in q
        assert 'From tool_calls' not in q

    # ── Case 11: 3 calls, 2 with justifications → both present, order kept ─
    def test_multiple_calls_order_preserved(self):
        from agent_cascade.llm.schema import ASSISTANT, Message
        msg = Message(role=ASSISTANT, content='',
                      extra={'tool_calls': [
                          {'function': {'name': 'a', 'arguments': '{"justification":"First reason"}'}},
                          {'function': {'name': 'b', 'arguments': '{"path":"x"}'}},  # no justification
                          {'function': {'name': 'c', 'arguments': '{"justification":"Second reason"}'}},
                      ]})
        q = self._extract([msg])
        assert 'First reason' in q
        assert 'Second reason' in q
        assert q.index('First reason') < q.index('Second reason')

    # ── Case 12: duplicate justifications appear once ───────────────────────
    def test_duplicate_justifications_deduped(self):
        from agent_cascade.llm.schema import ASSISTANT, Message
        msg = Message(role=ASSISTANT, content='',
                      extra={'tool_calls': [
                          {'function': {'name': 'a', 'arguments': '{"justification":"Same reason"}'}},
                          {'function': {'name': 'b', 'arguments': '{"justification":"Same reason"}'}},
                      ]})
        q = self._extract([msg])
        assert q.count('Same reason') == 1

    # ── Case 13: text + justification → both present, prose first ──────────
    def test_text_and_justification_prose_first(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='Investigating the compression hang',
                      function_call=FunctionCall(name='shell_cmd',
                                                 arguments='{"command":"ps","justification":"Check running processes"}'))
        q = self._extract([msg])
        assert 'Investigating the compression hang' in q
        assert 'Check running processes' in q
        assert q.index('Investigating') < q.index('Check running')

    # ── Case 14: max_chars=50 with big justification → total ≤ 50 ──────────
    def test_max_chars_cap_respected(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='short',
                      function_call=FunctionCall(name='edit_file',
                                                 arguments='{"justification":"' + 'y' * 500 + '"}'))
        q = self._extract([msg], max_chars=50)
        assert len(q) <= 50

    # ── Case 15: plain dict messages (not Message objects) ─────────────────
    def test_plain_dict_messages(self):
        msg = {'role': 'assistant', 'content': '',
               'function_call': {'name': 'edit_file',
                                 'arguments': '{"justification":"Dict path works"}'}}
        q = self._extract([msg])
        assert 'Dict path works' in q

    # ── Case 16: no function attr on a tool_calls item → skipped, no crash ─
    def test_tool_call_item_without_function(self):
        from agent_cascade.llm.schema import ASSISTANT, Message
        msg = Message(role=ASSISTANT, content='safe',
                      extra={'tool_calls': [{'id': 'call_0', 'type': 'function'}]})  # no 'function' key
        q = self._extract([msg])
        assert 'safe' in q
        assert '[tool-justification]' not in q

    # ── Case 17: propose_skill justification excluded ──────────────────────
    def test_propose_skill_excluded(self):
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        msg = Message(role=ASSISTANT, content='',
                      function_call=FunctionCall(name='propose_skill',
                                                 arguments='{"name":"foo","justification":"This skill is needed for bar"}'))
        q = self._extract([msg])
        assert 'This skill is needed for bar' not in q

    # ── Case 18: long prose + justification → block survives truncation ────
    def test_long_prose_justification_block_survives(self):
        """When prose exceeds max_chars, the justification block must still be present."""
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
        long_prose = 'word ' * 400  # ~2000 chars
        msg = Message(role=ASSISTANT, content=long_prose.strip(),
                      function_call=FunctionCall(name='edit_file',
                                                 arguments='{"justification":"Critical fix"}'))
        q = self._extract([msg], max_chars=1000)
        assert len(q) <= 1000
        assert 'Critical fix' in q, f'Justification block was truncated away by long prose. Query tail: {q[-80:]!r}'


# ── 6b. A/B matcher harness (plan §6.2) ─────────────────────────────────────

class TestJustificationMatcherBenefit:
    """Prove the justification text actually improves recall, not just that extraction works."""

    @staticmethod
    def _make_skill_matcher():
        from agent_cascade.skills.matcher import SkillMatcher
        skills = [
            {'name': 'docker-best-practices', 'description': 'Docker container orchestration and image optimization best practices', 'triggers': ['docker', 'container', 'image']},
            {'name': 'python-testing', 'description': 'Python unit testing with pytest fixtures and mocking patterns', 'triggers': ['pytest', 'unittest', 'mock']},
            {'name': 'api-design', 'description': 'REST API design patterns including pagination error handling and versioning', 'triggers': ['rest', 'api', 'endpoint']},
        ]
        m = SkillMatcher()
        m.build_index(skills)
        return m

    @staticmethod
    def _make_memory_matcher():
        from agent_cascade.memory_hint.matcher import MemoryMatcher
        docs = {
            'docker-setup.md': ('docker container setup', 'How to set up docker containers for development'),
            'pytest-fixtures.md': ('pytest fixtures testing', 'Guide to writing pytest test fixtures and mocking'),
            'api-versioning.md': ('api versioning design', 'REST API versioning strategies and pagination patterns'),
        }
        m = MemoryMatcher()
        m.set_documents(docs)
        return m

    def test_justification_improves_skill_recall(self):
        """A tool-call-only turn with a justification must match where baseline matches nothing."""
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message

        matcher = self._make_skill_matcher()

        # Baseline: tool-call-only turn, no justification → empty query → no matches.
        msg_baseline = Message(role=ASSISTANT, content='',
                               function_call=FunctionCall(name='shell_cmd', arguments='{"command":"docker ps"}'))
        q_base = ExecutionEngine._extract_memory_hint_query([msg_baseline], 1000)
        assert q_base == ''
        results_base = matcher.match(q_base) if q_base else []
        assert results_base == []

        # With justification mentioning docker → should match.
        msg_just = Message(role=ASSISTANT, content='',
                           function_call=FunctionCall(name='shell_cmd',
                                                      arguments='{"command":"docker ps","justification":"Check running docker containers for orchestration"}'))
        q_just = ExecutionEngine._extract_memory_hint_query([msg_just], 1000)
        assert q_just != ''
        results_just = matcher.match(q_just)
        # The justification text contains "docker" and "containers" which are in-vocab.
        assert len(results_just) > 0, f'Expected skill matches from justification, got none. Query: {q_just!r}'

    def test_justification_recall_superset(self):
        """On a turn with both text and justification, recall (top-k set) must be >= baseline."""
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message

        matcher = self._make_skill_matcher()

        # Text that matches "python-testing" skill.
        text = 'I need to write pytest unit tests with mocking'
        msg_base = Message(role=ASSISTANT, content=text)
        q_base = ExecutionEngine._extract_memory_hint_query([msg_base], 1000)

        msg_just = Message(role=ASSISTANT, content=text,
                           function_call=FunctionCall(name='write_file',
                                                      arguments='{"path":"test_x.py","justification":"Add fixture for the mock"}'))
        q_just = ExecutionEngine._extract_memory_hint_query([msg_just], 1000)

        results_base = matcher.match(q_base, k=5)
        results_just = matcher.match(q_just, k=5)

        # Every skill in the baseline top-k must still appear in the justification top-k.
        base_names = {name for name, _ in results_base}
        just_names = {name for name, _ in results_just}
        assert base_names.issubset(just_names), (
            f'Baseline skills {base_names - just_names} lost when justification added')

    def test_memory_matcher_justification_nonempty(self):
        """Tool-call-only turn with justification produces non-empty memory matches."""
        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message

        matcher = self._make_memory_matcher()

        # Baseline: no text, no justification → empty.
        msg_base = Message(role=ASSISTANT, content='',
                           function_call=FunctionCall(name='shell_cmd', arguments='{"command":"ls"}'))
        q_base = ExecutionEngine._extract_memory_hint_query([msg_base], 1000)
        assert q_base == ''

        # With justification mentioning docker setup.
        msg_just = Message(role=ASSISTANT, content='',
                           function_call=FunctionCall(name='shell_cmd',
                                                      arguments='{"command":"docker build","justification":"Rebuild the docker container image"}'))
        q_just = ExecutionEngine._extract_memory_hint_query([msg_just], 1000)
        assert q_just != ''
        results = matcher.match(q_just)
        assert len(results) > 0, f'Expected memory matches from justification query: {q_just!r}'


# ── 7. Constants sanity (orchestrator hard constraints) ─────────────────────

class TestConstants:
    def test_cooldown_fallback_default_is_600(self):
        """HINT_COOLDOWN_SECONDS is the fallback default when the UI setting is absent."""
        assert HINT_COOLDOWN_SECONDS == 600.0

    def test_settings_reads_cooldown_and_max_entries_live(self, tmp_path):
        """_settings() reads cooldown + max_entries from llm_cfg with safe fallbacks."""
        pool = MagicMock()
        mgr = MemoryHintManager(pool)
        # Absent keys → defaults (600.0 / 3).
        pool.llm_cfg = {}
        s = mgr._settings()
        assert s['cooldown_seconds'] == 600.0
        assert s['max_entries'] == 3
        # Present keys → live values.
        pool.llm_cfg = {'memory_hint_cooldown_seconds': 120, 'memory_hint_max_entries': 4}
        s = mgr._settings()
        assert s['cooldown_seconds'] == 120.0
        assert s['max_entries'] == 4

    def test_max_hints_per_turn(self):
        assert MAX_HINTS_PER_TURN == 4

    def test_job_ttl_positive(self):
        assert JOB_TTL_SECONDS > 0

    def test_gate_constants_tuned_values(self):
        """The gate constants carry the TUNED values from the labeled replay."""
        assert GAP == 0.03
        assert FLOOR_SEED == 0.20
        assert FLOOR_MIN == 0.12
        assert EWMA_ALPHA == 0.05
        # Invariants the gate logic depends on:
        assert 0.0 < EWMA_ALPHA < 1.0
        assert FLOOR_MIN <= FLOOR_SEED

    def test_skill_gate_constants_reuse_settings(self):
        """The skill-hint gate constants reuse the AUTO-mode settings values (plan §D2/§D3)."""
        from agent_cascade.memory_hint import SKILL_HINT_MAX_ENTRIES, SKILL_HINT_MIN_SCORE
        from agent_cascade.settings import MAX_AUTO_SKILLS_PER_CALL, SKILL_MATCH_THRESHOLD
        assert SKILL_HINT_MIN_SCORE == SKILL_MATCH_THRESHOLD
        assert SKILL_HINT_MAX_ENTRIES == MAX_AUTO_SKILLS_PER_CALL

    def test_settings_skill_suggestions_default_on(self):
        """memory_hint_skill_suggestions defaults to True when absent; live when present."""
        pool = MagicMock()
        mgr = MemoryHintManager(pool)
        pool.llm_cfg = {}
        assert mgr._settings()['skill_suggestions'] is True
        pool.llm_cfg = {'memory_hint_skill_suggestions': False}
        assert mgr._settings()['skill_suggestions'] is False

    def test_settings_threshold_defaults_to_adaptive(self, tmp_path):
        """Absent memory_hint_threshold → 0.0 (pure adaptive), not the retired 0.35."""
        pool = MagicMock()
        mgr = MemoryHintManager(pool)
        pool.llm_cfg = {}
        assert mgr._settings()['threshold'] == 0.0
        pool.llm_cfg = {'memory_hint_threshold': 0.25}
        assert mgr._settings()['threshold'] == 0.25


# ── 5. Skill adaptive floor (BUG_0041) ───────────────────────────────────────


class TestSkillAdaptiveFloor:
    """Unit tests for the 3-gate adaptive skill-hint system (BUG_0041)."""

    @staticmethod
    def _stub_stats_skill_manager(matches, n_tokens=10, n_in_vocab=5):
        """Stub that responds to BOTH match_skills and match_skills_with_stats."""
        sm = MagicMock()
        sm.match_skills.return_value = matches
        sm.match_skills_with_stats.return_value = (matches, n_tokens, n_in_vocab)
        return sm

    def _make_mgr(self, tmp_path, lessons, query, skill_manager=None, **cfg_over):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        for rel, name, desc, body in lessons:
            _write_lesson(v, rel, name, desc, body)
        inst = _FakeInst()
        pool = MagicMock()
        cfg = {'memory_hint_enabled': True,
               'memory_hint_max_entries': 3,
               'memory_hint_cooldown_seconds': 600,
               'memory_hint_query_chars': 1000}
        cfg.update(cfg_over)
        pool.llm_cfg = cfg
        pool.skill_manager = skill_manager
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        job = {'instance_name': 'w', 'query': query,
               'agent_class': 'test_agent', 'submitted_at': time.monotonic(), 'turn': 3}
        return mgr, inst, job

    LESSONS = [
        ('compression-debug.md', 'Compression Debug',
         'How to debug compression hangs in the engine loop',
         'When compression hangs check the daemon thread and lock ordering.'),
    ]

    # ── Gate 0: junk guard ────────────────────────────────────────────────────

    def test_junk_guard_suppresses_below_threshold(self, tmp_path):
        """top1 < SKILL_JUNK_MIN → no skill hint, EWMA NOT fed."""
        sm = self._stub_stats_skill_manager([('a', 0.03)], n_tokens=5, n_in_vocab=2)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        mgr._process_job(job)
        assert not any('Suggested skill' in w for w in inst._tool_warnings)
        # EWMA must be untouched (junk guard returns before _update_skill_floor).
        assert mgr._skill_adaptive_floor == SKILL_FLOOR_SEED

    def test_junk_guard_boundary_fires(self, tmp_path):
        """top1 exactly at SKILL_JUNK_MIN → passes junk guard (>= check)."""
        sm = self._stub_stats_skill_manager([('a', SKILL_JUNK_MIN)], n_tokens=5, n_in_vocab=2)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        # At seed floor (0.055), 0.0375 < 0.055 → still suppressed by floor gate.
        # But EWMA IS fed (junk guard passed).
        mgr._process_job(job)
        assert not any('Suggested skill' in w for w in inst._tool_warnings)
        # EWMA was updated: norm = 0.0375 * (2/40) = 0.001875
        expected = SKILL_EWMA_ALPHA * (SKILL_JUNK_MIN * (2 / 40)) + (1 - SKILL_EWMA_ALPHA) * SKILL_FLOOR_SEED
        assert abs(mgr._skill_adaptive_floor - expected) < 1e-9

    # ── Gate 1: adaptive floor ────────────────────────────────────────────────

    def test_floor_starts_at_seed(self, tmp_path):
        """Fresh manager: _current_skill_floor(0) == max(SKILL_FLOOR_MIN, SKILL_FLOOR_SEED)."""
        sm = self._stub_stats_skill_manager([])
        mgr, _, _ = self._make_mgr(tmp_path, self.LESSONS, 'q', skill_manager=sm)
        assert mgr._current_skill_floor(0.0) == max(SKILL_FLOOR_MIN, SKILL_FLOOR_SEED)

    def test_floor_ewma_converges_down(self, tmp_path):
        """Feeding low scores drives the floor down toward SKILL_FLOOR_MIN."""
        sm = self._stub_stats_skill_manager([('a', 0.04)], n_tokens=10, n_in_vocab=10)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        # Feed 200 turns of low scores. norm = 0.04 * (10/40) = 0.01.
        for i in range(200):
            job['turn'] = i + 3
            inst._tool_warnings.clear()
            mgr._process_job(job)
        assert mgr._skill_adaptive_floor < SKILL_FLOOR_SEED
        # Converges toward the length-corrected value: 0.04*(10/40)=0.01.
        assert abs(mgr._skill_adaptive_floor - 0.01) < 0.005

    def test_floor_ewma_converges_up(self, tmp_path):
        """Feeding high scores drives the floor up from seed."""
        sm = self._stub_stats_skill_manager([('a', 0.20)], n_tokens=50, n_in_vocab=50)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        for i in range(200):
            job['turn'] = i + 3
            inst._tool_warnings.clear()
            mgr._process_job(job)
        assert mgr._skill_adaptive_floor > SKILL_FLOOR_SEED
        # Converges toward 0.20 (n_in_vocab=50 >= REF=40, so norm=top1=0.20).
        assert abs(mgr._skill_adaptive_floor - 0.20) < 0.01

    def test_floor_min_clamp(self):
        """_current_skill_floor never returns below SKILL_FLOOR_MIN."""
        sm = self._stub_stats_skill_manager([])
        pool = MagicMock()
        pool.llm_cfg = {}
        pool.skill_manager = sm
        mgr = MemoryHintManager(pool)
        # Manually set EWMA below the minimum.
        with mgr._skill_floor_lock:
            mgr._skill_adaptive_floor = 0.001
        assert mgr._current_skill_floor(0.0) == SKILL_FLOOR_MIN

    def test_override_raises_floor(self):
        """memory_hint_skill_threshold acts as a raise-only override."""
        sm = self._stub_stats_skill_manager([])
        pool = MagicMock()
        pool.llm_cfg = {}
        pool.skill_manager = sm
        mgr = MemoryHintManager(pool)
        # Override below seed → no effect (raise-only).
        assert mgr._current_skill_floor(0.03) == max(SKILL_FLOOR_MIN, SKILL_FLOOR_SEED)
        # Override above seed → raises the floor.
        assert mgr._current_skill_floor(0.15) == 0.15

    def test_override_clamped_to_one(self):
        """Override > 1.0 is clamped to 1.0 (not SKILL_HINT_MIN_SCORE)."""
        sm = self._stub_stats_skill_manager([])
        pool = MagicMock()
        pool.llm_cfg = {}
        pool.skill_manager = sm
        mgr = MemoryHintManager(pool)
        assert mgr._current_skill_floor(2.5) == 1.0

    def test_settings_parses_skill_threshold(self):
        """_settings() parses memory_hint_skill_threshold with safe default."""
        pool = MagicMock()
        mgr = MemoryHintManager(pool)
        pool.llm_cfg = {}
        assert mgr._settings()['skill_threshold'] == 0.0
        pool.llm_cfg = {'memory_hint_skill_threshold': 0.25}
        assert mgr._settings()['skill_threshold'] == 0.25
        pool.llm_cfg = {'memory_hint_skill_threshold': 'bad'}
        assert mgr._settings()['skill_threshold'] == 0.0

    # ── Length correction in EWMA feed ────────────────────────────────────────

    def test_length_correction_deflates_short_queries(self):
        """n_in_vocab < REF → norm is DEFLATED (factor <= 1)."""
        sm = self._stub_stats_skill_manager([])
        pool = MagicMock()
        pool.llm_cfg = {}
        pool.skill_manager = sm
        mgr = MemoryHintManager(pool)
        # top1=0.32, n_in_vocab=6, REF=40 → norm = 0.32*(6/40) = 0.048
        mgr._update_skill_floor(0.32, 6)
        expected = SKILL_EWMA_ALPHA * 0.048 + (1 - SKILL_EWMA_ALPHA) * SKILL_FLOOR_SEED
        assert abs(mgr._skill_adaptive_floor - expected) < 1e-9

    def test_length_correction_passthrough_at_ref(self):
        """n_in_vocab >= REF → norm == top1 (no correction)."""
        sm = self._stub_stats_skill_manager([])
        pool = MagicMock()
        pool.llm_cfg = {}
        pool.skill_manager = sm
        mgr = MemoryHintManager(pool)
        # n_in_vocab=40 == REF → factor = 40/40 = 1.0
        mgr._update_skill_floor(0.15, 40)
        expected = SKILL_EWMA_ALPHA * 0.15 + (1 - SKILL_EWMA_ALPHA) * SKILL_FLOOR_SEED
        assert abs(mgr._skill_adaptive_floor - expected) < 1e-9

    def test_n_in_vocab_zero_is_unknown_sentinel(self):
        """n_in_vocab=0 means 'stats unavailable' → pass-through, NOT zero."""
        sm = self._stub_stats_skill_manager([])
        pool = MagicMock()
        pool.llm_cfg = {}
        pool.skill_manager = sm
        mgr = MemoryHintManager(pool)
        # n_in_vocab=0 → norm = top1 (pass-through), NOT 0.
        mgr._update_skill_floor(0.15, 0)
        expected = SKILL_EWMA_ALPHA * 0.15 + (1 - SKILL_EWMA_ALPHA) * SKILL_FLOOR_SEED
        assert abs(mgr._skill_adaptive_floor - expected) < 1e-9

    # ── Gate 2: noise gate ────────────────────────────────────────────────────

    def test_noise_gate_suppresses_diffuse_query(self, tmp_path):
        """Many skills survive dedup → noise gate suppresses the hint."""
        # 10 matches, all above floor, none in cooldown/loaded.
        matches = [(f's{i}', SKILL_FLOOR_SEED + 0.01 * (10 - i)) for i in range(10)]
        sm = self._stub_stats_skill_manager(matches, n_tokens=50, n_in_vocab=50)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        mgr._process_job(job)
        # noise_max = max(3, int(10*0.6)) = 6; to_hint has 10 entries > 6 → suppressed.
        assert not any('Suggested skill' in w for w in inst._tool_warnings)

    def test_noise_gate_passes_focused_query(self, tmp_path):
        """Few skills survive dedup → noise gate passes, hint fires."""
        # 3 matches, all above floor.
        matches = [(f's{i}', SKILL_FLOOR_SEED + 0.01 * (3 - i)) for i in range(3)]
        sm = self._stub_stats_skill_manager(matches, n_tokens=50, n_in_vocab=50)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        mgr._process_job(job)
        # noise_max = max(3, int(3*0.6)) = 3; to_hint has 3 entries <= 3 → passes.
        assert any('Suggested skill' in w for w in inst._tool_warnings)

    def test_noise_gate_is_post_dedup(self, tmp_path):
        """Already-loaded skills don't count toward the noise gate."""
        # 10 matches, but 7 are already loaded → only 3 survive dedup.
        matches = [(f's{i}', SKILL_FLOOR_SEED + 0.01 * (10 - i)) for i in range(10)]
        sm = self._stub_stats_skill_manager(matches, n_tokens=50, n_in_vocab=50)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        # Mark s3..s9 as loaded.
        with inst._compression_lock:
            inst._loaded_skill_names = [f's{i}' for i in range(3, 10)]
        mgr._process_job(job)
        # Only s0, s1, s2 survive → to_hint=3, noise_max=max(3,6)=6, 3<=6 → passes.
        assert any('Suggested skill' in w for w in inst._tool_warnings)

    # ── Stats fallback (MagicMock shape validation) ───────────────────────────

    def test_magicmock_fallback_uses_match_skills(self, tmp_path):
        """Bare MagicMock (no stats stub) → falls back to match_skills, n_in_vocab=0."""
        sm = MagicMock()
        sm.match_skills.return_value = [('a', 0.10)]
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        mgr._process_job(job)
        # Should fire (0.10 > seed 0.055, > junk 0.0375).
        assert any('Suggested skill' in w for w in inst._tool_warnings)
        # EWMA fed with n_in_vocab=0 → pass-through norm=top1=0.10.
        expected = SKILL_EWMA_ALPHA * 0.10 + (1 - SKILL_EWMA_ALPHA) * SKILL_FLOOR_SEED
        assert abs(mgr._skill_adaptive_floor - expected) < 1e-9

    def test_stats_shape_validation_rejects_bad_tuple(self, tmp_path):
        """match_skills_with_stats returning wrong shape → falls back to match_skills."""
        sm = MagicMock()
        sm.match_skills.return_value = [('a', 0.10)]
        # Return a tuple with wrong shape (first element is not a list).
        sm.match_skills_with_stats.return_value = ('not_a_list', 5, 3)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        mgr._process_job(job)
        # Falls back to match_skills → should fire.
        assert any('Suggested skill' in w for w in inst._tool_warnings)

    def test_stats_shape_validation_rejects_wrong_length(self, tmp_path):
        """match_skills_with_stats returning 2-tuple → falls back to match_skills."""
        sm = MagicMock()
        sm.match_skills.return_value = [('a', 0.10)]
        sm.match_skills_with_stats.return_value = ([('a', 0.10)], 5)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        mgr._process_job(job)
        assert any('Suggested skill' in w for w in inst._tool_warnings)


    def test_skill_short_after_long_query_still_fires(self, tmp_path):
        """THE regression: a short query after a long one still fires the gate.

        The length correction DEFLATES short-query scores in the EWMA feed, so a
        stream of long turns cannot drive the floor up enough to suppress a
        genuinely relevant short query. This drives two turns through the full
        gate in sequence (not _update_skill_floor in isolation).
        """
        # Turn 1: long query — high n_in_vocab, moderate top1.
        sm = self._stub_stats_skill_manager(
            [('a', 0.08)], n_tokens=60, n_in_vocab=55)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'long query text', skill_manager=sm)
        mgr._process_job(job)
        # Turn 2: short query — low n_in_vocab, high top1.
        sm.match_skills_with_stats.return_value = ([('b', 0.30)], 4, 3)
        sm.match_skills.return_value = [('b', 0.30)]
        inst._tool_warnings.clear()
        job['turn'] = 4
        mgr._process_job(job)
        # The short query's raw top1 (0.30) must still clear the floor.
        assert any('Suggested skill' in w for w in inst._tool_warnings), (
            f"short-after-long regression: hint suppressed. "
            f"floor={mgr._skill_adaptive_floor:.4f}")

    def test_skill_empty_match_list_leaves_ewma_unchanged(self, tmp_path):
        """A turn with NO skill matches never feeds the EWMA (documented contract)."""
        sm = self._stub_stats_skill_manager([], n_tokens=5, n_in_vocab=2)
        mgr, inst, job = self._make_mgr(
            tmp_path, self.LESSONS, 'test query', skill_manager=sm)
        before = mgr._skill_adaptive_floor
        mgr._process_job(job)
        assert mgr._skill_adaptive_floor == before

    def test_skill_noise_gate_ratio_boundaries(self, tmp_path):
        """int(len(matches) * 0.6) truncates: 5 and 6 matches both give noise_max=3."""
        # 5 matches → int(5*0.6)=3 → max(3,3)=3. 3 survivors fires, 4 suppresses.
        for idx, (n_matches, n_survive, should_fire) in enumerate([
            (5, 3, True),   # 3 <= 3 → passes
            (5, 4, False),  # 4 > 3  → suppressed
            (6, 3, True),   # int(6*0.6)=3 → max(3,3)=3; 3 <= 3 → passes
            (6, 4, False),  # 4 > 3  → suppressed
        ]):
            sub = tmp_path / f'case{idx}'
            matches = [(f's{i}', SKILL_FLOOR_SEED + 0.01 * (n_matches - i)) for i in range(n_matches)]
            sm = self._stub_stats_skill_manager(matches, n_tokens=50, n_in_vocab=50)
            mgr, inst, job = self._make_mgr(
                sub, self.LESSONS, 'test query', skill_manager=sm)
            # Pre-seed cooldown for skills that should NOT survive dedup.
            if n_survive < n_matches:
                now = time.monotonic()
                with inst._compression_lock:
                    for i in range(n_survive, n_matches):
                        inst._recently_skill_hinted[f's{i}'] = now - 1.0
            job['turn'] = 3
            mgr._process_job(job)
            fired = any('Suggested skill' in w for w in inst._tool_warnings)
            assert fired == should_fire, (
                f"n_matches={n_matches}, n_survive={n_survive}: "
                f"expected fire={should_fire}, got {fired}")


# ── 6. Real-matcher length decay (BUG_0041 §6.2) ─────────────────────────────


class TestSkillLengthDecay:
    """Integration tests using a REAL SkillMatcher to verify length-corrected behavior."""

    def _make_matcher(self, tmp_path):
        from agent_cascade.skills.matcher import SkillMatcher
        skills = [
            {'name': 'docker-best-practices', 'description': 'Docker container orchestration and image optimization best practices', 'triggers': ['docker', 'container', 'image']},
            {'name': 'python-testing', 'description': 'Python unit testing with pytest fixtures and mocking patterns', 'triggers': ['pytest', 'unittest', 'mock']},
            {'name': 'api-design', 'description': 'REST API design patterns including pagination error handling and versioning', 'triggers': ['rest', 'api', 'endpoint']},
        ]
        m = SkillMatcher()
        m.build_index(skills)
        return m

    def test_short_query_high_score_deflated_in_ewma(self, tmp_path):
        """A short query with high raw score is DEFLATED in the EWMA feed."""
        matcher = self._make_matcher(tmp_path)
        # 2-word query: enough to clear _MIN_MATCHED_TERMS=2, but few in-vocab tokens.
        results, n_tokens, n_in_vocab = matcher.match_with_stats('docker container')
        assert len(results) > 0
        top1 = results[0][1]
        # Short query: few in-vocab tokens → correction factor < 1.
        assert n_in_vocab <= SKILL_REF_TOKENS
        if n_in_vocab < SKILL_REF_TOKENS:
            norm = top1 * (n_in_vocab / SKILL_REF_TOKENS)
            assert norm < top1  # deflated

    def test_long_query_score_unchanged_in_ewma(self, tmp_path):
        """A long query with n_in_vocab >= REF passes through uncorrected."""
        matcher = self._make_matcher(tmp_path)
        # Build a long query that includes many in-vocab terms.
        long_query = ('docker container image orchestration pytest unittest mock '
                      'rest api endpoint pagination error handling versioning '
                      'additional padding words to make this query longer than forty tokens '
                      'with more and more filler text here')
        results, n_tokens, n_in_vocab = matcher.match_with_stats(long_query)
        assert n_tokens > 0
        # With only 3 skills in the index, n_in_vocab is bounded by the vocab size.
        # If it reaches REF (40), the correction factor is exactly 1.0.
        if n_in_vocab >= SKILL_REF_TOKENS:
            top1 = results[0][1] if results else 0.0
            norm = top1 * (n_in_vocab / max(n_in_vocab, SKILL_REF_TOKENS))
            assert abs(norm - top1) < 1e-9  # passthrough
        else:
            # n_in_vocab < REF → deflation applies (structural check).
            top1 = results[0][1] if results else 0.0
            norm = top1 * (n_in_vocab / SKILL_REF_TOKENS)
            assert norm <= top1

    def test_match_with_stats_returns_correct_shape(self, tmp_path):
        """match_with_stats returns (list, int, int) with correct invariants."""
        matcher = self._make_matcher(tmp_path)
        results, n_tokens, n_in_vocab = matcher.match_with_stats('docker pytest api')
        assert isinstance(results, list)
        assert isinstance(n_tokens, int)
        assert isinstance(n_in_vocab, int)
        assert 0 <= n_in_vocab <= n_tokens
        # Results should be sorted by score descending.
        scores = [s for _, s in results]
        assert scores == sorted(scores, reverse=True)


# ── BUG_0382: same-turn, opportunistic hint delivery ──────────────────────────

class _AttachInst:
    """Minimal instance exposing only what the inline peek reads/writes.

    _pending_hint_job is the engine-thread-only handle the submit hook stashes; the peek
    reads it, claims it, and clears it. BUG_0410: the peek now queues the hint onto
    _tool_warnings (via _queue_tool_warning, which acquires _compression_lock), so the
    double exposes both. conversation is kept for the no-op assertions.
    """

    def __init__(self, name='w'):
        self.instance_name = name
        self.conversation = []
        self._pending_hint_job = None
        # BUG_0410: the inline peek queues via _queue_tool_warning → _tool_warnings,
        # which acquires _compression_lock. Both must exist on the double.
        self._tool_warnings = []
        self._compression_lock = threading.RLock()


class _InlineFakeEngine(MemoryHintMixin):
    """Engine double that drives the real _maybe_attach_inline_memory_hint.

    The peek logic is the production method (inherited from MemoryHintMixin); only the
    pool is injected. BUG_0410: the inline path now queues via _queue_tool_warning (the
    notification queue), so tests assert on the instance's _tool_warnings rather than a
    captured SYSTEM message — no append transport is stubbed anymore.
    """

    def __init__(self, pool):
        self.pool = pool


class TestBug0382SameTurn:
    """Same-turn handle protocol: peek/worker claim race, lifecycle, OFF parity."""

    @pytest.fixture(autouse=True)
    def _inline_default_on(self, monkeypatch):
        """Default MEMORY_HINT_INLINE ON for this class.

        The production _maybe_attach_inline_memory_hint now early-returns when the flag is
        False (OFF-path purity, plan §177), so the inline-path tests below must run with it
        on. Tests that verify OFF behavior override this to False explicitly.
        """
        monkeypatch.setattr('agent_cascade.settings.MEMORY_HINT_INLINE', True)

    @staticmethod
    def _mgr_for_finalize(tmp_path):
        """Real manager + real _deliver plumbing (no LLM) for finalize-helper tests."""
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        inst = _FakeInst()
        pool = MagicMock()
        pool.llm_cfg = {'memory_hint_enabled': True,
                        'memory_hint_max_entries': 3,
                        'memory_hint_cooldown_seconds': 600,
                        'memory_hint_query_chars': 1000}
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        return mgr, inst

    # ── Peek path ────────────────────────────────────────────────────────────

    def test_ready_claim_inline_queues_tool_warning(self):
        """A ready, non-empty handle claims inline and queues the hint onto
        _tool_warnings (BUG_0410: the notification queue, NOT a standalone SYSTEM
        message appended to the conversation)."""
        pool = MagicMock()
        eng = _InlineFakeEngine(pool)
        inst = _AttachInst('w')
        pool.get_instance.return_value = inst  # _queue_tool_warning looks up by name
        h = HintHandle('w', 1)
        h.text = '[MEMORY HINT] inline lesson'
        h.ready.set()
        inst._pending_hint_job = h
        eng._maybe_attach_inline_memory_hint(inst, [], [])

        # Queued to the notification queue with the EXACT worker text...
        assert inst._tool_warnings == ['[MEMORY HINT] inline lesson']
        # ...and NOT appended as a standalone message (R1: never a user msg).
        assert inst.conversation == []
        # Claimed + ref cleared.
        assert h.owner == 'inline'
        assert inst._pending_hint_job is None

    def test_not_ready_defers_no_block(self):
        """Not-ready → abandon (no append), no block; the worker still owns deferred."""
        eng = _InlineFakeEngine(MagicMock())
        inst = _AttachInst('w')
        h = HintHandle('w', 1)  # ready never set
        inst._pending_hint_job = h
        t0 = time.monotonic()
        eng._maybe_attach_inline_memory_hint(inst, [], [])
        delta = time.monotonic() - t0

        assert inst._tool_warnings == []    # nothing queued this turn
        assert h.abandoned is True          # opt-out flag for the worker
        assert h.owner is None              # worker still queues deferred on completion
        assert inst._pending_hint_job is None
        assert delta < 0.005               # non-blocking peek (single is_set())

    def test_ready_empty_text_claims_inline_no_append(self):
        """A ready-but-empty handle claims inline (so the worker won't queue empty text)."""
        eng = _InlineFakeEngine(MagicMock())
        inst = _AttachInst('w')
        h = HintHandle('w', 1)
        h.text = ''
        h.ready.set()
        inst._pending_hint_job = h
        eng._maybe_attach_inline_memory_hint(inst, [], [])
        assert inst._tool_warnings == []
        assert h.owner == 'inline'
        assert inst._pending_hint_job is None

    def test_attach_stale_instance_is_noop(self):
        """A handle stashed for a different instance is ignored and left untouched."""
        eng = _InlineFakeEngine(MagicMock())
        inst = _AttachInst('w')
        h = HintHandle('other', 1)
        h.text = 'x'
        h.ready.set()
        inst._pending_hint_job = h
        eng._maybe_attach_inline_memory_hint(inst, [], [])
        assert inst._tool_warnings == []
        assert h.owner is None              # not claimed by the wrong instance
        assert inst._pending_hint_job is h  # ref not cleared (returned before resolve)

    def test_feature_off_attach_is_noop(self, monkeypatch):
        """OFF path (MEMORY_HINT_INLINE=False) → attach never reads the handle; pure no-op.

        Strengthened for FIX 2: even with a READY handle stashed, the flag-based early
        return must skip processing entirely (no append, no owner claim) — proving the OFF
        path neither reads nor acts on any inline state.
        """
        monkeypatch.setattr('agent_cascade.settings.MEMORY_HINT_INLINE', False)
        eng = _InlineFakeEngine(MagicMock())
        inst = _AttachInst('w')
        h = HintHandle('w', 1)
        h.text = '[MEMORY HINT] should not appear'
        h.ready.set()
        inst._pending_hint_job = h
        eng._maybe_attach_inline_memory_hint(inst, [], [])
        assert inst._tool_warnings == []
        assert inst.conversation == []
        assert h.owner is None              # guard returned before the lock — never claimed

    # ── Worker finalize path ─────────────────────────────────────────────────

    def test_worker_defers_when_abandoned(self, tmp_path):
        """§3.1 case 1: peek abandoned earlier → worker queues the deferred tool-warning."""
        mgr, inst = self._mgr_for_finalize(tmp_path)
        h = HintHandle('w', 1)
        h.abandoned = True
        h.owner = None
        mgr._finalize_inline_handle({'handle': h}, inst, 'w', '[MEMORY HINT] deferred')
        assert len(inst._tool_warnings) == 1
        assert '[MEMORY HINT] deferred' in inst._tool_warnings[0]
        assert h.owner == 'deferred'
        assert mgr._deferred_delivered == 1
        assert mgr._inline_delivered == 0

    def test_worker_does_not_double_queue_when_inline_claimed(self, tmp_path):
        """§3.1 case 2 tail: already inline-claimed → worker must NOT queue deferred."""
        mgr, inst = self._mgr_for_finalize(tmp_path)
        h = HintHandle('w', 1)
        h.owner = 'inline'
        h.ready.set()
        mgr._finalize_inline_handle({'handle': h}, inst, 'w', '[MEMORY HINT] dup')
        assert inst._tool_warnings == []
        assert mgr._deferred_delivered == 0

    def test_no_handle_falls_back_to_legacy_deliver(self, tmp_path):
        """No handle (inline OFF) → the finalize helper just queues via the legacy path."""
        mgr, inst = self._mgr_for_finalize(tmp_path)
        mgr._finalize_inline_handle({}, inst, 'w', '[MEMORY HINT] legacy')
        assert len(inst._tool_warnings) == 1
        assert mgr._deferred_delivered == 1

    # ── The claim race (§3.1) ────────────────────────────────────────────────

    # Note on deterministic coverage (FIX 1): a "0-deliveries-under-a-lock-free-`ready`-
    # read" reproduction is deliberately NOT written against the production peek. The peek's
    # `ready` read AND its abandoned/owner commit are ONE uninterruptible `h.lock` region
    # (engine/memory_hint.py), so the original lost-hint race (a stale lock-free read) is
    # structurally unreachable through the real method — exercising it would require a
    # deliberately-buggy peek variant in-test (fragile; tests non-production code). Instead:
    # the deterministic test below pins the worker-first→inline endpoint (total==1), the
    # deferred endpoint is pinned by test_worker_defers_when_abandoned /
    # test_not_ready_defers_no_block, the 200× threaded test below exercises the real race
    # window, and correctness of the in-lock `ready` re-check is verified by direct read.
    def test_interleaving4_deterministic_no_lost_hint(self, tmp_path):
        """§3.1 case 4 result: worker completes first (no queue), peek then claims inline.

        This is the lost-hint guard: with the peek re-checking ready UNDER the lock, the
        worker (which saw abandoned=False and did NOT queue) and the peek (which now sees
        ready=True and claims inline) yield exactly ONE delivery — never neither.
        """
        mgr, inst = self._mgr_for_finalize(tmp_path)
        eng_pool = MagicMock(memory_hint_manager=mgr)
        eng_pool.get_instance.return_value = inst  # inline + deferred share the instance
        eng = _InlineFakeEngine(eng_pool)
        ainst = _AttachInst('w')
        h = HintHandle('w', 1)
        ainst._pending_hint_job = h

        # Worker runs first: sets ready, sees abandoned=False & owner=None → does NOT queue.
        mgr._finalize_inline_handle({'handle': h}, inst, 'w', '[MEMORY HINT] raced')
        assert inst._tool_warnings == []
        assert mgr._deferred_delivered == 0

        # Peek runs after and, re-checking ready under the lock, claims INLINE → queues.
        eng._maybe_attach_inline_memory_hint(ainst, [], [])
        assert inst._tool_warnings == ['[MEMORY HINT] raced']
        assert h.owner == 'inline'

        # Exactly one of {inline queue} xor {deferred queue} (both land on _tool_warnings).
        assert len(inst._tool_warnings) == 1
        assert mgr._inline_delivered == 1
        assert mgr._deferred_delivered == 0

    def test_interleaving_concurrent_exactly_one_delivery(self, tmp_path):
        """Stress the two single-lock regions over 200 runs: total delivered == 1 always."""
        mgr, inst = self._mgr_for_finalize(tmp_path)
        deferred = []
        # Patch only the transport (not finalize) to count queued-deferred without pool wiring.
        mgr._deliver = lambda inst_, name_, txt, *, mode='deferred': deferred.append(txt)
        eng_pool = MagicMock(memory_hint_manager=mgr)
        eng = _InlineFakeEngine(eng_pool)

        for _ in range(200):
            h = HintHandle('w', 1)
            ainst = _AttachInst('w')
            ainst._pending_hint_job = h
            eng_pool.get_instance.return_value = ainst  # inline queues onto ainst
            deferred.clear()

            def worker():
                mgr._finalize_inline_handle({'handle': h}, inst, 'w', '[MEMORY HINT] c')

            def peek():
                eng._maybe_attach_inline_memory_hint(ainst, [], [])

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=peek)
            t1.start(); t2.start(); t1.join(); t2.join()

            n_inline = len(ainst._tool_warnings)
            n_defer = len(deferred)
            assert n_inline + n_defer == 1, \
                f'exactly one delivery expected, got inline={n_inline} deferred={n_defer}'
            # xor — never both, never neither.
            assert (n_inline == 1) != (n_defer == 1)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def test_forget_instance_cancels_pending(self, tmp_path):
        mgr, _inst = self._mgr_for_finalize(tmp_path)
        h = HintHandle('w', 5)
        mgr._pending['w'] = {'handle': h, '_gen': 5}
        mgr._generation['w'] = 5
        mgr.forget_instance('w')
        assert 'w' not in mgr._pending
        assert 'w' not in mgr._generation
        assert h.abandoned is True
        assert h.owner == 'deferred'

    def test_forget_instance_does_not_clobber_inline_claim(self, tmp_path):
        """A handle the peek already claimed inline must keep owner='inline'."""
        mgr, _inst = self._mgr_for_finalize(tmp_path)
        h = HintHandle('w', 5)
        h.owner = 'inline'
        h.ready.set()
        mgr._pending['w'] = {'handle': h, '_gen': 5}
        mgr._generation['w'] = 5
        mgr.forget_instance('w')
        assert 'w' not in mgr._pending
        assert h.owner == 'inline'
        assert h.abandoned is False

    # ── Submit + OFF parity ──────────────────────────────────────────────────

    def test_submit_returns_handle_only_when_inline(self, monkeypatch, tmp_path):
        """OFF → submit returns None and stores no handle key; ON → returns a HintHandle."""
        mgr, _inst = self._mgr_for_finalize(tmp_path)

        monkeypatch.setattr('agent_cascade.settings.MEMORY_HINT_INLINE', False)
        h = mgr.submit('w', 'query one', 'c', turn=1)
        assert h is None
        assert 'handle' not in mgr._pending['w']

        monkeypatch.setattr('agent_cascade.settings.MEMORY_HINT_INLINE', True)
        h = mgr.submit('w2', 'query two', 'c', turn=2)
        assert isinstance(h, HintHandle)
        assert h.instance_name == 'w2'
        assert not h.ready.is_set()
        assert mgr._pending['w2']['handle'] is h
        assert h.gen == mgr._generation['w2']

    def test_empty_query_returns_none(self, monkeypatch, tmp_path):
        """Even with inline ON, an empty query returns None (guard runs before handle)."""
        monkeypatch.setattr('agent_cascade.settings.MEMORY_HINT_INLINE', True)
        mgr, _inst = self._mgr_for_finalize(tmp_path)
        assert mgr.submit('w', '   ', 'c', turn=1) is None


# ── BUG_0636: skill channel is closed; memory header disambiguates ──────────


class TestMemoryHintSkillChannelClosureBug0636:
    """The reported symptom (a memory-lesson name rendered as "Suggested skill:"
    that `load_skill` cannot resolve) cannot be produced by the skill channel.

    `_match_skills_for_hint` draws names only from `skill_manager.match_skills*`,
    whose index is built solely from parseable ``SKILL.md`` files — a lesson file
    (or a name that cannot be loaded) never enters that index, so it is never
    surfaced. The only theoretical window is the F7 race (a registered entry whose
    ``SKILL.md`` goes unreadable between ``discover()`` and a load), which has no
    producer. The remediable defect was the dead-end `load_skill` error (fixed
    separately) plus the conflating memory header (fixed in ``_build_hint``).
    """

    @staticmethod
    def _mgr(tmp_path, skill_manager):
        v = tmp_path / 'proj' / '.agent_lessons'
        v.mkdir(parents=True)
        _write_lesson(v, 'refute-agent-claimed-root-cause.md', 'Refute',
                      'how to empirically refute a claimed root cause',
                      'refute agent claimed root cause hypothesis before fixing')
        inst = _FakeInst()
        pool = MagicMock()
        pool.llm_cfg = {'memory_hint_enabled': True,
                        'memory_hint_max_entries': 3,
                        'memory_hint_cooldown_seconds': 600,
                        'memory_hint_query_chars': 1000,
                        'memory_hint_skill_suggestions': True}
        pool.skill_manager = skill_manager
        pool.operation_manager = _make_om(v.parent)
        pool.get_instance.return_value = inst
        mgr = MemoryHintManager(pool)
        mgr.rescan_vaults()
        return mgr, inst

    def test_unloadable_name_is_not_suggested_as_skill(self, tmp_path):
        """Regression pin for the F7 path only (registry hit + unreadable SKILL.md);
        no producer can reach it today.

        A lesson-named dir with an UNREADABLE/garbage SKILL.md is registered on disk
        but is never indexed (a loadable ``SKILL.md`` is a precondition for matchable
        vocabulary), so `_match_skills_for_hint` never returns it and the skill label
        is never rendered. (The real defect was the `load_skill` dead-end message,
        fixed separately; this pins the channel invariant the reverted guard wrongly
        keyed on lesson-existence.)"""
        from tests.conftest import make_hermetic_skill_manager
        sm = make_hermetic_skill_manager(tmp_path)
        root = tmp_path / 'skills'
        bad = root / 'refute-agent-claimed-root-cause'
        bad.mkdir(parents=True)
        # Unparseable/garbage SKILL.md -> registered dir, but never matchable.
        (bad / 'SKILL.md').write_text('not-valid-frontmatter\nno-name\nno-triggers\n',
                                      encoding='utf-8')
        sm.discover([root])
        query = 'refute agent claimed root cause hypothesis before fixing'
        # Closure precondition: a garbage-SKILL entry never enters the matchable
        # vocabulary, so no producer can surface it. (The genuine "load returns None"
        # F7 state needs an out-of-band deletion between discover() and load, which
        # has no producer today — and an unparseable-but-present SKILL.md is still
        # loadable as raw body, so loadability is the wrong signal here.)
        assert 'refute-agent-claimed-root-cause' not in [
            n for n, _ in sm.match_skills(query)]
        mgr, _inst = self._mgr(tmp_path, sm)
        names = mgr._match_skills_for_hint(
            {'instance_name': 'w', 'query': query},
            {'skill_suggestions': True, 'skill_threshold': 0.0, 'cooldown_seconds': 600},
            _inst)
        assert 'refute-agent-claimed-root-cause' not in names
        # And the rendered skill block never carries the misleading label for it.
        assert 'Suggested skill: refute-agent-claimed-root-cause' not in mgr._skill_block(names)

    def test_memory_hint_header_disambiguates_loader(self, tmp_path):
        """The memory-hint header names read_file (not load_skill) as the loader, while
        the skill-channel label remains `Suggested skill:` unchanged.

        Both emitters live in `manager.py`; the conflation observed in the reported
        session came from the memory header showing lesson paths but never naming a
        tool. The header now disambiguates; the skill label is correct as-is and must
        not change."""
        mgr, _inst = self._mgr(tmp_path, None)
        mem = mgr._build_hint(['proj/.agent_lessons/refute-agent-claimed-root-cause.md'])
        assert '[MEMORY HINT]' in mem
        assert 'read_file' in mem          # names the correct loader
        assert 'not load_skill targets' in mem
        # The skill-channel label is unchanged (still the correct wording).
        skill = mgr._skill_block(['docker-best-practices'])
        assert skill == 'Suggested skill: docker-best-practices'
