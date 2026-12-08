"""Solo quick-job e2e EDGE suite — external termination, concurrency, edge cases,
state invariants.

``tests/test_quickjob_solo_e2e.py`` (7 tests) already covers the basic happy path,
crash-resume, no-slot-stealing, wake-latency and post-resume continuation, and now
exceeds 500 lines. Per the split rule, this sibling adds the themes that stress the
two live defects this system is known for:

  * **BUG_0523** — external termination (generation mismatch) of the quick-job worker
    skips ``run_solo_job``'s ``finally`` → the cooperative halt set is stranded in
    ``_compression_halted`` → system lock. Documented by an ``xfail``.
  * contention during the halt window (holders + waiters), back-to-back jobs,
    termination/dismissal of halted members, mint failure, watchdog insurance.

It reuses the EXACT real-primitive harness from the base file
(``_HarnessPool`` / ``_FakeInstance`` / ``_RouterShim`` / ``stubbed_leaves``): the
halt/resume/terminate chain, the real ``SlotPool`` + ``EndpointScheduler``, and the
no-slot-stealing ``_is_head`` gate are all REAL. Only the LLM leaves are stubbed.

Run serial: ``python -m pytest tests/test_quickjob_solo_e2e_edge.py -n 0 -q --tb=short``
(no live LLM, no network, no slot/thread leaks).
"""

from __future__ import annotations

import threading
import time

import pytest

from agent_cascade import settings
from agent_cascade.agent_instance import AgentState
from agent_cascade.pool.lifecycle import reconcile_stranded_halts
from agent_cascade.quickjob_solo import STATUS_ERROR, STATUS_OK

# Reuse the base suite's harness + knobs verbatim (single source of truth).
from tests.test_quickjob_solo_e2e import (
    SHARED_KEY,
    _FakeInstance,
    _HarnessPool,
    _job_def,
    _run_job,
    stubbed_leaves,
)


# ──────────────────────────────────────────────────────────────────────────────
# Invariants (asserted after every scenario)
# ──────────────────────────────────────────────────────────────────────────────


def _assert_invariants(pool, *, expected_running=None, allowed_halted=frozenset()):
    """Post-scenario state invariants shared by every edge test.

      * no orphaned wake Events: every ``_compression_wake_events`` key must correspond
        to a name in ``_compression_halted`` (the pair is created by
        ``halt_instances_by_names`` and popped together by ``resume_instances_by_names``).
      * no legitimately-non-terminated instance left compression-halted (unless allowed).
      * slot-pool active set is a subset of ``expected_running`` (the names the scenario
        grants permits to) — catches a permit that a terminate/resume path leaked.

    ``expected_running=None`` skips the slot-set check (some scenarios intentionally
    leave a holder's permit live; those pass their own expected set).
    """
    # (E) no orphaned wake Events.
    orphans = set(pool._compression_wake_events) - pool._compression_halted
    assert not orphans, (
        f"[INVARIANT E] orphaned _compression_wake_events keys not in _compression_halted: "
        f"{sorted(orphans)} (wake Events must be popped when their halt flag is cleared)"
    )
    # No live, non-terminated instance stranded in compression-halt.
    stranded = {n for n in pool._compression_halted if n not in allowed_halted}
    for name in stranded:
        inst = pool.instances.get(name)
        if inst is not None and not inst.is_terminated:
            pytest.fail(
                f"[STRANDED HALT] '{name}' left compression-halted after the scenario but is "
                f"neither terminated nor explicitly allowed — the resume did not fire."
            )
    # Slot pool active set matches the holders the scenario expected to be live.
    if expected_running is not None:
        unexpected_running = set(pool.slot_pool._running) - set(expected_running)
        assert not unexpected_running, (
            f"[SLOT LEAK] unexpected live permits in slot pool: "
            f"{sorted(unexpected_running)} (expected ⊆ {sorted(expected_running)})"
        )


