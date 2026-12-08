"""Solo-agent quick-job driver regression tests.

These pin the contract of ``agent_cascade.quickjob_solo``: parent-less solo spawn,
halt-set = endpoint holders + waiters, selective cooperative halt (NOT the global
all-toggle / effort dial), the GUARANTEED-resume ``finally`` (success / failure /
timeout), the stranded-stream watchdog, and the no-tool-re-dispatch invariant.

The driver's heavy collaborators (instance mint, the run loop, harvest) are replaced
with fakes so the tests assert control flow deterministically; the engine-side
invariants they rely on are cited in the assertions.
"""

import asyncio
import queue
import threading
import time
import types

import pytest

from agent_cascade import quickjob_solo as qs
from agent_cascade.agent_instance import AgentState


SLOT = 'https://api.example.com/v1'


class _FakeRouter:
    def __init__(self, slot_key=SLOT):
        self._slot_key = slot_key
        self.scheduler = None

    def get_effective_slot_info(self, agent_class, instance_name):
        return {'slot_key': self._slot_key, 'needs_slot': self._slot_key is not None}


class _FakeScheduler:
    def __init__(self, holders=(), waiters=()):
        # holders: tuples (instance_name, agent_name, granted_at, acquisition_id)
        self._holders = list(holders)
        self._waiters = list(waiters)  # (instance_name, agent_class)

    def get_slot_holders(self, slot_key=None):
        return {SLOT: list(self._holders)}

    def get_slot_waiters(self, slot_key=None):
        return {SLOT: list(self._waiters)}


class _FakePool:
    """Minimal pool surface the driver touches; records halt/resume/terminate calls."""

    def __init__(self, holders=(), waiters=(), slot_key=SLOT):
        self._compression_halted = set()
        self._halted_instances = set()
        self.instances = {}
        self.children = {}
        self.stopped = False
        self.api_router = _FakeRouter(slot_key)
        self.api_router.scheduler = _FakeScheduler(holders, waiters)
        self.halted_by_names_calls = []
        self.resumed_by_names_calls = []
        self.halt_all_calls = 0
        self.resume_all_calls = 0
        self.halt_instance_calls = []
        self.terminated = []

    def halt_instances_by_names(self, names):
        names = set(names)
        self.halted_by_names_calls.append(set(names))
        new = {n for n in names if n not in self._compression_halted}
        self._compression_halted |= new
        self._halted_instances |= names
        return new

    def resume_instances_by_names(self, names):
        names = set(names)
        self.resumed_by_names_calls.append(set(names))
        self._compression_halted -= names
        self._halted_instances -= names
        return len(names)

    def halt_all_instances(self, except_instance=None, except_instances=None):
        self.halt_all_calls += 1

    def resume_all_instances(self):
        self.resume_all_calls += 1

    def halt_instance(self, name):
        self.halt_instance_calls.append(name)

    def terminate_instance(self, name, set_global_stopped=False):
        self.terminated.append(name)

    def enqueue_message(self, name, text):
        self.instances.setdefault(name, types.SimpleNamespace(instance_name=name))

    def is_instance_halted(self, name):
        # Real pool semantics: per-instance cooperative halt only, NOT the global pause.
        return name in self._compression_halted

    def is_paused(self):
        return False


def _make_instance(name='job-quick_1'):
    # parent_instance=None is the load-bearing solo property; minted parent-less already.
    return types.SimpleNamespace(
        instance_name=name, parent_instance=None, effort_level_override=None,
    )


@pytest.fixture
def patched_mint(monkeypatch):
    """Route the driver's in-function import to a parent-less fake instance."""
    captured = {}

    def _create(**kwargs):
        captured['kwargs'] = kwargs
        inst = _make_instance()
        captured['instance'] = inst
        return inst

    monkeypatch.setattr('agent_cascade.api_integration.create_main_agent_instance', _create)
    monkeypatch.setattr(qs, '_harvest_last_assistant', lambda pool, name: 'the answer')
    return captured


def _job_def(job_id='quick', effort='low'):
    return {'job_id': job_id, 'system_prompt': '', 'prompt_template': '{text}',
            'max_turns': 8, 'effort': effort, 'enabled': True}


