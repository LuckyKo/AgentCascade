"""Successful L1 compression thaws a frozen system prompt for one next-turn rebuild.

Thaw-only (via the existing ``request_system_prompt_rebuild`` seam): compress_context
itself does not rewrite conv[0]; the next turn's NOT-frozen branch of
``_refresh_system_prompt`` re-derives it from live sources, then re-freezes.
Failed, dry-run, stable-class, and already-unfrozen compressions must not thaw.
"""
import time
from typing import List
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.compression.core import compress_context
from agent_cascade.llm.schema import SYSTEM, USER, Message
from tests.conftest import MockAgentPool


def _make_msg(role: str, content: str) -> Message:
    return Message(role=role, content=content)


class _SettingsStub:
    def __init__(self):
        self.compression_context_reserve_tokens = 3000
        self.compression_min_usage_pct = 50.0


def _build_history(num_pairs: int = 6) -> List[Message]:
    history: List[Message] = [_make_msg(SYSTEM, 'You are TestAgent.')]
    for i in range(num_pairs):
        history.append(_make_msg(USER, f"User question number {i} about the weather " * 3))
        history.append(_make_msg('assistant', f"Assistant reply number {i} with details " * 3))
    return history


def _make_instance(agent_class='orchestrator', frozen=True, last_config_version=7):
    from agent_cascade.agent_instance import AgentInstance

    inst = AgentInstance(instance_name='TestAgent', agent_class=agent_class,
                         conversation=_build_history(), created_at=time.monotonic(),
                         last_activity=time.monotonic(), latest_marker_index=-1,
                         system_started_at='2026-01-01 00:00', parent_instance=None)
    inst._system_prompt_frozen = frozen
    inst._last_config_version = last_config_version
    return inst


def _make_pool(inst) -> MockAgentPool:
    pool = MockAgentPool(_build_history())
    pool.instances['TestAgent'] = inst
    pool.settings = _SettingsStub()
    pool.get_instance = lambda name: pool.instances.get(name)
    return pool


def _run(pool: MockAgentPool, invoke_side_effect=None, **kwargs):
    kwargs.setdefault('agent_pool', pool)
    kwargs.setdefault('target_agent_name', 'TestAgent')
    kwargs.setdefault('fraction', 0.5)
    kwargs.setdefault('mode', 'auto')
    kwargs.setdefault('trigger', 'user')  # bypass min-usage guard
    with patch('agent_cascade.api_integration_pkg.tokens._resolve_max_tokens',
               return_value=1_000_000), \
         patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
        if invoke_side_effect is not None:
            mock_invoke.side_effect = invoke_side_effect
        else:
            mock_invoke.return_value = ('Fresh compression summary', '')
        result = compress_context(**kwargs)
    return result


def _refresh(pool, inst):
    """Drive the real per-turn refresh the way _setup_turn does (template=None)."""
    from agent_cascade.engine.turn_setup import TurnSetupMixin

    class _Engine(TurnSetupMixin):
        def __init__(self, pool_ref):
            self.pool = pool_ref

    engine = _Engine(pool)
    conv = list(inst.conversation)
    engine._refresh_system_prompt(inst, inst.instance_name, conv, None)
    inst.conversation = conv
    return conv


class TestL1SystemPromptThaw:
    def test_successful_compression_thaws_and_next_refresh_rebuilds(self):
        inst = _make_instance()
        pool = _make_pool(inst)
        old_content = inst.conversation[0].content

        result = _run(pool)

        assert result.success is True
        # Thawed, and forced one working-set rebuild; conv[0] itself untouched yet.
        assert inst._system_prompt_frozen is False
        assert inst._last_config_version == -1
        assert inst.conversation[0].content == old_content

        # Next turn: NOT-frozen branch re-derives conv[0] via the builder.
        with patch('agent_cascade.engine.turn_setup.build_instance_system_prompt',
                   return_value='You are TestAgent.\norchestrator-workflow-ultra live body') as builder:
            conv = _refresh(pool, inst)
        assert builder.call_count == 1
        assert 'orchestrator-workflow-ultra' in conv[0].content

    def test_failed_compression_does_not_thaw(self):
        inst = _make_instance()
        pool = _make_pool(inst)

        result = _run(pool, invoke_side_effect=RuntimeError('compressor down'))

        assert result.success is False
        assert inst._system_prompt_frozen is True
        assert inst._last_config_version == 7

    def test_dry_run_does_not_thaw(self):
        inst = _make_instance()
        pool = _make_pool(inst)

        result = _run(pool, dry_run=True)

        assert result.success is True  # dry-run reports success but mutates nothing
        assert inst._system_prompt_frozen is True
        assert inst._last_config_version == 7

    def test_stable_class_not_thawed(self):
        inst = _make_instance(agent_class='compressor')
        pool = _make_pool(inst)

        result = _run(pool)

        assert result.success is True
        assert inst._system_prompt_frozen is True
        assert inst._last_config_version == 7

    def test_unfrozen_instance_not_forced(self):
        inst = _make_instance(frozen=False)
        pool = _make_pool(inst)

        result = _run(pool)

        assert result.success is True
        assert inst._system_prompt_frozen is False
        # Already unfrozen: no needless _last_config_version = -1 cache bust.
        assert inst._last_config_version == 7

    def test_frozen_instance_without_compression_stays_frozen(self):
        """Negative control: the refresh discriminator above is not vacuous."""
        inst = _make_instance()
        pool = _make_pool(inst)

        with patch('agent_cascade.engine.turn_setup.build_instance_system_prompt') as builder:
            _refresh(pool, inst)

        assert builder.call_count == 0
        assert inst._system_prompt_frozen is True
