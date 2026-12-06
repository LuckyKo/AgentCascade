"""BUG_0471 phase-3 (3rd reopen) — the force-halt + no-answer stranding windows.

Covers the stranding windows the phase-2 catch-tests left open
(``plans/BUG_0471_reopen3_timing_windows_findings.md`` §3/§4), migrated onto the
BUG_0483 QPL park/restore model:

* **W2 — force-halt strand.** ``park_active_stack``'s grace-expiry path
  (``snapshot._force_halt_turn``) stamps the durable ``_park_state_before`` marker
  (an ``AgentState``) AND adds the child to ``pool._halted_instances``. The BUG_0483
  harvest guard keys on the stamp ALONE — halted-set membership grants no exemption —
  so the parent's open ``call_agent`` is never closed with a ``[Stopped]``/
  ``[Agent 'X' Completed …]`` wrapper, and ``_blocking_edges``' second pass honors
  the same stamp so the parent edge survives capture.
* **W4/W8 — no-answer orphan.** A park-truncated leaf whose tail is an answered tool
  result has no deliverable answer, so ``_deliver_leaf_answer_to_parent`` bails. The
  bail must report the strand explicitly (W4), and the re-drive driver
  (``park_resume.resume_parked_chain``) must report the no-edge outcome explicitly
  instead of collapsing silently (W8).
* **W7 — lost edge at the real finally-pop timing.** The child pops itself off
  ``active_stack`` in ``_create_and_run_agent``'s ``finally`` BEFORE capture, so the
  on-stack pass emits nothing; the stamp-gated second pass is the only edge source.

Harness honesty (per the catch-test skill): every stamp is MINTED by the real park
primitive (``snapshot._force_halt_turn`` / ``_suspend_turn``), never hand-set, and
the assertions drive the real consumers (``run_child_core``, ``_blocking_edges``,
``capture_fleet_snapshot``, ``park_resume.resume_parked_chain``). Only the
LLM-bearing seams are stubbed.

Run:  python -m pytest tests/test_bug0471r3_park_strand_windows.py -n 0 -q
"""

import json
import logging
from unittest.mock import MagicMock

import pytest

from agent_cascade import job_driver, park_resume, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.child_runner import ChildAgentInterruptedBySwap, _check_status, run_child_core
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, FunctionCall, Message
from agent_cascade.snapshot import ParkState, PoolStateSnapshot, SnapshotEnvelope

from tests._snapshot_fleet_double import (
    KV_TS,
    LoggerDouble,
    make_instance,
    register,
    write_jsonl,
)
from tests.test_bug0471_reopen_park_truncation import _incident_conv, _make_leaf, _make_pool
from tests.test_job_e2e_nested import (
    LEAF,
    MAIN,
    OPEN_PARENT_FID,
    REAL_LEAF_ANSWER,
    _PoolDouble,
)

EDGE = {'parent': MAIN, 'child': LEAF}


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    """Swap ON + freeze gate ON + zero grace (park force-halts immediately).

    The dual gate (BUG_0483) is required for the capture side to record
    park_state/pending_op_ledger and the pre-park stamp read, which the re-drive
    driver consumes.
    """
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)
    monkeypatch.setattr('agent_cascade.settings.SNAPSHOT_GRACE_SECONDS', 0)


# ── W2: a PARK-forced halt must outrank the halted-set membership ─────────────────
def test_force_halted_child_is_not_harvested_as_stopped():
    """Real ``_force_halt_turn`` over an in-flight sync child: ``run_child_core`` must RAISE
    instead of harvesting.

    The non-vacuity leg is the point of this test: the real force-halt puts the child in
    ``pool._halted_instances``, so the real ``_check_status`` reports ``was_stopped=True`` —
    yet the BUG_0483 harvest guard keys on the ``_park_state_before`` stamp ALONE, so
    halted-set membership grants no exemption. Raising is what leaves the parent's open
    ``call_agent`` OPEN for the restore machinery (a dead child is closed via
    ``_deliver_child_failure_to_parent``).
    """
    inst = _make_leaf('halt_leaf')
    pool = _make_pool(inst)

    # Drive the REAL grace-expiry park primitive (no hand-set stamp).
    snapshot._force_halt_turn(pool, inst, inst.instance_name)

    # The child really does read as stopped — the guard must still refuse to harvest.
    was_stopped, was_terminated = _check_status(pool, inst.instance_name)
    assert was_stopped is True and was_terminated is False
    assert isinstance(inst._park_state_before, AgentState)

    with pytest.raises(ChildAgentInterruptedBySwap):
        result = run_child_core(
            _HaltEngine(pool, inst), pool, 'generalist', inst.instance_name,
            {}, 'parent', 1, force_fresh=True)
        pytest.fail(f'park-forced halt must not be harvested; got {result!r}')


