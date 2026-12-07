"""BUG_0494 — a swap landing during a Security call stranded BOTH instances SLEEPING.

Two independent defects produced the observed unresponsiveness:

  * The quick-job swap-back only spawned the freeze re-drive driver when the LIVE
    pre-park gate said "mid-turn". That gate reads ``pool.active_stack``, which tracks
    SYSTEM agents only (the root/main agent is never appended), so a main agent parked
    mid-turn with no system agent running yielded ``was_mid_turn=False``: the envelope
    still held REISSUE members, restore landed them SLEEPING ("driver-owned wake"), and
    no driver ever woke them.
  * A transient Security advisor interrupted at the barrier was classified REISSUE
    (dangling tail / stamped), so a driver — when one did run — would kick it with a
    generic turn for a per-request verdict that no longer existed, and its captured
    stack/parent-link state could make the warm instance ineligible for reuse.

The fix: drive from the ENVELOPE's REISSUE set, park transient Security advisors
IDLE_PARKED (warm, off the captured stack, never a resume member), and let an
approval wait observe the park latch so the interrupted turn unwinds at the
boundary instead of running on into a fresh LLM/security call during capture.

Run: pytest tests/test_bug0494_session_swap_during_security_call.py -q
"""

import threading
from types import SimpleNamespace

import pytest

from agent_cascade import job_driver, park_resume, settings, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.snapshot import ParkState
from tests._snapshot_fleet_double import (
    PoolDouble,
    make_instance,
    register,
)

ROOT = 'Maine_20261115_143022'
GUARD = 'Security_guard'


@pytest.fixture(autouse=True)
def _freeze_gate_on(monkeypatch):
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)
    assert settings.park_exact_preservation_active()


def _attach_conversation(inst, messages):
    """Give a ``make_instance`` double the conversation capture reads."""
    inst.conversation = list(messages)
    inst._compression_lock = threading.RLock()
    return inst


def _open_edit_call(fid='fn_edit_1'):
    """Assistant tail still waiting on an approval-gated ``edit_file`` call."""
    return {
        'role': 'assistant',
        'content': '',
        'function_call': {'name': 'edit_file', 'arguments': '{}'},
        'extra': {'function_id': fid},
    }


def _capture(inst):
    return snapshot._capture_instance(
        inst,
        now_wall=1000.0,
        now_mono=500.0,
        log_ref={'path': 'x.jsonl', 'message_count': 0},
        kv_block=None,
        display_name=inst.instance_name,
        birth_stamp='20260101_143022',
        pop_approvals=False,
    )


# ── Capture classification ────────────────────────────────────────────────────

def test_transient_security_never_reissued():
    """A mid-turn Security advisor parks IDLE_PARKED/IDLE with an empty ledger."""
    guard = _attach_conversation(
        make_instance(GUARD, agent_class='Security', parent=ROOT, depth=1,
                      state=AgentState.RUNNING),
        [_open_edit_call()],
    )
    # A suspend/force-halt at the barrier would have stamped this.
    guard._park_state_before = AgentState.RUNNING

    snap = _capture(guard)

    assert snap.park_state == ParkState.IDLE_PARKED.value
    assert snap.pending_op_ledger == []
    assert snap.state['state'] == 'IDLE'


def test_root_mid_turn_still_reissued():
    """The non-Security member keeps the existing REISSUE contract."""
    root = _attach_conversation(
        make_instance(ROOT, agent_class='orchestrator', depth=0,
                      state=AgentState.RUNNING),
        [_open_edit_call()],
    )
    snap = _capture(root)
    assert snap.park_state == ParkState.REISSUE.value


