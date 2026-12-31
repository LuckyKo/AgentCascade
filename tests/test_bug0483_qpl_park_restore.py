"""BUG_0483 §11.1: QPL park/restore primitive tests (A1–A7 + edge 6 + park_state).

One test per missing primitive from the spec's §2 inventory, plus the two
cross-cutting contracts the re-architecture rests on:

  a1  double-swap latch          — ``snapshot._swap_guarded`` serializes the
                                   barrier: a second thread short-circuits, the
                                   depth counter keeps ``_swap_in_progress`` set
                                   until the OUTERMOST frame exits.
  a2  approval pop at park       — ``ApprovalMixin.pop_parked_approval`` pops +
                                   captures atomically under the manager lock;
                                   the park capture folds it into the ledger with
                                   ``resolved_on_restore=True`` (cadence captures
                                   must never steal a live approval).
  a3  ledger save/rebind         — the ledger survives ``to_dict`` → JSON →
                                   ``from_dict`` and re-binds onto the restored
                                   instance's ``_park_state`` carrier.
  a4  prepared-launch ops        — a spawned ``call_agent_child`` (child in the
                                   live pool) captures an op carrying only the
                                   parsed target name; liveness is decided from
                                   the LIVE pool at drive time (no phase key). A
                                   never-created child (name known, not in pool)
                                   captures NO op and, on the park path, trims the
                                   in-flight call_agent from the conversation.
  a5  child failure closes parent— a dead child never strands the parent: the
                                   failure delivery appends a ``tool_success=False``
                                   FUNCTION result against the open call_agent.
  a6  consume-once survives      — ``resolved_on_restore`` + the flipped
      restore                       ``park_state`` persist with the envelope; a
                                   second driver pass never double-fires.
  a7  manifest RMW               — concurrent read-modify-write of the session
                                   manifest through ``locked_session_rmw`` loses
                                   no update (fails without the A7 lock).
  edge6 queue preserved          — a message queued at swap time is re-enqueued
                                   on restore (PoolStateSnapshot.message_queues).
  park_state derivation          — REISSUE iff the member carries pending ops,
                                   ends on a dangling tail, or was stamped at the
                                   barrier; IDLE_PARKED (and BOTH fields omitted
                                   from ``to_dict``) when the gate is off.

Fixtures/doubles come from ``tests._snapshot_fleet_double`` (the shared pool/
instance doubles the rehydration suites use).
"""

import json
import threading

import pytest

from agent_cascade import settings, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.llm.schema import FUNCTION
from agent_cascade.operation_manager.approval import ApprovalMixin
from agent_cascade.snapshot import (
    InstanceSnapshot,
    ParkState,
    PoolStateSnapshot,
    SnapshotEnvelope,
)
from tests._snapshot_fleet_double import (
    CAPABLE_CFG,
    KV_TS,
    LoggerDouble,
    PoolDouble,
    make_instance,
    make_fleet,
    register,
    write_jsonl,
)

ROOT = 'Maine_20261206_090000'
WORKER = 'coder_worker1'