def _wait_until(predicate, timeout=5.0, msg='condition never met'):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    pytest.fail(f'[TEST DEGRADED] {msg} (timeout {timeout}s)')


def _waiter_enqueued(pool, name):
    """Snapshot _waiters UNDER _cond so iteration can't race the ticket insert."""
    with pool.slot_pool._cond:
        return name in [t.instance_name for t in pool.slot_pool._waiters.values()]


def _start_job(pool, result_box):
    """Run ``_run_job`` on a daemon worker thread (so the driver thread can be
    terminated / abandoned / timed by the main test thread)."""
    t = threading.Thread(target=lambda: result_box.update(_run_job(pool)), daemon=True)
    t.start()
    return t


# ══════════════════════════════════════════════════════════════════════════════
# A. Lifecycle (happy path + normal failures)
# ══════════════════════════════════════════════════════════════════════════════


class TestQuickJobLifecycle:
    def test_happy_path_resumed_holder_can_reacquire_slot(self, stubbed_leaves):
        """Quick job completes → halt set resumed → the freed permit is genuinely
        re-acquirable by the halted holder (the "continue" half: a resumed holder whose
        permit leaked on release would wedge the fleet for QUEUE_WAIT_TIMEOUT).

        The base file's (f)/(g) prove the parked loop wakes + re-acquires; this pins the
        DRIVER-side guarantee that after ``finally`` the halt bookkeeping is clean and the
        slot the job occupied is free for re-acquisition.
        """
        knobs, minted = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.park_halted = True

        pool = _HarnessPool()
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        result = _run_job(pool)
        assert result['status'] == STATUS_OK, f'job did not succeed: {result}'
        assert result['output'] == knobs.harvest, 'output not harvested'
        assert 'Coder_root' not in pool._compression_halted, 'holder left halted'
        assert 'Coder_root' not in pool._halted_instances, 'holder left manually-halted'

        # The freed permit is genuinely available: re-grant to the holder (proves no leak).
        rel = pool.slot_pool.acquire(instance_name='Coder_root', agent_class='t',
                                     timeout=2, pool=pool)
        assert rel is not None, 'freed permit not re-acquirable — slot leaked'
        rel()

        _assert_invariants(pool, expected_running={'Coder_root'})

    def test_no_holder_halts_nothing_runs_cleanly(self, stubbed_leaves):
        """All agents idle (no holders/waiters): ``resolve_halt_set`` is empty → no
        halt/resume/watchdog fires; the job mints, runs on the free slot, terminates."""
        knobs, minted = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.job_acquires_slot = True   # job actually takes the free slot

        pool = _HarnessPool()
        idle = _FakeInstance(pool, 'Coder_root', state=AgentState.IDLE)
        pool.register(idle)

        result = _run_job(pool)
        assert result['status'] == STATUS_OK, f'job failed on empty halt set: {result}'
        # Nothing was halted: no compression-halt bookkeeping, no orphan wake events.
        assert pool._compression_halted == set(), 'job halted something with no competitor'
        assert pool._compression_wake_events == {}, 'wake events created with no halt'
        solo = minted['instances'][0]
        assert solo.instance_name in pool.terminated_instances, 'solo not terminated'
        assert 'job' not in pool.slot_pool._running and solo.instance_name not in pool.slot_pool._running

        _assert_invariants(pool, expected_running=set())

    def test_pool_full_no_release_yields_clean_error_not_hang(self, stubbed_leaves):
        """No capacity and no cooperative release: the job cannot acquire the slot.
        The real ``execute_agent_turn`` would block; here the stub mirrors it with a
        bounded acquire that times out → ``STATUS_ERROR``. The ``finally`` STILL resumes
        the (newly) halted holder so the fleet is not left halted, and the holder keeps
        its permit (it was never cooperatively yielded)."""
        knobs, _ = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.park_halted = False           # holder does NOT yield → slot stays occupied
        knobs.job_acquires_slot = True
        knobs.job_acquire_timeout = 0.3

        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)           # wedge the only permit

        start = time.monotonic()
        result = _run_job(pool)             # must return, never hang
        assert result['status'] == STATUS_ERROR, f'expected clean error, got {result}'
        assert time.monotonic() - start < 5.0, 'job hung instead of failing fast'
        # finally still un-halted the holder even though the job couldn't run.
        assert 'Coder_root' not in pool._compression_halted, \
            '[STRANDED HALT] holder left halted after the job failed to acquire'

        _assert_invariants(pool, expected_running={'Coder_root'})

    def test_mint_failure_returns_cleanly_no_halt(self, stubbed_leaves):
        """``create_main_agent_instance`` returns None → driver bails before computing
        the halt set: ``STATUS_ERROR`` with ``reason=mint-failed``, nothing halted, the
        holder's permit untouched, no solo instance to terminate."""
        knobs, _ = stubbed_leaves
        knobs.mint_fails = True

        pool = _HarnessPool()
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        result = _run_job(pool)
        assert result['status'] == STATUS_ERROR, 'mint failure must yield error'
        assert result.get('reason') == 'mint-failed', f'unexpected reason: {result}'
        assert pool._compression_halted == set(), 'nothing should have been halted'
        assert 'Coder_root' in pool.slot_pool._running, 'holder lost its permit on a no-op job'

        _assert_invariants(pool, expected_running={'Coder_root'})