def test_transient_security_dropped_from_captured_stack(tmp_path):
    """Security is not persisted on the stack nor as a phantom blocking edge."""
    pool = PoolDouble(log_dir=tmp_path)
    root = make_instance(ROOT, agent_class='orchestrator', depth=0,
                         state=AgentState.RUNNING)
    guard = make_instance(GUARD, agent_class='Security', parent=ROOT, depth=1,
                          state=AgentState.RUNNING)
    # A barrier stamp makes the marker-gated second pass want a parent edge.
    guard._park_state_before = AgentState.RUNNING
    register(pool, root, on_stack=False)   # root is never on active_stack in production
    register(pool, guard, on_stack=True)

    env = snapshot.capture_fleet_snapshot(pool, trigger='job', pop_approvals=True)

    assert env is not None
    assert [name for name, _d in env.pool_state.active_stack] == []
    assert env.pool_state.blocking_calls == []
    assert env.instances[GUARD].park_state == ParkState.IDLE_PARKED.value


def test_delegating_security_is_not_transient(tmp_path):
    """A Security-class PARENT with call_agent children is durable work, not a verdict.

    ``Security_guard`` is a leaf advisor; a Security instance that delegates is a
    different shape and must keep the normal REISSUE contract (BUG_0471's settle suite
    models exactly this).
    """
    pool = PoolDouble(log_dir=tmp_path)
    parent = _attach_conversation(
        make_instance('sec_parent', agent_class='Security', depth=0,
                      state=AgentState.RUNNING),
        [_open_edit_call()],
    )
    parent._child_instances = ['sec_child']
    child = make_instance('sec_child', parent='sec_parent', depth=1,
                          state=AgentState.SLEEPING)
    register(pool, parent)
    register(pool, child)
    pool.children = {'sec_parent': ['sec_child']}

    assert not snapshot._is_transient_security_instance(parent)
    env = snapshot.capture_fleet_snapshot(pool, trigger='job', pop_approvals=True)
    assert env.instances['sec_parent'].park_state == ParkState.REISSUE.value


# ── Swap-back re-drive decision ────────────────────────────────────────────────

def _reissue_env():
    """Envelope shape the real capture produces for a root parked mid-turn."""
    return SimpleNamespace(
        stack_id=ROOT,
        instances={
            ROOT: SimpleNamespace(park_state=ParkState.REISSUE.value),
            # Capture lands the transient advisor quiescent (see the tests above).
            GUARD: SimpleNamespace(park_state=ParkState.IDLE_PARKED.value),
        },
        pool_state=SimpleNamespace(blocking_calls=[]),
    )


def test_ws_swap_back_drives_from_envelope_without_system_agent(monkeypatch):
    """A REISSUE root is driven even when ``active_stack`` is empty.

    This is the exact incident shape: the main agent was mid-turn, no system agent was
    running, so the legacy live gate produced ``was_mid_turn=False``. Only the envelope
    knows the member was cut at the barrier.
    """
    pool = PoolDouble()
    root = make_instance(ROOT, agent_class='orchestrator', depth=0,
                         state=AgentState.SLEEPING)
    pool.instances[ROOT] = root
    # active_stack intentionally empty — the legacy gate sees no live turn.
    assert pool.active_stack == []
    pool.stopped = False
    pool._pending_swap_event = threading.Event()
    pool.enqueue_message = lambda *a, **k: None

    env = _reissue_env()
    spawned = []

    monkeypatch.setattr(snapshot, 'park_active_stack', lambda p, **kw: env)
    monkeypatch.setattr(snapshot, 'activate_stack', lambda *a, **k: None)
    monkeypatch.setattr(snapshot, 'register_active_stack', lambda sid: None)
    import agent_cascade.api_integration as ai
    import agent_cascade.run_agent_unified as unified_mod
    monkeypatch.setattr(ai, 'create_main_agent_instance',
                        lambda **kw: _fake_created(pool, kw['instance_name']))
    monkeypatch.setattr(unified_mod, 'run_agent_thread_unified',
                        lambda **kw: iter(()))
    monkeypatch.setattr(park_resume, 'spawn_resume_driver',
                        lambda p, e, **kw: spawned.append((p, e, kw)))

    wired = SimpleNamespace()
    result = job_driver.run_job(pool, dict(_JOB), 'hi', send_queue=wired, loop=wired)

    assert result['status'] == 'ok'
    assert spawned, 're-drive driver was not spawned for a REISSUE envelope'
    assert spawned[0][1] is env
    assert result.get('will_resume') is True
    assert result.get('resume_leaf') == ROOT