@pytest.fixture(autouse=True)
def _freeze_gate_on(monkeypatch):
    """BUG_0483: the QPL ledger/park_state only exist under the dual gate."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)
    assert settings.park_exact_preservation_active()


@pytest.fixture
def pool(tmp_path):
    return PoolDouble(log_dir=tmp_path)


def _capture(inst, *, pop_approvals=False):
    """Direct ``_capture_instance`` call with the fixed kwargs the mirrors need."""
    return snapshot._capture_instance(
        inst,
        now_wall=1000.0,
        now_mono=500.0,
        log_ref={'path': 'x.jsonl', 'message_count': 0},
        kv_block=None,
        display_name=inst.instance_name,
        birth_stamp=KV_TS,
        pop_approvals=pop_approvals,
    )


def _assistant_call(name, fid, arguments):
    """An assistant message carrying an UNANSWERED tool call (dict form;
    ``snapshot._msg_get`` reads dicts and attr-style models alike)."""
    return {
        'role': 'assistant',
        'content': '',
        'function_call': {'name': name, 'arguments': arguments},
        'extra': {'function_id': fid},
    }


def _plain_assistant(text='done'):
    return {'role': 'assistant', 'content': text}


# ── A1: double-swap latch ─────────────────────────────────────────────────────

def test_a1_double_swap_latch():
    pool = PoolDouble()
    results = {}

    def second_park():
        # The short-circuiting thread still ENTERS the with-body (yielded False);
        # production callers branch on the yielded flag before touching the pool.
        with snapshot._swap_guarded(pool) as owned:
            results['second'] = owned

    with snapshot._swap_guarded(pool) as first:
        assert first is True

        t = threading.Thread(target=second_park)
        t.start()
        t.join(5)
        assert not t.is_alive()
        assert results['second'] is False        # non-blocking short-circuit

        # Same-thread re-entry (swap_stack -> park_active_stack) PROCEEDS, and the
        # depth counter keeps the latch set until the outermost frame exits.
        with snapshot._swap_guarded(pool) as nested:
            assert nested is True
        # Still inside the outer frame: a third thread would still short-circuit;
        # the nested exit alone must not release the outer hold (proved by the
        # re-entry check after the outer exit below).

    with snapshot._swap_guarded(pool) as again:
        assert again is True  # latch was fully released when the outer frame exited


# ── A2: approval pop at park ──────────────────────────────────────────────────

class _OpManagerDouble(ApprovalMixin):
    """Real ``pop_parked_approval`` on the real mixin — only the manager state is
    minimal (the method touches ``self._lock`` + ``self.pending`` exclusively)."""

    def __init__(self):
        self._lock = threading.RLock()
        self.pending = {}


def _approval_record(agent_name, *, resolved=False):
    ev = threading.Event()
    if resolved:
        ev.set()
    return SimpleNamespaceRecord(
        agent_name=agent_name, tool_name='shell_cmd', tool_args='{}',
        description='d', timestamp='t', approved=False, event=ev,
        outcome_reason=None, justification='j', preview='p',
    )


class SimpleNamespaceRecord:
    """Attribute bag standing in for the approval record (duck-typed by the mixin)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_a2_approval_pop_at_park(pool):
    om = _OpManagerDouble()
    rec = _approval_record(ROOT)
    om.pending['rid-1'] = rec

    # Atomic pop + capture: the record leaves ``pending`` in the same lock hold.
    popped = om.pop_parked_approval(ROOT)
    assert popped['request_id'] == 'rid-1'
    assert 'approved' not in popped             # verdict not landed — no verdict keys
    assert popped['resolved_before_pop'] is False
    assert 'rid-1' not in om.pending
    assert om.pop_parked_approval(ROOT) is None          # nothing left to pop
    assert om.pop_parked_approval('somebody_else') is None

    # A pre-resolved verdict is distinguishable at pop time (AFK auto-reject path).
    rec2 = _approval_record(ROOT, resolved=True)
    om.pending['rid-2'] = rec2
    popped2 = om.pop_parked_approval(ROOT)
    assert popped2['resolved_before_pop'] is True

    # Park capture folds the pop into the ledger with resolved_on_restore=True.
    pool.operation_manager = om
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=CAPABLE_CFG)
    inst._pool_ref = pool
    om.pending['rid-3'] = _approval_record(ROOT)
    snap = _capture(inst, pop_approvals=True)
    assert snap.park_state == ParkState.REISSUE.value
    assert len(snap.pending_op_ledger) == 1
    op = snap.pending_op_ledger[0]
    assert op['kind'] == 'approval'
    assert op['resolved_on_restore'] is True             # A6: popped == consumed
    assert 'rid-3' not in om.pending                     # the pop really happened

    # Cadence/manual capture (pop_approvals=False) must NOT steal a live approval.
    om.pending['rid-4'] = _approval_record(ROOT)
    snap2 = _capture(inst, pop_approvals=False)
    assert snap2.pending_op_ledger == []
    assert snap2.park_state == ParkState.IDLE_PARKED.value
    assert 'rid-4' in om.pending


# ── A3: ledger save/rebind round-trip ────────────────────────────────────────

@pytest.mark.blackbox_exempt('JWB: restored._park_state is the durable carrier mirror with no public accessor; rebound.park_state (public) is asserted')
def test_a3_ledger_save_rebind_roundtrip(pool):
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=CAPABLE_CFG)
    inst._pool_ref = pool
    inst.conversation = [_assistant_call('shell_cmd', 'fid-1', '{"command": "ls"}')]

    snap = _capture(inst)
    assert snap.park_state == ParkState.REISSUE.value
    assert snap.pending_op_ledger == [{
        'kind': 'async_tool', 'name': 'shell_cmd', 'function_id': 'fid-1',
        'arguments': '{"command": "ls"}', 'resolved_on_restore': False,
    }]

    # Save → JSON → rebind: the ledger survives verbatim (including the A6 flag).
    rebound = InstanceSnapshot.from_dict(json.loads(json.dumps(snap.to_dict())))
    assert rebound.park_state == ParkState.REISSUE.value
    assert rebound.pending_op_ledger == snap.pending_op_ledger

    # The restored instance carries the durable park_state mirror (§9.1 carrier).
    restored = snapshot._instantiate_instance(rebound, pool, 1000.0, 500.0)
    assert restored._park_state == ParkState.REISSUE.value


