"""Regression tests for BUG_0652: project-specificity validator warning,
cold-skill archival to INACTIVE/, advisor last_load_turn refresh, and defaults."""

import os
import time
from types import SimpleNamespace

from agent_cascade.settings import SKILL_ADVISOR_MAX_CANDIDATES, SKILL_CONVERSION_METRIC
from agent_cascade.skills.manager import SkillManager, _default_metrics_entry
from agent_cascade.skills.validator import validate_skill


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