# ── 1. solo spawn is parent-less (no call-graph edge) ─────────────────────────
def test_solo_spawn_is_parentless(monkeypatch, patched_mint):
    pool = _FakePool()
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        lambda *a, **k: iter([]))
    reg_calls = []
    monkeypatch.setattr('agent_cascade.snapshot.register_active_stack',
                        lambda *a, **k: reg_calls.append(a))

    result = qs.run_solo_job(pool, _job_def(), {'text': 'hi'})

    assert result['status'] == 'ok'
    assert patched_mint['instance'].parent_instance is None
    # Driver must NOT register the solo job on the active stack / call graph.
    assert reg_calls == [], 'solo job must not register an active-stack/call-graph edge'
    assert pool.terminated == ['job-quick_1']  # ephemeral, cleaned up


# ── 2. halt set = holders + waiters of the conflicting endpoint ───────────────
def test_resolve_halt_set_is_holders_plus_waiters():
    sched = _FakeScheduler(
        holders=[('holderA', 'main', 0, 'a1'), ('holderB', 'main', 0, 'b1')],
        waiters=[('waiterC', 'generalist')],
    )
    pool = _FakePool()
    pool.api_router.scheduler = sched
    # resolve_halt_set resolves via the router's get_effective_slot_info -> slot_key.
    got = qs.resolve_halt_set(pool, 'job-x', 'generalist')
    assert got == {'holderA', 'holderB', 'waiterC'}


def test_resolve_halt_set_none_slot_halts_nothing():
    pool = _FakePool(slot_key=None)
    assert qs.resolve_halt_set(pool, 'job-x', 'generalist') == set()


# ── 3. slot released on halt; quick job acquires (runs after halt) ────────────
def test_selective_halt_then_run_order(monkeypatch, patched_mint):
    pool = _FakePool(holders=[('holderA', 'main', 0, 'a1')],
                     waiters=[('waiterC', 'generalist')])
    events = []

    def _turn(p, name, prompt, ui_cfg):
        events.append('run')
        # The endpoint holders are cooperative-halted BEFORE the job runs, so the
        # released slot is free for the job to acquire.
        assert 'holderA' in p._compression_halted and 'waiterC' in p._compression_halted
        return iter([])

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn', _turn)
    monkeypatch.setattr(pool, 'halt_instances_by_names',
                        lambda names: pool_events_halt(pool, names, events))

    result = qs.run_solo_job(pool, _job_def(), {'text': 'hi'})
    assert result['status'] == 'ok'
    assert events == ['halt', 'run']
    # The engine releases a halted stream's slot inside _wait_for_compression_to_clear;
    # the driver only cooperatively marks them — verify it did NOT use the global toggle.
    assert pool.halt_all_calls == 0


def pool_events_halt(pool, names, events):
    events.append('halt')
    new = pool.__class__.halt_instances_by_names(pool, names)
    return new


# ── 4. guaranteed-resume fires on success, failure, and timeout ──────────────
def _run_with_turn_behavior(monkeypatch, behavior):
    pool = _FakePool(holders=[('holderA', 'main', 0, 'a1')])
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        behavior)
    return pool, qs.run_solo_job(pool, _job_def(), {'text': 'hi'})


def test_guaranteed_resume_on_success(monkeypatch, patched_mint):
    pool, result = _run_with_turn_behavior(
        monkeypatch, lambda p, n, pr, u: iter([]))
    assert result['status'] == 'ok'
    assert pool.resumed_by_names_calls == [{'holderA'}]


def test_guaranteed_resume_on_failure(monkeypatch, patched_mint):
    def _boom(p, n, pr, u):
        raise RuntimeError('job blew up')
    pool, result = _run_with_turn_behavior(monkeypatch, _boom)
    assert result['status'] == 'error'
    # finally still resumed the halted stream.
    assert pool.resumed_by_names_calls == [{'holderA'}]


def test_guaranteed_resume_on_runner_exception(monkeypatch, patched_mint):
    # The fake runner raises on the turn itself — this is the GENERIC runner-exception
    # path (any exception, here a TimeoutError), not a driver-managed timeout (the
    # driver has no timeout mechanism). finally still resumes.
    def _boom(p, n, pr, u):
        raise TimeoutError('quick job runner raised')
    pool, result = _run_with_turn_behavior(monkeypatch, _boom)
    assert result['status'] == 'error'
    assert pool.resumed_by_names_calls == [{'holderA'}]