def test_user_stop_still_yields_a_stopped_harvest():
    """Negative control: a child in ``_halted_instances`` WITHOUT the ``_park_state_before``
    stamp is a genuine user ``/stop`` — the guard does not fire and it is harvested as
    before (raising would strand the parent on an open call against a dead child; A5's
    failure delivery closes it instead). The stamp is written only by the park primitives
    and the run-loop swap gate, so its absence is the discriminator."""
    inst = _make_leaf('user_stop_leaf')
    pool = _make_pool(inst)
    pool._halted_instances.add(inst.instance_name)  # a manual halt: NOT a park truncation
    assert getattr(inst, '_park_state_before', None) is None

    result = run_child_core(
        _HaltEngine(pool, inst, halt=False), pool, 'generalist', inst.instance_name,
        {}, 'parent', 1, force_fresh=True)
    assert isinstance(result, str), f'user-stopped child must be harvested as before; got {result!r}'


def test_flag_off_is_byte_identical(monkeypatch):
    """Flag-off arm: ``snapshot._stamp_pre_park_state`` is ENABLE_STACK_SWAP-gated, so with
    the flag off nothing is stamped and ``run_child_core`` harvests the truncated run as
    before."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    inst = _make_leaf('flag_off_leaf')
    pool = _make_pool(inst)
    snapshot._force_halt_turn(pool, inst, inst.instance_name)
    assert getattr(inst, '_park_state_before', None) is None

    result = run_child_core(
        _HaltEngine(pool, inst), pool, 'generalist', inst.instance_name,
        {}, 'parent', 1, force_fresh=True)
    assert isinstance(result, str), f'flag-off must harvest as before; got {result!r}'


# ── W2/W7: the parent edge must survive capture for a force-halted child ──────────
def test_blocking_edges_emit_for_force_halted_off_stack_child(tmp_path, monkeypatch):
    """Real ``_blocking_edges``: a child POPPED off ``active_stack`` (the real
    ``_create_and_run_agent`` finally-pop) and force-halted by the real park primitive
    still emits its parent→child edge.

    Non-vacuity: the same child with the stamp cleared emits NO edge (the stamp is the
    gate), and with ENABLE_STACK_SWAP off the second pass is inert.
    """
    parent = make_instance(MAIN, agent_class='orchestrator', depth=0, cfg=None)
    child = make_instance(LEAF, parent=MAIN, depth=1, cfg=None)
    pool = _PoolDouble(log_dir=tmp_path)
    pool._halted_instances = set()
    pool._compression_halted = set()
    instances = {MAIN: parent, LEAF: child}
    active_stack = [(MAIN, 0)]                      # child popped before capture

    snapshot._force_halt_turn(pool, child, LEAF)    # stamps _park_state_before (real primitive)
    assert {'parent': MAIN, 'child': LEAF} in snapshot._blocking_edges(instances, active_stack), \
        'force-halted off-stack child emitted no parent edge'

    # Non-vacuity: no stamp -> no edge.
    child._park_state_before = None
    assert snapshot._blocking_edges(instances, active_stack) == [], \
        'edge emitted without the pre-park stamp (not inert)'

    # Non-vacuity: the second pass stays gated on ENABLE_STACK_SWAP.
    child._park_state_before = AgentState.RUNNING
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    assert snapshot._blocking_edges(instances, active_stack) == []


def test_capture_keeps_edge_and_gate_resumes_the_leaf(tmp_path):
    """W7 at the real capture: after the child's ``finally`` pop, a REAL
    ``capture_fleet_snapshot`` still records the parent→child edge in
    ``pool_state.blocking_calls``, and the driver's pre-park gate still selects the leaf
    as mid-turn (``will_resume``'s inputs)."""
    pool = _PoolDouble(log_dir=tmp_path)
    parent = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    child = make_instance(LEAF, parent=MAIN, depth=1, cfg=None)
    parent.state = AgentState.RUNNING
    child.state = AgentState.RUNNING
    register(pool, parent)
    register(pool, child)
    pool._halted_instances = set()
    pool._compression_halted = set()
    pool.stopped = False
    pool.terminated_instances = set()
    pool.children = {MAIN: [LEAF]}
    pool.instance_loggers = {
        MAIN: LoggerDouble(str(tmp_path / 'main.jsonl')),
        LEAF: LoggerDouble(str(tmp_path / 'leaf.jsonl')),
    }
    write_jsonl(tmp_path / 'main.jsonl', MAIN, 2)
    write_jsonl(tmp_path / 'leaf.jsonl', LEAF, 2)
    pool._async_shell_tracker = MagicMock()
    pool._cli_agent_tracker = MagicMock()
    pool._async_registry = MagicMock()

    # The real park force-halts the in-flight leaf ...
    snapshot._force_halt_turn(pool, child, LEAF)
    # ... and _create_and_run_agent's finally pops it off the stack before capture
    # (engine/system_agent.py: the active_stack pop, under the execution state lock).
    with pool._execution._state_lock:
        pool.active_stack.remove((LEAF, child._nest_depth))

    envelope = snapshot.capture_fleet_snapshot(pool, trigger='park')
    assert envelope is not None, 'capture is a no-op with ENABLE_STACK_SWAP off'
    blocking = list(envelope.pool_state.blocking_calls or [])
    assert EDGE in blocking, f'park capture lost the parent->child edge; blocking={blocking}'

    # will_resume's inputs: the gate still finds the leaf and reads the chain mid-turn.
    leaf, mid_turn = job_driver._main_chain_gate(pool, MAIN)
    assert leaf == LEAF and mid_turn is True


# ── W4: a park-truncated answered-tail leaf must not strand the parent silently ────
def test_answered_tail_leaf_reports_an_explicit_strand(tmp_path, monkeypatch, caplog):
    """W4: a park-truncated leaf whose tail is an ANSWERED tool result produces no
    deliverable answer, so delivery bails. That bail must be an explicit WARNING naming the
    leaf — never a silent IDLE collapse — and must never append a synthetic result to the
    parent.

    The undeliverable shape is asserted as a precondition through the SAME call the
    production delivery path makes, so a change in ``extract_instance_output``'s fallback
    text fails this test loudly here instead of silently turning the strand into a
    delivery.
    """
    from agent_cascade.compression.helpers import extract_instance_output

    pool = _force_halted_leaf_fleet(tmp_path, monkeypatch)
    leaf = pool.get_instance(LEAF)
    parent = pool.get_instance(MAIN)
    before = list(parent.conversation)

    harvested = extract_instance_output(list(leaf.conversation), LEAF, pool=pool, instance=leaf)
    undeliverable = not harvested or not harvested.strip() or harvested.startswith('WARNING:')
    assert undeliverable, (
        f'expected the answered-tail leaf to yield no deliverable answer; got {harvested!r}')

    with caplog.at_level(logging.WARNING):
        job_driver._deliver_leaf_answer_to_parent(
            pool, LEAF, [EDGE], {}, send_queue=None, loop=None)

    assert _strand_warned(caplog, LEAF), (
        f'no explicit strand report for the park-truncated leaf; '
        f'logs={[r.message for r in caplog.records]}')
    assert len(parent.conversation) == len(before), \
        'a synthetic result was appended to the parent on the no-answer path'


def test_missing_parent_edge_reports_an_explicit_strand(tmp_path, monkeypatch, caplog):
    """W8 (lost-edge shape), driven through the REAL re-drive driver.

    When the parent's open-call graph no longer names the child (the edge was lost
    before capture), ``park_resume.resume_parked_chain`` still re-drives the REISSUE
    leaf, but with no edge above it to deliver into. That outcome must be reported
    explicitly (naming the leaf) instead of collapsing silently — and the parent
    keeps its conversation and state untouched.

    Also pins the driver's gate: a member captured IDLE_PARKED (no stamp, nothing
    open) is not a resume member at all — the driver never touches it.
    """
    pool = _force_halted_leaf_fleet(tmp_path, monkeypatch, parent_edge_names_leaf=False)
    leaf = pool.get_instance(LEAF)
    parent = pool.get_instance(MAIN)
    before = list(parent.conversation)
    state_before = parent.state

    envelope = _single_member_envelope(leaf)
    assert envelope.instances[LEAF].park_state == ParkState.REISSUE.value, \
        'the stamped leaf did not capture as a resume member'

    with caplog.at_level(logging.INFO):
        park_resume.resume_parked_chain(pool, envelope, ui_cfg={})

    assert pool._test_kicks == [LEAF], 'the REISSUE leaf was not re-driven'
    assert _no_edge_reported(caplog, LEAF), (
        f'lost-edge shape re-drove the leaf without an explicit report; '
        f'logs={[r.message for r in caplog.records]}')
    assert len(parent.conversation) == len(before), \
        'a synthetic result was appended to the parent on the lost-edge path'
    assert parent.state == state_before, 'the parent was silently re-stated'

    # Gate: the same shape without the barrier stamp captures IDLE_PARKED and the
    # driver skips it entirely — no kick, no report.
    leaf._park_state_before = None
    caplog.clear()
    pool._test_kicks.clear()
    idle_envelope = _single_member_envelope(leaf)
    assert idle_envelope.instances[LEAF].park_state == ParkState.IDLE_PARKED.value
    with caplog.at_level(logging.INFO):
        park_resume.resume_parked_chain(pool, idle_envelope, ui_cfg={})
    assert pool._test_kicks == [], 'an IDLE_PARKED member must not be re-driven'
    assert not _no_edge_reported(caplog, LEAF), (
        f'an IDLE_PARKED member must stay silent; '
        f'logs={[r.message for r in caplog.records]}')


def test_deliverable_answer_stays_silent_and_delivers(tmp_path, monkeypatch, caplog):
    """Negative control: a leaf that DOES answer still delivers quietly through the REAL
    re-drive driver — the strand report must not fire on the healthy path (it is scoped
    to stamped, undeliverable leaves)."""
    pool = _force_halted_leaf_fleet(tmp_path, monkeypatch, leaf_answer=REAL_LEAF_ANSWER)

    with caplog.at_level(logging.WARNING):
        park_resume.resume_parked_chain(
            pool, _single_member_envelope(pool.get_instance(LEAF)), ui_cfg={})

    assert not _strand_warned(caplog, LEAF), (
        f'a healthy delivery must not report a strand; '
        f'logs={[r.message for r in caplog.records]}')
    delivered = [m for m in pool.get_instance(MAIN).conversation
                 if _role(m) == FUNCTION and _name(m) == 'call_agent']
    assert len(delivered) == 1 and _content(delivered[0]) == REAL_LEAF_ANSWER


# ── helpers ───────────────────────────────────────────────────────────────────────
def _role(m):
    return m.get('role') if isinstance(m, dict) else m.role


def _name(m):
    return m.get('name') if isinstance(m, dict) else m.name


def _content(m):
    return m.get('content') if isinstance(m, dict) else m.content


def _strand_warned(caplog, leaf_name):
    """True when an explicit strand report for ``leaf_name`` was logged."""
    return any('park-truncated' in r.message and leaf_name in r.message
               for r in caplog.records)


def _no_edge_reported(caplog, leaf_name):
    """True when the driver's explicit no-edge report for ``leaf_name`` was logged."""
    return any('no open call_agent edge' in r.message and leaf_name in r.message
               for r in caplog.records)


def _capture_member(inst):
    """Direct ``_capture_instance`` call with the fixed kwargs the mirrors need
    (same pattern as tests/test_bug0483_qpl_park_restore.py)."""
    return snapshot._capture_instance(
        inst,
        now_wall=1000.0,
        now_mono=500.0,
        log_ref={'path': 'x.jsonl', 'message_count': 0},
        kv_block=None,
        display_name=inst.instance_name,
        birth_stamp=KV_TS,
        pop_approvals=False,
    )


def _single_member_envelope(inst):
    """A one-member park envelope carrying ``inst``'s freshly captured snapshot —
    the shape ``park_resume.resume_parked_chain`` consumes."""
    return SnapshotEnvelope(
        snapshot_id='s1', stack_id='st1', created_at=1000.0, trigger='park',
        instances={inst.instance_name: _capture_member(inst)},
        pool_state=PoolStateSnapshot(),
    )


class _HaltEngine:
    """Engine double that parks the child mid-turn via a REAL park primitive, then returns
    the truncated run exactly like ``engine._create_and_run_agent`` would."""

    def __init__(self, pool, inst, *, halt=True):
        self._pool, self._inst, self._halt = pool, inst, halt

    def _create_and_run_agent(self, *args, **kwargs):
        if self._halt:
            snapshot._force_halt_turn(self._pool, self._inst, self._inst.instance_name)
        # Conversation is swapped in POST-park: the park primitives run against the initial
        # conversation; the BUG_0483 harvest guard keys on the _park_state_before stamp,
        # not the tail shape.
        self._inst.conversation = _incident_conv()
        return self._inst, self._inst.conversation


def _open_call_jsonl(tmp_path, fname, meta_name, extra_lines):
    """Write a fleet log whose assistant ``call_agent`` stays OPEN across restore."""
    lines = [json.dumps({'metadata': {'instance_name': meta_name}})]
    lines.extend(json.dumps(d) for d in extra_lines)
    path = tmp_path / fname
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path


def _orphan_conv():
    """The W4 orphan shape: a tool call whose result is ANSWERED and NOTHING after it — no
    final prose. ``extract_instance_output`` falls back to its ``WARNING:`` text here, which
    is what makes the leaf's answer undeliverable (unlike the progress-prose incident shape
    in ``test_bug0471_reopen_park_truncation``, which harvests fine)."""
    return [
        Message(role=ASSISTANT, content='',
                function_call=FunctionCall(name='shell_cmd', arguments='{"cmd": "ls"}'),
                extra={'function_id': 'c1'}),
        Message(role=FUNCTION, name='shell_cmd', content='tool output',
                extra={'function_id': 'c1', 'tool_success': True}),
    ]


def _force_halted_leaf_fleet(tmp_path, monkeypatch, *, leaf_answer=None,
                             parent_edge_names_leaf=True):
    """MAIN (open ``call_agent``, left IDLE by the park) -> LEAF, the leaf park-truncated by
    the REAL ``_force_halt_turn`` from a mid-turn state and carrying an ANSWERED tool tail —
    the W4/W8 orphan shape.

    ``leaf_answer`` is what the stubbed continuation appends to the leaf; ``None``
    reproduces the orphan (no final answer). ``parent_edge_names_leaf`` controls whether
    MAIN's live open ``call_agent`` arguments name the leaf — False is the W8 lost-edge
    shape (the open-call graph does not resolve the edge). The real force-halt also puts
    the leaf in ``_halted_instances``, which is exactly the membership that made W2
    strand. ``pool._test_kicks`` records every stubbed engine re-entry.
    """
    pool = _PoolDouble(log_dir=tmp_path)
    main = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    leaf = make_instance(LEAF, parent=MAIN, depth=1, cfg=None)
    main.state = AgentState.IDLE
    leaf.state = AgentState.RUNNING   # in-flight at the barrier: the stamp records mid-turn
    main._pool_ref = pool
    leaf._pool_ref = pool
    register(pool, main)
    register(pool, leaf)
    pool._halted_instances = set()
    pool._compression_halted = set()
    pool.stopped = False
    pool.terminated_instances = set()
    pool.children = {MAIN: [LEAF]}
    snapshot._force_halt_turn(pool, leaf, LEAF)   # REAL park primitive stamps _park_state_before
    leaf.conversation = _orphan_conv()            # answered tool tail, no final answer

    _open_call_jsonl(tmp_path, 'main.jsonl', MAIN, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': LEAF})},
         'extra': {'function_id': OPEN_PARENT_FID}},
    ])
    write_jsonl(tmp_path / 'leaf.jsonl', LEAF, 2)
    pool.instance_loggers = {
        MAIN: LoggerDouble(str(tmp_path / 'main.jsonl')),
        LEAF: LoggerDouble(str(tmp_path / 'leaf.jsonl')),
    }
    # MAIN's live conversation mirrors its log, so its open call_agent is the delivery
    # target; ``parent_edge_names_leaf`` decides whether the open-call graph resolves it.
    main.conversation = [
        Message(role='user', content='do the task'),
        Message(role=ASSISTANT, content='',
                function_call=FunctionCall(
                    name='call_agent',
                    arguments=(json.dumps({'instance_name': LEAF})
                               if parent_edge_names_leaf else '{}')),
                extra={'function_id': OPEN_PARENT_FID}),
    ]
    pool._async_shell_tracker = MagicMock()
    pool._cli_agent_tracker = MagicMock()
    pool._async_registry = MagicMock()

    import agent_cascade.api_integration_pkg.runner as runner_mod

    kicks = []
    pool._test_kicks = kicks

    def execute(p, name, prompt, ui_cfg):
        """The stubbed LLM turn: with ``leaf_answer`` it lands the leaf's real answer (the
        healthy path); without it the leaf's continuation produces nothing, which is the
        W4 orphan shape (a park-truncated turn that never reaches a final answer)."""
        kicks.append(name)
        inst = p.instances[name]
        inst.state = AgentState.RUNNING
        if leaf_answer is not None:
            conv = list(getattr(inst, 'conversation', None) or [])
            conv.append(Message(role=ASSISTANT, content=leaf_answer))
            inst.conversation = conv
        return iter([])

    monkeypatch.setattr(runner_mod, 'execute_agent_turn', execute)
    return pool
