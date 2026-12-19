"""Regression tests for BUG_0653: deliberate action rate, aged_out_* separation,
and structured skill_evolution telemetry events."""

import json
from types import SimpleNamespace

from agent_cascade.api_server import (
    _build_skill_action_table,
    _build_skill_evolution_aggregate,
    _build_skill_evolution_table,
    _empty_skill_evolution_slice,
)
from agent_cascade.skills.manager import SkillManager, _default_metrics_entry
from agent_cascade.telemetry import TelemetryCollector
from agent_cascade.tools.custom.propose_skill import ProposeSkill


def test_action_table_exposes_deliberate_action_rate():
    metrics = {
        'self-augmentation': {'hints': 50, 'total_loads': 999, 'agent_selected_loads': 1},
        'real-sk': {'hints': 20, 'total_loads': 10, 'agent_selected_loads': 2},
        'zero-hint': {'hints': 0, 'total_loads': 3, 'agent_selected_loads': 3},
    }
    rows = _build_skill_action_table(metrics)
    by = {r['skill']: r for r in rows}
    assert 'self-augmentation' not in by
    assert by['real-sk']['action_rate'] == 0.5
    assert by['real-sk']['agent_selected_loads'] == 2
    assert by['real-sk']['deliberate_action_rate'] == 0.1
    assert by['zero-hint']['deliberate_action_rate'] is None


def test_evolution_aggregate_separates_aged_out_from_acceptance_rate():
    metrics = {
        'sk-a': {'updates': 2, 'promotions': 1, 'discards': 1,
                 'aged_out_promotions': 3, 'aged_out_discards': 2,
                 'transitions': 7, 'status': 'active'},
    }
    table = _build_skill_evolution_table(metrics)
    agg = _build_skill_evolution_aggregate(table)
    assert agg['promotions'] == 1
    assert agg['discards'] == 1
    assert agg['aged_out_promotions'] == 3
    assert agg['aged_out_discards'] == 2
    assert agg['acceptance_rate'] == 0.5

    empty = _empty_skill_evolution_slice()['aggregate']
    assert empty['aged_out_promotions'] == 0
    assert empty['aged_out_discards'] == 0


def test_propose_skill_emits_skill_evolution_events(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    tel = TelemetryCollector(log_dir=str(tmp_path / 'tel'), instance_id='evo_test')
    try:
        m = SkillManager()
        m._metrics['sk-evo'] = _default_metrics_entry('active')
        m._skills_registry['sk-evo'] = {
            'name': 'sk-evo',
            'version': '1.0.0',
            '_parsed_data': {'frontmatter': {'name': 'sk-evo'}, 'body': 'b' * 120},
        }
        pool = SimpleNamespace(skill_manager=m, telemetry=tel, instances={})
        tool = ProposeSkill(agent_pool=pool)
        out = tool.call(json.dumps({'name': 'sk-evo', 'outcome': 'redundant'}), agent_instance_name='coder1')
        assert '4.0/10' in out

        tel.record_skill_evolution_event('auto_skill_triggered', instance_name='coder1')
        events = [e for e in tel.get_recent_events(20) if e.get('type') == 'skill_evolution']
        assert len(events) == 2
        rate_ev = next(e for e in events if e['event_kind'] == 'propose_rate')
        assert rate_ev['skill'] == 'sk-evo'
        assert rate_ev['rating'] == 4.0
        assert rate_ev['outcome'] == 'redundant'
        assert rate_ev['instance'] == 'coder1'
    finally:
        tel.close()
