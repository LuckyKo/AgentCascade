"""BUG_0711 Step 2 (Option A′): distinct-rater effective count anti-inflation tests.

Proves the plan §5 acceptance matrix against the REAL consumer paths:
  * ``SkillManager._classify_active`` (the aggregate classifier) — driven directly with a
    metrics snapshot, so the flag + rater data land exactly where production reads them.
  * the candidate gate's count slot — produced by ``_effective_rater_count`` (the helper
    ``_version_rating_avg`` returns as its count slot).

Everything is gated behind ``settings.SKILL_DISTINCT_RATER`` (default OFF); the flag is read
at CALL time, so a monkeypatched flip is visible within one pytest process.
"""
import time

import agent_cascade.settings as ac_settings
from agent_cascade.skills.manager import (
    SkillManager,
    _effective_rater_count,
    _stamp_rater_meta,
    _MAX_RATERS_TRACKED,
)
from agent_cascade.skills.scoring import CLASS_USEFUL, CLASS_UNPROVEN
from agent_cascade.tools.custom.propose_skill import _lineage_rater_key

# Activity age must be >= fair_window_turns (50) so a skill is NOT PROTECTED and gets
# classified by quality. A huge snapshot turn with no recorded last-activity makes age large.
_GLOBAL_TURNS = 100_000


def _mgr_bare():
    # _classify_active / _scoring_kwargs are lock-free and read only their args + constants,
    # so a bare instance is enough to drive the real classification code with no disk coupling.
    return SkillManager.__new__(SkillManager)


def _snap(ratings):
    # last_activity_turn=0 with a huge snapshot turn ⇒ A=large ⇒ past fair window ⇒ classified
    # by quality (not PROTECTED).
    return {'ratings': ratings, 'total_loads': 3, 'last_activity_turn': 0}


def _classify_one(mgr, ratings):
    score_kw = mgr._scoring_kwargs()
    info, _counts = mgr._classify_active({'s': _snap(ratings)}, ['s'], _GLOBAL_TURNS,
                                         time.time(), score_kw)
    return info['s']['class']


def _ratings(count, *, raters=None, avg=9.0):
    """Build a ratings block: sum chosen so avg == the requested per-rating mean."""
    d = {'count': count, 'sum': round(avg * count, 4), 'latest': avg}
    if raters is not None:
        d['raters'] = list(raters)
    return d


# ── §5 anti-inflation matrix (real _classify_active) ───────────────────────────────

def test_positive_five_distinct_raters_is_useful_flag_on(monkeypatch):
    monkeypatch.setattr(ac_settings, 'SKILL_DISTINCT_RATER', True)
    mgr = _mgr_bare()
    ratings = _ratings(5, raters=['r1', 'r2', 'r3', 'r4', 'r5'], avg=9.0)
    assert _classify_one(mgr, ratings) == CLASS_USEFUL


def test_negative_single_rater_repeated_is_unproven_flag_on(monkeypatch):
    """1 rater x5 must NOT reach USEFUL when the flag is on — n_eff=1 < n_min=5."""
    monkeypatch.setattr(ac_settings, 'SKILL_DISTINCT_RATER', True)
    mgr = _mgr_bare()
    ratings = _ratings(5, raters=['solo'], avg=9.0)
    assert _classify_one(mgr, ratings) == CLASS_UNPROVEN


def test_weaponized_five_perfect_from_one_rater_not_useful_flag_on(monkeypatch):
    """Weaponized: 5x10.0 from a single rater → n_eff=1, never USEFUL."""
    monkeypatch.setattr(ac_settings, 'SKILL_DISTINCT_RATER', True)
    mgr = _mgr_bare()
    ratings = _ratings(5, raters=['solo'], avg=10.0)
    assert _classify_one(mgr, ratings) != CLASS_USEFUL


def test_backcompat_flag_off_single_rater_is_useful_today(monkeypatch):
    """Flag OFF → today's behavior: raw count=5 clears n_min → USEFUL (control arm)."""
    monkeypatch.setattr(ac_settings, 'SKILL_DISTINCT_RATER', False)
    mgr = _mgr_bare()
    ratings = _ratings(5, raters=['solo'], avg=9.0)
    assert _classify_one(mgr, ratings) == CLASS_USEFUL


