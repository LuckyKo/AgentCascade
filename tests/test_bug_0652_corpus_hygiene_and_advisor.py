"""Regression tests for BUG_0652: project-specificity validator warning,
cold-skill archival to INACTIVE/, advisor last_load_turn refresh, and defaults."""

import os
import time

import pytest
from pathlib import Path
from types import SimpleNamespace

from agent_cascade.settings import SKILL_ADVISOR_MAX_CANDIDATES, SKILL_CONVERSION_METRIC
from agent_cascade.skills.manager import SkillManager, _default_metrics_entry, REASON_MANUAL
from agent_cascade.skills.validator import validate_skill
from agent_cascade.tools.custom.propose_skill import ProposeSkill


def test_phase5_defaults():
    assert SKILL_CONVERSION_METRIC is True
    assert SKILL_ADVISOR_MAX_CANDIDATES == 12


def test_validator_warns_on_project_or_ticket_specific_name():
    body = '## Goal\nProcedure body ' + ('word ' * 30)
    md = (
        '---\nname: ac-bug0407-weird-fix\n'
        'description: "Specific workaround for one ticket in AC repo"\n'
        'triggers:\n  - "bug0407"\n---\n\n' + body
    )
    passed, warnings = validate_skill(md, 'ac-bug0407-weird-fix', set(), check_injection=False)
    assert passed is True
    assert any('project- or ticket-specific' in w for w in warnings), warnings

    gen_md = (
        '---\nname: retry-backoff-diagnostics\n'
        'description: "General diagnostics for exponential retry backoff"\n'
        'triggers:\n  - "backoff"\n---\n\n' + body
    )
    passed2, warnings2 = validate_skill(gen_md, 'retry-backoff-diagnostics', set(), check_injection=False)
    assert passed2 is True
    assert not any('project- or ticket-specific' in w for w in warnings2)


