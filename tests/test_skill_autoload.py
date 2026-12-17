"""BUG_0263 — skill auto-load on repeat hint + "Most-missed hinted skills" telemetry.

Covers:
  A1  threshold-cross fires auto-load (real inject_skill path: enqueue + record)
  A2  below-threshold no-fire
  A3  already-loaded no-fire (idempotent)
  A4  disabled config no-fire
  A5  inject_skill failure is swallowed (best-effort, never breaks the hint path)
  T2  telemetry section present / sorted most-missed-first / omitted when empty
  C1  config parse + defaults (handlers + registry SSOT)

No network, no real LLM. Stubs bind the REAL ``AgentPool.inject_skill`` so the load path
exercised here is the same one ``load_skill`` and the memory-hint auto-loader share.
"""

import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_cascade.config_handlers import CONFIG_HANDLERS
from agent_cascade.memory_hint.manager import MemoryHintManager
from agent_cascade.pool.core import AgentPool
from agent_cascade.settings_registry import SETTINGS_REGISTRY, validate_registry
from agent_cascade.tools.custom.system_info import SystemInfo


# ── shared fixture helpers ──────────────────────────────────────────────────

def _make_inject_pool(inst, enqueued, *, fail=False):
    """Stub pool exposing exactly what AgentPool.inject_skill touches, with the REAL method
    bound (not auto-mocked). If ``fail`` is set, inject_skill itself raises (A5)."""
    if fail:
        def _raise(agent_name, skill_name, agent_selected=False):
            raise RuntimeError('boom: inject_skill blew up')
        return SimpleNamespace(
            skill_manager=SimpleNamespace(
                load_full_instructions=lambda n, count_load=True, agent_selected=False: 'BODY',
                is_skill_disabled=lambda n: False,
            ),
            get_instance=lambda name: inst,
            enqueue_message=lambda name, content: enqueued.append((name, content)),
            telemetry=None,
            inject_skill=_raise,
        )
    pool = SimpleNamespace(
        skill_manager=SimpleNamespace(
            load_full_instructions=lambda n, count_load=True, agent_selected=False: 'BODY',
            is_skill_disabled=lambda n: False,
        ),
        get_instance=lambda name: inst,
        enqueue_message=lambda name, content: enqueued.append((name, content)),
        telemetry=None,
    )
    pool.inject_skill = lambda agent_name, skill_name, agent_selected=False: \
        AgentPool.inject_skill(pool, agent_name, skill_name, agent_selected=agent_selected)
    return pool


def _mgr_for(pool):
    """A MemoryHintManager whose _pool is the stub pool with the real inject_skill. The MagicMock
    is only consumed by __init__; _maybe_autoload_skills uses self._pool, which we override."""
    mgr = MemoryHintManager(SimpleNamespace(llm_cfg={}))
    mgr._pool = pool
    return mgr


def _inst():
    return SimpleNamespace(_loaded_skill_names=None, agent_class='coder')


ON = {'skill_autoload_enabled': True, 'skill_autoload_threshold': 3}


# ── A1-A5: auto-load side effect ────────────────────────────────────────────

def test_a1_threshold_cross_fires_and_records():
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    mgr._maybe_autoload_skills(inst, 'Main', ['skill-a'], {'skill-a': 3}, set(), ON)
    assert len(enq) == 1, enq
    agent, content = enq[0]
    assert agent == 'Main'
    assert 'Apply the above guidelines' in content and 'skill-a' in content
    assert inst._loaded_skill_names == ['skill-a']


def test_a2_below_threshold_no_fire():
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    mgr._maybe_autoload_skills(inst, 'Main', ['skill-a'], {'skill-a': 2}, set(), ON)
    assert enq == []
    assert inst._loaded_skill_names is None


def test_a3_already_loaded_no_fire():
    inst = _inst()
    inst._loaded_skill_names = ['skill-a']
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    # loaded snapshot carries the (lowercased) name -> skip before calling inject_skill.
    mgr._maybe_autoload_skills(inst, 'Main', ['skill-a'], {'skill-a': 5}, {'skill-a'}, ON)
    assert enq == []
    assert inst._loaded_skill_names == ['skill-a']  # untouched


