"""Solo quick-job e2e / integration tests (real slot + halt/resume + idle-detection).

``tests/test_quickjob_solo.py`` is pure-fake (``_FakePool``/``_FakeRouter``/
``_FakeScheduler``): it pins control flow but cannot reproduce the two defects the
user hit live, because those only surface when the REAL slot pool, the REAL
halt/resume primitives, and the REAL ``afk_should_nudge`` idle gate run together.

This suite wires those real collaborators and stubs ONLY the leaves that require a
live LLM / network:

  * instance mint  -> ``create_main_agent_instance`` (a plain ``_FakeInstance``)
  * the solo turn  -> ``execute_agent_turn`` (a parameterizable stub)
  * harvest        -> ``_harvest_last_assistant``

Everything that the defects live in is REAL:
  * ``agent_cascade.pool.lifecycle.LifecycleMixin`` —
    ``halt_instances_by_names`` / ``resume_instances_by_names`` /
    ``terminate_instance`` / ``_release_slot_on_lifecycle_event``
  * ``agent_cascade.pool.slots.SlotsMixin`` — ``halt_instance`` / ``resume_instance``
  * ``agent_cascade.api_router_pkg.scheduler.EndpointScheduler`` + ``SlotPool`` —
    ``get_slot_holders`` / ``get_slot_waiters`` and the grant-path ``_is_head``
    halt-skip (the no-slot-stealing fix)
  * ``agent_cascade.api_server.afk_should_nudge`` — the idle gate

Run serial: ``python -m pytest tests/test_quickjob_solo_e2e.py -n 0 -q``
(no live LLM, no network, no thread leaks).
"""

from __future__ import annotations

import threading
import time
import types

import pytest

from agent_cascade import quickjob_solo as qs
from agent_cascade.agent_instance import AgentState
from agent_cascade.api_router_pkg.scheduler import EndpointScheduler
from agent_cascade.api_server import AFK_ADMIN_LEASE_TTL, afk_should_nudge
from agent_cascade.pool.lifecycle import LifecycleMixin
from agent_cascade.pool.slots import SlotsMixin
from agent_cascade.slot_queue import SlotPool

# The shared conc=0 slot key every sequential endpoint uses (scheduler.py:99). A solo
# quick job resolves to this same key, so holders/waiters and the job contend on ONE pool.
SHARED_KEY = '_shared_sequential_slot_'


# ──────────────────────────────────────────────────────────────────────────────
# Harness: a real-primitive pool (LifecycleMixin + SlotsMixin) on a REAL scheduler
# ──────────────────────────────────────────────────────────────────────────────


class _FakeInstance:
    """Plain (non-slotted) object mirroring the AgentInstance surface the real pool
    primitives touch: ``_state_lock`` / ``state`` / ``terminate()`` for the lifecycle
    methods, and ``_slot_release`` / ``_slot_key`` / ``_pool_ref`` for the sticky-slot
    release (``release_slot_permit``). NOT a MagicMock — attribute presence is explicit.
    """

    def __init__(self, pool, instance_name, *, state=AgentState.IDLE, effort_override=None):
        self.instance_name = instance_name
        self.state = state
        self.parent_instance = None          # load-bearing solo property (parent-less)
        self.effort_level_override = effort_override
        self.is_terminated = False
        self.last_activity = None
        self._state_lock = threading.RLock()
        self._slot_release = None            # real release callback, set by _grant_permit
        self._slot_key = None
        self._pool_ref = pool
        self.terminate_calls = 0

    def terminate(self):
        self.terminate_calls += 1
        self.is_terminated = True
        with self._state_lock:
            self.state = AgentState.TERMINATED


class _RouterShim:
    """Minimal router exposing the two things the driver/resolution path needs:
    a REAL ``scheduler`` and ``get_effective_slot_info``. The committed/held endpoint
    attrs satisfy ``release_slot_permit``'s best-effort marker writes without error.
    """

    def __init__(self, scheduler, slot_key):
        self.scheduler = scheduler
        self._slot_key = slot_key
        self._lock = threading.RLock()
        self._instance_committed_endpoint = {}
        self._instance_held_endpoint = {}

    def get_effective_slot_info(self, agent_class, instance_name):
        return {'slot_key': self._slot_key, 'needs_slot': self._slot_key is not None}

    def _endpoint_id_for_key(self, base, model):
        return None


