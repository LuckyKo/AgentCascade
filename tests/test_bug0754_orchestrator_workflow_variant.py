"""Orchestrator workflow variant at the system-prompt mint point.

Covers: ultra content preservation, NONE-mode exemption, auto/ultra selection,
restore normalization, residency immunity, cap survival, non-orchestrator
isolation, explicit-skills bypass, and the per-agent delegator toggle.
"""

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.engine.system_prompt import (
    _resolve_instance_skill_bodies,
    _select_orchestrator_workflow_variant,
    build_instance_system_prompt,
)
from agent_cascade.llm.schema import Message, SYSTEM

ROOT = Path(__file__).resolve().parents[1]
ULTRA_PATH = ROOT / 'agents' / 'global' / 'skills' / 'orchestrator-workflow-ultra' / 'SKILL.md'
AUTO_PATH = ROOT / 'agents' / 'global' / 'skills' / 'orchestrator-workflow-auto' / 'SKILL.md'
HIGH_PATH = ROOT / 'agents' / 'global' / 'skills' / 'orchestrator-workflow-high' / 'SKILL.md'
MEDIUM_PATH = ROOT / 'agents' / 'global' / 'skills' / 'orchestrator-workflow-medium' / 'SKILL.md'
LOW_PATH = ROOT / 'agents' / 'global' / 'skills' / 'orchestrator-workflow-low' / 'SKILL.md'
NOTCH_PATHS = {
    'low': LOW_PATH,
    'medium': MEDIUM_PATH,
    'high': HIGH_PATH,
    'ultra': ULTRA_PATH,
}
SOUL_PATH = ROOT / 'agents' / 'orchestrator_soul.md'

# Authoritative-reword pin: the ultra skill body must
# equal this exactly; any mid-body deletion or alteration fails.
_EXPECTED_WORKFLOW_BLOCK = "## Workflow\nCurrent setting: ULTRA effort. You must follow the following workflow — no exceptions, no improvisation. Deviate only when the user explicitly overrides it, and if you do, say so in your report.\n\nInvariants — never break them:\n1. Commit ONLY on explicit PASS from the reviewer. No PASS, no commit.\n2. If the task is high-risk, demand TWO independent reviews by TWO different reviewer instances: the second is a NEW instance, gives a first look at the committed diff, and has disjoint scope from the first.\n3. Never drop the quality bar: no dead code, single source of truth, DRY, house-style.\n\n1. DIG: Delegate a researcher to investigate and write a plan; review it to PASS. Put the quality bar (no dead code, single source of truth, DRY, house-style) in the plan's acceptance criteria. Call it with adequate planning skill. Moderate-or-higher blast-radius implementations get a polish pass on the plan before build. Do not build on an unreviewed plan.\n2. BUILD: Implement, then review; commit only on explicit PASS from the reviewer.\n3. POLISH:\n   - Contained / Moderate: Use ONE combined reviewer (correctness + code-quality in a single pass); re-review until clean PASS. No separate polish phase.\n   - High-risk: Demand TWO independent reviews by TWO different reviewer instances.\n     1. BUILD review — correctness, plan conformance, edge cases, test quality.\n     2. POLISH review — use a NEW instance, framed as a first look at the committed diff; scope disjoint (quality, bloat, duplication, house-style, root-cause vs symptom). Add an optimization-expert pass if there are performance-sensitive sections.\n     Fix every finding; re-review until clean PASS. Then commit.\n\nCommit ONLY on an explicit reviewer PASS. No PASS, no commit.\n"

def _skill_body(path):
    text = path.read_text(encoding='utf-8')
    parts = text.split('---\n', 2)
    assert len(parts) == 3, f'{path} missing frontmatter'
    return parts[2].lstrip('\n')


class _SkillManager:
    def __init__(self, bodies=None):
        self.bodies = bodies or {}
        self.calls = []

    def load_full_instructions(self, name, count_load=True, **kwargs):
        self.calls.append((name, count_load))
        if name in self.bodies:
            return self.bodies[name]
        return f'{name} body'


