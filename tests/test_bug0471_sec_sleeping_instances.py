"""BUG_0471 follow-on: settle orphaned SLEEPING security children on park/restore.

A ``call_agent`` child that is **SLEEPING** at park capture is captured as
``IDLE_PARKED`` (empty own ledger, non-dangling tail, no ``_park_state_before``
stamp), so the resume driver never re-drives it. Its state is therefore never
settled by the member-local final-act ``_settle_dispatchable`` (which only runs
for a *driven* member). The child stays a threadless SLEEPING zombie and later
wakes to run a wasted turn for an edge the parent has already closed.

The fix (``park_resume._drive_member``, ``call_agent_child`` branch) hoists the
registry close into ONE shared settle block placed before the
``resolved_on_restore`` mark, guarded on
``child is not None and not child.is_terminated and park_exact_preservation_active()``.
It calls ``registry.abandon_child(child_name)`` (best-effort, idempotent) then
``_settle_dispatchable(pool, child, child_name)``, covering BOTH the
harvested-answer and the in-flight/defer legs from a single site.

Tests:
  * T1 (reproducer, defer leg) — CHILD captured SLEEPING with a non-dangling tail
    that yields NO deliverable answer (no ``captured_result``). Pre-fix the child
    stays SLEEPING; post-fix it settles IDLE. Deleting the
    ``_settle_dispatchable`` line flips this test to FAILED (mutation proof).
  * T2 (harvest leg) — same shape but the child HAS a deliverable answer, so the
    op carries ``captured_result`` and it is delivered to the parent; the child
    still settles IDLE (pins the settle runs on both legs).
  * T3 (live-thread guard) — CHILD restored SLEEPING with a fake *alive* engine
    thread in ``pool2._instance_threads[CHILD]``: ``_settle_dispatchable`` must NOT
    settle; CHILD stays SLEEPING.
  * T4 (gate-off byte-identity) — ``park_exact_preservation_active()`` False: the
    ledger/park_state freeze fields are absent (byte-identical envelope) and no
    settle fires; CHILD state is unchanged.

Run:  python -m pytest tests/test_bug0471_sec_sleeping_instances.py -q
"""

import json

import pytest

from agent_cascade import park_resume, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.async_tools import AsyncToolRegistry, BackgroundToolEntry
from agent_cascade.llm.schema import FUNCTION
from agent_cascade.snapshot import ParkState

from tests._snapshot_fleet_double import (
    LoggerDouble,
    PoolDouble,
    make_instance,
    register,
)
from tests.test_job_e2e_nested import _open_call_jsonl


PARENT = 'sec_parent'
CHILD = 'sec_child'
CALL_FID = 'call_parent_to_child'
CHILD_FID = 'child_revived_handle'
CHILD_ANSWER = 'FINAL ANSWER: security review complete'
USER_MSG = 'any update?'

# Non-dangling tail with NO deliverable prose -> harvest returns None -> the op
# carries no captured_result -> the DEFER leg. (A plain-text deliverable tail is
# harvested into captured_result and lands in the harvest leg instead; the harvest
# gate has no state check, so "plain-text" alone cannot produce the defer leg.)
DEFER_TAIL = [{'role': 'assistant', 'content': ''}]
# Deliverable plain-text answer -> harvested into captured_result -> harvest leg.
HARVEST_TAIL = [{'role': 'assistant', 'content': CHILD_ANSWER}]


def _field(m, key):
    """Read ``key`` from a dict- or object-shaped conversation message."""
    return m.get(key) if isinstance(m, dict) else getattr(m, key, None)


