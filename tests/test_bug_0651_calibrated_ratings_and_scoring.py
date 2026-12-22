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


# ── BUG_0685: propose_skill retire mode (coercion guards + approval-rejection) ──


def _retire_pool(m, calls, approved=True, reason='approved'):
    """Pool exposing skill_manager + an operation_manager that records approve/reject calls."""
    def _approve(**kw):
        calls.append(kw)
        return (approved, reason)
    return SimpleNamespace(
        skill_manager=m,
        instances={},
        telemetry=None,
        operation_manager=SimpleNamespace(request_user_approval=_approve),
    )


def _retire_manager_with_skill(tmp_path, monkeypatch, name='retire-me'):
    """Bare hermetic manager with `name` registered (existence guards pass without a disk scan)."""
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    m = SkillManager()
    m._skills_registry[name] = {
        'name': name, 'version': '1.0.0',
        '_parsed_data': {'frontmatter': {'name': name}, 'body': 'b' * 120},
    }
    return m, name


def test_reflection_prompt_gains_retire_guidance():
    """Plan §4 #9: guidance present AND the four rating keys keep the coupling assertion green."""
    for key in SKILL_OUTCOME_RATINGS:
        assert key in AUTO_SKILL_REFLECTION_PROMPT
    assert '"retire"' in AUTO_SKILL_REFLECTION_PROMPT
    # 'retire' is a mode, not a rating alias — it must NOT join the rating-key coupling.
    assert 'retire' not in SKILL_OUTCOME_RATINGS


def test_retire_requires_justification_no_approval_call(tmp_path, monkeypatch):
    """Plan §4 #1: retire + no justification → ERROR, and the security guard is never called."""
    m, name = _retire_manager_with_skill(tmp_path, monkeypatch)
    calls = []
    tool = ProposeSkill(agent_pool=_retire_pool(m, calls))
    out = tool.call(json.dumps({'name': name, 'outcome': 'retire'}))
    assert out.startswith('ERROR:')
    assert 'justification' in out
    assert calls == []


def test_retire_rejects_content_and_rating(tmp_path, monkeypatch):
    """Plan §4 #2: retire + skill_content → ERROR; retire + explicit rating → ERROR; no approval."""
    m, name = _retire_manager_with_skill(tmp_path, monkeypatch)
    calls = []
    tool = ProposeSkill(agent_pool=_retire_pool(m, calls))

    out_content = tool.call(json.dumps(
        {'name': name, 'outcome': 'retire', 'justification': 'why', 'skill_content': 'x' * 40}))
    assert out_content.startswith('ERROR:')
    assert 'skill_content' in out_content

    out_rating = tool.call(json.dumps(
        {'name': name, 'outcome': 'retire', 'justification': 'why', 'rating': 5.0}))
    assert out_rating.startswith('ERROR:')
    assert 'rating' in out_rating
    assert calls == []


def test_retire_unknown_skill_no_approval_call(tmp_path, monkeypatch):
    """Plan §4 #3: retire of an unknown skill → ERROR before the existence guard reaches approval."""
    m, _ = _retire_manager_with_skill(tmp_path, monkeypatch)
    calls = []
    tool = ProposeSkill(agent_pool=_retire_pool(m, calls))
    out = tool.call(json.dumps({'name': 'ghost-skill', 'outcome': 'retire', 'justification': 'why'}))
    assert out.startswith('ERROR:')
    assert 'unknown skill' in out
    assert calls == []


def test_retire_rejected_leaves_no_side_effects(tmp_path, monkeypatch):
    """Plan §4 #4: approval rejected → REJECTED, skill still active (no status flip, no move)."""
    m, name = _retire_manager_with_skill(tmp_path, monkeypatch)
    calls = []
    pool = _retire_pool(m, calls, approved=False, reason='not destructive enough')
    tool = ProposeSkill(agent_pool=pool)
    out = tool.call(json.dumps({'name': name, 'outcome': 'retire', 'justification': 'why'}))
    assert out.startswith('REJECTED:')
    # Guard WAS called (correct tool_name), but the skill was never archived/disabled.
    assert calls and calls[0]['tool_name'] == 'propose_skill'
    assert name in m._skills_registry
    assert m.is_skill_disabled(name) is False


def test_retire_approved_returns_archive_msg_and_records_telemetry():
    """Review finding 2: the approved path must reach archive_skill and fire propose_retire.

    Uses a stub skill_manager (existence-guard satisfied via get_skill_metadata) so this
    exercises the tool's wiring + telemetry branch, not the disk move (covered in 0652).
    """
    events = []

    class _Tel:
        def record_skill_evolution_event(self, kind, **kw):
            events.append((kind, kw))

    class _Mgr:
        def get_skill_metadata(self, name):
            return {'version': '1.0.0'}

        def get_installed_version(self, name):
            return None

        def archive_skill(self, name):
            return (True, f"retired {name}")

    pool = SimpleNamespace(
        skill_manager=_Mgr(),
        instances={},
        telemetry=_Tel(),
        operation_manager=SimpleNamespace(request_user_approval=lambda **kw: (True, 'approved')),
    )
    tool = ProposeSkill(agent_pool=pool)
    out = tool.call(json.dumps({'name': 'harmful', 'outcome': 'retire', 'justification': 'misled me'}))
    # The tool returns archive_skill's message verbatim.
    assert out == 'retired harmful'
    # Exactly one propose_retire event with the right fields.
    assert len(events) == 1 and events[0][0] == 'propose_retire'
    kw = events[0][1]
    assert kw['skill_name'] == 'harmful' and kw['outcome'] == 'retire'