def test_field_absent_uses_raw_count_flag_on(monkeypatch):
    """No ``raters`` field (legacy entry) → effective count falls back to raw count,
    so flag ON is byte-identical to flag OFF for pre-change data."""
    monkeypatch.setattr(ac_settings, 'SKILL_DISTINCT_RATER', True)
    mgr = _mgr_bare()
    ratings = _ratings(5, raters=None, avg=9.0)
    assert _classify_one(mgr, ratings) == CLASS_USEFUL


def test_flag_flip_brackets_guard_same_process(monkeypatch):
    """Same entry, opposite flag → opposite class. Proves the flag read is live, not frozen."""
    mgr = _mgr_bare()
    ratings = _ratings(5, raters=['solo'], avg=9.0)
    monkeypatch.setattr(ac_settings, 'SKILL_DISTINCT_RATER', True)
    on = _classify_one(mgr, ratings)
    monkeypatch.setattr(ac_settings, 'SKILL_DISTINCT_RATER', False)
    off = _classify_one(mgr, ratings)
    assert on == CLASS_UNPROVEN and off == CLASS_USEFUL


# ── candidate-gate count slot (the value _version_rating_avg returns) ──────────────

def test_effective_count_gate_slot_flag_on_and_off():
    ratings = _ratings(5, raters=['solo'])
    assert _effective_rater_count(ratings, flag_enabled=True) == 1      # distinct
    assert _effective_rater_count(ratings, flag_enabled=False) == 5     # raw
    legacy = _ratings(5, raters=None)
    assert _effective_rater_count(legacy, flag_enabled=True) == 5       # field-absent fallback


def test_effective_count_empty_is_zero(monkeypatch):
    # avg None / count 0 → 0, so an unrated skill cannot pass the n_min bar via the count slot.
    assert _effective_rater_count({'count': 0, 'sum': 0.0}, flag_enabled=True) == 0


# ── write path: no-double-count + bounded raters + source tally ────────────────────

def test_stamp_rater_meta_no_double_count_same_rater():
    block = {'count': 3, 'sum': 27.0, 'latest': 9.0}
    for _ in range(3):
        _stamp_rater_meta(block, 'rootA', 'explicit')
    assert block['raters'] == ['rootA']                 # deduped: one key, three ratings
    assert block['sources']['explicit'] == 3


def test_stamp_rater_meta_distinct_keys_and_cap():
    block = {'count': 0, 'sum': 0.0, 'latest': 0.0}
    for i in range(_MAX_RATERS_TRACKED + 20):
        _stamp_rater_meta(block, f'r{i}', 'explicit')
    assert len(block['raters']) == _MAX_RATERS_TRACKED  # bounded, deduped


def test_stamp_rater_meta_noop_on_empty_rater_keeps_schema_byte_identical():
    block = {'count': 1, 'sum': 9.0, 'latest': 9.0}
    _stamp_rater_meta(block, '', 'explicit')
    assert 'raters' not in block                        # no key written → raw-count fallback
    assert 'sources' not in block


# ── lineage-rooted rater key (non-forgeable, fan-out collapses) ────────────────────

def test_lineage_rater_key_prefers_session_root_and_collapses_fanout():
    # All children of one orchestrator share session_name → collapse to ONE rater key.
    keys = {_lineage_rater_key({'session_name': 'orch', 'agent_instance_name': f'child{i}'})
            for i in range(5)}
    assert keys == {'orch'}


def test_lineage_rater_key_falls_back_to_leaf_then_empty():
    assert _lineage_rater_key({'agent_instance_name': 'leaf'}) == 'leaf'
    assert _lineage_rater_key({}) == ''


# ── reflect_skipped: PURE audit, out of the rating math ────────────────────────────

def test_reflection_audit_is_never_read_by_classify(monkeypatch):
    """A reflection_audit marker must not change classification (it is never in the rating math)."""
    monkeypatch.setattr(ac_settings, 'SKILL_DISTINCT_RATER', True)
    mgr = _mgr_bare()
    base = _ratings(5, raters=['solo'], avg=9.0)
    assert _classify_one(mgr, base) == CLASS_UNPROVEN
    # Add an audit marker to the same entry — classification is unaffected.
    entry = _snap(base)
    entry['reflection_audit'] = [{'rater': 'solo', 'turn': 1}]
    info, _ = mgr._classify_active({'s': entry}, ['s'], _GLOBAL_TURNS, time.time(),
                                   mgr._scoring_kwargs())
    assert info['s']['class'] == CLASS_UNPROVEN