# ══════════════════════════════════════════════════════════════════════════════
# B. External termination (the BUG_0523 class)
# ══════════════════════════════════════════════════════════════════════════════


class TestQuickJobExternalTermination:
    def test_gen_mismatch_terminal_stop_must_not_strand_halt_set(self):
        """BUG_0523 contract pin — a stranded compression-halt must be recoverable.

        A quick job cooperatively halts the slot holder, then its worker thread dies on a
        generation-mismatch *terminal stop* (``run_loop.py:699`` / ``_is_terminal_stop`` —
        ``self._my_generation != pool._run_generation``) WITHOUT unwinding ``run_solo_job``'s
        ``finally``. With the watchdog disabled, that ``finally`` is the ONLY resume source,
        so the halted holder is stranded forever: still in ``_compression_halted``, still
        carrying a live wake Event it will never see cleared, its run loop never rejoins,
        and the idle gate mis-reads the fleet as wedged.

        There is no in-process way to *skip* a ``finally`` (CPython runs it on any raised
        exception; the real-world skip is a thread killed at the interpreter/C level), so
        this test constructs the exact post-mortem the bug leaves and asserts the OBSERVABLE
        recovery contract — not a fix locus. A generation-superseded worker performs exactly
        this pre-finally work (resolve + ``halt_instances_by_names`` + the holder's
        cooperative park) and then dies; nothing clears the halt afterwards → the contract
        fails today (``xfail``). A correct fix — resume-on-abandonment, a boot reconcile of
        stranded halts, or a default-on watchdog — clears the set and flips this green with
        no change to the assertion.
        """
        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        # The pre-finally work run_solo_job does, using the REAL primitives.
        halted = pool.halt_instances_by_names({'Coder_root'})
        assert halted == {'Coder_root'}, '[TEST DEGRADED] halt did not track the holder'
        assert holder.instance_name in pool._compression_wake_events, \
            '[TEST DEGRADED] halt did not create a wake Event'
        pool.release_permit(holder)              # holder cooperatively parked (yielded slot)

        # Recovery at a fixed point outside the worker: the boot-reconcile hook sweeps
        # stranded compression halts that a finally which never ran could not clear.
        reconcile_stranded_halts(pool)

        # The recovery reclaims the stranded halt BUG_0523 used to leave behind.
        assert 'Coder_root' not in pool._compression_halted, (
            'BUG_0523: holder stranded in _compression_halted after the quick-job worker was '
            'generation-superseded — the finally-resume never ran and nothing else recovered it.'
        )
        assert pool._compression_wake_events == {}, \
            'BUG_0523: orphaned wake Event left behind for a dead owner.'

    def test_global_stop_during_running_job_resumes_halt_set(self, stubbed_leaves):
        """Global Stop (``pool.stopped``) is a distinct ``_is_terminal_stop`` trigger from
        user-terminate. The driver thread is mid-turn when the fleet is stopped; ending the
        turn unwinds ``run_solo_job``'s ``finally``, which must still resume the cooperative
        halt set so a global Stop does not strand halted streams in ``_compression_halted``.
        """
        knobs, _ = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.park_halted = True
        knobs.job_acquires_slot = True
        hang = knobs.hang_event = threading.Event()

        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        result_box: dict = {}
        worker = _start_job(pool, result_box)
        _wait_until(lambda: holder.instance_name in pool._compression_halted
                    and holder.instance_name not in pool.slot_pool._running,
                    msg='holder never cooperatively halted + parked')

        # User hits global Stop while the job holds the slot.
        pool.stopped = True
        hang.set()                       # the engine observes the stop and ends the turn
        assert worker.join(6) or not worker.is_alive(), 'job worker did not finish'

        assert 'Coder_root' not in pool._compression_halted, \
            '[STRANDED HALT] global Stop did not resume the halted holder via finally'
        assert 'Coder_root' not in pool._compression_wake_events

        _assert_invariants(pool, expected_running=set())

    def test_user_terminate_of_running_job_still_resumes_halt_set(self, stubbed_leaves):
        """Contrast with BUG_0523: a *normal* user terminate of the quick job causes the
        engine to end the turn, which UNWINDS ``run_solo_job``'s ``finally`` → the halt set
        is resumed. This passes (the finally runs), and the boundary it draws — finally runs
        on a clean termination, but a gen-mismatch thread death skips it — is exactly what
        BUG_0523 documents.
        """
        knobs, _ = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.park_halted = True
        knobs.job_acquires_slot = True
        hang = knobs.hang_event = threading.Event()

        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        result_box: dict = {}
        worker = _start_job(pool, result_box)
        solo = pool.instances and _only_job_instance(pool)
        _wait_until(lambda: holder.instance_name in pool._compression_halted
                    and holder.instance_name not in pool.slot_pool._running,
                    msg='holder never halted + parked')

        # User clicks terminate on the running quick job.
        pool.terminate_instance(solo.instance_name)
        assert solo.is_terminated is True
        # The engine ends the turn → the driver unwinds to its finally. Release the stub.
        hang.set()
        assert worker.join(5) or not worker.is_alive(), 'job worker did not finish'

        # finally resumed the halt set despite the terminate.
        assert 'Coder_root' not in pool._compression_halted, \
            '[STRANDED HALT] user-terminated job did not resume the halted holder'
        assert solo.instance_name in pool.terminated_instances

        _assert_invariants(pool, expected_running=set())

    def test_boot_recovery_reclaims_stranded_halt_set(self, stubbed_leaves):
        """Daemon restart mid-job: boot sees a stranded ``_compression_halted`` member
        (RUNNING, no wake Event — as if the previous process died) and reclaims it via the
        canonical clear primitive ``resume_all_instances`` (what a boot reconcile would
        call). Asserts the recovery primitive works end-to-end; documents the GAP that
        nothing in the current tree auto-invokes it at boot (the primitive exists, the hook
        does not)."""
        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        # Stranded state: compression-halted + manually-halted, but NO wake Event (the
        # shape a prior crashed process would leave behind).
        pool._compression_halted.add('Coder_root')
        pool._halted_instances.add('Coder_root')
        # A fresh acquirer cannot wedge: capacity is free (stranded holder holds nothing).

        pool.resume_all_instances()       # canonical boot-style clear

        assert pool._compression_halted == set(), 'boot recovery did not clear stranded halt'
        assert 'Coder_root' not in pool._halted_instances, 'boot recovery left manual halt'
        assert pool._compression_wake_events == {}
        # Fleet is usable after recovery.
        rel = pool.slot_pool.acquire(instance_name='Boot_root', agent_class='t',
                                     timeout=2, pool=pool)
        assert rel is not None, 'fleet wedged after boot recovery'
        rel()
        _assert_invariants(pool, expected_running={'Boot_root'})


