"""BUG_0699 — failed ``_rebuild_index`` must invalidate matching, not silently retain.

The bug: ``SkillManager._rebuild_index`` swallowed any exception and kept the
shared SkillMatcher's PREVIOUS index, while ``discover()`` had already cleared
and re-populated the live registry. Consumers (scan_skills, AUTO-mode
call_agent, the skill advisor — paths with NO registry guard, unlike the
BUG_0678 memory-hint containment) kept scoring against phantom skills: names
that left the registry but survived in the stale index.

The fix (flag + registry-only fallback, NOT an index clear — clearing would
collapse ``match()`` to zero results, the BUG_0020 regression):
- ``_matcher_index_invalid`` set on rebuild failure, cleared on success;
- while invalid, ``_keyword_match`` / the two stats siblings score against a
  throwaway ``SkillMatcher`` built from the LIVE registry (degrading to a
  token-overlap scan only if even that build fails).

Tests assert on returned values, not logger output. Several tests are
RED-then-GREEN by construction: they fail at HEAD (no flag / phantom returned
/ stale ``n_in_vocab`` counted), see the RED check in the ticket worklog.
"""

from pathlib import Path

import pytest

import agent_cascade.skills.manager as manager_mod
from agent_cascade.skills.manager import SkillManager
from agent_cascade.skills.matcher import SkillMatcher
from tests.conftest import make_hermetic_skill_manager  # shared hermetic factory

ACTIVE = 'calibrate-widgets-0699'
PHANTOM = 'retired-phantom-0699'
SERVABLE_INACTIVE = 'archive-widgets-0699'
# Shared terms so the G+C3 min-2-matched-terms gate passes; 'archive' is
# PHANTOM-ONLY (out-of-vocab against the live registry → stats RED marker).
QUERY = 'quantum widget calibration'
ACTIVE_DESC = 'quantum widget calibration protocol steps'
PHANTOM_DESC = 'quantum widget calibration archive protocol'
INACTIVE_DESC = 'quantum widget calibration archive vault'


def _reg_entry(name: str, desc: str, triggers=None) -> dict:
    """Registry-entry-shaped dict (see _build_registry_entry) for direct seeding."""
    return {
        'name': name,
        'description': desc,
        'source': 'system',
        'triggers': list(triggers or []),
        'version': '1.0.0',
        'file_path': 'x/SKILL.md',
        '_priority': 0,
        '_parsed_data': None,
    }


def _seed(mgr: SkillManager, registry_entries, index_meta):
    """Seed registry + shared matcher index directly (no disk discovery).

    ``index_meta`` may contain more names than the registry — that divergence
    IS the bug scenario (registry cleared/replaced while the old index lives).
    """
    for e in registry_entries:
        mgr._skills_registry[e['name']] = e
    mgr._matcher.build_index(list(index_meta))


def _force_rebuild_failure(monkeypatch):
    """Make SkillMatcher.build_index raise while _rebuild_index runs.

    Returns a ``.fail`` toggle: flipping it False makes build_index delegate to
    the real implementation again (recovery test)."""
    state = {'fail': True}
    original = SkillMatcher.build_index

    def _build(self, metadata):
        if state['fail']:
            raise RuntimeError('injected build failure (bug0699)')
        return original(self, metadata)

    monkeypatch.setattr(SkillMatcher, 'build_index', _build)
    return state


def _broken_matcher_class(monkeypatch):
    """Replace the module-global SkillMatcher so even the FALLBACK's local
    scorer build fails — exercises the token-overlap degradation rung."""
    class BrokenMatcher:
        def __init__(self):
            self._field_index = {}
            self._idf = {}

        def build_index(self, metadata):
            raise RuntimeError('injected broken fallback scorer (bug0699)')

        def match_with_stats(self, query, k=None):  # pragma: no cover - never reached
            raise AssertionError('match_with_stats called after failed build_index')

    monkeypatch.setattr(manager_mod, 'SkillMatcher', BrokenMatcher)


