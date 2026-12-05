"""BUG_0471 phase-3 (3rd reopen) — the force-halt + no-answer stranding windows.

Covers the two zero-coverage windows the phase-2 catch-tests left open
(``plans/BUG_0471_reopen3_timing_windows_findings.md`` §3/§4):

* **W2 — force-halt strand.** ``park_active_stack``'s grace-expiry path
  (``snapshot._force_halt_turn``) stamps ``_park_truncated`` AND adds the child to
  ``pool._halted_instances``, so the child_runner guard's ``not (was_stopped or
  was_terminated)`` clause used to SKIP the refusal → the parent's open ``call_agent``
  was closed with a ``[Stopped]``/``[Agent 'X' Completed …]`` wrapper. The guard now lets
  a PARK-forced halt outrank the halted-set membership (a user ``/stop`` never stamps the
  marker), and ``_blocking_edges``' second pass honors the same marker so the parent edge
  survives capture.
* **W4/W8 — no-answer orphan.** A park-truncated leaf whose tail is an answered tool
  result has no deliverable answer, so ``_deliver_leaf_answer_to_parent`` bailed out
  SILENTLY and the parent kept a dangling ``call_agent`` with nothing in the log to show
  for it. The bail-outs now report the strand explicitly.
* **W7 — lost edge at the real finally-pop timing.** The child pops itself off
  ``active_stack`` in ``_create_and_run_agent``'s ``finally`` BEFORE capture, so the
  on-stack pass emits nothing; the marker-gated second pass is the only edge source.

Harness honesty (per the catch-test skill): every marker is MINTED by the real park
primitive (``snapshot._force_halt_turn`` / ``_suspend_turn``), never hand-set, and the
assertions drive the real consumers (``run_child_core``, ``_blocking_edges``,
``capture_fleet_snapshot``, ``resume_restored_chain``). Only the LLM-bearing seams are
stubbed.

Run:  python -m pytest tests/test_bug0471r3_park_strand_windows.py -n 0 -q
"""

import json
import logging
from unittest.mock import MagicMock

import pytest

from agent_cascade import job_driver, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.child_runner import ChildAgentInterruptedBySwap, _check_status, run_child_core
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, FunctionCall, Message

