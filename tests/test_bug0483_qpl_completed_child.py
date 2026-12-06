"""BUG_0483 follow-up: completed-but-undelivered child (reproducer).

A quick-swap landing on the instant a ``call_agent`` child CLEANLY completes its
last turn (final answer present, not yet delivered) misclassifies the child as
IDLE_PARKED (never re-driven) while the parent's ``call_agent_child`` ledger op
carries no answer and defers to a child re-drive that never happens — both
members strand SLEEPING with the parent's ``call_agent`` open forever.

The fix has two halves, both exercised here over the REAL capture/restore
primitives:

  * capture-side (``snapshot._capture_prepared_child_ops``): a quiescent child
    (started, not dangling) gets its harvested answer recorded on the op as
    ``captured_result``;
  * driver-side (``park_resume._drive_member``): a ``call_agent_child`` op
    carrying ``captured_result`` with an alive child is delivered DIRECTLY into
    the member's open ``call_agent`` instead of deferring to the never-driven
    child.

On the unfixed tree the capture assertion fails (no ``captured_result``) and the
delivery assertion fails (open call_agent, both members parked) — the stranding.

Run:  python -m pytest tests/test_bug0483_qpl_completed_child.py -q
"""

import json

import pytest

from agent_cascade import park_resume, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.llm.schema import FUNCTION
from agent_cascade.snapshot import ParkState

from tests._snapshot_fleet_double import (
    LoggerDouble,
    PoolDouble,
    make_instance,
    register,
)
from tests.test_job_e2e_nested import _open_call_jsonl


PARENT = 'coder_qpl_parent'
CHILD = 'coder_qpl_child'
CALL_FID = 'call_parent_to_child'
CHILD_ANSWER = 'FINAL ANSWER: the task is done'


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


def test_completed_undelivered_child_delivered_on_restore(tmp_path, monkeypatch):
    """Parent P (open ``call_agent``) -> child C whose conversation ends on a
    plain-text final answer with NO ``_park_state_before`` stamp (the clean
    turn-complete path). Capture must record C as IDLE_PARKED with an empty
    ledger and P as REISSUE on one ``call_agent_child`` op carrying C's answer;
    after restore + ``resume_parked_chain`` the parent's open call_agent carries
    the paired FUNCTION result and neither member is stranded SLEEPING."""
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
    # Precondition: the clean turn-complete leaves NO barrier stamp (the run-loop
    # swap gate / _force_halt_turn / _suspend_turn never fired).
    assert getattr(child, '_park_state_before', None) is None
    register(pool, parent)
    register(pool, child)
    pool.children = {PARENT: [CHILD]}

    # Structured logs (write_jsonl only emits role/content): the parent's open
    # call_agent and the child's final answer must survive the restore rebuild.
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

    # 1. REAL capture: the quiescent child is IDLE_PARKED with an empty ledger
    #    (never re-driven); the parent is REISSUE on one call_agent_child op
    #    carrying the child's harvested answer.
    env = snapshot.capture_fleet_snapshot(pool)
    child_snap = env.instances[CHILD]
    assert child_snap.park_state == ParkState.IDLE_PARKED.value
    assert child_snap.pending_op_ledger == []
    parent_snap = env.instances[PARENT]
    assert parent_snap.park_state == ParkState.REISSUE.value
    ops = parent_snap.pending_op_ledger
    assert len(ops) == 1 and ops[0]['kind'] == 'call_agent_child'
    assert ops[0].get('captured_result') == CHILD_ANSWER, (
        'the quiescent child answer must be harvested into the op at capture')

    # 2. REAL restore into a fresh pool (Phase 5a rebuilds conversations from
    #    the logs; the blocked parent's open call_agent survives via the
    #    captured blocking edge).
    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, env)

    # 3. REAL driver. Only the LLM seam is stubbed (records the kick); the
    #    manifest write-back is best-effort and inert without a manifest.
    kicked = []

    def _execute(pool_arg, instance_name, prompt, ui_cfg=None, **kwargs):
        kicked.append(instance_name)
        return iter(())

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _execute)
    park_resume.resume_parked_chain(pool2, env)

    # 4. The parent's open call_agent carries the child's real answer, exactly
    #    once, on the real fid — delivered directly from the captured result.
    parent_r = pool2.instances[PARENT]
    delivered = [m for m in parent_r.conversation
                 if _field(m, 'role') == FUNCTION and _field(m, 'name') == 'call_agent']
    assert len(delivered) == 1, (
        f'expected exactly one call_agent result; got {len(delivered)} — '
        'the open call_agent stranded (the bug)')
    assert _field(delivered[0], 'content') == CHILD_ANSWER
    assert (_field(delivered[0], 'extra') or {}).get('function_id') == CALL_FID

    # 5. Neither member is stranded SLEEPING, and the cleanly-completed child is
    #    never re-driven (the parent is kicked exactly once).
    assert parent_r.state is not AgentState.SLEEPING
    assert pool2.instances[CHILD].state is not AgentState.SLEEPING
    assert kicked == [PARENT], f'unexpected kick set: {kicked}'

    # 6. Consume-once: the driven envelope copy carries the flipped marks
    #    (persisted via the envelope write-back in production).
    assert parent_snap.park_state == ParkState.IDLE_PARKED.value
    assert ops[0]['resolved_on_restore'] is True