# ── AC1: flag set on failure; previous index preserved (BUG_0020 invariant) ──


@pytest.mark.blackbox_exempt('JWB: raw shared-index identity/preservation has no public accessor; flag effect is asserted via match_skills phantom exclusion in sibling tests')
def test_failed_rebuild_sets_flag_and_keeps_previous_index(tmp_path, monkeypatch):
    """A failed rebuild marks the index invalid but must NOT clear it."""
    mgr = make_hermetic_skill_manager(tmp_path)
    _seed(mgr, [_reg_entry(ACTIVE, ACTIVE_DESC)],
          [_reg_entry(ACTIVE, ACTIVE_DESC), {'name': PHANTOM, 'description': PHANTOM_DESC}])
    index_before = mgr._matcher._field_index

    _force_rebuild_failure(monkeypatch)
    mgr._rebuild_index()

    assert mgr._matcher_index_invalid is True
    assert mgr._matcher._field_index is index_before
    assert mgr._matcher._field_index, 'index must not be emptied on rebuild failure'


@pytest.mark.blackbox_exempt('JWB: flag-clear on successful rebuild has no public observer — match_skills routes through the same fallback regardless; reviewer mutation-proven')
def test_successful_rebuild_clears_flag(tmp_path, monkeypatch):
    """A subsequent successful rebuild returns matching to the live registry."""
    mgr = make_hermetic_skill_manager(tmp_path)
    _seed(mgr, [_reg_entry(ACTIVE, ACTIVE_DESC)],
          [_reg_entry(ACTIVE, ACTIVE_DESC), {'name': PHANTOM, 'description': PHANTOM_DESC}])
    state = _force_rebuild_failure(monkeypatch)
    mgr._rebuild_index()
    # While invalid, the phantom (absent from the registry) must not surface.
    assert PHANTOM not in {n for n, _ in mgr.match_skills(QUERY)}
    # Restore the phantom to the live registry and rebuild successfully:
    # matching now trusts the fresh index again and surfaces it.
    mgr._skills_registry[PHANTOM] = _reg_entry(PHANTOM, PHANTOM_DESC)
    state['fail'] = False
    mgr._rebuild_index()
    assert PHANTOM in {n for n, _ in mgr.match_skills(QUERY)}
    assert mgr._matcher_index_invalid is False


# ── AC2: while invalid, no registry-absent (phantom) name can surface ────────


def test_phantom_never_surfaces_while_invalid(tmp_path, monkeypatch):
    """RED at HEAD: the stale-index phantom leaks into match_skills results.

    Registry holds ACTIVE only; the shared index still describes ACTIVE+PHANTOM.
    After a failed rebuild the results must be registry-only."""
    mgr = make_hermetic_skill_manager(tmp_path)
    _seed(mgr, [_reg_entry(ACTIVE, ACTIVE_DESC)],
          [{'name': ACTIVE, 'description': ACTIVE_DESC},
           {'name': PHANTOM, 'description': PHANTOM_DESC}])
    _force_rebuild_failure(monkeypatch)
    mgr._rebuild_index()

    results = mgr.match_skills(QUERY)
    names = {name for name, _ in results}
    assert PHANTOM not in names, f'phantom {PHANTOM!r} surfaced from stale index'
    assert ACTIVE in names
    # Registry-safety in general: every returned name resolves in the live registry.
    assert names <= set(mgr.get_skill_names())


@pytest.mark.blackbox_exempt('JWB: raw shared-matcher index contents have no public accessor; observable effect is match_skills exclusion in sibling tests')
def test_phantom_still_in_raw_shared_matcher_by_design(tmp_path, monkeypatch):
    """Documents WHY the flag (not a clear): the shared SkillMatcher index is
    deliberately kept intact (BUG_0020) — it still contains the phantom, the
    manager just no longer scores against it. This invariant must not 'drift'
    into a clear in future refactors."""
    mgr = make_hermetic_skill_manager(tmp_path)
    _seed(mgr, [_reg_entry(ACTIVE, ACTIVE_DESC)],
          [{'name': ACTIVE, 'description': ACTIVE_DESC},
           {'name': PHANTOM, 'description': PHANTOM_DESC}])
    _force_rebuild_failure(monkeypatch)
    mgr._rebuild_index()

    indexed_names = {n for fields in mgr._matcher._field_index.values() for n in fields}
    assert PHANTOM in indexed_names
    assert PHANTOM not in mgr.get_skill_names()


