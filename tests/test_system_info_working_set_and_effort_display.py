"""Regression tests for the system_info context-token basis (B2) and effort turn-cap display.

BUG_0442: instance.conversation is the full raw superset; the LLM working set is
pool.slice_history_for_llm(conv). Two system_info readouts still counted / printed the
superset or the unclamped instance.max_turns:
  - B2: _render_active_instances "context N tok" per instance
  - C-display: the turn caps shown by _render_active_instances ("turn t/M") and the
    shared _display_turn_cap used by the "Current Turn: N / M" readout.
"""

import time
from unittest.mock import MagicMock

from agent_cascade.agent_instance import AgentInstance, AgentState
from agent_cascade.llm.schema import Message, USER
from agent_cascade.settings import EFFORT_TURN_CAPS
from agent_cascade.tools.custom.system_info import SystemInfo
from agent_cascade.utils.utils import get_history_stats


def _make_inst(name, state, agent_class='coder', conv=None, max_turns=None, turn=0):
    now = time.monotonic()
    inst = AgentInstance(
        instance_name=name,
        agent_class=agent_class,
        conversation=conv if conv is not None else [],
        state=state,
        max_turns=max_turns,
        parent_instance=None,
        created_at=now,
        last_activity=now,
        compression_summary=None,
        latest_marker_index=-1,
    )
    inst._current_turn = turn
    return inst


def _pool(instances, working_set=None, effort_level=None):
    pool = MagicMock()
    pool.instances = instances
    pool.instance_conversations = instances
    # Default identity slice so token tests see the full list; B2 tests pass a strict
    # subset. Faithful to the one-arg + spine_toc signature of slice_history_for_llm.
    pool.slice_history_for_llm.side_effect = (working_set if working_set is not None
                                              else lambda history, spine_toc=None: list(history))
    if effort_level is not None:
        # Real str, not the auto-created child mock (which is non-str and normalizes to
        # EFFORT_LEVEL_DEFAULT) — see lesson magicmock-pool-setting-truthy-default.
        pool.settings.effort_level = effort_level
    return pool


def _tool(instances, **kw):
    return SystemInfo(agent_pool=_pool(instances, **kw))


def _no_schema(monkeypatch):
    # Pin the tool-schema token term to 0 so the context figure == the message-token count.
    monkeypatch.setattr(
        'agent_cascade.engine.helpers.estimate_instance_tool_schema_tokens',
        lambda inst, pool: 0)


class TestSystemInfoWorkingSetAndEffort:

    def test_b2_active_instances_context_counts_working_set(self, monkeypatch):
        """Per-instance 'context N tok' must reflect the working set, not the raw log (B2).

        Raw 200 msgs vs working set of 20 -> discriminating: the working-set row shows the
        20-msg token count; a raw-basis readout would show the 200-msg total instead.
        """
        _no_schema(monkeypatch)
        long = 'x' * 200
        conv = [Message(role=USER, content=f'msg {i} {long}') for i in range(200)]
        inst = _make_inst('coder', AgentState.RUNNING, conv=conv)
        tool = _tool({'coder': inst}, working_set=lambda h, spine_toc=None: list(h)[-20:])

        out = tool._render_active_instances()
        working_tokens = get_history_stats(conv[-20:])['tokens']
        raw_tokens = get_history_stats(conv)['tokens']
        assert working_tokens < raw_tokens                 # sanity: the slice really reduces
        assert f'context {working_tokens:,} tok' in out    # counts the working set ...
        assert f'context {raw_tokens:,} tok' not in out    # ... not the raw superset

    def test_c_display_render_active_instances_shows_clamped_turn_cap(self, monkeypatch):
        """The shown 'turn t/M' cap must match the enforced notch (C-display)."""
        _no_schema(monkeypatch)
        inst = _make_inst('coder', AgentState.RUNNING, max_turns=250, turn=7)
        tool = _tool({'coder': inst}, effort_level='low')
        out = tool._render_active_instances()
        assert 'turn 7/30 ' in out           # notch-clamped (low=30), not 'turn 7/250'
        assert 'turn 7/250' not in out

    def test_c_display_turn_cap_helper(self):
        """Shared _display_turn_cap clamps identically across both display sites.

        Covers the 'Current Turn: N / M' site, which delegates to the same helper.
        """
        tool = _tool({}, effort_level='low')
        assert tool._display_turn_cap(250) == EFFORT_TURN_CAPS['low']   # 30, not 250
        assert tool._display_turn_cap(10) == 10   # ceiling, not floor: below-notch honored
        tool.agent_pool.settings.effort_level = 'ultra'
        assert tool._display_turn_cap(250) == 250  # ultra: pass-through