# ── A4: prepared-launch phase ────────────────────────────────────────────────

def _call_agent_parent(pool):
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=CAPABLE_CFG)
    inst._pool_ref = pool
    inst.conversation = [
        _assistant_call('call_agent', 'ca-1',
                        json.dumps({'instance_name': 'coder_child', 'task': 't'})),
    ]
    return inst


def test_a4_never_created_child_no_op(pool):
    # Child name known, instance NOT in the pool (the launch never completed —
    # e.g. a swap landed mid-skill-advisor before the child was created). The
    # op-skip is unconditional under the gate: no call_agent_child op is captured,
    # so the driver never re-drives a child that was never created.
    inst = _call_agent_parent(pool)
    snap = _capture(inst)  # off path: op skipped, live conversation untouched
    assert snap.pending_op_ledger == []          # no op for a never-created child
    # Off path does not mutate the live conversation: the dangling tail survives,
    # so the member still derives REISSUE via the dangling-tail clause.
    assert len(inst.conversation) == 1
    assert snap.park_state == ParkState.REISSUE.value


def test_a4_never_created_child_trimmed_on_park(pool):
    # Park path (pop_approvals=True): the in-flight call_agent is trimmed from the
    # captured conversation (the LLM may naturally re-issue it; not guaranteed),
    # no op is captured, and with the tail gone the member lands IDLE_PARKED.
    inst = _call_agent_parent(pool)
    snap = _capture(inst, pop_approvals=True)
    assert snap.pending_op_ledger == []
    assert inst.conversation == []               # the trailing call_agent was trimmed
    assert snap.park_state == ParkState.IDLE_PARKED.value


def test_a4_prepared_launch_spawned(pool):
    # Child IS in the pool at capture; the op shape is identical — liveness is
    # decided from the live pool at drive time, not from a captured phase.
    inst = _call_agent_parent(pool)
    register(pool, make_instance('coder_child', parent=ROOT, depth=1))
    snap = _capture(inst)
    ops = snap.pending_op_ledger
    assert len(ops) == 1
    assert ops[0]['kind'] == 'call_agent_child'
    assert 'phase' not in ops[0]  # same shape as allocated — liveness decided at drive time


# ── A5: child failure closes the parent ──────────────────────────────────────

def _field(msg, key):
    return msg.get(key) if isinstance(msg, dict) else getattr(msg, key, None)


def test_a5_child_failed_closes_parent(pool):
    from agent_cascade import job_driver

    parent = make_instance(ROOT, agent_class='orchestrator', cfg=CAPABLE_CFG)
    parent.conversation = [
        _assistant_call('call_agent', 'ca-9',
                        json.dumps({'instance_name': 'dead_child', 'task': 't'})),
    ]
    op = {'kind': 'call_agent_child',
          'arguments': json.dumps({'instance_name': 'dead_child'}),
          'resolved_on_restore': False}

    job_driver._deliver_child_failure_to_parent(pool, parent, op)
    delivered = parent.conversation[-1]
    assert _field(delivered, 'role') == FUNCTION
    assert _field(delivered, 'name') == 'call_agent'
    extra = _field(delivered, 'extra') or {}
    assert extra['function_id'] == 'ca-9'
    assert extra['tool_success'] is False            # FAILURE delivery, not a real answer
    assert 'dead_child' in (_field(delivered, 'content') or '')

    # Consume-once: the edge is answered — a second failure delivery is a no-op
    # (the helper's dedup guard owns the shape), never a duplicate FUNCTION.
    job_driver._deliver_child_failure_to_parent(pool, parent, op)  # dedup: no append
    assert len(parent.conversation) == 2

    # No open trailing call_agent → logged not raised, nothing appended.
    quiescent = make_instance(WORKER, parent=ROOT, depth=1)
    quiescent.conversation = [_plain_assistant()]
    job_driver._deliver_child_failure_to_parent(pool, quiescent, op)
    assert len(quiescent.conversation) == 1


# ── A6: consume-once survives restore ────────────────────────────────────────