# ── AC3: no degrade-to-zero while the registry can still serve ───────────────


def test_fallback_returns_results_not_zero(tmp_path, monkeypatch):
    """The reason the index is NOT cleared: clearing makes match() return [].
    The fallback must still match a live registry skill."""
    mgr = make_hermetic_skill_manager(tmp_path)
    _seed(mgr, [_reg_entry(ACTIVE, ACTIVE_DESC)],
          [{'name': ACTIVE, 'description': ACTIVE_DESC},
           {'name': PHANTOM, 'description': PHANTOM_DESC}])
    _force_rebuild_failure(monkeypatch)
    mgr._rebuild_index()

    results = mgr.match_skills(QUERY)
    assert results, 'invalid-flag fallback must not collapse to zero results'
    scores = [s for _, s in results]
    assert all(s > 0 for s in scores)


def test_fallback_token_scan_rung_when_scorer_also_fails(tmp_path, monkeypatch):
    """Degradation rung 2: when even the fallback scorer's build_index fails,
    a token-overlap scan surfaces registry skills sharing query terms.

    Setup order matters: the shared ``_matcher`` instance was constructed at
    __init__, so the flag must be tripped via a SkillMatcher.build_index patch
    (class attribute — reaches existing instances); the module-GLOBAL name is
    only consulted by the fallback's throwaway local scorer, so swapping it
    AFTER the flag is set exercises rung 2."""
    mgr = make_hermetic_skill_manager(tmp_path)
    _seed(mgr, [_reg_entry(ACTIVE, ACTIVE_DESC)],
          [{'name': ACTIVE, 'description': ACTIVE_DESC},
           {'name': PHANTOM, 'description': PHANTOM_DESC}])
    state = _force_rebuild_failure(monkeypatch)  # shared instance fails → flag True
    mgr._rebuild_index()
    assert PHANTOM not in {n for n, _ in mgr.match_skills(QUERY)}
    state['fail'] = False  # shared path healthy again; rung 2 must fail on its own
    _broken_matcher_class(monkeypatch)  # fallback's local SkillMatcher() is now broken

    results = mgr.match_skills(QUERY)
    names = {name for name, _ in results}
    assert names == {ACTIVE}
    assert results[0][1] > 0


# ── include_inactive symmetry (no new listing asymmetry) ────────────────────


def test_fallback_include_inactive_resurfaces_servable(tmp_path, monkeypatch):
    """include_inactive=True under invalid must still surface disabled-but-
    servable skills, mirroring get_all_metadata's default-path contract."""
    mgr = make_hermetic_skill_manager(tmp_path)
    _seed(mgr, [_reg_entry(ACTIVE, ACTIVE_DESC)],
          [{'name': ACTIVE, 'description': ACTIVE_DESC}])
    # Simulate a status-flipped skill: disabled name + servable on-disk entry.
    mgr._disabled_names = {SERVABLE_INACTIVE}
    mgr._servable_index[SERVABLE_INACTIVE] = (
        Path('somewhere') / SERVABLE_INACTIVE / 'SKILL.md',
        {'frontmatter': {'description': INACTIVE_DESC, 'triggers': []},
         'version': '1.0.0', 'body': ''},
    )
    _force_rebuild_failure(monkeypatch)
    mgr._rebuild_index()

    incl = mgr.match_skills(QUERY, include_inactive=True)
    excl = mgr.match_skills(QUERY, include_inactive=False)
    assert SERVABLE_INACTIVE in {n for n, _ in incl}
    assert SERVABLE_INACTIVE not in {n for n, _ in excl}