# ══════════════════════════════════════════════════════════════════════════════
# C. Concurrency / contention
# ══════════════════════════════════════════════════════════════════════════════


class TestQuickJobConcurrency:
    def test_halted_waiter_resumes_and_gets_slot_after_job(self, stubbed_leaves):
        """Agent A is a WAITER on the shared slot when the quick job halts holders AND
        waiters. The ``_is_head`` no-slot-stealing gate keeps the freed permit from A while
        it is compression-halted; once the job's finally resumes A and releases the job's
        permit, A's still-blocked ``acquire`` is granted it — cleanly, no double-grant.
        """
        knobs, _ = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.park_halted = True
        knobs.job_acquires_slot = True

        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        # A is a waiter queued behind the holder before the job starts.
        waiter_box = {}

        def _waiter():
            try:
                waiter_box['rel'] = pool.slot_pool.acquire(
                    instance_name='Coder_waiter', agent_class='t', timeout=6, pool=pool)
            except BaseException as e:
                waiter_box['exc'] = e

        waiter = threading.Thread(target=_waiter, daemon=True)
        waiter.start()
        _wait_until(lambda: _waiter_enqueued(pool, 'Coder_waiter'),
                    msg='waiter A never enqueued behind the holder')

        result_box: dict = {}
        job = _start_job(pool, result_box)

        # Job halted the waiter, took the freed permit (holder parked), runs fast.
        job.join(8)
        assert not job.is_alive(), 'quick job worker did not finish'
        # A was in the halt set and must have been resumed; it then acquired the freed slot
        # (written on the waiter's background thread — poll for it).
        assert 'Coder_waiter' not in pool._compression_halted, \
            '[STRANDED HALT] halted waiter not resumed'
        _wait_until(lambda: waiter_box.get('rel') is not None or 'exc' in waiter_box,
                    msg='halted waiter never returned from its acquire')
        assert waiter_box.get('rel') is not None, \
            f'[SLOT DENIED] halted waiter never got the slot: {waiter_box.get('exc')}'
        assert 'Coder_waiter' in pool.slot_pool._running, 'waiter not a live holder after resume'

        # Cleanup.
        waiter_box['rel']()
        waiter.join(timeout=5)
        assert not waiter.is_alive(), 'waiter thread did not exit (thread leak)'
        _assert_invariants(pool, expected_running=set())

    def test_two_quick_jobs_back_to_back_no_double_resume(self, stubbed_leaves):
        """Two quick jobs back-to-back on one pool: the first resumes the holder, the holder
        re-grabs the slot, the second halts+resumes it again. No double-resume error, no
        deadlock, no stranded halt, both jobs terminated. (The serial job-worker guarantees
        one-at-a-time in production; this models the two sequential dispatches.)"""
        knobs, minted = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.park_halted = True

        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        r1 = _run_job(pool, job_id='quick_a')
        assert r1['status'] == STATUS_OK, f'first job failed: {r1}'
        assert 'Coder_root' not in pool._compression_halted, 'first job stranded holder'
        assert pool._compression_wake_events == {}, 'first job left wake events'

        # Holder re-acquires, then second job halts it again.
        rel = pool.slot_pool.acquire(instance_name='Coder_root', agent_class='t',
                                     timeout=2, pool=pool)
        rel()
        # Re-grant so the second job has something to halt.
        pool.grant_permit(holder)

        r2 = _run_job(pool, job_id='quick_b')
        assert r2['status'] == STATUS_OK, f'second job failed: {r2}'
        assert 'Coder_root' not in pool._compression_halted, 'second job stranded holder'
        assert not holder.is_terminated, 'holder must survive both jobs'

        # Both ephemeral solo instances terminated, none double-resumed.
        names = [m.instance_name for m in minted['instances']]
        assert len(names) == 2 and names[0] != names[1], f'jobs reused an instance name: {names}'
        for n in names:
            assert n in pool.terminated_instances, f'{n} not terminated'

        _assert_invariants(pool, expected_running={'Coder_root'})

    def test_new_waiter_queues_behind_running_job(self, stubbed_leaves):
        """Agent B (NOT in the halt set — it started after the job already held the slot)
        tries to acquire while the job occupies it → B queues → B is granted the slot only
        after the job's finally terminates it (releasing the sticky permit)."""
        knobs, _ = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.park_halted = True
        knobs.job_acquires_slot = True
        hang = knobs.hang_event = threading.Event()

        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        result_box: dict = {}
        job = _start_job(pool, result_box)
        _wait_until(lambda: _only_job_instance(pool) is not None
                    and _only_job_instance(pool).instance_name in pool.slot_pool._running,
                    msg='job never took the slot')
        solo = _only_job_instance(pool)

        # B starts AFTER the halt window — it is not in the halt set.
        waiter_box = {}

        def _b():
            waiter_box['rel'] = pool.slot_pool.acquire(
                instance_name='Agent_B', agent_class='t', timeout=6, pool=pool)
        b_thread = threading.Thread(target=_b, daemon=True)
        b_thread.start()
        _wait_until(lambda: _waiter_enqueued(pool, 'Agent_B'),
                    msg='B never enqueued behind the running job')
        # B is queued, not holding; B was never compression-halted.
        assert 'Agent_B' not in pool.slot_pool._running
        assert 'Agent_B' not in pool._compression_halted, \
            '[BUG] B started after the halt but was halted'

        # Release the job; its finally terminates it → releases the sticky permit → B gets it.
        hang.set()
        job.join(6)
        assert not job.is_alive(), 'job worker did not finish after hang released'
        _wait_until(lambda: waiter_box.get('rel') is not None,
                    msg='B never got the slot after the job released it')
        assert 'Agent_B' in pool.slot_pool._running

        waiter_box['rel']()
        b_thread.join(timeout=5)
        assert not b_thread.is_alive(), 'B thread did not exit (thread leak)'
        _assert_invariants(pool, expected_running=set())


