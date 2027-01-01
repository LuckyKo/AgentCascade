"""BUG_0786 — call_agent hides raw budgets and exposes a caller-capped effort_level."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from agent_cascade.lifecycle_manager import AgentLifecycleManager
from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.settings import (
    EFFORT_LEVELS,
    EFFORT_TURN_CAPS,
    effective_effort_level,
    effective_turn_cap,
)
from agent_cascade.tools._agent_instance_proxy import _build_schema_from_metadata


def test_call_agent_schema_hides_numeric_budgets_and_exposes_effort_enum():
    schema = _build_schema_from_metadata('call_agent', TOOL_METADATA['call_agent'])
    props = schema['parameters']['properties']
    assert 'max_turns' not in props
    assert 'token_budget' not in props
    assert props['effort_level']['enum'] == list(EFFORT_LEVELS)


def _pool(effort_level='high', auto_on=False):
    pool = MagicMock()
    pool.api_router = MagicMock()
    pool.settings = MagicMock(
        effort_level=effort_level,
        auto_effort_enabled=auto_on,
        auto_effort_estimator='heuristic',
        enable_agent_budgeting=True,
        token_budget=0,
        tail_sync_check_enabled=False,
    )
    pool._state_lock = threading.RLock()
    caller = SimpleNamespace(
        agent_class='caller_cls', _generate_cfg_override=None,
        max_turns=250, token_budget=0, budget_unit='turns',
        effort_level_override=None,
    )
    template = SimpleNamespace(
        name='Caller', agent_type='coder', llm=SimpleNamespace(generate_cfg=None))
    pool.get_instance = lambda name: caller if name == 'main' else None
    pool.get_template = lambda agent_class: template
    return pool, caller


def _child():
    return SimpleNamespace(
        instance_name='worker1', effort_level_override=None,
        auto_effort_score=None, max_turns=None, token_budget=0, budget_unit='turns',
    )


def _resolve(pool, child, args):
    return AgentLifecycleManager(pool)._resolve_dispatch_budget(
        child, 'main', 'child_cls', call_agent_args=args)


def test_lower_effort_selected_below_caller_high():
    pool, _ = _pool(effort_level='high')
    child = _child()
    resolved = _resolve(pool, child, {'task': 'do it', 'effort_level': 'low'})
    assert resolved[1] == 'low'
    assert effective_effort_level('high', child) == 'low'
    assert effective_turn_cap(resolved[0], resolved[1]) == EFFORT_TURN_CAPS['low']


def test_effort_above_caller_is_clamped_to_caller_notch():
    pool, _ = _pool(effort_level='high')
    child = _child()
    resolved = _resolve(pool, child, {'task': 'do it', 'effort_level': 'ultra'})
    assert resolved[1] == 'high'
    assert effective_effort_level('high', child) == 'high'


def test_invalid_effort_clamps_to_caller_notch_without_error():
    pool, _ = _pool(effort_level='medium')
    child = _child()
    resolved = _resolve(pool, child, {'task': 'do it', 'effort_level': 'banana'})
    assert resolved[1] == 'medium'
    assert effective_effort_level('medium', child) == 'medium'


def test_omitted_effort_inherits_caller_effective_effort():
    pool, caller = _pool(effort_level='ultra')
    caller.effort_level_override = 'medium'
    child = _child()
    resolved = _resolve(pool, child, {'task': 'do it'})
    assert resolved[1] == 'medium'
    assert effective_effort_level('ultra', child) == 'medium'


def test_explicit_effort_wins_over_auto_effort_estimator():
    pool, _ = _pool(effort_level='ultra', auto_on=True)
    child = _child()
    hard_task = ('Refactor every module across multiple files; migrate the schema '
                 'and then deploy to production')
    resolved = _resolve(pool, child, {'task': hard_task, 'effort_level': 'low'})
    assert resolved[1] == 'low'


def test_auto_effort_result_is_clamped_to_caller_effort():
    pool, caller = _pool(effort_level='ultra', auto_on=True)
    caller.effort_level_override = 'low'
    child = _child()
    hard_task = ('Refactor every module across multiple files; migrate the schema '
                 'and then deploy to production')
    resolved = _resolve(pool, child, {'task': hard_task})
    assert resolved[1] == 'low'


def test_legacy_numeric_args_still_resolve_caller_clamped_for_back_compat():
    pool, _ = _pool(effort_level='high')
    child = _child()
    resolved = _resolve(pool, child, {'task': 'do it', 'max_turns': 500, 'token_budget': 5000})
    assert resolved[0] == 250
    assert resolved[2] == 5000
