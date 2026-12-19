"""Regression tests for BUG_0650: Gate B expiry never promotes losing candidates,
separates aged_out_* counters, and prevents inactive equal-version collisions."""

import json
import os
import time
from types import SimpleNamespace

from agent_cascade.skills.manager import SkillManager, _PRIORITY_SYSTEM
from agent_cascade.tools.custom.propose_skill import ProposeSkill


def _make_mgr(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    m = SkillManager()
    m._candidates_dir = tmp_path / 'candidates'
    m._production_skills_dir = tmp_path / 'skills'
    m._pending_dir = tmp_path / 'pending'
    m._cache_ttl = 0.0
    return m


def _skill_md(name: str, version: str, body_marker: str) -> str:
    return (
        f'---\nname: {name}\ndescription: "Test skill for candidate gate verification"\n'
        f'version: "{version}"\ntriggers:\n  - "gate"\n  - "candidate"\n---\n\n'
        f'## Goal\n{body_marker} ' + ('details ' * 25) + '\n'
    )


def _seed_incumbent_and_candidate(m, name: str, prod_ver: str, cand_ver: str, age_days: float = 15.0):
    prod_dir = m._production_skills_dir / name
    prod_dir.mkdir(parents=True, exist_ok=True)
    (prod_dir / 'SKILL.md').write_text(_skill_md(name, prod_ver, 'INCUMBENT_BODY'), encoding='utf-8')
    m.discover([m._production_skills_dir])
    ok, errs = m.register_skill_from_content(_skill_md(name, cand_ver, 'CANDIDATE_BODY'))
    assert ok, errs
    cand_file = m._candidates_dir / name / 'SKILL.md'
    old = time.time() - age_days * 86400
    os.utime(cand_file, (old, old))
    return cand_file


def test_aged_out_losing_candidate_is_discarded_not_promoted(tmp_path, monkeypatch):
    m = _make_mgr(tmp_path, monkeypatch)
    name = 'losing-aged'
    _seed_incumbent_and_candidate(m, name, '1.0.0', '1.0.1')
    with m._metrics_lock:
        m._metrics[name]['ratings_by_version']['1.0.0'] = {'count': 3, 'sum': 26.0, 'latest': 8.5}  # 8.67
        m._metrics[name]['ratings_by_version']['1.0.1'] = {'count': 3, 'sum': 21.0, 'latest': 7.0}  # 7.00

    m.evaluate_candidates(refresh=False)

    assert not (m._candidates_dir / name).exists()
    on_disk = (m._production_skills_dir / name / 'SKILL.md').read_text(encoding='utf-8')
    assert 'INCUMBENT_BODY' in on_disk
    assert m._skills_registry[name]['_priority'] == _PRIORITY_SYSTEM
    assert m._skills_registry[name]['version'] == '1.0.0'
    ent = m.get_metrics(name)
    assert ent.get('aged_out_discards', 0) == 1
    assert ent.get('promotions', 0) == 0
    assert ent.get('discards', 0) == 0


def test_aged_out_unrated_honors_expiry_policy(tmp_path, monkeypatch):
    m = _make_mgr(tmp_path, monkeypatch)
    name_d = 'unrated-discard'
    _seed_incumbent_and_candidate(m, name_d, '1.0.0', '1.0.1')
    monkeypatch.setattr('agent_cascade.skills.manager.CANDIDATE_EXPIRY_POLICY', 'discard')

    m.evaluate_candidates(refresh=False)

    assert 'INCUMBENT_BODY' in (m._production_skills_dir / name_d / 'SKILL.md').read_text(encoding='utf-8')
    ent_d = m.get_metrics(name_d)
    assert ent_d.get('aged_out_discards', 0) == 1
    assert ent_d.get('aged_out_promotions', 0) == 0

    name_p = 'unrated-promote'
    _seed_incumbent_and_candidate(m, name_p, '1.0.0', '1.0.1')
    monkeypatch.setattr('agent_cascade.skills.manager.CANDIDATE_EXPIRY_POLICY', 'promote')

    m.evaluate_candidates(refresh=False)

    assert 'CANDIDATE_BODY' in (m._production_skills_dir / name_p / 'SKILL.md').read_text(encoding='utf-8')
    ent_p = m.get_metrics(name_p)
    assert ent_p.get('aged_out_promotions', 0) == 1
    assert ent_p.get('promotions', 0) == 0


def test_inactive_reproposal_equal_version_bumps_patch(tmp_path, monkeypatch):
    m = _make_mgr(tmp_path, monkeypatch)
    name = 'inactive-eq-ver'
    prod_dir = m._production_skills_dir / name
    prod_dir.mkdir(parents=True, exist_ok=True)
    (prod_dir / 'SKILL.md').write_text(_skill_md(name, '1.0.0', 'OLD_BODY'), encoding='utf-8')
    m.discover([m._production_skills_dir])
    assert m.disable_skill(name)[0]
    with m._write_lock:
        m._skills_registry.pop(name, None)
    m._rebuild_index()

    pool = SimpleNamespace(
        skill_manager=m,
        operation_manager=SimpleNamespace(request_user_approval=lambda **kw: (True, 'ok')),
        instances={},
    )
    tool = ProposeSkill(agent_pool=pool)
    out = tool.call(json.dumps({
        'name': name,
        'skill_content': _skill_md(name, '1.0.0', 'NEW_BODY'),
        'justification': 'Refresh inactive skill at same declared version',
    }))
    assert 'v1.0.1' in out, out
    assert m.get_skill_metadata(name)['version'] == '1.0.1'
