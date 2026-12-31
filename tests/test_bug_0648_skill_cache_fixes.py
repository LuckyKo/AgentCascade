"""Regression tests for BUG_0648: skill cache thrash, boot rebalance tug-of-war,
protected meta-skill eviction, transient-agent boundary skip, and incremental flip."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_cascade.engine import core as ac_core
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.settings import (
    SKILL_CACHE_PREFETCH_MIN_SCORE,
    SKILL_CACHE_PREFETCH_SPAM_HINTS_MIN,
    SKILL_CACHE_PREFETCH_TOP_K,
)
from agent_cascade.skills.manager import (
    ORIGIN_DEMAND,
    ORIGIN_PROBATION,
    REASON_CACHE,
    SkillManager,
    _default_metrics_entry,
)


def _make_mgr(tmp_path, monkeypatch, metrics=None):
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    m = SkillManager()
    m._candidates_dir = tmp_path / 'candidates'
    m._production_skills_dir = tmp_path / 'skills'
    m._pending_dir = tmp_path / 'pending'
    if metrics is not None:
        m._metrics = metrics
    return m


def _write_skill(root: Path, name: str, desc: str, triggers: str) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    p = d / 'SKILL.md'
    p.write_text(
        f'---\nname: {name}\ndescription: "{desc}"\nversion: "1.0.0"\ntriggers:\n  - "{triggers}"\n---\n\n'
        + ('Useful procedural instructions. ' * 8),
        encoding='utf-8',
    )
    return p


@pytest.mark.blackbox_exempt('JWB: private _cache_ttl/_cache_target seeding forces TTL-expired cache deterministically; public get_metrics asserts remain')
def test_rebalance_caps_reenable_at_cache_target_and_clears_reason(tmp_path, monkeypatch):
    names = [f'sk{i}' for i in range(15)]
    root = tmp_path / 'skills'
    for nm in names:
        _write_skill(root, nm, f'desc {nm}', nm)
    m = _make_mgr(tmp_path, monkeypatch)
    m._cache_ttl = 0.0
    m.pool = SimpleNamespace(
        llm_cfg={
            'skill_cache_active_enabled': True,
            'skill_cache_target_size': 5,
        }
    )
    m._cache_target = lambda: 5  # explicit target below min_cap floor for test determinism
    m._global_activity_turns = 200
    for idx, nm in enumerate(names):
        ent = _default_metrics_entry('active' if idx < 5 else 'inactive')
        ent['ratings'] = {'count': 6, 'sum': 48.0, 'latest': 8.0, 'last_version': '1.0.0'}
        ent['last_activity_turn'] = 0
        if idx >= 5:
            ent['inactive_reason'] = REASON_CACHE
            ent['origin'] = ORIGIN_PROBATION
            m._disabled_names.add(nm)
        m._metrics[nm] = ent
    m.discover([root])

    summary = m.rebalance_active_skills(k=1.0, min_cap=1, max_cap=200)
    assert summary['reenabled'] == []
    assert sum(1 for v in m.get_metrics().values() if v.get('status') == 'active') == 5

    # When active_now < cache_target, rebalance fills only up to cache_target and clears stale reason.
    m._metrics['sk0']['status'] = 'inactive'
    m._metrics['sk0']['inactive_reason'] = REASON_CACHE
    m._metrics['sk0']['origin'] = ORIGIN_PROBATION
    m._disabled_names.add('sk0')
    summary2 = m.rebalance_active_skills(k=1.0, min_cap=1, max_cap=200)
    assert len(summary2['reenabled']) == 1
    re_nm = summary2['reenabled'][0]
    assert m.get_metrics(re_nm)['status'] == 'active'
    assert m.get_metrics(re_nm)['inactive_reason'] is None
    assert m.get_metrics(re_nm)['origin'] in (None, ORIGIN_DEMAND)


def test_load_metrics_clears_stale_inactive_reason_on_active(tmp_path, monkeypatch):
    mf = tmp_path / 'skills-metrics.json'
    mf.write_text(
        '{"schema_version":"1.3","global_activity_turns":10,"skills":{'
        '"stale-active":{"total_loads":1,"by_version":{"1.0.0":1},"status":"active","inactive_reason":"cache_evicted"},'
        '"real-inactive":{"total_loads":1,"by_version":{"1.0.0":1},"status":"inactive","inactive_reason":"cache_evicted"}'
        '}}',
        encoding='utf-8',
    )
    m = _make_mgr(tmp_path, monkeypatch)
    assert m.get_metrics('stale-active')['inactive_reason'] is None
    assert m.get_metrics('real-inactive')['inactive_reason'] == REASON_CACHE


def test_cache_evict_tick_spares_always_protected_and_pending_candidates(tmp_path, monkeypatch):
    m = _make_mgr(tmp_path, monkeypatch)
    m.pool = SimpleNamespace(llm_cfg={'skill_cache_active_enabled': True, 'skill_cache_max_evict_per_tick': 10})
    m._global_activity_turns = 500
    m._cache_target = lambda: 1
    for nm, orig in (('self-augmentation', ORIGIN_PROBATION), ('skill-creator', None), ('cand-skill', None), ('victim', None)):
        ent = _default_metrics_entry('active')
        ent['origin'] = orig
        ent['prefetched_turn'] = 0 if orig == ORIGIN_PROBATION else None
        ent['last_load_turn'] = None
        m._metrics[nm] = ent
    m._skills_registry['cand-skill'] = {'name': 'cand-skill', '_priority': 4}

    victims = m.cache_evict_tick(commit=True)
    assert victims == ['victim']
    assert m.get_metrics('self-augmentation')['status'] == 'active'
    assert m.get_metrics('skill-creator')['status'] == 'active'
    assert m.get_metrics('cand-skill')['status'] == 'active'


def test_consume_turn_skips_cache_boundary_for_security_and_compressor(monkeypatch):
    calls = []

    class _StubThread:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            self._target, self._args = target, args

        def start(self):
            self._target(*self._args)

    monkeypatch.setattr(ac_core.threading, 'Thread', _StubThread)

    sm = SimpleNamespace(
        bump_activity_turn=lambda: None,
        _cache_enabled=lambda: True,
        _cache_commit_enabled=lambda: False,
        prefetch_for_task=lambda t, commit=False: calls.append(('prefetch', t)) or [],
        cache_evict_tick=lambda commit=False: calls.append(('evict',)) or [],
    )
    eng = SimpleNamespace(
        pool=SimpleNamespace(skill_manager=sm),
        _telemetry=lambda: None,
        _extract_cache_task_text=lambda inst: ExecutionEngine._extract_cache_task_text(None, inst),
        _run_skill_cache_boundary=lambda *a: ExecutionEngine._run_skill_cache_boundary(None, *a),
    )

    for ac in ('security', 'compressor'):
        inst = SimpleNamespace(instance_name=ac, agent_class=ac, _turn_consumed=False,
                               conversation=[{'role': 'user', 'content': 'check'}])
        ExecutionEngine._consume_turn(eng, inst, 3)
    assert calls == []

    coder = SimpleNamespace(instance_name='coder1', agent_class='coder', _turn_consumed=False,
                          conversation=[{'role': 'user', 'content': 'check'}])
    ExecutionEngine._consume_turn(eng, coder, 3)
    assert [c[0] for c in calls] == ['prefetch', 'evict']


@pytest.mark.blackbox_exempt('JWB: private _cache_ttl seeding forces TTL-expired cache deterministically; admitted list and public discover call_count asserted')
def test_prefetch_defaults_spam_veto_and_incremental_refresh(tmp_path, monkeypatch):
    assert SKILL_CACHE_PREFETCH_TOP_K == 3
    assert SKILL_CACHE_PREFETCH_MIN_SCORE > 0.0
    assert SKILL_CACHE_PREFETCH_SPAM_HINTS_MIN >= 20

    root = tmp_path / 'skills'
    _write_skill(root, 'zebra-good', 'zebra quantum solver', 'zebra quantum')
    _write_skill(root, 'zebra-spam', 'zebra quantum spammer', 'zebra quantum')
    m = _make_mgr(tmp_path, monkeypatch)
    m._cache_ttl = 0.0
    m.pool = SimpleNamespace(llm_cfg={'skill_cache_active_enabled': True, 'skill_cache_commit_enabled': True})
    for nm, hints in (('zebra-good', 2), ('zebra-spam', SKILL_CACHE_PREFETCH_SPAM_HINTS_MIN)):
        ent = _default_metrics_entry('inactive')
        ent['inactive_reason'] = REASON_CACHE
        ent['hints'] = hints
        ent['agent_selected_loads'] = 0
        m._metrics[nm] = ent
        m._disabled_names.add(nm)
    m.discover([root])

    with patch.object(m, 'discover', wraps=m.discover) as spy_discover:
        admitted = m.prefetch_for_task('zebra quantum', commit=True)
    assert admitted == ['zebra-good']
    assert spy_discover.call_count == 0