def _pool(mode='AUTO', auto_effort=False, effort='ultra', wf=None, bodies=None):
    if wf is None:
        wf = {}
    return SimpleNamespace(
        skill_manager=_SkillManager(bodies),
        settings=SimpleNamespace(
            default_load_skill_mode=mode,
            auto_effort_enabled=auto_effort,
            effort_level=effort,
        ),
        get_ui_delegator_workflow_enabled=lambda cls: wf.get(cls, str(cls or '').lower() == 'orchestrator'),
    )


def _inst(cls='orchestrator', loaded=None, conv=None, resident=None):
    inst = SimpleNamespace(agent_class=cls)
    if loaded is not None:
        inst._loaded_skill_names = list(loaded)
    if resident is not None:
        inst._resident_skill_names = set(resident)
    inst.conversation = conv or []
    return inst


def _names(pairs):
    return [n for n, _ in pairs]


# ── Content preservation ─────────────────────────────────────────────────────

def test_ultra_skill_is_workflow_only_and_soul_keeps_identity_sections():
    # Full-block pin: any mid-body deletion or alteration in the ultra
    # SKILL.md fails here, not just a sampled representative line.
    assert _skill_body(ULTRA_PATH) == _EXPECTED_WORKFLOW_BLOCK
    assert _EXPECTED_WORKFLOW_BLOCK.startswith('## Workflow\n')
    soul = SOUL_PATH.read_text(encoding='utf-8')
    # Identity sections live in the soul; only Workflow is notch-dependent.
    for heading in ('## Core Principles', '## Calibrate to Blast Radius',
                    '## Verification'):
        assert heading in soul, f'soul missing identity section: {heading}'
    assert '## Workflow' not in soul
    assert _EXPECTED_WORKFLOW_BLOCK not in soul
    assert '## Who You Are' in soul and '## How You Communicate' in soul


def test_auto_skill_is_elastic_and_keeps_quality_bar():
    auto = _skill_body(AUTO_PATH)
    assert 'elastic' in auto.lower()
    assert 'quality bar never drops' in auto
    assert 'TWO independent reviews' in auto
    assert '## Core Principles' not in auto and '## Verification' not in auto


def _notch_body(notch):
    return _skill_body(NOTCH_PATHS[notch])


def test_all_notch_variants_are_workflow_only():
    for notch in ('low', 'medium', 'high', 'ultra'):
        body = _notch_body(notch)
        assert body.startswith('## Workflow'), notch
        for step in ('1. DIG:', '2. BUILD:', '3. POLISH:'):
            assert step in body, f'{notch} missing {step}'
        for heading in ('## Core Principles', '## Calibrate to Blast Radius',
                        '## Verification'):
            assert heading not in body, f'{notch} leaked identity section: {heading}'
        flat = body.replace('\n   ', ' ')
        if notch == 'medium':
            assert 'then self review.' in flat, notch
            assert 're-review until clean PASS. Then commit.' in flat, notch
        else:
            assert 'commit only on explicit PASS' in flat, notch


def test_review_strictness_progression_across_notches():
    high, medium, low = _notch_body('high'), _notch_body('medium'), _notch_body('low')
    # High-risk two-reviewer rule is unconditional in every notch.
    for body in (high, medium, low, _skill_body(ULTRA_PATH)):
        flat = body.replace('\n   ', ' ').replace('\n  ', ' ')
        assert 'TWO independent reviews' in flat
        assert 'NEW instance' in flat
    # Default is one combined reviewer in low and medium; low is self plan+build.
    assert 'ONE combined reviewer' in medium
    assert 'ONE combined reviewer' in low.replace('\n   ', ' ')
    assert 'Review lighter' in low
    assert 'Check the work before shipping' in low
    assert 'Write the plan yourself' in low
    assert 'Implement it yourself' in low
    assert 'delegate ONLY review + polish' in low.replace('\n   ', ' ')
    assert 'Delegate plan AND build to a coder' in medium
    assert 'DIG/plan before building' in medium.replace('\n   ', ' ')


