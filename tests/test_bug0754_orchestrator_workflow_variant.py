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
SOUL_PATH = ROOT / 'agents' / 'orchestrator_soul.md'

# Verbatim workflow lines from the former soul workflow block.
_WORKFLOW_LINES = [
    '## Core Principles',
    'Every implementation is independently reviewed before shipping; re-review until PASS.',
    '## Calibrate to Blast Radius (sets review weight; the quality bar never drops)',
    '## Workflow',
    '2. BUILD: Implement, then review; commit only on explicit PASS from the reviewer.',
    '## Verification',
    'Ask sub-agents for "findings + verdict," not a wall of what they checked.',
]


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
        get_ui_delegator_workflow_enabled=lambda cls: wf.get(cls, True),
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

def test_ultra_skill_preserves_workflow_and_soul_drops_it():
    ultra = _skill_body(ULTRA_PATH)
    soul = SOUL_PATH.read_text(encoding='utf-8')
    for line in _WORKFLOW_LINES:
        assert line in ultra, f'workflow line missing from ultra skill: {line}'
    for heading in ('## Core Principles', '## Workflow', '## Verification'):
        assert heading not in soul
    assert '## Who You Are' in soul and '## How You Communicate' in soul


def test_auto_skill_is_elastic_and_keeps_quality_bar():
    auto = _skill_body(AUTO_PATH)
    assert 'elastic' in auto.lower()
    assert 'quality bar never drops' in auto


# ── Selection ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('effort', ['low', 'medium', 'high', 'ultra'])
def test_non_auto_notches_resolve_to_ultra(effort):
    assert _select_orchestrator_workflow_variant(
        _pool(auto_effort=False, effort=effort), _inst()) == 'orchestrator-workflow-ultra'


def test_auto_effort_resolves_to_auto_regardless_of_notch():
    assert _select_orchestrator_workflow_variant(
        _pool(auto_effort=True, effort='low'), _inst()) == 'orchestrator-workflow-auto'


def test_selector_non_orchestrator_and_toggle_off():
    assert _select_orchestrator_workflow_variant(_pool(), _inst('coder')) is None
    assert _select_orchestrator_workflow_variant(
        _pool(wf={'orchestrator': False}), _inst()) is None
    assert _select_orchestrator_workflow_variant(
        _pool(wf={'orchestrator': True}), _inst()) == 'orchestrator-workflow-ultra'


# ── Resolver ─────────────────────────────────────────────────────────────────

def test_none_mode_orchestrator_keeps_only_variant():
    pairs = _resolve_instance_skill_bodies(_pool(mode='NONE'), _inst(loaded=['other-skill']))
    assert _names(pairs) == ['orchestrator-workflow-ultra']


def test_none_mode_non_orchestrator_gets_nothing():
    assert _resolve_instance_skill_bodies(_pool(mode='NONE'), _inst('coder', loaded=['x'])) == []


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


def test_variant_immune_to_residency_eviction():
    pairs = _resolve_instance_skill_bodies(
        _pool(), _inst(loaded=['keep'], resident={'keep'}))
    assert 'orchestrator-workflow-ultra' in _names(pairs)


def test_toggle_off_strips_stale_family_everywhere():
    pool = _pool(wf={'orchestrator': False})
    conv = [{'content': '## Active Skills\n\n### Skill orchestrator-workflow-ultra\n\nbody\n'}]
    pairs = _resolve_instance_skill_bodies(
        pool, _inst(loaded=['orchestrator-workflow-ultra'], conv=conv,
                    resident={'orchestrator-workflow-ultra'}))
    assert not any(n.startswith('orchestrator-workflow-') for n in _names(pairs))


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


def _bare(pool, name, loaded=None):
    from agent_cascade.agent_instance import AgentInstance
    inst = AgentInstance(instance_name=name, agent_class='orchestrator',
                         conversation=[Message(role=SYSTEM, content='')],
                         created_at=time.monotonic(), last_activity=time.monotonic(),
                         latest_marker_index=-1, system_started_at='2026-01-01 00:00',
                         parent_instance=None)
    inst._bespoke_base_override = 'You are a test orchestrator.\nBase soul.'
    if loaded is not None:
        inst._loaded_skill_names = list(loaded)
    return inst


def _real_skill_manager():
    bodies = {'orchestrator-workflow-ultra': _skill_body(ULTRA_PATH),
              'orchestrator-workflow-auto': _skill_body(AUTO_PATH)}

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
    for line in _WORKFLOW_LINES:
        assert line in prompt, line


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