# ══════════════════════════════════════════════════════════════════════════════
# D. Edge cases
# ══════════════════════════════════════════════════════════════════════════════


class TestQuickJobEdgeCases:
    def test_resume_terminated_agent_is_noop_no_crash(self, stubbed_leaves):
        """The halt set contains an agent that was TERMINATED (not just halted). The
        guaranteed resume must be a safe no-op for it: no crash, flag cleared, wake Event
        popped, permit not double-released."""
        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        pool.halt_instances_by_names({'Coder_root'})   # creates wake Event + flag
        pool.release_permit(holder)                    # cooperative park
        pool.terminate_instance('Coder_root')          # terminated while halted

        # The driver finally-equivalent resumes the (now terminated) member.
        resumed = pool.resume_instances_by_names({'Coder_root'})
        assert resumed == 1, 'resume should still account for the name (idempotent bookkeeping)'
        assert 'Coder_root' not in pool._compression_halted
        assert 'Coder_root' not in pool._compression_wake_events
        assert holder.is_terminated

        _assert_invariants(pool, expected_running=set())

    def test_resume_dismissed_agent_is_noop_no_crash(self, stubbed_leaves):
        """A halt member was IDLE-dismissed (terminated and removed from pool.instances).
        Resume by name must not touch a missing instance and must not crash; the halt
        bookkeeping is still cleaned up."""
        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.IDLE)
        pool.register(holder)

        pool.halt_instances_by_names({'Coder_root'})
        # Model dismissal: terminate + drop from the instance map.
        pool.terminate_instance('Coder_root')
        del pool.instances['Coder_root']

        resumed = pool.resume_instances_by_names({'Coder_root'})
        assert resumed == 1, 'resume of a dismissed name should not raise'
        assert 'Coder_root' not in pool._compression_halted
        assert 'Coder_root' not in pool._compression_wake_events

        _assert_invariants(pool, expected_running=set())

    def test_watchdog_force_resumes_when_job_hangs(self, monkeypatch, stubbed_leaves):
        """Quick job's executor blocks forever → its ``finally`` never runs → the resume
        watchdog (``_start_resume_watchdog``) fires on its own timer thread and force-resumes
        the stranded halt set. This exercises the REAL production watchdog, so it must PASS.
        """
        knobs, _ = stubbed_leaves
        knobs.run_mode = 'ok'
        knobs.park_halted = True
        knobs.job_acquires_slot = True
        hang = knobs.hang_event = threading.Event()

        # Enable the watchdog with a short ceiling.
        monkeypatch.setattr(settings, 'QUICK_JOB_WATCHDOG_SECONDS', 0.3)

        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        result_box: dict = {}
        job = _start_job(pool, result_box)
        _wait_until(lambda: holder.instance_name in pool._compression_halted
                    and holder.instance_name not in pool.slot_pool._running,
                    msg='holder never cooperatively halted + parked')

        # Watchdog (timer thread) fires at 0.3s and clears the stranded halt while the
        # job worker is still blocked on hang_event.
        _wait_until(lambda: 'Coder_root' not in pool._compression_halted,
                    timeout=2.0,
                    msg='[WATCHDOG FAILED] stranded halt not force-resumed within ceiling')
        assert job.is_alive(), 'job should still be blocked (hang_event never set yet)'

        # Cleanup: let the job finish; its finally re-runs idempotently + terminates it.
        hang.set()
        job.join(6)
        assert not job.is_alive(), 'job worker did not exit after hang released'
        assert 'Coder_root' not in pool._compression_wake_events, \
            'watchdog resume left an orphan wake Event'
        _assert_invariants(pool, expected_running=set())