from tests._snapshot_fleet_double import (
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
    """Swap ON + zero grace, matching the job-e2e suite (park force-halts immediately)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.SNAPSHOT_GRACE_SECONDS', 0)


# ── W2: a PARK-forced halt must outrank the halted-set membership ─────────────────
def test_force_halted_child_is_not_harvested_as_stopped():
    """Real ``_force_halt_turn`` over an in-flight sync child: ``run_child_core`` must RAISE
    instead of harvesting.

    The non-vacuity leg is the point of this test: the real force-halt puts the child in
    ``pool._halted_instances``, so the real ``_check_status`` reports ``was_stopped=True``
    — exactly the value that made the pre-fix guard skip the refusal and mint the fake
    ``[Stopped]`` / ``[Agent 'X' Completed …]`` close of the parent's open ``call_agent``.
    Raising is what leaves that call OPEN for the restore machinery.
    """
    inst = _make_leaf('halt_leaf')
    pool = _make_pool(inst)

    # Drive the REAL grace-expiry park primitive (no hand-set marker).
    snapshot._force_halt_turn(pool, inst, inst.instance_name)

    # The child really does read as stopped — the guard must still refuse to harvest.
    was_stopped, was_terminated = _check_status(pool, inst.instance_name)
    assert was_stopped is True and was_terminated is False
    assert getattr(inst, '_park_truncated', False) is True
    assert getattr(inst, '_run_interrupted_by_swap', False) is False

    with pytest.raises(ChildAgentInterruptedBySwap):
        result = run_child_core(
            _HaltEngine(pool, inst), pool, 'generalist', inst.instance_name,
            {}, 'parent', 1, force_fresh=True)
        pytest.fail(f'park-forced halt must not be harvested; got {result!r}')


def test_user_stop_still_yields_a_stopped_harvest():
    """Negative control: a child in ``_halted_instances`` WITHOUT the park marker is a
    genuine user ``/stop`` — it must still fall through to the stopped/terminated dismiss
    path, never raise (raising would strand the parent on an open call against a dead
    child). The marker is written only by the park primitives, so its absence is the
    discriminator."""
    inst = _make_leaf('user_stop_leaf')
    pool = _make_pool(inst)
    pool._halted_instances.add(inst.instance_name)  # a manual halt: NOT a park truncation
    assert not getattr(inst, '_park_truncated', False)

    result = run_child_core(
        _HaltEngine(pool, inst, halt=False), pool, 'generalist', inst.instance_name,
        {}, 'parent', 1, force_fresh=True)
    assert isinstance(result, str), f'user-stopped child must be harvested as before; got {result!r}'


def test_flag_off_is_byte_identical(monkeypatch):
    """Flag-off arm: ``_mark_park_truncated`` is ENABLE_STACK_SWAP-gated, so with the flag
    off nothing is stamped and ``run_child_core`` harvests the truncated run exactly as
    before the fix."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    inst = _make_leaf('flag_off_leaf')
    pool = _make_pool(inst)
    snapshot._force_halt_turn(pool, inst, inst.instance_name)
    assert getattr(inst, '_park_truncated', False) is False

    result = run_child_core(
        _HaltEngine(pool, inst), pool, 'generalist', inst.instance_name,
        {}, 'parent', 1, force_fresh=True)
    assert isinstance(result, str), f'flag-off must harvest as before; got {result!r}'


# ── W2/W7: the parent edge must survive capture for a force-halted child ──────────
def test_blocking_edges_emit_for_force_halted_off_stack_child(tmp_path, monkeypatch):
    """Real ``_blocking_edges``: a child POPPED off ``active_stack`` (the real
    ``_create_and_run_agent`` finally-pop) and force-halted by the real park primitive
    still emits its parent→child edge.

    Non-vacuity: the same child with the marker removed emits NO edge (the marker is the
    gate), and with ENABLE_STACK_SWAP off the second pass is inert.
    """
    parent = make_instance(MAIN, agent_class='orchestrator', depth=0, cfg=None)
    child = make_instance(LEAF, parent=MAIN, depth=1, cfg=None)
    pool = _PoolDouble(log_dir=tmp_path)
    pool._halted_instances = set()
    pool._compression_halted = set()
    instances = {MAIN: parent, LEAF: child}
    active_stack = [(MAIN, 0)]                      # child popped before capture

    snapshot._force_halt_turn(pool, child, LEAF)    # mints _park_truncated (real primitive)
    assert {'parent': MAIN, 'child': LEAF} in snapshot._blocking_edges(instances, active_stack), \
        'force-halted off-stack child emitted no parent edge'

    # Non-vacuity: no marker -> no edge.
    child._park_truncated = False
    assert snapshot._blocking_edges(instances, active_stack) == [], \
        'edge emitted without a park-truncation marker (not inert)'

    # Non-vacuity: the second pass stays gated on ENABLE_STACK_SWAP.
    child._park_truncated = True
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
    """W8 (lost-edge shape), driven through the REAL entry point.

    When the child was popped off ``active_stack`` before capture, ``blocking_calls`` comes
    back EMPTY, so ``resume_restored_chain``'s ``has_parent`` is False and
    ``_deliver_leaf_answer_to_parent`` is never called at all — the leaf is kicked, the
    parent keeps its dangling ``call_agent``, and (before the fix) NOTHING was logged. The
    strand must be reported from that branch instead.

    Also asserts the new branch stays marker-gated: the same no-edge shape with a
    NON-park-truncated leaf is a healthy chain and must stay silent.
    """
    pool = _force_halted_leaf_fleet(tmp_path, monkeypatch)
    leaf = pool.get_instance(LEAF)
    parent = pool.get_instance(MAIN)
    before = list(parent.conversation)
    state_before = parent.state

    with caplog.at_level(logging.WARNING):
        job_driver.resume_restored_chain(
            pool, LEAF, [], {}, send_queue=None, loop=None)

    assert _strand_warned(caplog, LEAF), (
        f'lost-edge shape stranded the parent silently; '
        f'logs={[r.message for r in caplog.records]}')
    assert len(parent.conversation) == len(before), \
        'a synthetic result was appended to the parent on the lost-edge path'
    assert parent.state == state_before, 'the parent was silently re-stated'

    # Marker-gating: a no-edge leaf that was NOT park-truncated is a healthy chain.
    leaf._park_truncated = False
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        job_driver.resume_restored_chain(
            pool, LEAF, [], {}, send_queue=None, loop=None)
    assert not _strand_warned(caplog, LEAF), (
        f'a healthy no-edge chain must stay silent; '
        f'logs={[r.message for r in caplog.records]}')


def test_deliverable_answer_stays_silent_and_delivers(tmp_path, monkeypatch, caplog):
    """Negative control: a leaf that DOES answer still delivers quietly — the new WARNING
    must not fire on the healthy path (it is scoped to park-truncated leaves)."""
    pool = _force_halted_leaf_fleet(tmp_path, monkeypatch, leaf_answer=REAL_LEAF_ANSWER)

    with caplog.at_level(logging.WARNING):
        job_driver.resume_restored_chain(
            pool, LEAF, [EDGE], {}, send_queue=None, loop=None)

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


class _HaltEngine:
    """Engine double that parks the child mid-turn via a REAL park primitive, then returns
    the truncated run exactly like ``engine._create_and_run_agent`` would."""

    def __init__(self, pool, inst, *, halt=True):
        self._pool, self._inst, self._halt = pool, inst, halt

    def _create_and_run_agent(self, *args, **kwargs):
        if self._halt:
            snapshot._force_halt_turn(self._pool, self._inst, self._inst.instance_name)
        # Conversation is swapped in POST-park: the park primitives run against the initial
        # conversation, and only the anti-harvest guard reads the tail shape.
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


def _force_halted_leaf_fleet(tmp_path, monkeypatch, *, leaf_answer=None):
    """MAIN (open ``call_agent``, left IDLE by the park) -> LEAF, the leaf park-truncated by
    the REAL ``_force_halt_turn`` and carrying an ANSWERED tool tail — the W4/W8 orphan shape.

    ``leaf_answer`` is what the stubbed continuation appends to the leaf; ``None``
    reproduces the orphan (no final answer). The real force-halt also puts the leaf in
    ``_halted_instances``, which is exactly the membership that made W2 strand.
    """
    pool = _PoolDouble(log_dir=tmp_path)
    main = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    leaf = make_instance(LEAF, parent=MAIN, depth=1, cfg=None)
    main.state = AgentState.IDLE
    leaf.state = AgentState.IDLE
    register(pool, main)
    register(pool, leaf)
    pool._halted_instances = set()
    pool._compression_halted = set()
    pool.stopped = False
    pool.terminated_instances = set()
    pool.children = {MAIN: [LEAF]}
    snapshot._force_halt_turn(pool, leaf, LEAF)   # REAL park primitive mints the marker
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
    # MAIN's live conversation mirrors its log, so its open call_agent is the delivery target.
    main.conversation = [
        Message(role='user', content='do the task'),
        Message(role=ASSISTANT, content='',
                function_call=FunctionCall(name='call_agent', arguments='{}'),
                extra={'function_id': OPEN_PARENT_FID}),
    ]
    pool._async_shell_tracker = MagicMock()
    pool._cli_agent_tracker = MagicMock()
    pool._async_registry = MagicMock()

    import agent_cascade.api_integration_pkg.runner as runner_mod

    def execute(p, name, prompt, ui_cfg):
        """The stubbed LLM turn: with ``leaf_answer`` it lands the leaf's real answer (the
        healthy path); without it the leaf's continuation produces nothing, which is the
        W4 orphan shape (a park-truncated turn that never reaches a final answer)."""
        inst = p.instances[name]
        inst.state = AgentState.RUNNING
        if leaf_answer is not None:
            conv = list(getattr(inst, 'conversation', None) or [])
            conv.append(Message(role=ASSISTANT, content=leaf_answer))
            inst.conversation = conv
        return iter([])

    monkeypatch.setattr(runner_mod, 'execute_agent_turn', execute)
    return pool
