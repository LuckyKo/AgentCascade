"""Regression tests for BUG_0651: anchored reflection outcome rubric and
hint non-conversion CLASS_USELESS rule."""

import json
from types import SimpleNamespace

from agent_cascade.prompts.dna import AUTO_SKILL_REFLECTION_PROMPT
from agent_cascade.settings import SKILL_HINT_USELESS_MIN, SKILL_OUTCOME_RATINGS
from agent_cascade.skills.manager import SkillManager
from agent_cascade.skills.scoring import CLASS_PROTECTED, CLASS_UNPROVEN, CLASS_USELESS, skill_classify
from agent_cascade.tools.custom.propose_skill import ProposeSkill


def test_reflection_prompt_uses_anchored_outcomes_and_bans_skipping():
    for key in SKILL_OUTCOME_RATINGS:
        assert key in AUTO_SKILL_REFLECTION_PROMPT
    assert 'Do NOT skip redundant' in AUTO_SKILL_REFLECTION_PROMPT
    assert 'barely needed / ignored it → no rating / skip' not in AUTO_SKILL_REFLECTION_PROMPT


def test_propose_skill_maps_outcome_to_anchored_rating(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    m = SkillManager()
    m._skills_registry['sk-out'] = {
        'name': 'sk-out',
        'version': '1.0.0',
        '_parsed_data': {'frontmatter': {'name': 'sk-out'}, 'body': 'b' * 120},
    }
    pool = SimpleNamespace(skill_manager=m, instances={})
    tool = ProposeSkill(agent_pool=pool)

    out_red = tool.call(json.dumps({'name': 'sk-out', 'outcome': 'redundant'}))
    assert str(SKILL_OUTCOME_RATINGS['redundant']) in out_red
    assert m.get_rating_average('sk-out') == SKILL_OUTCOME_RATINGS['redundant']

    out_bad = tool.call(json.dumps({'name': 'sk-out', 'outcome': 'harmful'}))
    assert str(SKILL_OUTCOME_RATINGS['harmful']) in out_bad

    out_inv = tool.call(json.dumps({'name': 'sk-out', 'outcome': 'bogus'}))
    assert out_inv.startswith('ERROR: Invalid outcome')

    # Explicit numeric rating wins over outcome when both are passed.
    out_num = tool.call(json.dumps({'name': 'sk-out', 'outcome': 'harmful', 'rating': 9.0}))
    assert '9.0/10' in out_num


def test_skill_classify_marks_high_hint_zero_deliberate_load_as_useless():
    assert SKILL_HINT_USELESS_MIN > 0
    # Past fair window with repeated hints and 0 deliberate loads -> CLASS_USELESS even if low rating count.
    assert skill_classify(
        1, 8.0, 100,
        hints=SKILL_HINT_USELESS_MIN,
        agent_selected_loads=0,
        hint_useless_min=SKILL_HINT_USELESS_MIN,
    ) == CLASS_USELESS
    # Deliberate load protects from non-conversion rule -> stays UNPROVEN (n=1, qhat>5.5).
    assert skill_classify(
        1, 9.0, 100,
        hints=SKILL_HINT_USELESS_MIN,
        agent_selected_loads=1,
        hint_useless_min=SKILL_HINT_USELESS_MIN,
    ) == CLASS_UNPROVEN
    # Inside fair window -> still PROTECTED.
    assert skill_classify(
        0, None, 5,
        hints=SKILL_HINT_USELESS_MIN,
        agent_selected_loads=0,
        hint_useless_min=SKILL_HINT_USELESS_MIN,
    ) == CLASS_PROTECTED