def test_a4_disabled_config_no_fire():
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    off = {'skill_autoload_enabled': False, 'skill_autoload_threshold': 3}
    mgr._maybe_autoload_skills(inst, 'Main', ['skill-a'], {'skill-a': 5}, set(), off)
    assert enq == []
    assert inst._loaded_skill_names is None


def test_a5_inject_failure_swallowed():
    """inject_skill raising must not propagate — the hint path keeps going."""
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq, fail=True))
    # Must NOT raise despite the failing inject_skill (best-effort by design).
    mgr._maybe_autoload_skills(inst, 'Main', ['skill-a'], {'skill-a': 3}, set(), ON)
    assert enq == []  # nothing enqueued (inject_skill raised before enqueue)


def test_a6_below_threshold_emits_debug_log(caplog):
    """BUG_0263 observability: the below-threshold skip (the common 'hinted N×, 0 loads'
    case) now logs WHY it did not fire. Functionality-neutral: inject_skill NOT called."""
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    # Root-level DEBUG (no `logger=` kwarg) — the emitter is the shared
    # `agent_cascade.log.logger`, so scoping by module name would be a no-op.
    with caplog.at_level(logging.DEBUG):
        mgr._maybe_autoload_skills(inst, 'Main', ['skill-a'], {'skill-a': 2}, set(), ON)
    assert enq == []  # below threshold (2 < 3) -> no auto-load, behavior unchanged
    assert inst._loaded_skill_names is None
    skip = [r.getMessage() for r in caplog.records if 'not auto-loading' in r.getMessage()]
    assert len(skip) == 1, skip
    assert 'skill-a' in skip[0] and 'hints=2' in skip[0] and 'threshold=3' in skip[0]


# ── T2: "Most-missed hinted skills" telemetry ───────────────────────────────

class _Telem:
    """Minimal collector satisfying the 4 getters _render_telemetry_dump uses (all `or {}`/`or []`)."""
    def get_session_summary(self): return {}
    def get_config_comparison(self): return []
    def get_agent_class_summary(self): return []
    def get_skill_usage_summary(self): return []


def _inst_counts(counts, loaded):
    return SimpleNamespace(_skill_hint_counts=counts, _loaded_skill_names=loaded)


def test_t2_section_present_sorted_and_omitted():
    # agg: a hinted=7 loaded=0 (missed 7), c hinted=4 loaded=1 (missed 3), b hinted=1 loaded=0 (missed 1)
    pool = SimpleNamespace(
        telemetry=_Telem(),
        instances={
            'Main': _inst_counts({'a': 5, 'b': 1}, []),
            'W': _inst_counts({'a': 2, 'c': 4}, ['c']),
        },
    )
    out = SystemInfo(agent_pool=pool).call('{"help": "telemetry"}')
    assert 'Most-missed hinted skills:' in out
    assert '  a: hinted=7 loaded=0' in out
    assert '  c: hinted=4 loaded=1' in out
    assert '  b: hinted=1 loaded=0' in out
    # most-missed first: a (7) before c (3) before b (1)
    assert out.index('a: hinted=7') < out.index('c: hinted=4') < out.index('b: hinted=1')

    # omitted when no instance has any hint counts
    empty = SimpleNamespace(telemetry=_Telem(), instances={
        'Main': _inst_counts({}, []),
        'W': _inst_counts({}, None),
    })
    out2 = SystemInfo(agent_pool=empty).call('{"help": "telemetry"}')
    assert 'Most-missed hinted skills:' not in out2


def test_t2_helper_omits_when_no_instances_attr():
    # pool without an `instances` attribute -> default {} -> '' (no raise, no section)
    si = SystemInfo(agent_pool=SimpleNamespace(telemetry=_Telem()))
    assert si._render_missed_skills() == ''


# ── C1: config parse + defaults ─────────────────────────────────────────────