# ── stats consistency under invalid (Finding 1: both siblings) ──────────────


def test_stats_siblings_use_registry_vocab_while_invalid(tmp_path, monkeypatch):
    """RED at HEAD: n_in_vocab is read from the stale shared index, so tokens
    only a phantom carried count as in-vocabulary and feed wrong counts to the
    memory-hint adaptive floor."""
    mgr = make_hermetic_skill_manager(tmp_path)
    _seed(mgr, [_reg_entry(ACTIVE, ACTIVE_DESC)],
          [{'name': ACTIVE, 'description': ACTIVE_DESC},
           {'name': PHANTOM, 'description': PHANTOM_DESC}])
    _force_rebuild_failure(monkeypatch)
    mgr._rebuild_index()

    # 'archive' exists ONLY in the phantom's description → out-of-vocab against
    # the live registry. 'quantum widget calibration' = 3 in-vocab terms.
    query = QUERY + ' archive'
    results, n_tokens, n_in_vocab = mgr.match_skills_with_stats(query)
    assert results == mgr.match_skills(query)
    assert n_tokens == 4
    assert n_in_vocab == 3, f'stale phantom-only vocab counted: {n_in_vocab}'


# ── AC4: recovery to the healthy path is byte-identical ─────────────────────


def test_recovery_matches_fresh_healthy_manager(tmp_path, monkeypatch):
    """After a successful rebuild, matching must equal a never-failed manager's."""
    state_mgr = make_hermetic_skill_manager(tmp_path)
    fresh_mgr = make_hermetic_skill_manager(tmp_path)
    entries = [_reg_entry(ACTIVE, ACTIVE_DESC),
               _reg_entry('resize-widgets-0699', 'quantum widget resizing protocol steps')]
    meta = [{'name': e['name'], 'description': e['description'], 'triggers': e['triggers']}
            for e in entries]
    for m in (state_mgr, fresh_mgr):
        _seed(m, entries, meta)

    state = _force_rebuild_failure(monkeypatch)
    state_mgr._rebuild_index()
    state['fail'] = False
    state_mgr._rebuild_index()

    query = 'quantum widget resizing protocol'
    assert state_mgr.match_skills(query) == fresh_mgr.match_skills(query)
    for _ in range(3):
        assert state_mgr.match_skills(query) == fresh_mgr.match_skills(query)


# ── discover() end-to-end: clear-then-failed-rebuild window is closed ───────


def test_discover_with_failed_rebuild_excludes_archived_skill(tmp_path, monkeypatch):
    """The real-world sequence (BUG_0678 symptom): skill P is archived between
    discovery passes — it vanishes from the new registry while surviving in the
    old index. A failed rebuild during discover() used to leave it matchable."""
    root = tmp_path / 'skills'

    def _write_skill(name, desc):
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: {desc}\nversion: "1.0.0"\n'
            'triggers:\n  - test\n---\n# Body\n', encoding='utf-8')

    _write_skill(ACTIVE, ACTIVE_DESC)
    mgr = make_hermetic_skill_manager(tmp_path)
    mgr._cache_ttl = 0.0
    mgr.discover([root])
    assert ACTIVE in mgr.get_skill_names()

    # Simulate the earlier era where the (later archived) phantom was indexed.
    mgr._matcher.build_index([
        {'name': ACTIVE, 'description': ACTIVE_DESC},
        {'name': PHANTOM, 'description': PHANTOM_DESC},
    ])

    # Registry changes (second active skill added) + the rebuild fails.
    _write_skill('resize-widgets-0699', 'quantum widget resizing protocol steps')
    _force_rebuild_failure(monkeypatch)
    mgr.discover([root])

    assert 'resize-widgets-0699' in mgr.get_skill_names()
    names = {n for n, _ in mgr.match_skills(QUERY)}
    assert PHANTOM not in names, f'archived phantom {PHANTOM!r} survived discover()'
    assert ACTIVE in names