@pytest.fixture(autouse=True)
def _freeze_gate_on(monkeypatch):
    """The ledger/park_state/settle machinery only exists under the dual gate
    (byte-identity contract: with the gate OFF nothing is frozen — covered by T4)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)


def _build_stack(tmp_path, child_tail):
    """PARENT (RUNNING, open ``call_agent``->CHILD) + CHILD (SLEEPING) with the
    given tail. Returns ``(pool, parent, child)`` before capture."""
    args = json.dumps({'instance_name': CHILD, 'task': 'run the security review'})

    pool = PoolDouble(log_dir=tmp_path)
    parent = make_instance(PARENT, agent_class='Security', depth=0, cfg=None)
    child = make_instance(CHILD, parent=PARENT, depth=1, cfg=None)
    parent._pool_ref = pool
    child._pool_ref = pool
    parent.state = AgentState.RUNNING      # blocked parent, mid-dispatch
    child.state = AgentState.SLEEPING      # the orphan: threadless SLEEPING
    parent.conversation = [
        {'role': 'user', 'content': 'run the security review'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent', 'arguments': args},
         'extra': {'function_id': CALL_FID}},
    ]
    child.conversation = [
        {'role': 'user', 'content': 'run the security review'},
    ] + child_tail
    assert getattr(child, '_park_state_before', None) is None
    register(pool, parent)
    register(pool, child)
    pool.children = {PARENT: [CHILD]}

    _open_call_jsonl(tmp_path, 'parent.jsonl', PARENT, parent.conversation)
    _open_call_jsonl(tmp_path, 'child.jsonl', CHILD, child.conversation)
    pool.instance_loggers = {
        PARENT: LoggerDouble(str(tmp_path / 'parent.jsonl')),
        CHILD: LoggerDouble(str(tmp_path / 'child.jsonl')),
    }
    return pool


def _capture_restore(tmp_path, child_tail):
    """REAL capture -> REAL restore (swap path, ``normalize_states=False``) into a
    fresh pool2. Captured SLEEPING/SLEEPING states are kept verbatim, so the child
    is SLEEPING post-restore. Returns ``(env, pool2, child_op)``."""
    pool = _build_stack(tmp_path, child_tail)
    env = snapshot.capture_fleet_snapshot(pool)

    # Common capture invariants: the SLEEPING child parks IDLE_PARKED (never
    # driven), the parent is REISSUE on exactly one call_agent_child op.
    assert env.instances[CHILD].park_state == ParkState.IDLE_PARKED.value
    parent_snap = env.instances[PARENT]
    assert parent_snap.park_state == ParkState.REISSUE.value
    child_ops = [o for o in parent_snap.pending_op_ledger
                 if o['kind'] == 'call_agent_child']
    assert len(child_ops) == 1, f'expected one call_agent_child op; got {child_ops}'
    child_op = child_ops[0]

    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, env)
    # Swap path keeps captured states verbatim (normalize_states=False): the
    # orphaned SLEEPING child is restored SLEEPING — the pre-fix bug state.
    assert pool2.instances[CHILD].state is AgentState.SLEEPING
    return env, pool2, child_op


def _instrument_child_registry(pool2):
    """Attach a real AsyncToolRegistry carrying CHILD's revived pending handle.
    The entry is keyed under ``_pending[CHILD]`` (so ``has_pending(CHILD)`` is
    True) and its ``child_instance_name`` is CHILD (so ``abandon_child(CHILD)``
    resolves it). Data-level only — nothing is submitted to an executor."""
    registry = AsyncToolRegistry(pool=pool2)
    registry._pending[CHILD] = [BackgroundToolEntry(
        tool_call=lambda: '',
        agent_instance_name=CHILD,
        function_id=CHILD_FID,
        child_instance_name=CHILD,
    )]
    pool2._async_registry = registry
    pool2.has_pending = registry.has_pending
    return registry


def _make_fake_turn(kicked):
    """Fake ``execute_agent_turn`` with the REAL post-turn decision shape: yields
    one plain-text assistant message, then leaves the final state to the same
    ``has_pending`` signal the engine finalize keys on. Records the kick."""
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
    return _execute


class _LiveThreadStub:
    """Stand-in for a live engine thread owning CHILD (is_alive -> True). Never
    ``threading.current_thread()``, so ``_settle_dispatchable`` treats it as a live
    owner and skips the settle."""
    def is_alive(self):
        return True


def test_defer_leg_sleeping_child_settled_idle(tmp_path, monkeypatch):
    """T1 reproducer + fix. CHILD captured SLEEPING with a non-deliverable tail
    (no ``captured_result``) parks IDLE_PARKED and is never driven; the shared
    settle block must still settle it SLEEPING->IDLE and cut its registry wake
    source. Removing the ``_settle_dispatchable`` line leaves CHILD SLEEPING and
    fails this test (mutation proof)."""
    env, pool2, child_op = _capture_restore(tmp_path, DEFER_TAIL)
    assert 'captured_result' not in child_op, (
        'the defer-leg shape must not harvest an answer')

    registry = _instrument_child_registry(pool2)
    assert registry.has_pending(CHILD), 'fixture: child wake source must be live'

    kicked = []
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _make_fake_turn(kicked))
    park_resume.resume_parked_chain(pool2, env)

    assert kicked == [PARENT], f'CHILD must NOT be driven; kicked={kicked}'

    child_r = pool2.instances[CHILD]
    assert child_r.state is AgentState.IDLE, (
        'orphaned SLEEPING child never settled — wakes later for a wasted turn '
        '(BUG_0471 follow-on)')
    # The shared block also cut the registry wake source.
    assert not registry.has_pending(CHILD), (
        'child registry wake source must be closed at settle')
    # No delivery landed on the child (defer leg delivers nothing to it).
    assert not [m for m in child_r.conversation if _field(m, 'role') == FUNCTION]


def test_harvest_leg_child_still_settled_idle(tmp_path, monkeypatch):
    """T2. Same shape but CHILD has a deliverable answer, so the op carries
    ``captured_result`` and it is delivered into the parent's open call_agent. The
    child must STILL settle IDLE — pins that the shared settle runs on the harvest
    leg too, not only the defer leg."""
    env, pool2, child_op = _capture_restore(tmp_path, HARVEST_TAIL)
    assert child_op.get('captured_result') == CHILD_ANSWER

    registry = _instrument_child_registry(pool2)
    assert registry.has_pending(CHILD)

    kicked = []
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _make_fake_turn(kicked))
    park_resume.resume_parked_chain(pool2, env)

    assert kicked == [PARENT], f'unexpected kick set: {kicked}'

    # The harvested answer is delivered into the parent's open call_agent, once.
    parent_r = pool2.instances[PARENT]
    delivered = [m for m in parent_r.conversation
                 if _field(m, 'role') == FUNCTION and _field(m, 'name') == 'call_agent']
    assert len(delivered) == 1
    assert _field(delivered[0], 'content') == CHILD_ANSWER

    child_r = pool2.instances[CHILD]
    assert child_r.state is AgentState.IDLE, (
        'harvest-leg child must also settle IDLE (settle covers both legs)')
    assert not registry.has_pending(CHILD)


def test_live_thread_guard_blocks_settle(tmp_path, monkeypatch):
    """T3. CHILD restored SLEEPING but a fake *alive* engine thread owns it, so
    ``_settle_dispatchable`` must NOT settle (the thread can still drain it). CHILD
    stays SLEEPING; the parent is still driven."""
    env, pool2, _ = _capture_restore(tmp_path, DEFER_TAIL)
    _instrument_child_registry(pool2)
    pool2._instance_threads = {CHILD: _LiveThreadStub()}

    kicked = []
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _make_fake_turn(kicked))
    park_resume.resume_parked_chain(pool2, env)

    assert kicked == [PARENT], f'unexpected kick set: {kicked}'
    assert pool2.instances[CHILD].state is AgentState.SLEEPING, (
        'settle must not fire while a live engine thread owns the child')


def test_gate_off_byte_identity(tmp_path, monkeypatch):
    """T4. With the freeze gate OFF the ledger/park_state are never produced
    (byte-identical envelope, freeze fields absent) and no settle fires: the child
    state is unchanged by the restore+drive."""
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', False)

    pool = _build_stack(tmp_path, DEFER_TAIL)
    env = snapshot.capture_fleet_snapshot(pool)

    # Byte-identity: no freeze fields on the envelope.
    parent_snap = env.instances[PARENT]
    assert parent_snap.pending_op_ledger == [], (
        'gate OFF must not produce an op ledger')
    raw = parent_snap.to_dict()
    assert 'park_state' not in raw and 'pending_op_ledger' not in raw, (
        'gate OFF must omit the freeze fields (byte-identity)')

    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, env)
    child_state_before = pool2.instances[CHILD].state

    kicked = []
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        _make_fake_turn(kicked))
    park_resume.resume_parked_chain(pool2, env)

    # Gate OFF: nothing is REISSUE, so nothing is driven and no settle fires.
    assert kicked == [], f'gate OFF must not drive any member; kicked={kicked}'
    assert pool2.instances[CHILD].state is child_state_before, (
        'gate OFF must leave the child state unchanged (no settle)')
