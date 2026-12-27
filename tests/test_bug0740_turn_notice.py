"""BUG_0740 — turn-budget notice always present for call_agent children.

Hoisted budget resolution: ``_resolve_dispatch_budget`` runs before
``build_task_message``; ``propagate_settings`` reuses its tuple so
``apply_auto_effort`` fires once. System-advisor path passes no cap.
"""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent_cascade.budget_words import budget_allocation_notice
from agent_cascade.engine.run_loop import RunLoopMixin
from agent_cascade.engine.system_agent import SystemAgentMixin
from agent_cascade.lifecycle_manager import AgentLifecycleManager
from agent_cascade.settings import DEFAULT_MAX_TURNS, effective_turn_cap


def _mgr():
    return AgentLifecycleManager.__new__(AgentLifecycleManager)


def _content(msg):
    return msg.content if hasattr(msg, 'content') else msg


# ── wording ──────────────────────────────────────────────────────────────

def test_notice_note_none_is_byte_identical():
    assert budget_allocation_notice(10, 'turns') == '\n\nYour turn budget for this task: 10 turns.'


def test_notice_with_effort_note():
    out = budget_allocation_notice(30, 'turns', note='low effort')
    assert '30 turns' in out and '(low effort)' in out


# ── builder (pool-free) ──────────────────────────────────────────────────

def test_no_budget_args_uses_resolved_cap_notice():
    msg = _mgr().build_task_message({'task': 'do it', 'context': 'ctx'}, 'caller',
                                    effective_turn_cap=30, effort_level='low')
    assert '30 turns (low effort)' in _content(msg)


def test_explicit_max_turns_shows_clamped_not_raw():
    msg = _mgr().build_task_message({'task': 'do it', 'max_turns': 200}, 'caller',
                                    effective_turn_cap=30, effort_level='low')
    text = _content(msg)
    assert '30 turns' in text and '200 turns' not in text


def test_token_budget_precedence():
    msg = _mgr().build_task_message({'task': 'do it', 'token_budget': 4000}, 'caller',
                                    effective_turn_cap=30, effort_level='low')
    text = _content(msg)
    assert 'token budget' in text and 'turn budget' not in text


def test_ultra_notice_shows_max_turns_per_run():
    msg = _mgr().build_task_message({'task': 'do it'}, 'caller',
                                    effective_turn_cap=DEFAULT_MAX_TURNS, effort_level='ultra')
    text = _content(msg)
    assert f'{DEFAULT_MAX_TURNS} turns (Max Turns per Run)' in text
    assert '(ultra effort)' not in text


def test_single_turn_notice_suppressed():
    msg = _mgr().build_task_message({'task': 'do it', 'max_turns': 1}, 'caller',
                                    effective_turn_cap=1, effort_level='low')
    assert 'turn budget' not in _content(msg)


def test_legacy_max_turns_one_also_suppressed():
    # Pool-free fallback (cap=None) mirrors the resolved-cap rule: 1-turn
    # children get no spawn notice.
    msg = _mgr().build_task_message({'task': 'do it', 'max_turns': 1}, 'caller')
    assert 'turn budget' not in _content(msg)


def test_system_builder_path_has_no_cap():
    # _build_system_task_message passes no cap kwargs -> no budget notice.
    mixin = SystemAgentMixin.__new__(SystemAgentMixin)
    mixin.lifecycle = _mgr()
    inst = SimpleNamespace(agent_class='Compressor')
    msg = mixin._build_system_task_message(inst, {'task': 'check', 'context': 'ctx'}, 'caller')
    text = _content(msg)
    assert 'turn budget' not in text and 'token budget' not in text


def test_cap_none_stays_silent():
    msg = _mgr().build_task_message({'task': 'do it', 'context': 'ctx'}, 'caller')
    text = _content(msg)
    assert 'turn budget' not in text and 'token budget' not in text


# ── resolution parity ────────────────────────────────────────────────────

def _pool(effort_level='low', auto_on=False):
    pool = MagicMock()
    pool.api_router = MagicMock()
    pool.settings = MagicMock(
        effort_level=effort_level, auto_effort_enabled=auto_on,
        auto_effort_estimator='heuristic', enable_agent_budgeting=True,
        token_budget=0, tail_sync_check_enabled=False)
    pool._state_lock = threading.RLock()
    caller = SimpleNamespace(agent_class='caller_cls', _generate_cfg_override=None,
                             max_turns=250, token_budget=0, budget_unit='turns')
    template = SimpleNamespace(name='Caller', agent_type='coder',
                               llm=SimpleNamespace(generate_cfg=None))
    pool.get_instance = lambda name: caller if name == 'main' else None
    pool.get_template = lambda agent_class: template
    pool.get_ui_disabled_tools_for_agent = lambda *a, **k: set()
    return pool


