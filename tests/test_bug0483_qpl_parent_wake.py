"""BUG_0483 follow-up #2: parent must stay wakeable after a completed-child
delivery (reproducer).

When the driver delivers a quiescent child's ``captured_result`` directly into
the parent's open ``call_agent`` (``park_resume._drive_member``), two stranding
halves used to combine:

  * (A) the child's ``BackgroundToolEntry`` in the async registry was never
    marked completed, so ``pool.has_pending(parent)`` stayed True and the
    re-driven parent's own finalize (_transition_to_sleeping_if_pending,
    engine/sleep_wake.py) re-SLEEPed it inside its own re-run;
  * (B) once the driver thread exits, a SLEEPING member has NO draining thread,
    yet ``relaunch_idle_agent`` refuses non-IDLE states on the "SLEEPING has a
    live drain thread" invariant — a queued user message could never dispatch.

The fix closes the registry entry at delivery (A) and settles a threadless
SLEEPING landing back to IDLE as the driver's final act (B1), both gated on
``park_exact_preservation_active()``. Two scenarios pin the halves:

  * ``test_parent_wakeable_after_completed_child_delivery`` — the parent's ONLY
    pending entry is the delivered child's: (A) closes it, the re-driven turn
    ends clean (IDLE) and a queued user message dispatches;
  * ``test_sleeping_landing_settled_idle_when_pending_survives_delivery`` —
    the parent ALSO carries a pending entry for a DIFFERENT child that
    ``abandon_child(delivered_child)`` cannot close, so the re-driven turn
    legitimately re-lands SLEEPING; (B1) must settle it to IDLE or the parent
    is stranded forever.

Unlike test_bug0483_qpl_completed_child.py (whose kick stub is a no-op, so its
SLEEPING assertion passes trivially), the kicks here run the REAL post-turn
decision shape: the fake ``execute_agent_turn`` yields one plain-text assistant
message and leaves the final state to the same ``has_pending`` signal the real
finalize keys on, over an instrumented pool carrying revived pending entries
(the restore-carryover case the plan §5 flags).

On the unfixed tree the parent re-lands SLEEPING in both scenarios and
``relaunch_idle_agent`` returns False; with (B1) removed the second scenario's
parent stays SLEEPING (its turn's SLEEPING landing is legitimate there).

Run:  python -m pytest tests/test_bug0483_qpl_parent_wake.py -q
"""

import json

import pytest

from agent_cascade import park_resume, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.async_tools import AsyncToolRegistry, BackgroundToolEntry
from agent_cascade.llm.schema import FUNCTION
from agent_cascade.snapshot import ParkState
from agent_cascade.utils.wakeup_helpers import relaunch_idle_agent

from tests._snapshot_fleet_double import (
    LoggerDouble,
    PoolDouble,
    make_instance,
    register,
)
from tests.test_job_e2e_nested import _open_call_jsonl


PARENT = 'coder_qpl_parent'
CHILD = 'coder_qpl_child'
OTHER_CHILD = 'coder_qpl_other_child'
CALL_FID = 'call_parent_to_child'
OTHER_FID = 'call_parent_to_other'
CHILD_ANSWER = 'FINAL ANSWER: the task is done'
USER_MSG = 'any update?'


def _field(m, key):
    """Read ``key`` from a dict- or object-shaped conversation message."""
    return m.get(key) if isinstance(m, dict) else getattr(m, key, None)