# ── 5. watchdog force-resumes a stranded halted stream ────────────────────────
def test_watchdog_force_resumes_stranded_stream(monkeypatch):
    monkeypatch.setattr(qs, '_watchdog_ceiling', lambda: 0.05)
    pool = _FakePool()
    timer = qs._start_resume_watchdog(pool, {'holderA'})
    assert timer is not None
    # Do NOT call _stop_watchdog — the watchdog itself must be the wake source.
    timer.join(timeout=2.0)
    assert pool.resumed_by_names_calls == [{'holderA'}]


def test_watchdog_disabled_when_ceiling_zero(monkeypatch):
    monkeypatch.setattr(qs, '_watchdog_ceiling', lambda: 0.0)
    assert qs._start_resume_watchdog(_FakePool(), {'holderA'}) is None


# ── 6. resume delivers the held tool return; tool NOT re-dispatched ──────────
def test_driver_runs_turn_once_and_never_halts_directly(monkeypatch, patched_mint):
    """The driver turns the job exactly ONCE; it never re-drives after a halt.

    Scope is DRIVER-LEVEL only: it must invoke the run exactly once and only RESUME the
    halted streams (not re-execute the job, not halt instances directly). The engine-side
    no-re-dispatch invariant — the compression-halt check preceding ``_dispatch_single_tool``
    in ``tool_execution.py:285-290`` — is out of this test's scope (asserted by the engine's
    own suite), so this test does not pin it.
    """
    dispatches = {'execute_turn': 0}

    def _once(p, n, pr, u):
        dispatches['execute_turn'] += 1
        return iter([])

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn', _once)
    pool = _FakePool(holders=[('holderA', 'main', 0, 'a1')])
    qs.run_solo_job(pool, _job_def(), {'text': 'hi'})
    assert dispatches['execute_turn'] == 1, 'job turn must be driven exactly once (no re-run)'
    # The halted stream was RESUMED, not re-dispatched by the driver.
    assert pool.resumed_by_names_calls == [{'holderA'}]
    assert pool.halt_instance_calls == [], 'driver must not call halt_instance directly'


# ── 7. concurrent non-halted streams unaffected (global-toggle exceptions) ────
def test_concurrent_non_halted_streams_unaffected(monkeypatch, patched_mint):
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        lambda *a, **k: iter([]))
    pool = _FakePool(holders=[('holderA', 'main', 0, 'a1')],
                     waiters=[('waiterC', 'generalist')])
    pool.stopped = False

    qs.run_solo_job(pool, _job_def(effort='low'), {'text': 'hi'})

    # Driver halts/resumes ONLY the endpoint set, never globally.
    assert pool.halt_all_calls == 0
    assert pool.resume_all_calls == 0
    assert pool.halt_instance_calls == []
    assert pool.halted_by_names_calls == [{'holderA', 'waiterC'}]
    assert pool.resumed_by_names_calls == [{'holderA', 'waiterC'}]
    # Effort is applied PER-INSTANCE, never on a process-wide dial (the solo driver must
    # not toggle any global effort / stopped signal that concurrent streams read).
    assert patched_mint['instance'].effort_level_override == 'low'
    # Global stop signal untouched.
    assert pool.stopped is False


# ── 8. grant path skips a compression-halted head (Finding 1) ────────────────
def test_grant_skips_compression_halted_head_to_fresh_acquirer():
    """Freed permit must skip a halted head and reach the next non-halted waiter.

    Directly exercises ``SlotPool`` grant logic with an AgentPool-shaped ``pool`` carrying
    ``_compression_halted``: a compression-halted head waiter (W) sits at the queue head
    behind a non-halted fresh acquirer (F). When the holder (A) releases, the freed permit
    must go to F — NOT to the halted head, which would otherwise spend a full LLM turn
    before ``run_loop.py:702`` catches the halt and re-releases.
    """
    import threading
    import time
    from agent_cascade.slot_queue import SlotPool, SlotCancelled

    halt_set = {'W'}  # W is the compression-halted stream
    pool = SlotPool(key='test', capacity=1)
    # SlotPool.acquire reads pool._compression_halted (via the `pool` kwarg that
    # scheduler.acquire threads through); emulate the AgentPool surface here.
    ep_pool = types.SimpleNamespace(_compression_halted=halt_set)

    holder_a = pool.acquire('A', 'test', pool=ep_pool)  # A holds → pool full (returns release cb)

    f_release = []
    w_granted = threading.Event()
    f_granted = threading.Event()

    def w():  # halted head waiter
        try:
            cb = pool.acquire('W', 'test', pool=ep_pool)
            w_granted.set()
            cb()
        except SlotCancelled:
            pass  # unblocked by teardown below

    def f():  # non-halted fresh acquirer, enqueued behind W
        cb = pool.acquire('F', 'test', pool=ep_pool)
        f_release.append(cb)
        f_granted.set()

    tw = threading.Thread(target=w); tw.start()
    time.sleep(0.1)                    # W enqueues first → literal head
    tw_f = threading.Thread(target=f); tw_f.start()
    time.sleep(0.1)                    # F enqueues behind W
    assert list(pool._waiters.values())[0].instance_name == 'W', 'W must be the queue head'
    assert 'W' in halt_set

    holder_a()                         # freed permit → must skip halted W (acquire returns a release callback)

    assert f_granted.wait(2), 'non-halted F behind the halted head must get the freed permit'
    assert not w_granted.is_set(), 'compression-halted head W must NOT steal the freed permit'
    waiter_names = {t.instance_name for t in pool._waiters.values()}
    assert 'W' in waiter_names and 'W' not in pool._running

    # Teardown: cancel the still-blocked halted waiter, release F.
    with pool._cond:
        wt = next((t for t in pool._waiters.values() if t.instance_name == 'W'), None)
    if wt is not None:
        pool.cancel(ticket_id=wt.ticket_id)
    tw.join(timeout=3)
    for cb in f_release:
        cb()
    tw_f.join(timeout=3)


