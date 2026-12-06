"""BUG_0483 follow-up #3: skill-advisor call_agent trim (reproducer + guards).

When the swap lands while the parent is still inside the skill-advisor gate —
which runs BEFORE ``find_or_create_instance`` — the ``call_agent``'s child was
NEVER created. The old capture tracked that phantom edge as a
``call_agent_child`` ledger op; the restore driver then found no child and
delivered a SYNTHETIC failure into the parent's open call_agent. The fix
("drop the tracking, trim the history", user-confirmed design intent):

  * capture-side (``snapshot._capture_prepared_child_ops``): a ``call_agent``
    whose named child is NOT in ``pool.instances`` is trimmed out of the
    captured conversation (the tail ends at the last complete turn) and emits
    NO ledger op — restore lands the parent clean: no synthetic failure, no
    re-drive;
  * a child that WAS created (alive or terminated — terminate never evicts from
    ``pool.instances``) is captured exactly as before, so a delegation that
    actually ran and still delivers its real failure (regression guard below).

Detection signal: ``_call_agent_child_name(op)`` not resolvable via
``pool.get_instance`` at capture. The trim is PARK-path only (``pop_approvals``
marker) and under the ``park_exact_preservation_active()`` dual gate: with the
gate OFF the legacy capture is byte-identical (no trim, no freeze fields).

On the unfixed tree T1 fails: the op is captured, the parent parks REISSUE, and
the drive delivers the synthetic failure + kick the trim must prevent.

Run:  python -m pytest tests/test_bug0483_qpl_skilltrim.py -q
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


PARENT = 'coder_qpl_st_parent'
CHILD = 'coder_qpl_st_child'
GHOST_CHILD = 'coder_qpl_st_ghost'
CALL_FID = 'call_st_parent_to_child'
USER_MSG = 'do the task'


def _field(m, key):
    """Read ``key`` from a dict- or object-shaped conversation message."""
    return m.get(key) if isinstance(m, dict) else getattr(m, key, None)


@pytest.fixture(autouse=True)
def _freeze_gate_on(monkeypatch):
    """The QPL ledger/park_state only exist under the dual gate (byte-identity
    contract: with the gate OFF the ledger stays empty and no trim happens —
    pinned by test_gate_off_capture_is_byte_identical below)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)


def _parent_stack(tmp_path, *, child):
    """Parent P with an in-flight open ``call_agent`` to ``child`` (registered or
    not) + its structured log. Capture must be the park path
    (``pop_approvals=True``), mirroring ``park_active_stack``."""
    args = json.dumps({'instance_name': CHILD, 'task': 'finish the job'})
    pool = PoolDouble(log_dir=tmp_path)
    parent = make_instance(PARENT, agent_class='orchestrator', depth=0, cfg=None)
    parent._pool_ref = pool
    parent.state = AgentState.RUNNING     # blocked parent, mid-dispatch
    parent.conversation = [
        {'role': 'user', 'content': USER_MSG},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args},
         'extra': {'function_id': CALL_FID}},
    ]
    # No barrier stamp: the clean test-world contract (IDLE_PARKED when trimmed).
    assert getattr(parent, '_park_state_before', None) is None
    register(pool, parent)
    if child is not None:
        child._pool_ref = pool
        register(pool, child)
        pool.children = {PARENT: [CHILD]}
    _open_call_jsonl(tmp_path, 'parent.jsonl', PARENT, parent.conversation)
    pool.instance_loggers = {
        PARENT: LoggerDouble(str(tmp_path / 'parent.jsonl')),
    }
    if child is not None:
        _open_call_jsonl(tmp_path, 'child.jsonl', CHILD, child.conversation)
        pool.instance_loggers[CHILD] = LoggerDouble(str(tmp_path / 'child.jsonl'))
    return pool, parent, args