class _HarnessPool(LifecycleMixin, SlotsMixin):
    """A pool running the REAL halt/resume/terminate primitives over a REAL
    ``SlotPool`` embedded in a REAL ``EndpointScheduler``. ``__init__`` provides only
    the attribute set those real methods read (no LLM, no threads)."""

    def __init__(self, slot_key=SHARED_KEY, capacity=1):
        # scheduler + real slot pool the defects live in
        self.scheduler = EndpointScheduler()
        self.slot_pool = SlotPool(key=slot_key, capacity=capacity)
        self.scheduler._pools[slot_key] = self.slot_pool
        self.api_router = _RouterShim(self.scheduler, slot_key)

        # lifecycle state the real primitives require
        self.instances = {}
        self.children = {}
        self.terminated_instances = set()
        self.message_queues = {}
        self._halted_instances = set()
        self._compression_halted = set()
        self._pool_lock = threading.RLock()
        self._children_lock = threading.RLock()
        self._queue_lock = threading.RLock()
        self._stopped_event = threading.Event()
        self.memory_hint_manager = None

        # idle-detection state afk_should_nudge reads
        self.stopped = False
        self._afk_admin_in_flight_ts = 0.0
        self._afk_last_nudge_ts = 0.0
        self._afk_nudge_lock = threading.Lock()

        # AFK settings facade (afk_should_nudge only checks afk_enabled / afk_mode)
        self.operation_manager = types.SimpleNamespace(afk_enabled=True, afk_mode='admin')

    # ── harness-only helpers (NOT production behavior) ──────────────────────

    def register(self, inst):
        """Put an instance in the pool (what create_main_agent_instance would do)."""
        self.instances[inst.instance_name] = inst

    def grant_permit(self, inst):
        """Grant a REAL permit to ``inst`` on the shared pool and wire the sticky-slot
        fields release_slot_permit needs (so terminate releases it for real)."""
        release = self.slot_pool.acquire(instance_name=inst.instance_name,
                                         agent_class='t', pool=self)
        inst._slot_release = release
        inst._slot_key = SHARED_KEY
        return release

    def release_permit(self, inst):
        """Cooperative-park: drop ``inst``'s real permit and nullify the sticky fields
        — mirrors the run loop's ``_wait_for_compression_to_clear`` releasing the slot.
        Idempotent."""
        if inst._slot_release is not None:
            inst._slot_release()
            inst._slot_release = None
            inst._slot_key = None

    def fleet_is_generating(self):
        """Fleet-generating predicate mirroring how the live idle loop observes
        'anything running': a live instance (not terminated, not compression-halted)
        that still holds a slot permit is mid-run."""
        for name, inst in self.instances.items():
            if inst.is_terminated or inst.instance_name in self._compression_halted:
                continue
            if name in self.slot_pool._running:
                return True
        return False


# ──────────────────────────────────────────────────────────────────────────────
# Mint / run / harvest stubs
# ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def stubbed_leaves(monkeypatch):
    """Route the driver's in-function imports to stubs. The returned object is a knob:
      run_mode='ok'   — solo turn returns cleanly
      run_mode='raise'— solo turn raises (crash path)
      park_halted=True— the stub first cooperative-parks every compression-halted holder
                        (mirrors the run loop releasing their endpoints so the solo job
                        can take the freed slot) — this is what exposes defect (b).
    """
    knobs = types.SimpleNamespace(run_mode='ok', park_halted=False, harvest='the answer')
    minted = {'instances': []}

    def _create(pool=None, instance_name=None, system_message_content='', max_turns=None, **kw):
        inst = _FakeInstance(pool, instance_name)
        pool.register(inst)
        minted['instances'].append(inst)
        return inst

    def _run(pool, job_name, prompt, ui_cfg):
        if knobs.park_halted:
            # The solo job now occupies the endpoint: whoever it cooperatively halted has
            # saved KV and released its permit, exactly as the run loop would do.
            for name in list(pool._compression_halted):
                held = pool.instances.get(name)
                if held is not None:
                    pool.release_permit(held)
        if knobs.run_mode == 'raise':
            raise RuntimeError('simulated solo-turn crash')
        yield {'role': 'assistant', 'content': knobs.harvest}

    monkeypatch.setattr('agent_cascade.api_integration.create_main_agent_instance', _create)
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn', _run)
    monkeypatch.setattr(qs, '_harvest_last_assistant', lambda pool, name: knobs.harvest)
    return knobs, minted