# ── BUG_0482: guaranteed resume must broadcast a status frame clearing is_halted ──
def _run_solo_with_ws(monkeypatch, pool):
    """Run ``run_solo_job`` off the event loop, against a real background loop.

    Mirrors production: the driver runs on a worker thread (here the caller thread) and
    pushes its heal frame via ``run_coroutine_threadsafe`` onto the loop-bound send_queue;
    a drain task on that loop forwards frames into a thread-safe ``queue.Queue`` so the
    assertion can observe them. Returns the received-frame queue.
    """
    received = queue.Queue()
    boot = threading.Event()
    box = {}

    def _loop_thread():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _drain(sq):
            while True:
                received.put(await sq.get())

        async def _boot():
            box['send_queue'] = asyncio.Queue()
            box['loop'] = loop
            asyncio.ensure_future(_drain(box['send_queue']))
            boot.set()

        loop.run_until_complete(_boot())
        loop.run_forever()

    threading.Thread(target=_loop_thread, daemon=True).start()
    assert boot.wait(5), 'background event loop failed to boot'

    # send_queue+loop are set, so the driver streams via run_agent_thread_unified; both
    # seams are stubbed — this test targets the finally's resume broadcast, not the run.
    monkeypatch.setattr('agent_cascade.run_agent_unified.run_agent_thread_unified',
                        lambda **kw: None)
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        lambda *a, **k: iter([]))

    qs.run_solo_job(pool, _job_def(), {'text': 'hi'},
                    send_queue=box['send_queue'], loop=box['loop'])
    return received


def test_resume_broadcasts_status_frame_clearing_is_halted(monkeypatch, patched_mint):
    """A quick job that cooperatively halts a running competitor must, on resume, push
    one lightweight status frame whose instance snapshot reports the competitor
    un-halted — the only way a client whose tab was halted clears is_halted without a
    full page refresh (BUG_0482)."""
    pool = _FakePool(holders=[('holderA', 'main', 0, 'a1')])
    # holderA must be pool-readable so build_instance_status_from_pool reports it.
    pool.instances['holderA'] = types.SimpleNamespace(
        state=AgentState.RUNNING, _state_lock=threading.Lock())
    # run_solo_job's WS branch calls pool.enqueue_message for the solo instance; the
    # shared _FakePool mints a stateless namespace there, which would make
    # build_instance_status_from_pool return None (unreliable) and omit `instances`.
    # Give minted instances a state/lock so the post-resume snapshot stays reliable.
    pool.enqueue_message = lambda name, text: pool.instances.setdefault(
        name, types.SimpleNamespace(instance_name=name, state=AgentState.IDLE,
                                    _state_lock=threading.Lock()))

    received = _run_solo_with_ws(monkeypatch, pool)

    # Drain until the queue settles (only one frame is produced per job resume).
    frames = []
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            frames.append(received.get(timeout=0.4))
        except queue.Empty:
            break

    status = [f for f in frames if f.get('type') == 'status']
    assert status, 'no status frame reached the send_queue after the guaranteed resume'
    assert len(status) == 1, f'expected exactly ONE status frame per resume, got {len(status)}'

    inst = status[0].get('instances') or {}
    assert 'holderA' in inst, 'halted competitor must be present in the instance snapshot'
    assert inst['holderA'].get('is_halted') is False, (
        'post-resume snapshot must report the resumed stream is_halted=false so the '
        'client (applyServerStatus) clears its stale halt flag')
    # The stream resumed into RUNNING, so it must read active — proves this is a genuine
    # un-halt, not a fake-idle that the client could mistake for completion.
    assert inst['holderA'].get('active') is True