def test_advisor_refresh_load_turn_does_not_inflate_agent_selected_loads(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    m = SkillManager()
    m._global_activity_turns = 42
    m._metrics['adv-sk'] = _default_metrics_entry('active')
    m._skills_registry['adv-sk'] = {
        'name': 'adv-sk',
        'version': '1.0.0',
        '_parsed_data': {'frontmatter': {'name': 'adv-sk'}, 'body': 'advisor body'},
    }
    body = m.load_full_instructions('adv-sk', refresh_load_turn=True)
    assert body == 'advisor body'
    ent = m.get_metrics('adv-sk')
    assert ent['total_loads'] == 1
    assert ent['agent_selected_loads'] == 0
    assert ent['last_load_turn'] == 42


def test_archive_cold_skills_dry_run_and_reversible_move(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    m = SkillManager()
    prod = tmp_path / 'skills'
    m._production_skills_dir = prod
    m._candidates_dir = tmp_path / 'candidates'
    old_ts = time.time() - 40 * 86400

    for nm in ('cold-unused', 'cold-spam', 'cold-used', 'skill-creator', 'cand-pending', 'fresh-unused'):
        d = prod / nm
        d.mkdir(parents=True, exist_ok=True)
        f = d / 'SKILL.md'
        f.write_text(f'---\nname: {nm}\ndescription: "desc for {nm} skill"\ntriggers:\n  - "{nm}"\n---\n\n' + ('x' * 120),
                     encoding='utf-8')
        if nm != 'fresh-unused':
            os.utime(f, (old_ts, old_ts))

    m._metrics['cold-used'] = _default_metrics_entry('active')
    m._metrics['cold-used']['total_loads'] = 3
    m._metrics['cold-spam'] = _default_metrics_entry('active')
    m._metrics['cold-spam']['hints'] = 30
    m._metrics['cold-spam']['agent_selected_loads'] = 0
    m._skills_registry['cand-pending'] = {'name': 'cand-pending', '_priority': 4}

    would = m.archive_cold_skills(cold_days=30, dry_run=True)
    assert set(would) == {'cold-unused', 'cold-spam'}
    assert (prod / 'cold-unused' / 'SKILL.md').exists()

    moved = m.archive_cold_skills(cold_days=30, dry_run=False)
    assert set(moved) == {'cold-unused', 'cold-spam'}
    assert (prod / 'INACTIVE' / 'cold-unused' / 'SKILL.md').exists()
    assert (prod / 'INACTIVE' / 'cold-spam' / 'SKILL.md').exists()
    assert (prod / 'cold-used' / 'SKILL.md').exists()
    assert (prod / 'skill-creator' / 'SKILL.md').exists()
    assert (prod / 'cand-pending' / 'SKILL.md').exists()
    assert (prod / 'fresh-unused' / 'SKILL.md').exists()
    # Disabled/0 returns empty no-op.
    assert m.archive_cold_skills(cold_days=0) == []


# ── BUG_0685: SkillManager.archive_skill / _move_to_inactive ──


def _prod_manager(tmp_path, monkeypatch):
    """Bare hermetic manager whose production root is a fresh tmp tree."""
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    m = SkillManager()
    m._production_skills_dir = tmp_path / 'skills'
    m._candidates_dir = tmp_path / 'candidates'
    m._production_skills_dir.mkdir(parents=True, exist_ok=True)
    return m


def _seed_skill(m, name, *, registered=True):
    """Materialize ``name`` under the production root and register it."""
    d = m._production_skills_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: "desc for {name}"\nversion: "1.0.0"\n'
        f'triggers:\n  - "{name}"\n---\n\n' + ('x' * 120), encoding='utf-8')
    if registered:
        m._skills_registry[name] = {
            'name': name, 'version': '1.0.0',
            'file_path': str(d / 'SKILL.md'),
            '_parsed_data': {'frontmatter': {'name': name}, 'body': 'x' * 120},
        }


@pytest.mark.blackbox_exempt('JWB: _servable_skill_names/_skills_registry drop has no public servability accessor; filesystem, is_skill_disabled and archive return asserted')
def test_archive_skill_moving_production_root_skill(tmp_path, monkeypatch):
    """Plan §4 #5: production-root skill → moved to INACTIVE/, status inactive + manual_disabled.

    After the move the skill is no longer servable (INACTIVE/ is two levels deep, outside the
    one-level discovery scan), which is exactly why load_skill can no longer resolve it.
    """
    m = _prod_manager(tmp_path, monkeypatch)
    _seed_skill(m, 'retire-me')
    # _skill_paths is empty on a bare manager; point it at the production root so
    # _servable_skill_names() actually reflects on-disk servability (and can fail).
    monkeypatch.setattr(m, '_skill_paths', [m._production_skills_dir])
    assert 'retire-me' in m._servable_skill_names()  # sanity: visible before the move
    ok, msg = m.archive_skill('retire-me')
    assert ok, msg
    assert 'archived in INACTIVE/' in msg and 'manual_disabled' in msg
    assert (m._production_skills_dir / 'INACTIVE' / 'retire-me' / 'SKILL.md').exists()
    assert not (m._production_skills_dir / 'retire-me').exists()
    assert m.is_skill_disabled('retire-me')
    with m._metrics_lock:
        assert m._metrics['retire-me']['status'] == 'inactive'
        assert m._metrics['retire-me']['inactive_reason'] == REASON_MANUAL
    # Dropped from the registry AND no longer servable (load_skill's backing-file lookup fails).
    assert 'retire-me' not in {k for k in m._skills_registry if k.lower() == 'retire-me'}
    assert 'retire-me' not in m._servable_skill_names()


def test_archive_skill_refuses_protected_skill(tmp_path, monkeypatch):
    """Plan §4 #6: an always-protected meta-skill is refused and left untouched."""
    m = _prod_manager(tmp_path, monkeypatch)
    _seed_skill(m, 'skill-creator')
    ok, msg = m.archive_skill('skill-creator')
    assert not ok
    assert 'always-protected' in msg
    assert (tmp_path / 'skills' / 'skill-creator' / 'SKILL.md').exists()
    assert not (tmp_path / 'skills' / 'INACTIVE').exists()
    assert not m.is_skill_disabled('skill-creator')


def test_archive_skill_non_production_location_is_disable_only(tmp_path, monkeypatch):
    """Plan §4 #7: a skill NOT under the production root is soft-disabled, file stays put."""
    m = _prod_manager(tmp_path, monkeypatch)
    # Registered, but the backing dir lives OUTSIDE the production root.
    m._skills_registry['tiered'] = {
        'name': 'tiered', 'version': '1.0.0',
        '_parsed_data': {'frontmatter': {'name': 'tiered'}, 'body': 'x' * 120},
    }
    ok, msg = m.archive_skill('tiered')
    assert ok, msg
    assert 'disabled' in msg and 'non-production location' in msg
    assert not (tmp_path / 'skills' / 'INACTIVE').exists()
    assert m.get_metrics('tiered')['inactive_reason'] == REASON_MANUAL


@pytest.mark.blackbox_exempt('JWB: private _move_to_inactive helper; only public caller is archive_skill, already covered')
def test_move_to_inactive_existing_destination_is_noop(tmp_path, monkeypatch):
    """Plan §4 #8: _move_to_inactive is a safe no-op when the destination already exists."""
    m = _prod_manager(tmp_path, monkeypatch)
    _seed_skill(m, 'dup')
    dst = m._production_skills_dir / 'INACTIVE' / 'dup'
    dst.mkdir(parents=True)
    (dst / 'SKILL.md').write_text('existing', encoding='utf-8')
    assert m._move_to_inactive(m._production_skills_dir / 'dup') is False
    # Source dir still in place; nothing was clobbered.
    assert (m._production_skills_dir / 'dup' / 'SKILL.md').exists()
    assert (dst / 'SKILL.md').read_text(encoding='utf-8') == 'existing'