def test_restored_high_risk_and_low_tokens_pinned():
    for notch in ('low', 'medium', 'high', 'ultra'):
        assert 'TWO independent reviews by TWO different reviewer instances' \
            in _notch_body(notch).replace('\n   ', ' ').replace('\n  ', ' ')
    low = _notch_body('low').replace('\n   ', ' ')
    assert 'Write the plan yourself (no researcher delegation)' in low
    assert 'Implement it yourself. Run the affected tests yourself.' in low
    assert 'delegate ONLY review + polish' in low
    assert 'Moderate+ only' not in low
    assert 'Contained: no separate plan' not in low
    assert 'Do contained work yourself' not in low


def test_high_is_near_ultra_except_plan_polish_trim():
    high, ultra = _notch_body('high'), _skill_body(ULTRA_PATH)
    assert 'Moderate-or-higher' in ultra
    assert 'Moderate-or-higher' not in high
    assert 'High-risk implementations get a polish pass' in high
    assert 'review it to PASS' in high
    assert 'commit only on explicit PASS' in high
    assert 'TWO independent reviews' in high
    assert len(high) > len(ultra) * 0.8


def test_medium_single_combined_reviewer_default():
    medium = _notch_body('medium').replace('\n   ', ' ')
    assert 'Delegate plan AND build to a coder in one delegation' in medium
    assert 'Call it with adequate planning+building skills.' in medium
    assert 'DIG/plan before building: investigate, write a plan, review it to PASS internally' in medium
    assert 'ONE combined reviewer (correctness + code-quality in a single pass)' in medium
    assert 'delegate review + polish in one' in medium
    assert 'TWO independent reviews' in medium
    assert 'then self review.' in medium
    assert 're-review until clean PASS. Then commit.' in medium


def test_low_is_most_concise_and_lighter_never_skips():
    bodies = {notch: _notch_body(notch) for notch in ('low', 'medium', 'high')}
    assert len(bodies['low']) < len(bodies['medium']) < len(bodies['high'])
    low = bodies['low'].replace('\n   ', ' ')
    assert 'Review lighter, never skip' in low
    assert 'quality bar never drops' in low
    assert 'Check the work before shipping' in low
    assert 'Write the plan yourself' in low
    assert 'Implement it yourself' in low
    assert 'Run the affected tests yourself' in low
    assert 'delegate ONLY review + polish' in low


# ── Selection ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('effort', ['low', 'medium', 'high', 'ultra'])
def test_each_notch_resolves_to_its_variant(effort):
    assert _select_orchestrator_workflow_variant(
        _pool(auto_effort=False, effort=effort), _inst()) == f'orchestrator-workflow-{effort}'


def test_instance_override_wins_over_pool_dial():
    inst = _inst()
    inst.effort_level_override = 'low'
    assert _select_orchestrator_workflow_variant(
        _pool(auto_effort=False, effort='ultra'), inst) == 'orchestrator-workflow-low'


def test_auto_effort_resolves_to_auto_regardless_of_notch():
    assert _select_orchestrator_workflow_variant(
        _pool(auto_effort=True, effort='low'), _inst()) == 'orchestrator-workflow-auto'


def test_selector_non_orchestrator_and_toggle_off():
    assert _select_orchestrator_workflow_variant(_pool(), _inst('coder')) is None
    assert _select_orchestrator_workflow_variant(
        _pool(wf={'orchestrator': False}), _inst()) is None
    assert _select_orchestrator_workflow_variant(
        _pool(wf={'orchestrator': True}), _inst()) == 'orchestrator-workflow-ultra'


def test_selector_non_orchestrator_explicit_on_gets_variant():
    assert _select_orchestrator_workflow_variant(
        _pool(effort='high', wf={'coder': True}), _inst('coder')) == 'orchestrator-workflow-high'