def test_c1_config_defaults_and_parse():
    # registry SSOT carries both keys sourced from llm_cfg, and validate_registry passes
    validate_registry()
    assert 'memory_hint_skill_autoload_threshold' in SETTINGS_REGISTRY
    assert SETTINGS_REGISTRY['memory_hint_skill_autoload_threshold'].value_source == 'llm_cfg'
    assert 'memory_hint_skill_autoload_enabled' in SETTINGS_REGISTRY

    # default when key absent: threshold 3, enabled True
    pool = SimpleNamespace(llm_cfg={})
    CONFIG_HANDLERS['memory_hint_skill_autoload_threshold']({}, pool, [])
    CONFIG_HANDLERS['memory_hint_skill_autoload_enabled']({}, pool, [])
    assert pool.llm_cfg['memory_hint_skill_autoload_threshold'] == 3
    assert pool.llm_cfg['memory_hint_skill_autoload_enabled'] is True

    # parse string value, invalid falls back to default 3, 0 clamped to 1
    pool2 = SimpleNamespace(llm_cfg={})
    CONFIG_HANDLERS['memory_hint_skill_autoload_threshold'](
        {'memory_hint_skill_autoload_threshold': '5'}, pool2, [])
    assert pool2.llm_cfg['memory_hint_skill_autoload_threshold'] == 5
    pool3 = SimpleNamespace(llm_cfg={})
    CONFIG_HANDLERS['memory_hint_skill_autoload_threshold'](
        {'memory_hint_skill_autoload_threshold': 'x'}, pool3, [])
    assert pool3.llm_cfg['memory_hint_skill_autoload_threshold'] == 3
    pool4 = SimpleNamespace(llm_cfg={})
    CONFIG_HANDLERS['memory_hint_skill_autoload_threshold'](
        {'memory_hint_skill_autoload_threshold': 0}, pool4, [])
    assert pool4.llm_cfg['memory_hint_skill_autoload_threshold'] == 1

    # BUG_0469 relevance-gate keys: registry SSOT + defaults + parse + band clamp.
    assert 'memory_hint_skill_relevance_gate' in SETTINGS_REGISTRY
    assert SETTINGS_REGISTRY['memory_hint_skill_relevance_gate'].value_source == 'llm_cfg'
    assert 'memory_hint_skill_relevance_band' in SETTINGS_REGISTRY
    assert SETTINGS_REGISTRY['memory_hint_skill_relevance_band'].value_source == 'llm_cfg'

    # defaults when absent: gate False (OFF), band 0.5
    g_pool = SimpleNamespace(llm_cfg={})
    CONFIG_HANDLERS['memory_hint_skill_relevance_gate']({}, g_pool, [])
    CONFIG_HANDLERS['memory_hint_skill_relevance_band']({}, g_pool, [])
    assert g_pool.llm_cfg['memory_hint_skill_relevance_gate'] is False
    assert g_pool.llm_cfg['memory_hint_skill_relevance_band'] == 0.5

    # gate parses truthy string to bool; band parses string, clamps to [0,1], bad → default.
    g2 = SimpleNamespace(llm_cfg={})
    CONFIG_HANDLERS['memory_hint_skill_relevance_gate'](
        {'memory_hint_skill_relevance_gate': 'true'}, g2, [])
    CONFIG_HANDLERS['memory_hint_skill_relevance_band']({'memory_hint_skill_relevance_band': '0.65'}, g2, [])
    assert g2.llm_cfg['memory_hint_skill_relevance_gate'] is True
    assert g2.llm_cfg['memory_hint_skill_relevance_band'] == 0.65
    g3 = SimpleNamespace(llm_cfg={})
    CONFIG_HANDLERS['memory_hint_skill_relevance_band']({'memory_hint_skill_relevance_band': '1.5'}, g3, [])
    assert g3.llm_cfg['memory_hint_skill_relevance_band'] == 1.0        # clamped to max
    g4 = SimpleNamespace(llm_cfg={})
    CONFIG_HANDLERS['memory_hint_skill_relevance_band']({'memory_hint_skill_relevance_band': 'x'}, g4, [])
    assert g4.llm_cfg['memory_hint_skill_relevance_band'] == 0.5        # invalid → default

