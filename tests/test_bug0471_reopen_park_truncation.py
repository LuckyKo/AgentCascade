"""BUG_0471 REOPEN catch-tests: a park-truncated sync-nested call_agent child must
NOT be harvested as "Completed".

Under BUG_0483's QPL park/restore model the park truncation primitives
(``snapshot._force_halt_turn`` / ``_suspend_turn``) stamp a durable pre-park state
marker ``_park_state_before`` (an ``AgentState``) on the instance, and
``run_child_core``'s harvest guard refuses to harvest a stamped child EVEN WITH
progress prose — the guard keys on ``isinstance(_park_state_before, AgentState)``
alone (the old ``_run_interrupted_by_swap`` / no-prose legs and the
``was_stopped``/``was_terminated`` exemption are gone; A5 backstops dead children
via ``_deliver_child_failure_to_parent``).

These tests drive the REAL ``run_child_core`` + REAL snapshot park primitives — the
e2e fleet doubles never invoke ``run_child_core``, so they cannot cover this shape.
"""

import threading
from types import SimpleNamespace

import pytest

from agent_cascade import snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.child_runner import ChildAgentInterruptedBySwap, run_child_core
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, USER, FunctionCall, Message


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)


def _incident_conv():
    """The incident shape: progress prose, a tool call, then its ANSWERED result —
    and NOTHING after (the park cut the run here). The prose DEFEATS the old
    Change 2 no-prose leg; the answered tail makes the old flag leg the only hope."""
    return [
        Message(role=USER, content='commit the thing'),
        Message(role=ASSISTANT, content='Not a git repo. Checking the candidate repos.'),
        Message(role=ASSISTANT, content='',
                function_call=FunctionCall(name='shell_cmd', arguments='{"cmd": "ls"}'),
                extra={'function_id': 'c1'}),
        Message(role=FUNCTION, name='shell_cmd', content='tool output',
                extra={'function_id': 'c1', 'tool_success': False}),
    ]


def _make_leaf(name='park_leaf'):
    """A minimal instance double carrying exactly what the park primitives and
    run_child_core read. Deliberately has NO ``_park_state_before`` attribute
    (getattr defaults must apply), like a real mid-run instance truncated for
    the FIRST time."""
    return SimpleNamespace(
        instance_name=name,
        agent_class='generalist',
        is_terminated=False,
        state=AgentState.RUNNING,
        conversation=[],
        _compression_lock=threading.Lock(),
        _transition=lambda target: None,
    )


def _make_pool(inst):
    return SimpleNamespace(
        stopped=False,
        terminated_instances=set(),
        _halted_instances=set(),
        _compression_halted=set(),
        instance_loggers={},
        instances={inst.instance_name: inst},
        get_instance=lambda n: inst if n == inst.instance_name else None,
    )


class _ParkEngine:
    """Engine double that runs the child 'inline' on the parent's thread: it parks
    the instance mid-turn via a REAL snapshot park primitive, then returns the
    truncated run exactly like engine._create_and_run_agent would."""

    def __init__(self, pool, inst, park):
        self._pool, self._inst, self._park = pool, inst, park

    def _create_and_run_agent(self, *args, **kwargs):
        if self._park == 'suspend':
            snapshot._suspend_turn(self._pool, self._inst, self._inst.instance_name)
        elif self._park == 'halt':
            snapshot._force_halt_turn(self._pool, self._inst, self._inst.instance_name)
        # Conversation is swapped in POST-park: the park primitives run against the
        # (empty) initial conversation; the BUG_0483 harvest guard keys on the
        # _park_state_before stamp, not the tail shape.
        self._inst.conversation = _incident_conv()
        return self._inst, self._inst.conversation


def _run(pool, inst, park):
    return run_child_core(
        _ParkEngine(pool, inst, park), pool, 'generalist', inst.instance_name,
        {}, 'parent', 1, force_fresh=True)


def test_park_truncated_child_with_progress_prose_is_not_harvested():
    """A leaf suspended by a genuine park that emitted progress prose must RAISE
    ChildAgentInterruptedBySwap instead of returning the fake "Completed" wrapper.

    Under BUG_0483 the harvest guard keys on the ``_park_state_before`` stamp
    ALONE — the tail shape (prose vs. answered tool result) no longer matters,
    and suspend's non-membership in ``_halted_instances`` grants no exemption.
    Raising is what leaves the parent's trailing call_agent OPEN for the restore
    machinery (run_child_core's raise propagates past the dispatcher unchanged).
    """
    inst = _make_leaf()
    pool = _make_pool(inst)
    with pytest.raises(ChildAgentInterruptedBySwap):
        result = _run(pool, inst, 'suspend')
        pytest.fail(f'park-truncated child must not be harvested; got {result!r}')
    # Non-vacuity: the real suspend primitive stamped the pre-park state.
    assert isinstance(inst._park_state_before, AgentState)


def test_genuine_completion_is_unchanged():
    """Control: a child that completes WITHOUT any park truncation carries no
    ``_park_state_before`` stamp and is harvested normally — the guard must not
    disturb the completion path."""
    inst = _make_leaf()
    pool = _make_pool(inst)
    result = _run(pool, inst, None)
    assert isinstance(result, str) and result.startswith("[Agent 'park_leaf' Completed")
    assert getattr(inst, '_park_state_before', None) is None


def test_park_primitives_stamp_pre_park_state():
    """Setter pin: BOTH park truncation primitives stamp ``_park_state_before``
    with the instance's pre-park state (an ``AgentState``) under BUG_0483 — this
    single durable stamp is the harvest guard's and the blocking-edge pass's gate."""
    for primitive in ('suspend', 'halt'):
        inst = _make_leaf(f'park_leaf_{primitive}')
        pool = _make_pool(inst)
        if primitive == 'suspend':
            snapshot._suspend_turn(pool, inst, inst.instance_name)
        else:
            snapshot._force_halt_turn(pool, inst, inst.instance_name)
        assert isinstance(inst._park_state_before, AgentState), primitive
        assert inst._park_state_before is AgentState.RUNNING, primitive


def test_flag_off_is_byte_identical(monkeypatch):
    """Flag-off arm: with ENABLE_STACK_SWAP off, ``_stamp_pre_park_state`` writes
    nothing and run_child_core harvests the same truncated run as before."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    inst = _make_leaf()
    pool = _make_pool(inst)
    result = _run(pool, inst, 'suspend')
    assert isinstance(result, str), f'flag-off must harvest as before; got {result!r}'
    assert getattr(inst, '_park_state_before', None) is None
