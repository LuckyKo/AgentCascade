"""BUG_0471 slice-C residual (reproducer): in-flight cascade delivery pairs by function_id.

A parent holding TWO simultaneously-open ``call_agent`` children that are both
ALIVE and IN-FLIGHT (started, non-quiescent — their turns were cut mid-tool-call,
so capture records NO ``captured_result``) cannot take the ledger's captured-result
path: each op defers to the child's own bottom-up re-drive, and the answer is
delivered up the open-call graph via ``park_resume._chain_edges`` ->
``job_driver._deliver_leaf_answer_to_parent``.

The residual: that cascade must pair each answer to its OWN open ``call_agent``
edge by ``function_id``. With only the trailing-edge scan, the first child's
answer lands on the TRAILING edge (mispair) and the second child's answer
strands — no open trailing ``call_agent`` left to close.

Shape: FID_A is the NON-trailing edge, FID_B the trailing one. Drive the REAL
``park_resume.resume_parked_chain`` over fleet doubles (only the LLM seam is
stubbed; the stub simulates each re-driven child finishing with its answer).
Both answers must land as FUNCTION records, each with ``extra.function_id``
matching its OWN edge.

Run:  python -m pytest tests/test_bug0471_inflight_cascade_fid.py -q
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


PARENT = 'coder_inflight_parent'
CHILD_A = 'coder_inflight_child_a'
CHILD_B = 'coder_inflight_child_b'
FID_A = 'call_parent_to_child_a'   # non-trailing open edge
FID_B = 'call_parent_to_child_b'   # trailing open edge
TOOL_FID_A = 'call_child_a_tool'   # the children's own cut-mid-turn tool calls
TOOL_FID_B = 'call_child_b_tool'
ANSWER_A = 'FINAL ANSWER A: the first task is done'
ANSWER_B = 'FINAL ANSWER B: the second task is done'


def _field(m, key):
    """Read ``key`` from a dict- or object-shaped conversation message."""
    return m.get(key) if isinstance(m, dict) else getattr(m, key, None)


@pytest.fixture(autouse=True)
def _freeze_gate_on(monkeypatch):
    """The QPL ledger/park_state only exist under the dual gate (byte-identity
    contract: with the gate OFF the cascade never runs at all)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)


def test_two_inflight_children_each_answer_own_edge(tmp_path, monkeypatch):
    """Parent P holds two open ``call_agent`` children A and B, both in-flight
    (each ends on an unanswered tool call — no ``captured_result`` on either op).
    After restore + ``resume_parked_chain`` each child is re-driven, and each
    finished answer must be delivered on its OWN open edge by ``function_id`` —
    FID_A's answer on the NON-trailing edge, FID_B's on the trailing one."""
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
    child_a.state = AgentState.RUNNING    # both children cut mid-turn (in-flight)
    child_b.state = AgentState.RUNNING
    parent.conversation = [
        {'role': 'user', 'content': 'do both tasks'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args_a},
         'extra': {'function_id': FID_A}},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args_b},
         'extra': {'function_id': FID_B}},
    ]
    # In-flight tail: each child ends on an UNANSWERED tool call, so capture
    # classifies it REISSUE and records NO captured_result on the parent's op.
    child_a.conversation = [
        {'role': 'user', 'content': 'first job'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{"cmd": "echo a"}'},
         'extra': {'function_id': TOOL_FID_A}},
    ]
    child_b.conversation = [
        {'role': 'user', 'content': 'second job'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{"cmd": "echo b"}'},
         'extra': {'function_id': TOOL_FID_B}},
    ]
    register(pool, parent)
    register(pool, child_a)
    register(pool, child_b)
    pool.children = {PARENT: [CHILD_A, CHILD_B]}

    # The log carries the full dict shape (assistant function_call + own
    # extra.function_id) so every open edge survives the restore rebuild.
    _open_call_jsonl(tmp_path, 'parent.jsonl', PARENT, parent.conversation)
    _open_call_jsonl(tmp_path, 'child_a.jsonl', CHILD_A, child_a.conversation)
    _open_call_jsonl(tmp_path, 'child_b.jsonl', CHILD_B, child_b.conversation)
    pool.instance_loggers = {
        PARENT: LoggerDouble(str(tmp_path / 'parent.jsonl')),
        CHILD_A: LoggerDouble(str(tmp_path / 'child_a.jsonl')),
        CHILD_B: LoggerDouble(str(tmp_path / 'child_b.jsonl')),
    }

    # 1. REAL capture: one op per open edge, each carrying its OWN function_id
    #    and NO captured_result (both children in-flight — the deferred path).
    env = snapshot.capture_fleet_snapshot(pool)
    ops = env.instances[PARENT].pending_op_ledger
    child_ops = [op for op in ops if op['kind'] == 'call_agent_child']
    assert len(child_ops) == 2, f'expected one op per open edge; got {ops}'
    ops_by_fid = {op.get('function_id'): op for op in child_ops}
    assert set(ops_by_fid) == {FID_A, FID_B}
    assert all('captured_result' not in op for op in child_ops), (
        'in-flight children must defer to their own re-drive — no captured_result')
    for child in (CHILD_A, CHILD_B):
        assert env.instances[child].park_state == ParkState.REISSUE.value, (
            f'{child} is in-flight and must be re-driven')

    # 2. REAL restore into a fresh pool + REAL driver. The stubbed LLM seam
    #    simulates each re-driven child finishing its turn with its answer.
    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, env)

    answers = {CHILD_A: ANSWER_A, CHILD_B: ANSWER_B}
    kicked = []

    def _execute(pool_arg, instance_name, prompt, ui_cfg=None, **kwargs):
        kicked.append(instance_name)
        inst = pool2.instances.get(instance_name)
        if inst is not None and instance_name in answers:
            inst.conversation.append(
                {'role': 'assistant', 'content': answers[instance_name]})
        return iter(())

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _execute)
    park_resume.resume_parked_chain(pool2, env)

    # 3. Delivery: exactly one call_agent result PER edge, each carrying its own
    #    child's answer — FID_A lands on the NON-trailing edge (the trailing
    #    scan alone would mispair it onto FID_B and strand FID_A's answer).
    parent_r = pool2.instances[PARENT]
    delivered = [m for m in parent_r.conversation
                 if _field(m, 'role') == FUNCTION and _field(m, 'name') == 'call_agent']
    assert len(delivered) == 2, (
        f'expected one result per open edge; got {len(delivered)} — trailing-only '
        'pairing mispairs/strands when several in-flight children share one parent')
    by_fid = {(_field(m, 'extra') or {}).get('function_id'): _field(m, 'content')
              for m in delivered}
    assert by_fid == {FID_A: ANSWER_A, FID_B: ANSWER_B}, (
        'each answer must land on its OWN open call_agent edge')

    # 4. Every member was re-driven and none is stranded SLEEPING.
    assert {CHILD_A, CHILD_B, PARENT} <= set(kicked), f'unexpected kick set: {kicked}'
    for name in (PARENT, CHILD_A, CHILD_B):
        assert pool2.instances[name].state is not AgentState.SLEEPING, (
            f'{name} stranded SLEEPING')

    # 5. Consume-once: every ledger op resolved on the driven envelope copy.
    assert all(op['resolved_on_restore'] is True
               for snap in env.instances.values()
               for op in snap.pending_op_ledger)