# ── BUG_0469 §4.2: relevance/recency auto-load gate (new toggle, default OFF) ──────────
# The gate replaces the fixed count-threshold with `score >= band OR count >= REPEAT_BAR`
# when `skill_relevance_gate` is ON. Settings are read via settings.get(...) — the OFF path
# (no skill_relevance_gate key) runs the verbatim count-threshold branch, so existing A1-A6
# above are the byte-identity proof. REPEAT_BAR is the manager module constant (==2).


def _gate_settings(band=0.5):
    """Gate-ON settings dict; band controls the relevance threshold."""
    return {
        'skill_autoload_enabled': True,
        'skill_autoload_threshold': 3,
        'skill_relevance_gate': True,
        'skill_relevance_band': band,
    }


def test_gate_on_relevant_skill_loads_even_below_count():
    """Gate ON, score >= band, count 1 (way below both the old threshold AND REPEAT_BAR):
    loads. This is the whole point of the gate — a clearly-relevant skill loads immediately
    instead of waiting for repeat hints."""
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    mgr._maybe_autoload_skills(
        inst, 'Main', ['skill-a'], {'skill-a': 1}, set(), _gate_settings(0.5),
        {'skill-a': 0.80})
    assert len(enq) == 1, enq
    assert inst._loaded_skill_names == ['skill-a']


def test_gate_on_irrelevant_skill_not_loaded(caplog):
    """Gate ON, score < band AND count < REPEAT_BAR → NOT loaded, and an INFO skip line
    records the score/band/counts for band tuning (the off case is now observable)."""
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    with caplog.at_level(logging.INFO):
        mgr._maybe_autoload_skills(
            inst, 'Main', ['skill-a'], {'skill-a': 1}, set(), _gate_settings(0.5),
            {'skill-a': 0.30})
    assert enq == []
    assert inst._loaded_skill_names is None
    skip = [r.getMessage() for r in caplog.records if 'relevance gate skip' in r.getMessage()]
    assert len(skip) == 1, skip
    assert 'skill-a' in skip[0] and 'score=0.300' in skip[0] and 'band=0.50' in skip[0]


def test_gate_on_recency_bar_loads_low_score_skill():
    """Gate ON, score < band (irrelevant this turn) BUT count >= REPEAT_BAR → loads.
    Recency alone carries the load when the skill keeps being hinted; pins REPEAT_BAR == 2
    (count exactly 2 crosses the bar)."""
    from agent_cascade.memory_hint.manager import REPEAT_BAR
    assert REPEAT_BAR == 2  # the value the test below is calibrated against
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    mgr._maybe_autoload_skills(
        inst, 'Main', ['skill-a'], {'skill-a': REPEAT_BAR}, set(), _gate_settings(0.5),
        {'skill-a': 0.10})
    assert len(enq) == 1, enq
    assert inst._loaded_skill_names == ['skill-a']


def test_gate_on_no_double_load_real_inst():
    """BUG_0469 no-double-load guard on a REAL _inst (not a MagicMock, so an auto-created
    attribute can't mask a missing guard): a skill already in `loaded` is never re-injected
    even when its score clears the band. Asserts the enqueue list stays empty and
    inst._loaded_skill_names is untouched."""
    inst = _inst()
    inst._loaded_skill_names = ['skill-a']       # already loaded this session (lowercase)
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    mgr._maybe_autoload_skills(
        inst, 'Main', ['skill-a'], {'skill-a': 1}, {'skill-a'}, _gate_settings(0.5),
        {'skill-a': 0.99})
    assert enq == [], 'already-loaded skill must not be re-injected'
    assert inst._loaded_skill_names == ['skill-a']  # not mutated


def test_gate_off_runs_verbatim_count_threshold():
    """OFF is byte-identical: with the gate key absent, a score-high but count-low skill
    does NOT load (old threshold rules), and a count-that-crosses skill DOES — i.e. the
    scores dict is ignored entirely on the OFF path."""
    inst = _inst()
    enq = []
    mgr = _mgr_for(_make_inject_pool(inst, enq))
    off = {'skill_autoload_enabled': True, 'skill_autoload_threshold': 3}
    # score 1.0 but count 2 < 3 → OFF path ignores score → no load
    mgr._maybe_autoload_skills(inst, 'Main', ['skill-a'], {'skill-a': 2}, set(), off,
                               {'skill-a': 1.0})
    assert enq == []
    # count crosses threshold → loads exactly as the pre-gate code did
    mgr._maybe_autoload_skills(inst, 'Main', ['skill-a'], {'skill-a': 3}, set(), off,
                               {'skill-a': 1.0})
    assert len(enq) == 1, enq