def test_selector_non_orchestrator_default_off():
    assert _select_orchestrator_workflow_variant(_pool(), _inst('coder')) is None
    assert _select_orchestrator_workflow_variant(_pool(), _inst('researcher')) is None


def test_selector_orchestrator_default_on():
    assert _select_orchestrator_workflow_variant(
        _pool(), _inst()) == 'orchestrator-workflow-ultra'


# ── Resolver ─────────────────────────────────────────────────────────────────

def test_none_mode_orchestrator_keeps_only_variant():
    pairs = _resolve_instance_skill_bodies(_pool(mode='NONE'), _inst(loaded=['other-skill']))
    assert _names(pairs) == ['orchestrator-workflow-ultra']


def test_none_mode_non_orchestrator_gets_nothing():
    assert _resolve_instance_skill_bodies(_pool(mode='NONE'), _inst('coder', loaded=['x'])) == []


def test_none_mode_non_orchestrator_explicit_on_keeps_only_variant():
    pairs = _resolve_instance_skill_bodies(
        _pool(mode='NONE', wf={'coder': True}), _inst('coder', loaded=['x']))
    assert _names(pairs) == ['orchestrator-workflow-ultra']


def test_resolver_strips_stale_family_from_loaded_names():
    pool = _pool()
    pairs = _resolve_instance_skill_bodies(
        pool, _inst(loaded=['orchestrator-workflow-low', 'orchestrator-workflow-high', 'keep']))
    assert _names(pairs).count('orchestrator-workflow-ultra') == 1
    assert 'orchestrator-workflow-low' not in _names(pairs)
    assert 'keep' in _names(pairs)


def test_restore_normalizes_stale_conv_variant():
    conv = [{'content': '## Active Skills\n\n### Skill orchestrator-workflow-low\n\nbody\n'}]
    pairs = _resolve_instance_skill_bodies(_pool(), _inst(conv=conv))
    assert _names(pairs) == ['orchestrator-workflow-ultra']


@pytest.mark.parametrize('current', ['low', 'medium', 'high', 'ultra'])
def test_restore_normalizes_stale_variant_to_current_notch(current):
    conv = [{'content': '## Active Skills\n\n### Skill orchestrator-workflow-ultra\n\nbody\n'}]
    pairs = _resolve_instance_skill_bodies(_pool(effort=current), _inst(conv=conv))
    assert _names(pairs) == [f'orchestrator-workflow-{current}']


def test_variant_immune_to_residency_eviction():
    pairs = _resolve_instance_skill_bodies(
        _pool(), _inst(loaded=['keep'], resident={'keep'}))
    assert 'orchestrator-workflow-ultra' in _names(pairs)


@pytest.mark.parametrize('cls', ['orchestrator', 'coder'])
def test_toggle_off_strips_stale_family_everywhere(cls):
    pool = _pool(wf={cls: False})
    conv = [{'content': '## Active Skills\n\n### Skill orchestrator-workflow-ultra\n\nbody\n'}]
    pairs = _resolve_instance_skill_bodies(
        pool, _inst(cls, loaded=['orchestrator-workflow-ultra'], conv=conv,
                    resident={'orchestrator-workflow-ultra'}))
    assert not any(n.startswith('orchestrator-workflow-') for n in _names(pairs))


def test_variant_fetch_uses_count_load_false():
    pool = _pool()
    _resolve_instance_skill_bodies(pool, _inst(loaded=['keep']))
    variant_calls = [c for c in pool.skill_manager.calls
                     if c[0] == 'orchestrator-workflow-ultra']
    assert variant_calls, 'variant should be fetched at the mint point'
    assert all(count_load is False for _, count_load in variant_calls)
    assert all(count_load is False for _, count_load in pool.skill_manager.calls)


def test_variant_not_in_loaded_names_after_resolve():
    pool = _pool()
    inst = _inst()
    _resolve_instance_skill_bodies(pool, inst)
    assert not hasattr(inst, '_loaded_skill_names')


# ── Builder (real pool) ──────────────────────────────────────────────────────