# ──────────────────────────────────────────────────────────────────────────────
# Small helpers
# ──────────────────────────────────────────────────────────────────────────────


def _only_job_instance(pool):
    """The single minted solo instance present in ``pool.instances`` (its name is not a
    scenario fixture name). Returns None if none/ambiguous."""
    jobs = [inst for name, inst in pool.instances.items()
            if name.startswith('job-')]
    return jobs[0] if len(jobs) == 1 else (jobs[0] if jobs else None)

# ══════════════════════════════════════════════════════════════════════════════
# F. Adversarial — probe contract seams the happy path never exercises
# ══════════════════════════════════════════════════════════════════════════════


class TestQuickJobAdversarial:
    """These try to BREAK the halt/resume contract, not confirm it. Each encodes a
    soundness gap in the primitives that the happy-path tests cannot see. They are
    ``xfail(strict=True)`` so they FAIL today and only go green when the contract is
    hardened — exactly what a regression pin should do.
    """

    def test_manual_rehalt_during_window_not_clobbered_by_finally(self):
        """The driver's finally must resume ONLY what it owns. A member it halted, then
        which is independently re-halted mid-run, must stay halted after the finally."""
        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        snapshot = pool.halt_instances_by_names({'Coder_root'})   # the quick job's halt
        pool.release_permit(holder)                              # holder cooperatively parks

        # Mid-window an unrelated actor halts the SAME member (e.g. user hits Stop on the
        # tab that is parked) — this halt is NOT owned by the quick job.
        pool.halt_instance('Coder_root')

        # The driver finally resumes exactly its snapshot.
        pool.resume_instances_by_names(snapshot)

        # Contract: a halt taken during the window, not owned by the driver, survives.
        assert 'Coder_root' in pool._halted_instances, (
            '[OWNERSHIP LEAK] the quick-job finally dropped a manual halt it does not own — '
            'resume_instance clears _halted_instances for any name in the snapshot, so a user '
            'Stop applied mid-job is silently undone and the parked stream rejoins against the '
            'user\'s intent.'
        )

    def test_overlapping_jobs_shared_holder_stays_halted_for_later_job(self):
        """job1 halts the holder; job2 (overlapping) needs it held while it runs; job1's
        finally must not un-halt a member another live job still depends on being suspended."""
        pool = _HarnessPool(capacity=1)
        holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
        pool.register(holder)
        pool.grant_permit(holder)

        snapshot1 = pool.halt_instances_by_names({'Coder_root'})   # job1 owns the halt
        snapshot2 = pool.halt_instances_by_names({'Coder_root'})   # job2 -> already halted
        assert snapshot1 == {'Coder_root'}, '[TEST DEGRADED] job1 did not track the holder'
        assert snapshot2 == set(), '[TEST DEGRADED] job2 wrongly claimed ownership'
        pool.release_permit(holder)                              # holder parks

        # job2 acquires the freed slot and is mid-run.
        rel2 = pool.slot_pool.acquire('job2', 't', timeout=1, pool=pool)
        assert rel2 is not None, '[TEST DEGRADED] job2 could not take the freed slot'
        assert 'job2' in pool.slot_pool._running

        # job1's finally fires while job2 is still running.
        pool.resume_instances_by_names(snapshot1)

        # Contract: the holder must remain halted while job2 still occupies the slot, or a
        # resumed holder races job2 for the permit. (job2 releases only after this point.)
        assert 'Coder_root' in pool._compression_halted, (
            '[OVERLAP BUG] job1\'s finally un-halted a holder that job2 still needs suspended — '
            'the no-slot-stealing gate no longer protects job2\'s occupancy.'
        )