def test_score_threaded_to_gate_real_process_job_call_site():
    """Wiring proof: _process_job reads self._last_skill_match_scores and passes it as the
    scores arg to _maybe_autoload_skills. We patch only the two SUB-PIPELINES + render +
    deliver + the consumer (to capture args), so the REAL line-1115 read → line-1206/1207
    pass is exercised. SENTINEL reaches the consumer only through that real wiring, so this
    fails if the read or the arg is dropped."""
    SENTINEL = {'skill-a': 0.77}
    inst = SimpleNamespace(
        state='READY', _compression_lock=threading.RLock(),
        _recently_hinted={}, _recently_skill_hinted={}, _skill_hint_counts={},
        _loaded_skill_names=None, _last_skill_hint_turn=-1, _last_memory_hint_turn=-1)
    pool = SimpleNamespace(
        llm_cfg={'memory_hint_enabled': True, 'memory_hint_skill_relevance_gate': True},
        get_instance=lambda name: inst,
        skill_manager=None)
    mgr = MemoryHintManager(pool)

    captured = {}

    def _fake_autoload(i, nm, names, counts, loaded, settings, scores):
        captured['scores'] = scores
        captured['names'] = names

    def _fake_match(job, settings, i):
        # Mirror production's contract: the skill sub-pipeline populates the stash.
        mgr._last_skill_match_scores = SENTINEL
        return ['skill-a']

    with patch.object(mgr, '_match_memories', return_value=([], [])), \
            patch.object(mgr, '_match_skills_for_hint', side_effect=_fake_match), \
            patch.object(mgr, '_build_combined', return_value='Suggested skill:\n  - skill-a'), \
            patch.object(mgr, '_finalize_inline_handle'), \
            patch.object(mgr, '_maybe_autoload_skills', side_effect=_fake_autoload):
        mgr._process_job({'instance_name': 'Main', 'query': 'q', 'turn': 1,
                          'submitted_at': time.monotonic()})

    assert captured.get('names') == ['skill-a'], captured
    assert captured.get('scores') == SENTINEL, (
        f'stash not threaded to autoload gate: got {captured.get('scores')!r}')


def test_settings_hydrates_relevance_keys():
    """Regression guard for BUG_0469 defect #1: _settings() must map the PREFIXED llm_cfg keys
    to the UNPREFIXED keys _maybe_autoload_skills reads. If this mapping is dropped the gate is
    inert — settings.get('skill_relevance_gate', False) returns False forever. Uses a REAL dict
    for llm_cfg (a MagicMock's .get() auto-creates truthy children and would mask the bug)."""
    from agent_cascade.memory_hint.manager import MemoryHintManager

    mgr = MemoryHintManager.__new__(MemoryHintManager)  # avoid __init__ side effects
    mgr._pool = SimpleNamespace(llm_cfg={
        'memory_hint_enabled': True,
        'memory_hint_skill_relevance_gate': True,
        'memory_hint_skill_relevance_band': 0.7,
    })
    s = mgr._settings()
    assert s['skill_relevance_gate'] is True, 'prefixed→unprefixed hydration dropped'
    assert s['skill_relevance_band'] == 0.7, 'band hydration dropped'
    # Defaults when keys absent (real dict, not a mock): gate OFF, band 0.5.
    mgr2 = MemoryHintManager.__new__(MemoryHintManager)
    mgr2._pool = SimpleNamespace(llm_cfg={})
    s2 = mgr2._settings()
    assert s2['skill_relevance_gate'] is False
    assert s2['skill_relevance_band'] == 0.5


if __name__ == '__main__':
    import sys
    sys.exit(pytest.main([__file__, '-q', '-n', '0']))