def test_driver_skips_transient_security_member(monkeypatch):
    """``resume_parked_chain`` drives only the REISSUE root, never the advisor."""
    pool = PoolDouble()
    pool.instances[ROOT] = make_instance(ROOT, agent_class='orchestrator', depth=0,
                                         state=AgentState.SLEEPING)
    pool.instances[GUARD] = make_instance(GUARD, agent_class='Security', parent=ROOT,
                                          depth=1, state=AgentState.IDLE)

    env = snapshot.SnapshotEnvelope(
        snapshot_id='s', stack_id=ROOT, created_at=0.0, trigger='job',
        instances={
            ROOT: SimpleNamespace(park_state=ParkState.REISSUE.value),
            GUARD: SimpleNamespace(park_state=ParkState.IDLE_PARKED.value),
        },
    )

    driven = []
    monkeypatch.setattr(park_resume, '_drive_member',
                        lambda p, name, s, **kw: driven.append(name))
    monkeypatch.setattr(snapshot, '_write_stack_state', lambda *a, **k: True)

    park_resume.resume_parked_chain(pool, env)

    assert driven == [ROOT]


def test_post_swap_health_settles_stray_sleeping_security():
    """A SLEEPING, non-REISSUE stray is settled IDLE; a REISSUE member is left alone."""
    pool = PoolDouble()
    pool.instances[ROOT] = make_instance(ROOT, agent_class='orchestrator', depth=0,
                                         state=AgentState.SLEEPING)
    pool.instances[ROOT]._park_state = ParkState.REISSUE.value
    guard = make_instance(GUARD, agent_class='Security', parent=ROOT, depth=1,
                          state=AgentState.SLEEPING)
    guard._state_lock = threading.RLock()
    # Capture lands a transient advisor IDLE_PARKED; a SLEEPING landing is the stray.
    guard._park_state = ParkState.IDLE_PARKED.value
    pool.instances[GUARD] = guard

    env = SimpleNamespace(instances={
        ROOT: SimpleNamespace(park_state=ParkState.REISSUE.value),
    })

    stranded = park_resume.check_post_swap_health(pool, env)

    assert stranded == [GUARD]
    assert guard.state == AgentState.IDLE
    # Settled -> the frozen carrier is dropped so a later boot pass cannot skip it.
    assert guard._park_state is None
    assert pool.instances[ROOT].state == AgentState.SLEEPING  # driver-owned, untouched
    assert pool.instances[ROOT]._park_state == ParkState.REISSUE.value


def test_envelope_reissue_names_skips_terminated_member():
    """A terminated REISSUE member must not trigger a no-op driver + latch hold."""
    pool = PoolDouble()
    live = make_instance(ROOT, agent_class='orchestrator', depth=0,
                         state=AgentState.SLEEPING)
    dead = make_instance(GUARD, agent_class='coder', parent=ROOT, depth=1,
                         state=AgentState.SLEEPING)
    dead.is_terminated = True
    pool.instances[ROOT] = live
    pool.instances[GUARD] = dead

    env = SimpleNamespace(instances={
        ROOT: SimpleNamespace(park_state=ParkState.REISSUE.value),
        GUARD: SimpleNamespace(park_state=ParkState.REISSUE.value),
    })

    assert job_driver._envelope_reissue_names(env, pool) == [ROOT]


# ── Stopped-pool deferred re-drive ────────────────────────────────────────────