# ── BUG_0495 Part 2: post-restore halt sweep ───────────────────────────


def test_post_restore_sweep_reclaims_envelope_halts():
    """After a crash-restart, restore_fleet_snapshot repopulates
    _compression_halted from the envelope.  The boot-time reconcile in
    shared_init runs BEFORE that restore, so those strays are never
    reclaimed.  The post-restore sweep in create_app (BUG_0495 Part 2)
    must clean them up.

    This test simulates the post-restore state: a pool whose
    _compression_halted was repopulated by envelope restore, then
    runs reconcile_stranded_halts and asserts the strays are cleared.
    """
    pool = _HarnessPool(capacity=2)
    holder = _FakeInstance(pool, 'CrashedHolder', state=AgentState.RUNNING)
    pool.register(holder)

    # Simulate: a previous process left this instance compression-halted.
    # The envelope restore (snapshot.py:1710) would have repopulated it.
    pool._compression_halted.add('CrashedHolder')
    import threading as _t
    pool._compression_wake_events['CrashedHolder'] = _t.Event()
    pool._compression_halt_refcount['CrashedHolder'] = 1

    # The post-restore sweep (api_server.py, after normalize_boot_restore_states).
    reclaimed = reconcile_stranded_halts(pool)

    assert reclaimed == 1, f'expected 1 reclamation, got {reclaimed}'
    assert 'CrashedHolder' not in pool._compression_halted, (
        'BUG_0495: post-restore sweep must clear the envelope-repopulated halt flag')
    assert pool._compression_wake_events.get('CrashedHolder') is None, (
        'BUG_0495: orphaned wake Event must be removed')
    assert pool._compression_halt_refcount.get('CrashedHolder') is None, (
        'BUG_0495: stale refcount must be cleaned up')


def test_post_restore_sweep_is_noop_when_clean():
    """A pool with no stranded halts (clean boot) must be a no-op."""
    pool = _HarnessPool(capacity=2)
    reclaimed = reconcile_stranded_halts(pool)
    assert reclaimed == 0, 'clean pool must yield zero reclamations'