def _job_def(job_id='quick'):
    return {'job_id': job_id, 'system_prompt': '', 'prompt_template': '{payload}',
            'max_turns': 8, 'enabled': True}


def _run_job(pool, job_id='quick'):
    # Plain string payload: a dict with a 'payload' key collides with the
    # payload=json.dumps(...) kwarg _render_prompt injects (format() TypeError).
    return qs.run_solo_job(pool, _job_def(job_id), 'do the thing')


# ──────────────────────────────────────────────────────────────────────────────
# (a) Basic lifecycle
# ──────────────────────────────────────────────────────────────────────────────


def test_basic_lifecycle_halts_runs_resumes_terminates(stubbed_leaves):
    """trigger path: the solo agent minted parent-less halts the slot holder, runs,
    resumes the halted set in ``finally``, and terminates itself. Result delivered."""
    knobs, minted = stubbed_leaves
    knobs.run_mode = 'ok'
    knobs.park_halted = True

    pool = _HarnessPool()
    holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
    pool.register(holder)
    pool.grant_permit(holder)          # root holds the shared slot

    result = _run_job(pool)

    assert result['status'] == qs.STATUS_OK, f"job did not succeed: {result}"
    solo = minted['instances'][0]
    assert solo.parent_instance is None, 'solo agent must be minted parent-less'

    # The halted holder was resumed by the finally (real resume_instances_by_names).
    assert 'Coder_root' not in pool._compression_halted, \
        'holder left compression-halted after the job'
    assert 'Coder_root' not in pool._halted_instances, \
        'holder left manually-halted after the job'
    # The ephemeral solo instance was terminated.
    assert solo.instance_name in pool.terminated_instances, 'solo instance not terminated'
    assert solo.is_terminated is True

    # GUARD (anti-degradation): the halt actually happened, else the resume is vacuous.
    assert holder.instance_name not in pool.slot_pool._running, \
        '[TEST DEGRADED] holder permit was never cooperatively released — the run stub ' \
        'did not park the halted holder, so the halt/run/resume path was not exercised.'


# ──────────────────────────────────────────────────────────────────────────────
# (b) Child-tracking / idle-detection — EXPECTED FAILURE on the buggy tree
# ──────────────────────────────────────────────────────────────────────────────


def test_running_child_not_left_idle_after_solo_job(stubbed_leaves):
    """A child RUNNING on the shared slot is cooperatively halted by the solo job and
    resumed in its ``finally``. After the job the child must be resumed AND still
    observed as generating, so ``afk_should_nudge`` returns False — NO spurious AFK_admin.

    CORRECT contract: the driver cooperatively yielded a still-running child; it must not
    make the child disappear from the fleet's 'generating' view. On the current tree the
    ``finally`` clears only the halt bookkeeping (``resume_instances_by_names`` →
    ``resume_instance``, which just drops the name from ``_halted_instances``); nothing
    restores the child's live generation / permit, so the idle gate sees an idle fleet.

    FIDELITY NOTE (read before trusting a green/red): this pins the halt/resume primitives
    + the REAL ``afk_should_nudge`` gate. Production ``_is_generating`` is a PER-SESSION
    flag (api_server.py:182-200) that the halt/resume chain never touches; a child's
    re-establishment of it is delegated to its own run loop, which this harness has no
    thread for. The harness therefore models "still generating" as live slot occupancy —
    so a fix that lands purely in the engine run loop (not in the driver/primitives the
    suite drives) will not flip this green. It is a regression pin for the driver/resume
    half of the defect, not an end-to-end reproduction of the live session-flag path.
    """
    knobs, minted = stubbed_leaves
    knobs.run_mode = 'ok'
    knobs.park_halted = True           # solo occupies the slot; child parked mid-run

    pool = _HarnessPool()
    child = _FakeInstance(pool, 'Coder_child', state=AgentState.RUNNING)
    pool.register(child)
    pool.grant_permit(child)           # child genuinely running on the shared slot

    assert pool.fleet_is_generating() is True, \
        '[TEST DEGRADED] child must be generating before the job'

    _run_job(pool)

    # The child was resumed out of the halt set (this half passes today).
    assert 'Coder_child' not in pool._compression_halted, \
        'child left compression-halted after the job'
    assert 'Coder_child' not in pool._halted_instances, \
        'child left manually-halted after the job'
    assert not child.is_terminated, 'child must not be terminated by the solo job'

    # The idle gate, deriving `generating` from fleet state exactly as afk_should_nudge
    # is invoked live (generating=_is_generating(session)). It must NOT nudge a fleet that
    # still has a running child.
    nudge = afk_should_nudge(
        pool, pool.operation_manager,
        instance_name='Coder_child', instance=child,
        generating=pool.fleet_is_generating(), now=pool._afk_last_nudge_ts + 1000.0,
    )
    assert nudge is False, (
        '[SPURIOUS AFK_NUDGE] afk_should_nudge returned True for a fleet that still has a '
        "running child — the solo job's halt/resume did not leave the child generating. "
        f"fleet_is_generating={pool.fleet_is_generating()}, "
        f"child_in_running={child.instance_name in pool.slot_pool._running}, "
        f"child_slot_release={child._slot_release!r}"
    )