def _child(override=None):
    from agent_cascade.agent_instance import AgentInstance
    child = AgentInstance(instance_name='worker1', agent_class='child_cls', conversation=[],
                          max_turns=None, parent_instance='main', created_at=0.0,
                          last_activity=0.0, compression_summary=None, latest_marker_index=-1)
    child.effort_level_override = override
    child.auto_effort_score = None
    return child


def test_notice_matches_enforcement_low():
    pool, child = _pool('low'), _child()
    resolved = AgentLifecycleManager(pool)._resolve_dispatch_budget(
        child, 'main', 'child_cls', call_agent_args={'task': 'do it'})
    cap = effective_turn_cap(resolved[0], resolved[1])
    assert cap == 30
    loop = RunLoopMixin.__new__(RunLoopMixin)
    loop._get_pool_setting = lambda name, default: 'low'
    assert cap == loop._effort_max_turns(250, child)


def test_notice_matches_enforcement_override():
    pool, child = _pool('ultra'), _child(override='medium')
    resolved = AgentLifecycleManager(pool)._resolve_dispatch_budget(
        child, 'main', 'child_cls', call_agent_args=None)
    assert resolved[1] == 'medium'
    assert effective_turn_cap(resolved[0], resolved[1]) == 50


def test_notice_matches_enforcement_explicit_above_notch():
    pool, child = _pool('low'), _child()
    resolved = AgentLifecycleManager(pool)._resolve_dispatch_budget(
        child, 'main', 'child_cls', call_agent_args={'task': 'x', 'max_turns': 200})
    assert effective_turn_cap(resolved[0], resolved[1]) == 30


def test_notice_matches_enforcement_no_router_fallback():
    pool = SimpleNamespace(api_router=None,
                           settings=SimpleNamespace(effort_level='low'))
    child = SimpleNamespace(effort_level_override=None, max_turns=None,
                            token_budget=0, budget_unit='turns')
    resolved = AgentLifecycleManager(pool)._resolve_dispatch_budget(
        child, 'main', 'child_cls', call_agent_args={'task': 'x'})
    assert resolved[0] is None
    cap = effective_turn_cap(resolved[0], resolved[1])
    loop = RunLoopMixin.__new__(RunLoopMixin)
    loop._get_pool_setting = lambda name, default: 'low'
    assert cap == loop._effort_max_turns(None, child) == 30


def test_apply_auto_effort_called_once():
    pool, child = _pool('ultra', auto_on=True), _child()
    mgr = AgentLifecycleManager(pool)
    with patch('agent_cascade.effort_estimator.apply_auto_effort') as est:
        resolved = mgr._resolve_dispatch_budget(
            child, 'main', 'child_cls', call_agent_args={'task': 'do it'})
        mgr.propagate_settings(child, 'main', 'child_cls',
                               call_agent_args={'task': 'do it'}, resolved_budget=resolved)
    assert est.call_count == 1


def test_apply_auto_effort_never_double_fires_off():
    pool, child = _pool('high', auto_on=False), _child(override='low')
    mgr = AgentLifecycleManager(pool)
    with patch('agent_cascade.effort_estimator.apply_auto_effort') as est:
        resolved = mgr._resolve_dispatch_budget(
            child, 'main', 'child_cls', call_agent_args={'task': 'do it'})
        mgr.propagate_settings(child, 'main', 'child_cls',
                               call_agent_args={'task': 'do it'}, resolved_budget=resolved)
    est.assert_not_called()
    assert child.effort_level_override is None
    assert resolved[1] == 'high'


def test_initialize_child_run_notice_and_once():
    pool = _pool('low', auto_on=True)
    mgr = AgentLifecycleManager(pool)
    child = _child()
    mixin = SystemAgentMixin.__new__(SystemAgentMixin)
    mixin.lifecycle, mixin.pool = mgr, pool
    captured = {}

    def _fake_init(inst, sys_msg, task_msg, *a, **k):
        captured['task'] = task_msg
        return []

    mgr.initialize_conversation = _fake_init
    mixin._boot_system_agent = lambda *a, **k: None
    with patch('agent_cascade.effort_estimator.apply_auto_effort',
               side_effect=lambda *a, **k: setattr(a[1], 'effort_level_override', 'low')) as est:
        mixin._initialize_child_run(child, 'worker1', {'task': 'do it', 'context': 'ctx'},
                                    'main', MagicMock(), False, False, 'child_cls')
    assert est.call_count == 1
    assert '30 turns (low effort)' in _content(captured['task'])