@pytest.fixture(autouse=True)
def _freeze_gate_on(monkeypatch):
    """The QPL ledger/park_state only exist under the dual gate (byte-identity
    contract: with the gate OFF the ledger stays empty and no captured_result is
    added — covered by the test_job_e2e_nested byte-identity suite)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)


def _capture_restore_stack(tmp_path):
    """P (open ``call_agent`` to C) + quiescent C with a harvested answer:
    REAL capture → REAL restore into a fresh pool2. Returns ``(env, pool2)``.

    Capture must classify C as IDLE_PARKED (empty ledger) and P as REISSUE on
    one ``call_agent_child`` op carrying C's answer. Restore lands P RUNNING:
    Phase 5b2's SLEEPING is overridden by Phase 5d's re-block on the open edge
    (snapshot.py:1656-1658), so the field stranding happens INSIDE the
    re-driven turn — which is what the fake turn below models.
    """
    args = json.dumps({'instance_name': CHILD, 'task': 'finish the job'})

    pool = PoolDouble(log_dir=tmp_path)
    parent = make_instance(PARENT, agent_class='orchestrator', depth=0, cfg=None)
    child = make_instance(CHILD, parent=PARENT, depth=1, cfg=None)
    parent._pool_ref = pool
    child._pool_ref = pool
    parent.state = AgentState.RUNNING     # blocked parent, mid-dispatch
    child.state = AgentState.IDLE         # cleanly completed its last turn
    parent.conversation = [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args},
         'extra': {'function_id': CALL_FID}},
    ]
    child.conversation = [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': CHILD_ANSWER},
    ]
    assert getattr(child, '_park_state_before', None) is None
    register(pool, parent)
    register(pool, child)
    pool.children = {PARENT: [CHILD]}

    _open_call_jsonl(tmp_path, 'parent.jsonl', PARENT, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args},
         'extra': {'function_id': CALL_FID}},
    ])
    _open_call_jsonl(tmp_path, 'child.jsonl', CHILD, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': CHILD_ANSWER},
    ])
    pool.instance_loggers = {
        PARENT: LoggerDouble(str(tmp_path / 'parent.jsonl')),
        CHILD: LoggerDouble(str(tmp_path / 'child.jsonl')),
    }

    env = snapshot.capture_fleet_snapshot(pool)
    assert env.instances[CHILD].park_state == ParkState.IDLE_PARKED.value
    parent_snap = env.instances[PARENT]
    assert parent_snap.park_state == ParkState.REISSUE.value
    ops = parent_snap.pending_op_ledger
    assert len(ops) == 1 and ops[0]['kind'] == 'call_agent_child'
    assert ops[0].get('captured_result') == CHILD_ANSWER

    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, env)
    assert pool2.instances[PARENT].state is AgentState.RUNNING
    return env, pool2


def _instrument_registry(pool2, *entries):
    """Attach a real AsyncToolRegistry carrying ``entries`` as the restored
    pool's revived pending handles for PARENT (the carryover case plan §5
    flags). Data-level manipulation only — entries are never submitted to an
    executor, so no worker runs. Returns the registry."""
    registry = AsyncToolRegistry(pool=pool2)
    registry._pending[PARENT] = list(entries)
    pool2._async_registry = registry
    pool2.has_pending = registry.has_pending
    return registry


def _make_fake_turn(kicked, landed):
    """Fake ``execute_agent_turn`` with the REAL post-turn decision shape:
    yields one plain-text assistant message, then leaves the final state to
    the same ``has_pending`` signal the engine finalize keys on
    (sleep_wake.py `_transition_to_sleeping_if_pending`): pending async work
    re-SLEEPs the member; a clean end lands IDLE. Records the kick and the
    state the turn decided on."""
    def _execute(pool_arg, instance_name, prompt, ui_cfg=None, **kwargs):
        kicked.append(instance_name)
        inst = pool_arg.instances[instance_name]
        with inst._state_lock:
            inst.state = AgentState.RUNNING      # engine's atomic turn-start
        yield {'role': 'assistant', 'content': 'continuing after delivery'}
        state = (AgentState.SLEEPING
                 if pool_arg.has_pending(instance_name)
                 else AgentState.IDLE)
        with inst._state_lock:
            inst.state = state
        landed.append(state)
    return _execute


def _stub_relaunch_spawn(monkeypatch):
    """Neutralize the relaunch thread's engine-run target — the dispatch
    GATE (state must be IDLE) is the claim under test, not the run."""
    monkeypatch.setattr('agent_cascade.utils.wakeup_helpers._drive_instance_run',
                        lambda pool_arg, name: None)


def test_parent_wakeable_after_completed_child_delivery(tmp_path, monkeypatch):
    """Pins fix (A): the parent's ONLY pending entry is the delivered child's,
    so closing it at delivery lets the re-driven turn end clean (IDLE) and a
    queued user message dispatch (``relaunch_idle_agent`` returns True)."""
    env, pool2 = _capture_restore_stack(tmp_path)
    registry = _instrument_registry(pool2, BackgroundToolEntry(
        tool_call=lambda: '',
        agent_instance_name=PARENT,
        function_id=CALL_FID,
        child_instance_name=CHILD,
    ))
    assert registry.has_pending(PARENT)

    kicked, landed = [], []
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _make_fake_turn(kicked, landed))
    park_resume.resume_parked_chain(pool2, env)
    assert kicked == [PARENT], f'unexpected kick set: {kicked}'

    # The delivered answer is in the parent's open call_agent, exactly once.
    parent_r = pool2.instances[PARENT]
    delivered = [m for m in parent_r.conversation
                 if _field(m, 'role') == FUNCTION and _field(m, 'name') == 'call_agent']
    assert len(delivered) == 1
    assert _field(delivered[0], 'content') == CHILD_ANSWER

    # (A): the delivery closed the entry — the re-driven turn saw no pending
    # work, ended IDLE on its own, and the parent never re-lands SLEEPING.
    assert not registry.has_pending(PARENT), (
        'the delivered child entry must be marked completed at delivery')
    assert landed == [AgentState.IDLE]
    assert parent_r.state is not AgentState.SLEEPING, (
        'parent stranded SLEEPING after its own re-drive (BUG_0483 follow-up #2)')
    assert parent_r.state is AgentState.IDLE

    # A queued user message dispatches through the IDLE gate.
    pool2.enqueue_message(PARENT, USER_MSG)
    _stub_relaunch_spawn(monkeypatch)
    assert relaunch_idle_agent(pool2, PARENT) is True, (
        'queued user message cannot dispatch — parent unwakeable '
        '(BUG_0483 follow-up #2)')


def test_sleeping_landing_settled_idle_when_pending_survives_delivery(
        tmp_path, monkeypatch):
    """Pins fix (B1): the parent ALSO carries a pending entry for a DIFFERENT
    child, which ``abandon_child(delivered_child)`` cannot close — so the
    re-driven turn legitimately re-lands SLEEPING. With no drain thread left
    after the driver exits, the driver's final act must settle that landing to
    IDLE; otherwise ``relaunch_idle_agent``'s IDLE gate strands the parent
    forever. Removing ``_settle_dispatchable`` fails this test (the parent
    stays SLEEPING and the relaunch returns False)."""
    env, pool2 = _capture_restore_stack(tmp_path)
    registry = _instrument_registry(pool2,
        BackgroundToolEntry(
            tool_call=lambda: '',
            agent_instance_name=PARENT,
            function_id=CALL_FID,
            child_instance_name=CHILD,
        ),
        BackgroundToolEntry(
            tool_call=lambda: '',
            agent_instance_name=PARENT,
            function_id=OTHER_FID,
            child_instance_name=OTHER_CHILD,
        ),
    )

    kicked, landed = [], []
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _make_fake_turn(kicked, landed))
    park_resume.resume_parked_chain(pool2, env)
    assert kicked == [PARENT], f'unexpected kick set: {kicked}'

    # The turn's SLEEPING landing is legitimate: (A) closed only the delivered
    # child's entry; the OTHER child's handle keeps has_pending True.
    assert landed == [AgentState.SLEEPING]
    assert registry.has_pending(PARENT)

    parent_r = pool2.instances[PARENT]
    # (B1): the driver settled the threadless SLEEPING landing to IDLE.
    assert parent_r.state is AgentState.IDLE, (
        'parent stranded SLEEPING with no drain thread — unwakeable '
        '(BUG_0483 follow-up #2 B)')

    # A queued user message dispatches through the IDLE gate.
    pool2.enqueue_message(PARENT, USER_MSG)
    _stub_relaunch_spawn(monkeypatch)
    assert relaunch_idle_agent(pool2, PARENT) is True, (
        'queued user message cannot dispatch — parent unwakeable '
        '(BUG_0483 follow-up #2)')