# ──────────────────────────────────────────────────────────────────────────────
# (c) Force-kill recovery — slot released; _afk_admin_in_flight_ts lease self-expires
# ──────────────────────────────────────────────────────────────────────────────


def test_force_kill_releases_slot_and_clears_in_flight_flag(stubbed_leaves):
    """Force-terminating an agent mid-run must release its slot (fleet not wedged) AND
    must not leave the ``_afk_admin_in_flight_ts`` lease permanently active.

    The slot half is handled today (``terminate_instance`` → ``_release_slot_on_lifecycle_event``).
    The in-flight flag is owned ONLY by the ``_afk_admin_nudge`` daemon's ``finally``
    (api_server.py:2168); when the AFK_admin is force-killed that thread is interrupted
    before its finally, so nothing resets the flag and every subsequent idle check is
    suppressed (and vice-versa the admin can be re-dispatched against a wedged slot).
    """
    pool = _HarnessPool()
    afk = _FakeInstance(pool, 'AFK_Admin', state=AgentState.RUNNING)
    pool.register(afk)
    pool.grant_permit(afk)            # admin holds the slot mid-run
    # Daemon dispatched this window. Model the force-kill wedge: by the time the gate is
    # checked below the lease is older than AFK_ADMIN_LEASE_TTL, i.e. the daemon thread
    # died (skipping its finally's clear) and the lease is now stale.
    now = pool._afk_last_nudge_ts + 1000.0
    pool._afk_admin_in_flight_ts = now - (AFK_ADMIN_LEASE_TTL + 1.0)  # stale lease

    # Force-kill (UI/API terminate).
    pool.terminate_instance('AFK_Admin', set_global_stopped=False)

    # Slot released → fleet not wedged (assert with a REAL re-acquire).
    assert 'AFK_Admin' not in pool.slot_pool._running, \
        'force-killed admin did not release its slot permit'
    assert afk.is_terminated is True
    rel = pool.slot_pool.acquire(instance_name='Next_root', agent_class='t',
                                 timeout=2, pool=pool)   # must not block/hang
    assert rel is not None, 'fleet wedged: could not re-acquire after force-kill'
    rel()

    # Observable contract (fix-locus agnostic): the force-killed owner's run thread is
    # gone, so the ``_afk_admin_in_flight_ts`` lease MUST NOT stay active forever —
    # otherwise every subsequent idle check is suppressed and the idle-nudge watchdog is
    # dead. Assert this through the REAL idle gate, not by pinning a specific mutation:
    # a TTL lease expired in ``afk_should_nudge`` satisfies it (the lease is older than
    # AFK_ADMIN_LEASE_TTL set above); only a lease that never expires fails.
    root = _FakeInstance(pool, 'Admin_root', state=AgentState.IDLE)
    pool.register(root)
    nudge = afk_should_nudge(
        pool, pool.operation_manager,
        instance_name='Admin_root', instance=root,
        generating=False, now=now,
    )
    assert nudge is True, (
        '[FORCE-KILL WEDGE] the AFK idle gate is permanently suppressed after '
        'force-terminating the in-flight owner: afk_should_nudge stays False because '
        '_afk_admin_in_flight_ts is still an active lease and the TTL did not expire it.'
    )

    # Anti-degradation: a FRESH lease (daemon still alive) must still debounce the gate —
    # pinning that adding the TTL did not turn the debounce into a no-op.
    pool._afk_admin_in_flight_ts = now  # lease just taken → (now - ts) = 0 < TTL
    nudge_debounced = afk_should_nudge(
        pool, pool.operation_manager,
        instance_name='Admin_root', instance=root,
        generating=False, now=now,
    )
    assert nudge_debounced is False, (
        '[DEBOUNCE REGRESSION] a fresh _afk_admin_in_flight_ts lease must suppress the gate'
    )