_SOUL = '---\nname: SoulRefreshTest\ntagline: Minimal test soul\n---\n\nYou are the original soul body.\n'


@pytest.fixture(autouse=True)
def _deterministic_untrusted(monkeypatch):
    monkeypatch.delenv('AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT', raising=False)


@pytest.fixture
def soul_pool(tmp_path):
    agents_dir = tmp_path / 'agents'
    agents_dir.mkdir()
    (agents_dir / 'soulrefreshtest_soul.md').write_text(_SOUL, encoding='utf-8')
    llm_cfg = {'model': 'test_model', 'model_server': 'http://localhost:1234/v1', 'api_key': 'EMPTY'}
    with patch('agent_cascade.operation_manager.OperationManager') as mock_op, \
            patch('agent_cascade.telemetry.TelemetryCollector'), \
            patch('agent_cascade.api_router.APIRouter') as mock_router:
        op = MagicMock()
        op.base_dir = MagicMock()
        op.base_dir.__str__ = lambda self: str(tmp_path / 'workspace')
        op.extra_work_folders_ro = []
        op.extra_work_folders_rw = []
        mock_op.return_value = op
        router = MagicMock()
        router.get_effective_concurrency.return_value = 1
        router.get_llm_config.return_value = llm_cfg
        router.default_llm_cfg = llm_cfg
        router._config_dir = tmp_path
        mock_router.return_value = router
        from agent_cascade.agent_pool import AgentPool
        pool = AgentPool(llm_cfg=llm_cfg, agents_dir=str(agents_dir),
                         workspace_dir=str(tmp_path / 'workspace'))
    pool.get_logger = lambda *a, **k: type('PinnedLog', (), {'log_path': '/fixed/log.jsonl'})()
    return pool


def _bare(pool, name, loaded=None, agent_class='orchestrator'):
    from agent_cascade.agent_instance import AgentInstance
    inst = AgentInstance(instance_name=name, agent_class=agent_class,
                         conversation=[Message(role=SYSTEM, content='')],
                         created_at=time.monotonic(), last_activity=time.monotonic(),
                         latest_marker_index=-1, system_started_at='2026-01-01 00:00',
                         parent_instance=None)
    inst._bespoke_base_override = 'You are a test orchestrator.\nBase soul.'
    if loaded is not None:
        inst._loaded_skill_names = list(loaded)
    return inst


def _real_skill_manager():
    bodies = {f'orchestrator-workflow-{notch}': _skill_body(path)
              for notch, path in NOTCH_PATHS.items()}
    bodies['orchestrator-workflow-auto'] = _skill_body(AUTO_PATH)

    def load(name, count_load=True, **kwargs):
        return bodies.get(name, f'{name} live body')

    sm = MagicMock()
    sm.load_full_instructions = MagicMock(side_effect=load)
    return sm


def test_builder_ultra_prompt_contains_workflow(soul_pool):
    pool = soul_pool
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.settings.auto_effort_enabled = False
    pool.skill_manager = _real_skill_manager()
    prompt = build_instance_system_prompt(pool, _bare(pool, 'Ultra1', loaded=[]))
    # Compose strips the prompt's trailing newline; the block itself is verbatim.
    assert _EXPECTED_WORKFLOW_BLOCK.rstrip('\n') in prompt


@pytest.mark.parametrize('notch', ['low', 'medium', 'high', 'ultra'])
def test_builder_prompt_carries_exactly_the_dialed_notch(soul_pool, notch):
    pool = soul_pool
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.settings.auto_effort_enabled = False
    pool.settings.effort_level = notch
    pool.skill_manager = _real_skill_manager()
    prompt = build_instance_system_prompt(pool, _bare(pool, f'Notch{notch}', loaded=[]))
    assert f'### Skill orchestrator-workflow-{notch}' in prompt
    assert prompt.count('### Skill orchestrator-workflow-') == 1
    assert _notch_body(notch).rstrip('\n') in prompt