def test_stopped_pool_defers_reissue_member_until_resume(monkeypatch):
    """A restore landing on a stopped pool arms a wake instead of leaving it frozen."""
    pool = PoolDouble()
    pool.stopped = True
    pool.instances[ROOT] = make_instance(ROOT, agent_class='orchestrator', depth=0,
                                         state=AgentState.SLEEPING)

    env = snapshot.SnapshotEnvelope(
        snapshot_id='s', stack_id=ROOT, created_at=0.0, trigger='job',
        instances={ROOT: SimpleNamespace(park_state=ParkState.REISSUE.value)},
    )

    driven = []
    spawned = []
    monkeypatch.setattr(park_resume, '_drive_member',
                        lambda p, name, s, **kw: driven.append(name))
    monkeypatch.setattr(snapshot, '_write_stack_state', lambda *a, **k: True)
    monkeypatch.setattr(park_resume, 'spawn_resume_driver',
                        lambda p, e, **kw: spawned.append((p, e, kw)))

    park_resume.resume_parked_chain(pool, env)

    assert driven == []                                   # never kicks a stopped pool
    assert getattr(pool, '_deferred_resume', []) == [env]

    # The stop->run transition drains the queue exactly once.
    park_resume.wake_deferred_resume(pool)
    assert spawned and spawned[0][1] is env
    assert getattr(pool, '_deferred_resume', None) == []

    park_resume.wake_deferred_resume(pool)                # idempotent — nothing queued
    assert len(spawned) == 1


def test_stopped_setter_wakes_deferred_resume(monkeypatch):
    """The pool's stop->run transition actually calls the deferred-wake hook."""
    from agent_cascade.pool.core import AgentPool

    woken = []
    monkeypatch.setattr(park_resume, 'wake_deferred_resume',
                        lambda p: woken.append(p))
    fake = SimpleNamespace(
        _stopped_event=threading.Event(),
        _idle=SimpleNamespace(start=lambda: None),
        _async_registry=None,
        settings=SimpleNamespace(max_workers=1),
        memory_hint_manager=None,
    )
    fake._stopped_event.set()

    AgentPool.stopped.fset(fake, False)

    assert fake._stopped_event.is_set() is False
    assert woken == [fake]


# ── Approval wait observes the park latch ─────────────────────────────────────

def test_approval_wait_cancels_when_park_latches(tmp_path):
    """A turn blocked in an approval must unwind at park entry, not run on into capture.

    Without this, the interrupted tool keeps the turn alive through the grace window and
    can dispatch a FRESH LLM turn / security check while the fleet is being captured.
    """
    from agent_cascade.operation_manager import OperationManager

    pool = SimpleNamespace(
        stopped=False,
        auto_security=True,       # keep the approval on the blocking (user) path
        _pending_swap_event=threading.Event(),
    )
    om = OperationManager(base_dir=str(tmp_path / 'ops'), agent_pool=pool)
    om.afk_enabled = False

    result = {}

    def _worker():
        result['verdict'] = om.request_user_approval(
            ROOT, 'edit_file', {'path': 'x'}, description='risky edit')

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    # Wait until the approval registered, then park (latch) as the real park does.
    import time as _time
    deadline = _time.time() + 5
    while not om.list_pending_approvals() and _time.time() < deadline:
        _time.sleep(0.01)
    assert om.list_pending_approvals(), 'approval did not register'

    start = _time.time()
    pool._pending_swap_event.set()
    t.join(timeout=5)
    elapsed = _time.time() - start

    assert not t.is_alive(), 'approval waiter ignored the park latch'
    assert elapsed < 1.0, 'latch must cancel the wait promptly'
    ok, reason = result['verdict']
    assert ok is False
    assert 'parked' in reason.lower() or 'swapped' in reason.lower()
    assert om.list_pending_approvals() == []


# ── helpers ───────────────────────────────────────────────────────────────────

_JOB = {'job_id': 'quick', 'system_prompt': 'Answer quickly.',
        'prompt_template': '{payload}', 'max_turns': 8}


def _fake_created(pool, name):
    inst = SimpleNamespace(
        instance_name=name,
        conversation=[],
        _compression_lock=threading.RLock(),
        agent_class='orchestrator',
    )
    pool.instances[name] = inst
    return inst