# ──────────────────────────────────────────────────────────────────────────────
# (d) Guaranteed resume on crash
# ──────────────────────────────────────────────────────────────────────────────


def test_crash_in_solo_run_still_resumes_halted_set(stubbed_leaves):
    """The solo turn raises; the unconditional ``finally`` must still resume the halted
    set via the REAL primitives and terminate the solo instance."""
    knobs, minted = stubbed_leaves
    knobs.run_mode = 'raise'
    knobs.park_halted = True

    pool = _HarnessPool()
    holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
    pool.register(holder)
    pool.grant_permit(holder)

    result = _run_job(pool)

    assert result['status'] == qs.STATUS_ERROR, 'crash must yield an error result'
    solo = minted['instances'][0]

    # GUARANTEED resume fired despite the raising body.
    assert 'Coder_root' not in pool._compression_halted, \
        '[STRANDED STREAM] holder left compression-halted after a crash — the finally ' \
        'did not resume it'
    assert 'Coder_root' not in pool._halted_instances, \
        '[STRANDED STREAM] holder left halted after a crash'
    assert solo.instance_name in pool.terminated_instances, \
        'solo instance not terminated after a crash'
    assert solo.is_terminated is True


# ──────────────────────────────────────────────────────────────────────────────
# (e) No slot-stealing: a freed slot is not stolen by a compression-halted head waiter
# ──────────────────────────────────────────────────────────────────────────────


def test_freed_slot_not_stolen_by_halted_waiter():
    """After holders+waiters are halted, a freed permit must NOT be grabbed by a
    compression-halted head waiter (the ``_is_head`` halt-skip). The permit stays free
    for the solo job's fresh fast-path acquire.

    Drives a REAL ``SlotPool`` (capacity=1) with a background waiter so the blocking
    acquire never wedges the main thread.
    """
    pool = _HarnessPool(capacity=1)

    holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
    pool.register(holder)
    pool.grant_permit(holder)                       # _running == {'Coder_root'}

    waiter_box = {}

    def _waiter():
        try:
            waiter_box['rel'] = pool.slot_pool.acquire(
                instance_name='Coder_waiter', agent_class='t', timeout=4, pool=pool)
        except BaseException as e:                  # SlotCancelled / TimeoutError
            waiter_box['exc'] = e

    waiter = threading.Thread(target=_waiter, daemon=True)
    waiter.start()

    # Wait for the waiter to enqueue its ticket behind the holder. Snapshot _waiters
    # UNDER _cond (the waiter inserts its ticket under _cond, slot_queue.py:357) so a
    # main-thread iteration can't race the insert into a "dictionary changed size" crash.
    deadline = time.monotonic() + 5.0
    enqueued = False
    while time.monotonic() < deadline:
        with pool.slot_pool._cond:
            names = [t.instance_name for t in pool.slot_pool._waiters.values()]
        if 'Coder_waiter' in names:
            enqueued = True
            break
        time.sleep(0.02)
    if not enqueued:
        pytest.fail('[TEST DEGRADED] waiter never enqueued — no queue to steal from')

    # The solo job halts the waiter (it is now in _compression_halted).
    pool._compression_halted.add('Coder_waiter')

    # The holder releases (cooperative halt) → capacity free, waiter is head but halted.
    pool.release_permit(holder)

    # A fresh acquirer (the solo job) must get the freed permit; the halted waiter must
    # NOT steal it.
    solo_rel = pool.slot_pool.acquire(instance_name='Solo_job', agent_class='t',
                                      timeout=2, pool=pool)
    assert solo_rel is not None, 'solo job could not take the freed slot'
    assert 'Solo_job' in pool.slot_pool._running, \
        '[SLOT STOLEN] freed permit not held by the solo job'
    assert 'Coder_waiter' not in pool.slot_pool._running, \
        '[SLOT STOLEN] compression-halted head waiter stole the freed permit'

    # Cleanup: cancel the waiter's ticket so its thread returns promptly (no leak).
    pool.slot_pool.cancel(agent_name='Coder_waiter')
    waiter.join(timeout=5)
    assert not waiter.is_alive(), 'waiter thread did not exit after ticket cancel'
    if waiter_box.get('rel') is not None:
        waiter_box['rel']()
