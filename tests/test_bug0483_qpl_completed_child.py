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
from types import SimpleNamespace

import pytest

from agent_cascade import park_resume, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.job_driver import _append_open_call_agent_result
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

CHILD_A = 'coder_qpl_child_a'
CHILD_B = 'coder_qpl_child_b'
FID_A = 'call_parent_to_child_a'
FID_B = 'call_parent_to_child_b'
ANSWER_A = 'FINAL ANSWER A: the first task is done'
ANSWER_B = 'FINAL ANSWER B: the second task is done'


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


def test_two_completed_children_each_answer_own_edge(tmp_path, monkeypatch):
    """A parent holding TWO simultaneously-open ``call_agent`` children whose
    answers both land before the park: capture must emit one op per edge, each
    carrying its OWN ``function_id`` and its own harvested ``captured_result``,
    and restore must deliver each answer on its OWN edge. The trailing edge
    belongs to the SECOND child, so trailing-only pairing would put ANSWER_A on
    fidB's edge and leave fidA's open (mispair + dropped answer)."""
    args_a = json.dumps({'instance_name': CHILD_A, 'task': 'first job'})
    args_b = json.dumps({'instance_name': CHILD_B, 'task': 'second job'})

    pool = PoolDouble(log_dir=tmp_path)
    parent = make_instance(PARENT, agent_class='orchestrator', depth=0, cfg=None)
    child_a = make_instance(CHILD_A, parent=PARENT, depth=1, cfg=None)
    child_b = make_instance(CHILD_B, parent=PARENT, depth=1, cfg=None)
    parent._pool_ref = pool
    child_a._pool_ref = pool
    child_b._pool_ref = pool
    parent.state = AgentState.RUNNING     # blocked parent, mid-dispatch
    child_a.state = AgentState.IDLE       # both children cleanly completed
    child_b.state = AgentState.IDLE
    parent.conversation = [
        {'role': 'user', 'content': 'do both tasks'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args_a},
         'extra': {'function_id': FID_A}},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args_b},
         'extra': {'function_id': FID_B}},
    ]
    child_a.conversation = [
        {'role': 'user', 'content': 'first job'},
        {'role': 'assistant', 'content': ANSWER_A},
    ]
    child_b.conversation = [
        {'role': 'user', 'content': 'second job'},
        {'role': 'assistant', 'content': ANSWER_B},
    ]
    register(pool, parent)
    register(pool, child_a)
    register(pool, child_b)
    pool.children = {PARENT: [CHILD_A, CHILD_B]}

    # Both open edges must survive the restore rebuild (the log carries the full
    # dict shape incl. each assistant's own extra.function_id), and each child's
    # plain-text final answer must survive for the capture-side harvest.
    _open_call_jsonl(tmp_path, 'parent.jsonl', PARENT, [
        {'role': 'user', 'content': 'do both tasks'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args_a},
         'extra': {'function_id': FID_A}},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args_b},
         'extra': {'function_id': FID_B}},
    ])
    _open_call_jsonl(tmp_path, 'child_a.jsonl', CHILD_A, [
        {'role': 'user', 'content': 'first job'},
        {'role': 'assistant', 'content': ANSWER_A},
    ])
    _open_call_jsonl(tmp_path, 'child_b.jsonl', CHILD_B, [
        {'role': 'user', 'content': 'second job'},
        {'role': 'assistant', 'content': ANSWER_B},
    ])
    pool.instance_loggers = {
        PARENT: LoggerDouble(str(tmp_path / 'parent.jsonl')),
        CHILD_A: LoggerDouble(str(tmp_path / 'child_a.jsonl')),
        CHILD_B: LoggerDouble(str(tmp_path / 'child_b.jsonl')),
    }

    # 1. REAL capture: one op per open edge, each carrying its OWN function_id
    #    and its own harvested answer.
    env = snapshot.capture_fleet_snapshot(pool)
    parent_snap = env.instances[PARENT]
    assert parent_snap.park_state == ParkState.REISSUE.value
    ops = parent_snap.pending_op_ledger
    assert len(ops) == 2 and all(op['kind'] == 'call_agent_child' for op in ops)
    ops_by_fid = {op.get('function_id'): op for op in ops}
    assert set(ops_by_fid) == {FID_A, FID_B}, (
        'each call_agent_child op must carry its open edge function_id')
    assert ops_by_fid[FID_A].get('captured_result') == ANSWER_A
    assert ops_by_fid[FID_B].get('captured_result') == ANSWER_B

    # 2. REAL restore into a fresh pool + REAL driver (only the LLM seam stubbed).
    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, env)

    kicked = []

    def _execute(pool_arg, instance_name, prompt, ui_cfg=None, **kwargs):
        kicked.append(instance_name)
        return iter(())

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _execute)
    park_resume.resume_parked_chain(pool2, env)

    # 3. Delivery: exactly one call_agent result PER edge, each carrying its own
    #    child's answer — no mispair, no dropped answer.
    parent_r = pool2.instances[PARENT]
    delivered = [m for m in parent_r.conversation
                 if _field(m, 'role') == FUNCTION and _field(m, 'name') == 'call_agent']
    assert len(delivered) == 2, (
        f'expected one result per open edge; got {len(delivered)} — trailing-only '
        'pairing mispairs/drops when a parent holds several call_agent children')
    by_fid = {(_field(m, 'extra') or {}).get('function_id'): _field(m, 'content')
              for m in delivered}
    assert by_fid == {FID_A: ANSWER_A, FID_B: ANSWER_B}

    # 4. Neither member stranded SLEEPING; the parent is kicked exactly once and
    #    the cleanly-completed children are never re-driven.
    assert parent_r.state is not AgentState.SLEEPING
    assert pool2.instances[CHILD_A].state is not AgentState.SLEEPING
    assert pool2.instances[CHILD_B].state is not AgentState.SLEEPING
    assert kicked == [PARENT], f'unexpected kick set: {kicked}'

    # 5. Consume-once: both ops resolved on the driven envelope copy.
    assert all(op['resolved_on_restore'] is True for op in ops)


def test_append_open_call_agent_result_pairing_legs():
    """The delivery primitive's pairing legs, driven directly: WITHOUT
    ``function_id`` it still pairs the trailing open edge (the back-compat leg —
    older envelopes carry no fid on the op), and a ``function_id`` that matches
    no open edge appends NOTHING (no mispair, no dangling result)."""
    def _parent_with_open_call(fid):
        return SimpleNamespace(
            instance_name=PARENT,
            conversation=[
                {'role': 'user', 'content': 'do the task'},
                {'role': 'assistant', 'content': '',
                 'function_call': {'name': 'call_agent', 'arguments': '{}'},
                 'extra': {'function_id': fid}},
            ],
        )

    # Trailing fallback: no function_id -> the open edge is answered.
    parent = _parent_with_open_call('fidX')
    fn_msg = _append_open_call_agent_result(parent, 'X')
    assert fn_msg is not None
    assert _field(fn_msg, 'role') == FUNCTION
    assert _field(fn_msg, 'name') == 'call_agent'
    assert _field(fn_msg, 'content') == 'X'
    assert (_field(fn_msg, 'extra') or {}).get('function_id') == 'fidX'
    assert len(parent.conversation) == 3

    # Missing edge: a function_id matching no open call_agent -> no append at all.
    parent2 = _parent_with_open_call('fidX')
    before = len(parent2.conversation)
    assert _append_open_call_agent_result(parent2, 'X', function_id='fidZZZ') is None
    assert len(parent2.conversation) == before