# ── BUG_0525: quick-job must NOT bump pool._run_generation ────────────


def test_quickjob_ws_path_passes_bump_generation_false(monkeypatch, patched_mint):
    """The WS quick-job path must pass bump_generation=False so a concurrent
    agent's turn is not killed by a pool-global generation mismatch."""
    captured = {}

    def _capture(**kw):
        captured.update(kw)

    monkeypatch.setattr('agent_cascade.run_agent_unified.run_agent_thread_unified', _capture)
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        lambda *a, **k: iter([]))
    pool = _FakePool(holders=[])
    pool.enqueue_message = lambda name, text: None

    # Drive the WS path (send_queue + loop set → WS branch).
    import queue as _q
    send_q = _q.Queue()
    loop = asyncio.new_event_loop()
    try:
        qs.run_solo_job(pool, _job_def(), {'text': 'hi'},
                       send_queue=send_q, loop=loop)
    finally:
        loop.close()

    assert 'bump_generation' in captured, 'WS quick-job must explicitly pass bump_generation'
    assert captured['bump_generation'] is False, (
        'WS quick-job must NOT bump the pool-global generation (BUG_0525)')


def test_run_agent_thread_unified_gates_generation_bump():
    """run_agent_thread_unified must only increment pool._run_generation
    when bump_generation=True (default).  Fresh-instance callers (quick-job
    solo, job driver WS) pass False to avoid killing concurrent turns."""
    import types
    from agent_cascade import run_agent_unified as rau

    exec_ns = types.SimpleNamespace(_state_lock=threading.Lock(), active_stack=[])
    pool = types.SimpleNamespace(
        _run_generation=42,
        stopped=False,
        _execution=exec_ns,
        _ws_send_queue=None,
        _ws_loop=None,
        _instance_threads={},
        _instance_threads_lock=threading.Lock(),
        instances={},
    )

    # Default (True) → bumps
    rau.run_agent_thread_unified(
        pool, 'x', None, {}, None, None,
    )
    assert pool._run_generation == 43, 'default bump_generation=True must bump'

    # Explicit False → does NOT bump
    rau.run_agent_thread_unified(
        pool, 'x', None, {}, None, None,
        bump_generation=False,
    )
    assert pool._run_generation == 43, 'bump_generation=False must NOT bump'


# ── BUG_0526: WS /quick must forward send_queue + loop ─────────────────


def test_ws_quick_forwards_send_queue_and_loop(monkeypatch):
    """The WS /quick handler must forward send_queue and loop into
    trigger_solo_quick so run_solo_job can send the BUG_0482 resume
    heal-frame to the connected WebSocket client."""
    import queue as _q
    captured = {}

    def _fake_trigger(pool, job_id, payload, ui_cfg=None, effort=None,
                      *, on_complete=None, on_start=None,
                      send_queue=None, loop=None):
        captured['send_queue'] = send_queue
        captured['loop'] = loop
        return 1

    monkeypatch.setattr('agent_cascade.quickjob_solo.trigger_solo_quick',
                       _fake_trigger)

    # Build a minimal WS handler with the attributes the /quick path touches.
    from agent_cascade.ws_handlers import WsMessageHandler
    handler = WsMessageHandler.__new__(WsMessageHandler)
    handler.agent_pool = object()
    handler.send_queue = _q.Queue()
    handler._make_quick_on_complete = lambda loop: None
    handler._make_quick_on_start = lambda loop: None

    # Run inside an event loop so asyncio.get_running_loop() returns a real loop.
    import asyncio

    async def _drive():
        handler._ui_cmd_quick('hello')

    asyncio.run(_drive())

    assert captured['send_queue'] is handler.send_queue, (
        'WS /quick must forward send_queue to trigger_solo_quick (BUG_0526)')
    assert captured['loop'] is not None, (
        'WS /quick must forward a live event loop to trigger_solo_quick (BUG_0526)')