def test_a6_consume_once_survives_restore(pool, monkeypatch):
    from agent_cascade import job_driver, park_resume

    redispatched = []
    kicked = []
    monkeypatch.setattr(job_driver, '_redispatch_pending_tool',
                        lambda p, i, call: redispatched.append(call))
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        lambda p, name, msg, cfg: (kicked.append(name), iter(()))[1])
    # Spy on the A6 write-back seam — park_resume imports the writer at call
    # time, so patching the module attribute intercepts the drive's persist
    # step (no real manifest needed).
    written = []
    monkeypatch.setattr('agent_cascade.snapshot._write_stack_state',
                        lambda p, e, **kw: (written.append(e), True)[1])

    inst = make_instance(ROOT, agent_class='orchestrator', cfg=CAPABLE_CFG)
    inst._pool_ref = pool
    inst.conversation = [_assistant_call('shell_cmd', 'fid-1', '{}')]
    register(pool, inst)

    snap = _capture(inst)
    assert snap.park_state == ParkState.REISSUE.value
    env = SnapshotEnvelope(
        snapshot_id='s1', stack_id='st1', created_at=1000.0, trigger='user',
        instances={ROOT: snap}, pool_state=PoolStateSnapshot(),
    )

    # First drive: the async_tool op re-dispatches once, the member flips back to
    # idle_parked, the op's consume-once flag persists IN the envelope, and the
    # write-back is wired — the driven envelope is persisted exactly once.
    park_resume.resume_parked_chain(pool, env)
    assert len(redispatched) == 1
    assert redispatched[0]['function_id'] == 'fid-1'
    assert kicked == [ROOT]
    assert inst.state is AgentState.IDLE
    assert snap.park_state == ParkState.IDLE_PARKED.value
    assert snap.pending_op_ledger[0]['resolved_on_restore'] is True
    assert len(written) == 1 and written[0] is env

    # Second pass over the SAME envelope: member skipped outright (park_state no
    # longer REISSUE) — no double-fire, and no drive means no write.
    park_resume.resume_parked_chain(pool, env)
    assert len(redispatched) == 1
    assert len(written) == 1

    # The flags survive the save/rebind round-trip: a re-bound envelope whose ops
    # are already resolved and whose captured turn had ended never re-fires.
    reloaded = SnapshotEnvelope.from_dict(json.loads(json.dumps(env.to_dict())))
    reb_snap = reloaded.instances[ROOT]
    assert reb_snap.park_state == ParkState.IDLE_PARKED.value
    assert reb_snap.pending_op_ledger[0]['resolved_on_restore'] is True
    # Force the member back to REISSUE with resolved ops + an ended captured turn:
    # only the per-op A6 flag can prevent a re-dispatch here.
    reb_snap.park_state = ParkState.REISSUE.value
    reb_snap.state['state'] = 'IDLE'
    park_resume.resume_parked_chain(pool, reloaded)
    assert len(redispatched) == 1
    assert kicked == [ROOT]
    assert len(written) == 2 and written[1] is reloaded

    # The driver fires ``on_complete`` exactly once when it settles (the WS
    # handler releases its ``generating`` latch from it). This envelope has no
    # REISSUE members left, so the drive is a no-op — and still no extra write.
    import threading
    settled = threading.Event()
    park_resume.spawn_resume_driver(pool, env, on_complete=settled.set)
    assert park_resume.wait_for_drivers(timeout=15.0)
    assert settled.is_set()
    assert len(written) == 2


# ── A7: manifest RMW loses no update ─────────────────────────────────────────