def test_builder_explicit_skills_bypasses_variant(soul_pool):
    pool = soul_pool
    pool.skill_manager = _real_skill_manager()
    prompt = build_instance_system_prompt(pool, _bare(pool, 'Explicit1', loaded=[]),
                                          skills=[('plain', 'plain body')])
    assert '### Skill plain' in prompt
    assert 'orchestrator-workflow-ultra' not in prompt


def test_builder_cap_keeps_variant(soul_pool):
    pool = soul_pool
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.skill_manager = _real_skill_manager()
    loaded = [f'filler-{i}' for i in range(9)]
    prompt = build_instance_system_prompt(pool, _bare(pool, 'Cap1', loaded=loaded))
    assert '### Skill orchestrator-workflow-ultra' in prompt


def test_builder_toggle_off_removes_variant(soul_pool):
    pool = soul_pool
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.skill_manager = _real_skill_manager()
    pool.set_ui_delegator_workflow({'orchestrator': False})
    prompt = build_instance_system_prompt(pool, _bare(pool, 'Off1', loaded=[]))
    assert 'orchestrator-workflow-ultra' not in prompt
    pool.set_ui_delegator_workflow({})
    assert pool.get_ui_delegator_workflow_enabled('orchestrator') is True


def test_builder_non_orchestrator_toggle_on_injects_workflow(soul_pool):
    pool = soul_pool
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.settings.auto_effort_enabled = False
    pool.settings.effort_level = 'high'
    pool.skill_manager = _real_skill_manager()
    pool.set_ui_delegator_workflow({'coder': True})
    prompt = build_instance_system_prompt(
        pool, _bare(pool, 'CoderOn', loaded=[], agent_class='coder'))
    assert '### Skill orchestrator-workflow-high' in prompt
    assert _notch_body('high').rstrip('\n') in prompt
    pool.set_ui_delegator_workflow({})
    assert pool.get_ui_delegator_workflow_enabled('coder') is False
    prompt = build_instance_system_prompt(
        pool, _bare(pool, 'CoderDefault', loaded=[], agent_class='coder'))
    assert 'orchestrator-workflow-' not in prompt


def test_builder_stable_class_gets_no_workflow_even_explicit_on(soul_pool):
    # STABLE exemption (system_prompt.py `if not stable:`) sits above the
    # resolver, so assert at builder level: explicit ON must stay inert.
    pool = soul_pool
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.skill_manager = _real_skill_manager()
    pool.set_ui_delegator_workflow({'security': True})
    prompt = build_instance_system_prompt(
        pool, _bare(pool, 'SecOn', loaded=[], agent_class='security'))
    assert 'orchestrator-workflow-' not in prompt


# ── Registry / handler / snapshot ────────────────────────────────────────────

def test_registry_seam_and_snapshot_emit(soul_pool):
    from agent_cascade import settings_registry as reg
    assert 'delegator_workflow' in reg._EXTRA_KEYS
    assert reg._SEED_DEFAULTS['delegator_workflow'] == {}
    assert set(reg._DEFAULTS) - set(reg.ALL_KEYS) == set()
    assert reg._EXTRA_PERSIST_KEY_COUNT == len(reg.EXTRA_PERSIST_KEYS)
    reg.validate_registry()
    from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot
    pool = soul_pool
    pool.set_ui_delegator_workflow({'orchestrator': False})
    snap = build_pool_settings_snapshot(pool)
    assert snap.get('delegator_workflow') == {'orchestrator': False}
    import json
    json.dumps(snap)


def test_handler_coerces_and_clears(soul_pool):
    from agent_cascade.config_handlers import _handle_delegator_workflow
    _handle_delegator_workflow({'delegator_workflow': {'orchestrator': 0}}, soul_pool, [])
    assert soul_pool.get_ui_delegator_workflow_enabled('orchestrator') is False
    _handle_delegator_workflow({'delegator_workflow': {}}, soul_pool, [])
    assert soul_pool.get_ui_delegator_workflow_enabled('orchestrator') is True
    _handle_delegator_workflow({'delegator_workflow': 'bad'}, soul_pool, [])