def test_never_created_child_trimmed_parent_lands_clean(tmp_path, monkeypatch):
    """T1 (reproducer): the child was NEVER created (swap landed inside the
    skill-advisor gate). Capture must trim the in-flight ``call_agent`` from the
    parent's conversation, emit NO ``call_agent_child`` op, park the parent
    IDLE_PARKED, and leave the append-only log untouched; restore + drive must
    then land the parent clean — no synthetic failure, no re-drive."""
    pool, parent, _args = _parent_stack(tmp_path, child=None)

    # 1. REAL capture on the park path: trim + op-skip fire under the gate.
    env = snapshot.capture_fleet_snapshot(pool, pop_approvals=True)
    assert [ _field(m, 'role') for m in parent.conversation ] == ['user'], (
        'the in-flight call_agent must be trimmed from the captured conversation')
    parent_snap = env.instances[PARENT]
    assert parent_snap.pending_op_ledger == [], (
        'a never-created child must NOT be tracked as a call_agent_child op')
    assert parent_snap.park_state == ParkState.IDLE_PARKED.value, (
        'trimmed tail + empty ledger -> the parent parks quiescent')
    # The append-only log is the restore source of truth and stays untouched.
    log_text = (tmp_path / 'parent.jsonl').read_text(encoding='utf-8')
    assert 'call_agent' in log_text, 'the trim must NOT rewrite the log'

    # 2. REAL restore into a fresh pool (Phase 5a rebuilds from the log; the
    #    killed-close pass skips call_agent unconditionally, so the log-derived
    #    open call survives WITHOUT any synthetic close).
    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, env)

    # 3. REAL driver: the parent is IDLE_PARKED -> not a resume member at all.
    kicked = []

    def _execute(pool_arg, instance_name, prompt, ui_cfg=None, **kwargs):
        kicked.append(instance_name)
        return iter(())

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _execute)
    park_resume.resume_parked_chain(pool2, env)

    # 4. Clean landing: no re-drive, no synthetic failure in the conversation.
    assert kicked == [], f'the trimmed parent must not be re-driven; kicked={kicked}'
    parent_r = pool2.instances[PARENT]
    fn_msgs = [m for m in parent_r.conversation if _field(m, 'role') == FUNCTION]
    assert fn_msgs == [], (
        f'no synthetic failure may be delivered; got {[ _field(m, 'content') for m in fn_msgs ]}')
    assert parent_r.state is not AgentState.SLEEPING


def test_created_then_terminated_child_still_delivers_real_failure(tmp_path, monkeypatch):
    """T2 (regression guard): the child WAS created and then terminated — it is
    still in ``pool.instances`` (terminate never evicts), so the capture is
    UNCHANGED: the ``call_agent_child`` op IS captured and the parent REISSUEs.
    On restore the driver finds the terminated child and delivers the REAL
    failure into the parent's open call_agent (``_deliver_child_failure_to_parent``
    — untouched by the fix). A delegation that actually ran and died must never
    be mis-trimmed."""
    child = make_instance(CHILD, parent=PARENT, depth=1, cfg=None)
    child.state = AgentState.TERMINATED
    child.is_terminated = True
    child.conversation = [
        {'role': 'user', 'content': USER_MSG},
        {'role': 'assistant', 'content': 'working on it'},
    ]
    pool, parent, _args = _parent_stack(tmp_path, child=child)

    # 1. REAL capture: the terminated child is present -> op captured, no trim.
    env = snapshot.capture_fleet_snapshot(pool, pop_approvals=True)
    assert [ _field(m, 'role') for m in parent.conversation ] == ['user', 'assistant'], (
        'a created-then-terminated child must NOT be trimmed')
    parent_snap = env.instances[PARENT]
    ops = parent_snap.pending_op_ledger
    assert len(ops) == 1 and ops[0]['kind'] == 'call_agent_child', (
        'the dead child edge must still be tracked')
    assert 'captured_result' not in ops[0], 'a terminated child has no answer to harvest'
    assert parent_snap.park_state == ParkState.REISSUE.value

    # 2. REAL restore: the child lands terminated (Phase 5b honors the captured
    #    is_terminated), the parent re-blocks RUNNING on the captured edge.
    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, env)
    assert pool2.instances[CHILD].is_terminated

    # 3. REAL driver: op -> child terminated -> real failure delivery + kick.
    kicked = []

    def _execute(pool_arg, instance_name, prompt, ui_cfg=None, **kwargs):
        kicked.append(instance_name)
        return iter(())

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _execute)
    park_resume.resume_parked_chain(pool2, env)

    # 4. The REAL failure lands in the parent's open call_agent, exactly once.
    assert kicked == [PARENT], f'unexpected kick set: {kicked}'
    parent_r = pool2.instances[PARENT]
    delivered = [m for m in parent_r.conversation
                 if _field(m, 'role') == FUNCTION and _field(m, 'name') == 'call_agent']
    assert len(delivered) == 1, (
        f'expected exactly one call_agent failure result; got {len(delivered)}')
    assert CHILD in _field(delivered[0], 'content'), (
        'the failure must name the dead child')