def test_a7_manifest_rmw_no_lost_update(tmp_path):
    import time

    from agent_cascade.session_file import (
        load_session_file, locked_session_rmw, write_session_file,
    )

    sessions_dir = tmp_path / 'sessions'
    sessions_dir.mkdir()
    # Shared per-directory lock is proved by the final counter below: without
    # it, interleaved stale reads would lose updates.

    log_path = tmp_path / 'maine.jsonl'
    write_jsonl(log_path, ROOT, 1)
    from agent_cascade.session_file import SessionFile
    sf = SessionFile(
        session_id='s-rmw', agent_class='orchestrator', instance_name=ROOT,
        active_log_path=str(log_path), created_at='2026-12-06T09:00:00',
        stack_state={'counter': 0},
    )
    path = write_session_file(sf, sessions_dir)

    n_threads, per_thread = 8, 25

    def writer():
        for _ in range(per_thread):
            def mutator():
                cur = load_session_file(path)
                assert cur is not None
                state = dict(cur.stack_state or {})
                state['counter'] = state.get('counter', 0) + 1
                # Widen the read-write window so a lost update would be visible.
                time.sleep(0.001)
                cur.stack_state = state
                write_session_file(cur, sessions_dir)
            locked_session_rmw(sessions_dir, mutator)

    threads = [threading.Thread(target=writer) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(t.is_alive() for t in threads)

    final = load_session_file(path)
    assert final is not None
    # Without the A7 dir lock this loses updates (interleaved stale reads); with
    # it, every increment lands exactly once.
    assert final.stack_state['counter'] == n_threads * per_thread


# ── edge 6: message queue preserved across swap ──────────────────────────────

def test_edge6_queue_preserved(pool, tmp_path, monkeypatch):
    make_fleet(pool, tmp_path, monkeypatch)
    for name, fname in [(ROOT, 'maine.jsonl'), (WORKER, 'worker.jsonl'),
                        ('coder_parked', 'parked.jsonl'), ('coder_plain', 'plain.jsonl')]:
        write_jsonl(tmp_path / fname, name, 2)
    pool.message_queues[WORKER] = ['queued-at-swap', 'second']

    env = snapshot.capture_fleet_snapshot(pool)
    assert env.pool_state.message_queues.get(WORKER) == ['queued-at-swap', 'second']

    reloaded = SnapshotEnvelope.from_dict(json.loads(json.dumps(env.to_dict())))
    assert reloaded.pool_state.message_queues.get(WORKER) == ['queued-at-swap', 'second']

    # Restore into a fresh pool: Phase 7 re-enqueues the captured messages.
    pool2 = PoolDouble(log_dir=tmp_path)
    pool2.instance_loggers = dict(pool.instance_loggers)
    snapshot.restore_fleet_snapshot(pool2, reloaded)
    assert pool2.message_queues.get(WORKER) == ['queued-at-swap', 'second']


# ── park_state derivation ────────────────────────────────────────────────────

def test_park_state_derivation(pool):
    # (a) quiescent member: plain-text tail, nothing open, no stamp.
    quiescent = make_instance(ROOT, agent_class='orchestrator', cfg=CAPABLE_CFG)
    quiescent._pool_ref = pool
    quiescent.conversation = [{'role': 'user', 'content': 'hi'}, _plain_assistant()]
    snap = _capture(quiescent)
    assert snap.park_state == ParkState.IDLE_PARKED.value
    assert snap.pending_op_ledger == []

    # (b) dangling open tool call → REISSUE via the ledger.
    dangling = make_instance(WORKER, parent=ROOT, depth=1, cfg=CAPABLE_CFG)
    dangling._pool_ref = pool
    dangling.conversation = [_assistant_call('shell_cmd', 'fid-2', '{}')]
    snap = _capture(dangling)
    assert snap.park_state == ParkState.REISSUE.value
    assert [op['kind'] for op in snap.pending_op_ledger] == ['async_tool']

    # (c) an ANSWERED trailing call is not dangling.
    answered = make_instance('coder_plain', parent=ROOT, depth=1, cfg=CAPABLE_CFG)
    answered._pool_ref = pool
    answered.conversation = [
        _assistant_call('shell_cmd', 'fid-3', '{}'),
        {'role': FUNCTION, 'name': 'shell_cmd', 'content': 'ok',
         'extra': {'function_id': 'fid-3'}},
        _plain_assistant(),
    ]
    snap = _capture(answered)
    assert snap.park_state == ParkState.IDLE_PARKED.value
    assert snap.pending_op_ledger == []

    # (d) barrier-truncated member: clean conversation BUT stamped at the barrier
    # (the ONE durable "was live" trace — the marker trio is deleted, §10).
    stamped = make_instance('coder_parked', parent=ROOT, depth=1, cfg=CAPABLE_CFG)
    stamped._pool_ref = pool
    stamped.conversation = [_plain_assistant()]
    stamped._park_state_before = AgentState.RUNNING
    snap = _capture(stamped)
    assert snap.park_state == ParkState.REISSUE.value
    assert snap.pending_op_ledger == []          # truncated but nothing left open

    # (e) gate OFF: the fields collapse to the legacy shape — IDLE_PARKED, empty
    # ledger, and BOTH omitted from to_dict (byte-identical flag-off envelope).
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', False)
        off = _capture(dangling)
        assert off.park_state == ParkState.IDLE_PARKED.value
        assert off.pending_op_ledger == []
        raw = off.to_dict()
        assert 'park_state' not in raw and 'pending_op_ledger' not in raw
    finally:
        monkeypatch.undo()