def test_gate_off_capture_is_byte_identical(tmp_path, monkeypatch):
    """T3 (byte-identity): with the dual gate OFF the freeze-the-stack machinery
    never runs — the conversation is NOT trimmed, no op exists, and the envelope
    carries no freeze fields (``to_dict`` omits them), exactly as before the fix."""
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', False)
    pool, parent, _args = _parent_stack(tmp_path, child=None)

    env = snapshot.capture_fleet_snapshot(pool, pop_approvals=True)
    assert [ _field(m, 'role') for m in parent.conversation ] == ['user', 'assistant'], (
        'gate OFF must NOT trim the conversation')
    parent_snap = env.instances[PARENT]
    assert parent_snap.pending_op_ledger == []
    assert parent_snap.park_state == ParkState.IDLE_PARKED.value
    raw = parent_snap.to_dict()
    assert 'park_state' not in raw and 'pending_op_ledger' not in raw, (
        'gate OFF envelopes stay byte-identical (freeze fields omitted)')


def test_off_path_capture_keeps_conversation_skips_op(tmp_path):
    """T4 (Finding-1 guard): gate ON but OFF-path capture (``pop_approvals=False``
    — cadence/manual/shutdown). The trim must NOT fire (it would del a message
    from a live running member's conversation) while the op-skip still applies:
    conversation intact, no ``call_agent_child`` op. The untrimmed dangling
    ``call_agent`` tail keeps the member REISSUE — that is the off-path
    contract; park is what trims."""
    pool, parent, _args = _parent_stack(tmp_path, child=None)

    env = snapshot.capture_fleet_snapshot(pool)  # pop_approvals defaults False
    assert [_field(m, 'role') for m in parent.conversation] == ['user', 'assistant'], (
        'off-path capture must NOT trim the live conversation')
    parent_snap = env.instances[PARENT]
    assert parent_snap.pending_op_ledger == [], (
        'the never-created-child op-skip is unconditional under the gate')
    assert parent_snap.park_state == ParkState.REISSUE.value, (
        'untrimmed dangling call_agent tail -> REISSUE (park is what trims)')


def test_stamped_parent_reissues_generic_kick_no_synthetic_failure(tmp_path, monkeypatch):
    """T5 (production landing, Finding 2): the park barrier stamps
    ``_park_state_before``, so a trimmed parent still derives REISSUE and the
    driver takes a GENERIC mid-turn kick — not a call_agent re-drive — and
    crucially still delivers NO synthetic failure (the unconditional op-skip is
    what prevents it). The unstamped clean IDLE_PARKED skip is T1's contract."""
    pool, parent, _args = _parent_stack(tmp_path, child=None)
    parent._park_state_before = AgentState.RUNNING  # the barrier stamp

    env = snapshot.capture_fleet_snapshot(pool, pop_approvals=True)
    assert [_field(m, 'role') for m in parent.conversation] == ['user'], (
        'park path trims the never-created child edge')
    parent_snap = env.instances[PARENT]
    assert parent_snap.pending_op_ledger == []
    assert parent_snap.park_state == ParkState.REISSUE.value, (
        'the stamp alone REISSUEs the trimmed parent in production')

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

    assert kicked == [PARENT], f'stamped parent takes the generic kick; got {kicked}'
    parent_r = pool2.instances[PARENT]
    fn_msgs = [m for m in parent_r.conversation if _field(m, 'role') == FUNCTION]
    assert fn_msgs == [], (
        'no synthetic failure even on the stamped REISSUE path; got '
        f'{[_field(m, 'content') for m in fn_msgs]}')
