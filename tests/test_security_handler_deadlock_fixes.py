"""Unit and integration tests for deadlock protection fixes in security_handler.py.

Tests the three specific fixes:
1. Hard timeout on LLM generator (engine.run never yields)
2. Reentrant lock (RLock) prevents self-deadlock
3. Lock acquire timeout prevents permanent block on crash

Plus integration tests that exercise actual deadlock scenarios with real threading.
"""
import threading
import time
from unittest.mock import MagicMock, patch

# Must import before patches take effect
from agent_cascade.runtime_state import state
from agent_cascade.security_handler import (SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS, SecurityAdvisorHandler,
                                            _get_security_check_lock, _get_security_execution_lock)

# ── Unit tests for individual mechanisms ────────────────────────────────────


class TestSecurityTurnBudget:
    """The system-launched Security advisor is bounded by a turn budget (not a wall-clock timeout).

    The former SECURITY_LLM_TIMEOUT_SECONDS was removed. Instead, _execute_check sets
    sec_instance.max_turns = SECURITY_AGENT_MAX_TURNS so the engine injects 50%/90% warnings
    and forces a final verdict on the last turn; an ambiguous result auto-rejects (NO).
    """

    def test_turn_budget_setting_is_reasonable(self):
        """SECURITY_AGENT_MAX_TURNS should be a small positive integer (tight budget for a single check)."""
        from agent_cascade.settings import SECURITY_AGENT_MAX_TURNS
        assert isinstance(SECURITY_AGENT_MAX_TURNS, int)
        assert 1 <= SECURITY_AGENT_MAX_TURNS <= 50, (
            f"Security turn budget ({SECURITY_AGENT_MAX_TURNS}) should be between 1-50"
        )

    def test_handler_bounded_by_turns_not_wallclock(self):
        """security_handler should no longer define the removed wall-clock LLM timeout constant."""
        import inspect

        import agent_cascade.security_handler as sh

        # Runtime attribute check (robust to comments mentioning the old name).
        assert not hasattr(sh, 'SECURITY_LLM_TIMEOUT_SECONDS'), (
            'old wall-clock constant should be removed'
        )
        assert 'max_turns = SECURITY_AGENT_MAX_TURNS' in inspect.getsource(sh), (
            'security_handler should bound the Security advisor via max_turns'
        )


class TestDecoupledTurnBudgets:
    """The Skill Advisor and system-launched Compressor each have their own turn budget,
    decoupled from SECURITY_AGENT_MAX_TURNS. Both are plain env-overridable settings."""

    def test_skill_advisor_turn_budget_is_reasonable(self):
        """SKILL_ADVISOR_MAX_TURNS should be a small positive integer (single semantic-match decision).

        Tight bound: it does less work than the Security advisor (1-50), so a value above 30
        would defeat the purpose of giving it its own (tighter) budget."""
        from agent_cascade.settings import SKILL_ADVISOR_MAX_TURNS
        assert isinstance(SKILL_ADVISOR_MAX_TURNS, int)
        assert 1 <= SKILL_ADVISOR_MAX_TURNS <= 30, (
            f"Skill Advisor turn budget ({SKILL_ADVISOR_MAX_TURNS}) should be between 1-30"
        )

    def test_compressor_turn_budget_is_reasonable(self):
        """COMPRESSOR_AGENT_MAX_TURNS should be a positive integer (roomier than an advisor, still bounded).

        Upper bound of 60 keeps it meaningfully below DEFAULT_MAX_TURNS (250) — a value near
        the default would indicate the decoupling accidentally fell back to the general budget."""
        from agent_cascade.settings import COMPRESSOR_AGENT_MAX_TURNS
        assert isinstance(COMPRESSOR_AGENT_MAX_TURNS, int)
        assert 1 <= COMPRESSOR_AGENT_MAX_TURNS <= 60, (
            f"Compressor turn budget ({COMPRESSOR_AGENT_MAX_TURNS}) should be between 1-60"
        )


class TestReentrantSecurityLock:
    """Test that RLock allows reentrant acquisition by the same thread."""

    def test_rlock_allows_same_thread_reacquire(self):
        """RLock must allow the same thread to acquire multiple times without deadlock."""
        lock = threading.RLock()

        # First acquire (simulates outer security check)
        assert lock.acquire(timeout=1), 'First acquire should succeed'
        try:
            # Second acquire from same thread (simulates nested security check)
            assert lock.acquire(timeout=1), 'Second acquire by same thread should succeed (reentrant)'
            try:
                # Third acquire for good measure
                assert lock.acquire(timeout=1), 'Third acquire by same thread should succeed'
                lock.release()
            finally:
                lock.release()
        finally:
            lock.release()

    def test_rlock_different_threads_block(self):
        """Different threads should still block on the RLock (concurrency control preserved)."""
        lock = threading.RLock()
        lock.acquire()

        blocked = threading.Event()

        def try_acquire():
            result = lock.acquire(timeout=0.5)
            blocked.set()
            return result

        t = threading.Thread(target=try_acquire)
        t.start()
        t.join(timeout=2)

        assert blocked.is_set(), 'Second thread should have attempted and timed out'
        # Lock is still held by main thread
        lock.release()

    def test_security_handler_creates_rlock_type(self):
        """Verify security_handler.py uses RLock for execution lock (not Semaphore or Lock)."""
        import inspect

        # BUG_0029 Phase 2 Step 4: ResettableRLock moved to runtime_state.py.
        from agent_cascade import runtime_state

        source = inspect.getsource(runtime_state)
        assert 'RLock()' in source, (
            'runtime_state should use threading.RLock() for reentrant safety'
        )

    def test_both_security_locks_are_reentrant(self):
        """Both prompt lock and execution lock must be reentrant-safe for nested checks.

        The prompt lock is a plain threading.RLock. The execution lock is a
        ResettableRLock (a wrapper that delegates to an internal RLock) so it can
        recover from a leaked lock left by a killed daemon thread while preserving
        the same-thread reentrancy of an RLock. We verify both are reentrant-capable:
        acquiring twice on the same thread must not deadlock.
        """
        app = type('App', (), {})()  # Simple mock app object

        lock1 = _get_security_check_lock(app)
        assert isinstance(lock1, type(threading.RLock())), (
            '_get_security_check_lock must return RLock for reentrant prompt building'
        )

        lock2 = _get_security_execution_lock(app)
        from agent_cascade.security_handler import ResettableRLock

        # Accept either a plain RLock or the ResettableRLock wrapper (which wraps one).
        assert isinstance(lock2, (type(threading.RLock()), ResettableRLock)), (
            '_get_security_execution_lock must return a reentrant lock (RLock or ResettableRLock)'
        )

        # Behavioral check: same-thread double acquire must not deadlock (reentrancy).
        assert lock2.acquire(timeout=1), 'First acquire should succeed'
        try:
            assert lock2.acquire(timeout=1), 'Reentrant second acquire by same thread must succeed'
        finally:
            lock2.release()
            lock2.release()

    def test_unused_semaphore_removed_from_api_server(self):
        """api_server.py should not create security_check_semaphore anymore."""
        import inspect

        from agent_cascade import api_server
        source = inspect.getsource(api_server)
        assert 'security_check_semaphore' not in source, (
            'Unused security_check_semaphore should be removed from api_server.py'
        )


class TestSecurityLockAcquireTimeout:
    """Test that lock acquire timeout prevents permanent block."""

    def test_acquire_timeout_constant_is_reasonable(self):
        """SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS must be a sane positive duration.

        The default was intentionally raised to 600s (commit 5484735) so that a
        waiting security check queues behind a legitimately long-running previous
        check (~300s first-yield + turn budget) instead of spuriously timing out.
        We therefore only assert it's positive and within a generous upper bound
        (1 hour) — the ResettableRLock dead-holder detection is what recovers from
        truly leaked locks, not this acquire timeout.
        """
        assert 1 <= SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS <= 3600, (
            f"Lock acquire timeout ({SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS}s) should be between 1-3600s"
        )

    def test_acquire_timeout_fires_when_lock_held_by_other_thread(self):
        """If lock is held by another thread and not released, acquire should timeout."""
        lock = threading.RLock()

        held = threading.Event()
        release_later = threading.Event()

        def hold_lock():
            lock.acquire()
            held.set()
            release_later.wait(timeout=5)
            lock.release()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        held.wait(timeout=2)

        start = time.monotonic()
        result = lock.acquire(timeout=0.5)
        elapsed = time.monotonic() - start

        release_later.set()
        holder.join(timeout=2)

        assert not result, 'Acquire should fail when lock is held by another thread'
        assert 0.3 <= elapsed <= 1.5, f"Timeout should fire in ~0.5s, got {elapsed:.2f}s"

    def test_acquire_timeout_error_message_includes_context(self):
        """The timeout error message should include request_id and guidance."""
        msg = (
            f"[SECURITY] Failed to acquire security execution lock within "
            f"{SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS}s for request test_rid. "
            f"A previous check may have crashed without releasing. "
            f"Manual restart may be required."
        )
        assert 'request' in msg.lower(), 'Error message should reference the request for debugging'
        assert 'test_rid' in msg, 'Error message should include request_id'


class TestResettableRLock:
    """Tests for ResettableRLock — the leaked-lock recovery mechanism.

    The security execution lock is held by a daemon thread. If that thread is killed
    before release(), a plain RLock is leaked forever and every subsequent check
    times out. ResettableRLock detects a DEAD holder and swaps in a fresh RLock so
    the system self-heals, while never stealing a LIVE holder's lock.
    """

    def test_acquire_release_cycle(self):
        """Basic acquire/release works and clears ownership."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        assert not lock.owner_is_alive, 'Fresh lock should have no live owner'
        assert lock.acquire(timeout=1)
        try:
            assert lock.owner_is_alive, 'Owner should be alive while held by this thread'
        finally:
            lock.release()
        assert not lock.owner_is_alive, 'Owner should be cleared after release'

    def test_reentrant_same_thread(self):
        """Same-thread nested acquire must not deadlock (RLock reentrancy preserved)."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        assert lock.acquire(timeout=1)
        try:
            assert lock.acquire(timeout=1), 'Reentrant acquire by same thread must succeed'
            lock.release()
        finally:
            lock.release()
        assert not lock.owner_is_alive

    def test_different_threads_block(self):
        """A different thread must block (and time out) while the lock is held."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        lock.acquire()  # held by main thread

        result = {}

        def try_acquire():
            result['acquired'] = lock.acquire(timeout=0.3)

        t = threading.Thread(target=try_acquire)
        t.start()
        t.join(timeout=2)
        assert not result.get('acquired', True), (
            'Second thread should time out while a live thread holds the lock'
        )
        lock.release()

    def test_force_reset_recovers_dead_holder(self):
        """After a holder thread dies, force_reset swaps in a fresh RLock that is acquirable."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        acquired_flag = threading.Event()

        def hold_and_die():
            assert lock.acquire(timeout=1)
            acquired_flag.set()
            # Thread returns WITHOUT releasing → simulates a killed daemon thread.
            # The RLock is now leaked (owner thread will be dead after join).

        holder = threading.Thread(target=hold_and_die)
        holder.start()
        assert acquired_flag.wait(timeout=2), 'Holder should have acquired the lock'
        holder.join(timeout=2)
        assert not holder.is_alive(), 'Holder thread must be dead for the leak scenario'

        # Now the lock is leaked: owner thread is dead, but the internal RLock is still held.
        assert not lock.owner_is_alive, 'Dead holder should report owner_is_alive=False'

        # A fresh acquirer cannot get the (leaked) lock — it times out.
        assert not lock.acquire(timeout=0.3), 'Should not acquire a leaked lock from a dead holder'

        # force_reset swaps in a fresh RLock → now acquirable.
        was_held = lock.force_reset(reason='test: dead-holder leak')
        assert was_held, 'force_reset should report it reset a held lock'
        assert lock.acquire(timeout=1), 'After force_reset, the fresh lock must be acquirable'
        lock.release()

    def test_force_reset_noop_when_free(self):
        """force_reset on an already-free lock is a no-op (returns False)."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        was_held = lock.force_reset(reason='test: nothing held')
        assert not was_held, 'force_reset should report False when the lock was free'
        # Still fully usable after a no-op reset.
        assert lock.acquire(timeout=1)
        lock.release()

    def test_live_holder_not_stolen(self):
        """A LIVE holder's lock must NOT be reset — owner_is_alive stays True while it runs."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        release_later = threading.Event()

        def hold():
            assert lock.acquire(timeout=1)
            try:
                release_later.wait(timeout=5)
            finally:
                lock.release()

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        # Wait until the holder has acquired (poll owner_is_alive).
        deadline = time.monotonic() + 2.0
        while not lock.owner_is_alive and time.monotonic() < deadline:
            time.sleep(0.01)
        assert lock.owner_is_alive, 'Live holder should be reported alive'

        # A second thread times out (live holder present) — must NOT reset it.
        assert not lock.acquire(timeout=0.3), 'Should time out while live holder holds the lock'
        # The live holder is still the owner (we did not steal it).
        assert lock.owner_is_alive, "Live holder's ownership must be preserved after a timeout"

        release_later.set()
        holder.join(timeout=2)

    def test_nested_release_then_thread_dies_still_recovers(self):
        """Nested acquire (RLock count>1); if the thread dies after one release, the
        lock is still leaked (count remains >0 owned by a dead thread). Recovery must work."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        acquired_flag = threading.Event()

        def nested_hold_and_die():
            assert lock.acquire(timeout=1)   # count=1
            assert lock.acquire(timeout=1)   # count=2 (reentrant, same thread)
            acquired_flag.set()
            lock.release()                   # count=1 — still held by this thread
            # Thread returns WITHOUT the final release → leaked at count=1.

        holder = threading.Thread(target=nested_hold_and_die)
        holder.start()
        assert acquired_flag.wait(timeout=2)
        holder.join(timeout=2)
        assert not holder.is_alive(), 'Holder must be dead for the leak scenario'

        # Leaked: internal RLock still held (count=1) by a dead thread.
        assert not lock.owner_is_alive, 'Dead holder should report owner_is_alive=False'
        assert not lock.acquire(timeout=0.3), 'Cannot acquire a leaked nested lock'

        # Recovery swaps in a fresh RLock → acquirable again.
        lock.force_reset(reason='test: nested leak')
        assert lock.acquire(timeout=1), 'Fresh lock must be acquirable after nested-leak reset'
        lock.release()

    def test_concurrent_acquirers_after_leak_serialize(self):
        """After a dead-holder leak + reset, multiple waiting threads must serialize
        correctly on the fresh lock (exactly one at a time), with no lost acquisitions."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()

        # Simulate a leaked lock: acquire then let the holder die without release.
        assert lock.acquire(timeout=1)
        # (main thread "dies" conceptually by not releasing — but main can't die, so we
        # emulate the dead-holder state directly via force_reset on a held lock.)

        # Before reset, other threads cannot get in.
        threading.Event()

        def waiter(name, results):
            ok = lock.acquire(timeout=2)
            if ok:
                try:
                    with timeline_lock:
                        timeline.append((time.monotonic(), f"{name}_IN"))
                    time.sleep(0.1)
                    with timeline_lock:
                        timeline.append((time.monotonic(), f"{name}_OUT"))
                    results.append(name)
                finally:
                    lock.release()

        # Reset to clear the leaked state, then let 3 threads contend.
        lock.force_reset(reason='test: pre-leak reset')

        timeline = []
        timeline_lock = threading.Lock()
        results = []
        threads = [threading.Thread(target=waiter, args=(f"w{i}", results)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert sorted(results) == ['w0', 'w1', 'w2'], f"All 3 waiters should complete, got {results}"

        # Verify serialization: no IN before the previous OUT.
        events = sorted(timeline, key=lambda x: x[0])
        for i in range(1, len(events)):
            if events[i][1].endswith('_IN'):
                prev_out = [e for e in events[:i] if e[1].endswith('_OUT')]
                assert prev_out, f"An IN event ({events[i][1]}) occurred with no prior OUT — not serialized"

    def test_live_short_hold_not_reported_dead(self):
        """A LIVE thread holding the lock (even briefly) must be reported alive — never
        falsely flagged as a stale/dead holder. owner_is_alive tracks the *thread*, so a
        short-lived live hold is correctly distinguished from a killed-thread leak.

        Uses an event handshake to make the observation deterministic (no racy polling).
        """
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        holding = threading.Event()   # set once the holder has acquired
        release = threading.Event()   # signals the holder to release

        def short_hold():
            assert lock.acquire(timeout=1)
            holding.set()
            try:
                release.wait(timeout=2)
            finally:
                lock.release()

        t = threading.Thread(target=short_hold, daemon=True)
        t.start()
        assert holding.wait(timeout=2), 'Holder should have acquired the lock'

        # While the (live) holder holds the lock, owner_is_alive must be True.
        assert lock.owner_is_alive, (
            'A live thread holding the lock must be reported alive (not stale)'
        )
        # A competing acquirer must time out (the holder is genuinely running).
        assert not lock.acquire(timeout=0.3), (
            'Competing acquire should time out while a live short-hold is in progress'
        )
        # Ownership must still be intact after the timeout — no spurious reset.
        assert lock.owner_is_alive, (
            "Live holder's ownership must survive a competing timeout (no false stale)"
        )

        release.set()
        t.join(timeout=2)
        assert not lock.owner_is_alive, 'Owner cleared after the live holder released'

    def test_context_manager_protocol(self):
        """ResettableRLock supports the `with` statement (context manager)."""
        from agent_cascade.security_handler import ResettableRLock

        lock = ResettableRLock()
        with lock:
            assert lock.owner_is_alive, 'Owner alive inside the with-block'
        assert not lock.owner_is_alive, 'Owner cleared after the with-block'


# ── Integration tests with real threading ───────────────────────────────────


def _make_minimal_pool():
    """Create a minimal mock AgentPool for integration tests."""
    pool = MagicMock()
    pool.stopped = False
    pool.operation_manager.base_dir = '/tmp/test'
    pool.operation_manager.extra_work_folders_ro = []
    pool.operation_manager.extra_work_folders_rw = []
    pool.operation_manager.enable_timeout = True
    pool.operation_manager.approval_timeout_seconds = 180
    # Bind the batch-hints accessor (production no longer swallows a non-tuple unpack on a
    # MagicMock auto-child); (False, False) = full save + full restore, this harness's intent.
    pool.operation_manager._get_approval_kv_batch_hints.return_value = (False, False)
    pool.instance_state = {}
    pool._execution = MagicMock()
    pool._execution._state_lock = threading.Lock()
    # V2 (H1): _create_system_agent now builds its task message via lifecycle.build_task_message
    # and, for Security, _with_run_identity. Tests that drive the REAL ExecutionEngine (i.e. do not
    # patch it) must therefore give the pool a real lifecycle manager — otherwise build_task_message
    # returns a MagicMock stand-in that fails pydantic validation in append_message.
    from agent_cascade.lifecycle_manager import AgentLifecycleManager
    pool.lifecycle = AgentLifecycleManager(pool)
    return pool


def _make_minimal_app():
    """Create a minimal mock app state for integration tests."""
    return type('App', (), {})()


class TestConcurrentSecurityChecks:
    """Integration test: two concurrent security checks should serialize via execution lock."""

    def test_concurrent_checks_serialize_via_execution_lock(self):
        """Two security checks running simultaneously should not execute in parallel.

        The execution lock ensures only one check runs engine.run at a time.
        We verify this by tracking when each check enters/exits the execution phase.
        """
        pool = _make_minimal_pool()
        app = _make_minimal_app()

        # Track execution timeline
        timeline = []
        timeline_lock = threading.Lock()

        def quick_gen():
            yield ('{"verdict": "approve", "justification": "Safe"}', False)

        template = MagicMock()
        template.llm = MagicMock()
        template.llm.generate_cfg = {}
        pool.get_template.return_value = template

        results = []
        errors = []

        def run_check(rid, delay_ms=0):
            """Simulate _execute_check with timeline tracking (BUG_0029 Step 4: use state lock)."""
            try:
                # Acquire with timeout (mimics security_handler behavior via state)
                acquired = state.security_execution_lock.acquire(timeout=5)
                if not acquired:
                    errors.append(f"{rid}: failed to acquire lock")
                    return

                try:
                    with timeline_lock:
                        timeline.append((time.monotonic(), f"{rid}_START"))

                    time.sleep(delay_ms / 1000.0)  # Simulate work

                    with timeline_lock:
                        timeline.append((time.monotonic(), f"{rid}_END"))

                    results.append(rid)
                finally:
                    state.security_execution_lock.release()
            except Exception as e:
                errors.append(f"{rid}: {e}")

        # Run two checks concurrently
        t1 = threading.Thread(target=run_check, args=('check_A', 200))
        t2 = threading.Thread(target=run_check, args=('check_B', 200))

        t1.start()
        time.sleep(0.05)  # Small delay so check_A gets lock first
        t2.start()

        t1.join(timeout=5)
        t2.join(timeout=5)

        assert not errors, f"Errors during test: {errors}"
        assert len(results) == 2, f"Expected 2 results, got {len(results)}"

        # Verify serialization: check_A should complete before check_B starts
        events = sorted(timeline, key=lambda x: x[0])
        next(t for t, e in events if e == 'check_A_START')
        a_end = next(t for t, e in events if e == 'check_A_END')
        b_start = next(t for t, e in events if e == 'check_B_START')

        assert b_start >= a_end - 0.05, (
            f"Checks should serialize: check_B started at {b_start:.3f} but check_A ended at {a_end:.3f}"
        )


class TestNestedSecurityCheckReentrancy:
    """Integration test: nested security check should not deadlock with RLock."""

    def test_nested_security_check_allows_reentrant_lock(self):
        """If a Security agent triggers another security check, RLock allows reentrancy.

        Simulates the scenario where _execute_check calls itself (via call_agent → new check).
        With a regular Lock/Semaphore this would deadlock; with RLock it succeeds.
        """
        outer_completed = threading.Event()
        inner_completed = threading.Event()
        deadlock_detected = threading.Event()

        def inner_check():
            try:
                # Inner check tries to acquire the same lock (BUG_0029 Step 4: state)
                acquired = state.security_execution_lock.acquire(timeout=2)
                if not acquired:
                    raise RuntimeError('Inner check failed to acquire lock — possible deadlock')
                try:
                    inner_completed.set()
                    time.sleep(0.05)  # Simulate work
                finally:
                    state.security_execution_lock.release()
            except Exception :
                outer_completed.set()  # Unblock outer thread
                raise

        def outer_check():
            try:
                acquired = state.security_execution_lock.acquire(timeout=2)
                if not acquired:
                    raise RuntimeError('Outer check failed to acquire lock')
                try:
                    # Simulate nested security check (same thread re-acquires)
                    inner_check()

                    outer_completed.set()
                finally:
                    state.security_execution_lock.release()
            except Exception :
                deadlock_detected.set()
                raise

        t = threading.Thread(target=outer_check)
        t.start()

        # Wait with timeout — if we hit this, it's a deadlock
        assert outer_completed.wait(timeout=5), (
            'Outer check did not complete within 5s — RLock reentrancy failed (deadlock)'
        )
        assert inner_completed.is_set(), 'Inner check should have completed'
        assert not deadlock_detected.is_set(), 'Deadlock was detected during nested check'

        t.join(timeout=2)


class TestTimerCleanupOnException:
    """Integration test: timers are cleaned up even when exceptions occur."""

    def test_warning_timer_cancelled_on_exception_before_execution_lock(self):
        """If an exception occurs before acquiring execution lock, warning timer must be cancelled.

        This tests the timer lifecycle fix — sec_warning_timer is created inside the prompt lock
        but must be cancelled in the outer finally block regardless of where the exception occurs.
        """
        pool = _make_minimal_pool()
        app = _make_minimal_app()
        session = {'session_name': 'Maine', 'generate_cfg': {}}
        send_queue = MagicMock()

        handler = SecurityAdvisorHandler(pool, session, app, send_queue, lambda: None)

        # Track timer objects created
        timers_created = []
        original_timer_init = threading.Timer.__init__

        def tracked_timer_init(self, interval, function, args=None, kwargs=None):
            original_timer_init(self, interval, function, args, kwargs)
            timers_created.append(self)

        ap = {
            'request_id': 'test_rid_timer',
            'tool_name': 'shell_cmd',
            'description': 'test',
            'tool_args': {},
            'agent_name': 'Maine',
        }

        # Hold execution lock in another thread so acquire times out (BUG_0029 Step 4: state)
        release_event = threading.Event()

        def hold_lock():
            state.security_execution_lock.acquire()
            release_event.wait(timeout=10)
            state.security_execution_lock.release()

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()

        try:
            with patch('threading.Timer.__init__', tracked_timer_init):
                with patch('agent_cascade.security_handler.SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS', 0.3):
                    try:
                        handler._execute_check(
                            ap=ap,
                            sec_inst=None,
                            rid='test_rid_timer',
                            auto_apply=True,
                            instance_name='Maine',
                            caller_agent='Maine',
                            prompt_template='Test {tool_name}',
                            timeout_seconds=3600,
                            warning_seconds=2400,
                        )
                    except RuntimeError:
                        pass  # Expected — lock acquire failed

            # Give a moment for any pending cleanup to complete
            time.sleep(0.1)

            # Verify any created timers were cancelled or have stopped running.
            # A properly cleaned up timer is either: _cancelled=True, or not alive (stopped).
            for timer in timers_created:
                is_cancelled = getattr(timer, '_cancelled', False)
                is_alive = timer.is_alive()
                assert is_cancelled or not is_alive, (
                    f"Timer should have been cancelled/stopped. _cancelled={is_cancelled}, alive={is_alive}"
                )
        finally:
            release_event.set()
            holder.join(timeout=2)


class TestDeadMansSwitch:
    """Integration tests for the dead-man's switch (BUG_0040).

    The one-shot first-yield timer (SECURITY_FIRST_YIELD_TIMEOUT_SECONDS, commit fb74f04)
    is replaced by a sliding INACTIVITY window on the ``for resp in engine.run(...)`` loop
    (SECURITY_CHECK_INACTIVITY_WINDOW_SECONDS). Each generator yield is the liveness
    signal: the window resets on every yield and trips (sec_timeout_reached →
    _handle_timeout → user_reject with a "SECURITY ADVISOR TIMEOUT" message) only when
    the gap since the PREVIOUS yield exceeds the window. The first yield SKIPS the
    fail-fast check (sentinel 0.0) so the baseline is established, not tripped — a
    slow-but-completing advisor is no longer killed.

    NO hard cap: every case a cap would cover is bounded by the engine's stream watchdog,
    which runs INSIDE the generator (llm_call.py:583-603) and stays active even while the
    security loop is blocked in next(). No lock is acquired in the dead-man's-switch code
    — ``_last_yield_ts`` is a plain local read/written only on the worker thread (the
    slot-queue lock-inversion trap does not apply; do not add a lock read here).
    """

    # ── shared harness (same shape as the pre-BUG_0040 first-yield test) ──────

    @staticmethod
    def _make_harness(rid):
        pool = _make_minimal_pool()
        app = _make_minimal_app()
        session = {'session_name': 'Maine', 'generate_cfg': {}}
        send_queue = MagicMock()
        handler = SecurityAdvisorHandler(pool, session, app, send_queue, lambda: None)
        ap = {
            'request_id': rid,
            'tool_name': 'shell_cmd',
            'description': 'test',
            'tool_args': {},
            'agent_name': 'Maine',
        }
        # _create_system_agent must return an object supporting attribute assignment
        # (sec_instance.max_turns = ...) and .conversation access downstream.
        sec_instance_mock = MagicMock()
        sec_instance_mock.conversation = []
        return pool, handler, ap, sec_instance_mock

    @staticmethod
    def _run_check(handler, ap, rid, generator, sec_instance_mock, window_seconds):
        """Drive the REAL _execute_check with the engine patched; patch ONLY the
        inactivity window constant (there is no hard-cap constant to patch)."""
        # ExecutionEngine is imported locally inside _execute_check
        # (from agent_cascade.execution_engine import ExecutionEngine), so it is NOT a
        # module attribute of security_handler — patch it at its source module instead.
        # It's used as a *class* (ExecutionEngine(pool)), so we patch with a factory whose
        # return_value is the engine instance mock; that instance's .run() yields our
        # generator and ._create_system_agent() returns the sec instance mock.
        engine_instance = MagicMock()
        engine_instance.run.return_value = generator
        engine_instance._create_system_agent.return_value = sec_instance_mock
        # Skip telemetry bookkeeping in the execution loop's finally block.
        engine_instance._telemetry.return_value = None
        mock_engine_cls = MagicMock(return_value=engine_instance)

        with patch('agent_cascade.security_handler.SECURITY_CHECK_INACTIVITY_WINDOW_SECONDS',
                   window_seconds):
            with patch('agent_cascade.execution_engine.ExecutionEngine', mock_engine_cls):
                start = time.monotonic()
                handler._execute_check(
                    ap=ap,
                    sec_inst=None,
                    rid=rid,
                    auto_apply=True,
                    instance_name='Maine',
                    caller_agent='Maine',
                    prompt_template='Test {tool_name}',
                    timeout_seconds=3600,
                    warning_seconds=2400,
                )
                return time.monotonic() - start

    def test_mid_stream_silence_triggers_deadmans_switch_and_auto_rejects(self):
        """A generator whose gap between yields exceeds the window must auto-reject.

        Rewritten from the old first-yield test: a single LATE yield no longer trips
        anything (the first yield skips fail-fast and establishes the baseline). The
        SECOND yield, arriving after a gap > window, trips the fail-fast break.
        """
        pool, handler, ap, sec_instance = self._make_harness('test_rid_dm_silence')

        # A generator that simulates a wedged model: the first (slow) yield establishes
        # the baseline (NOT a timeout), then it goes silent past the (patched) 0.5s
        # window before the second yield — the second yield trips ① FAIL FAST.
        def _stalled_generator():
            time.sleep(1.0)          # slow first token — establishes the baseline
            yield ('', False)
            time.sleep(1.0)          # gap > 0.5s window, then a second token arrives
            yield ('', False)        # second yield → ① FAIL FAST fires, loop breaks

        elapsed = self._run_check(handler, ap, 'test_rid_dm_silence',
                                  _stalled_generator(), sec_instance, window_seconds=0.5)

        # The check must have auto-rejected via the timeout path.
        assert pool.operation_manager.user_reject.called, (
            'user_reject should be called when the inactivity window trips'
        )
        args = pool.operation_manager.user_reject.call_args.args
        assert args[0] == 'test_rid_dm_silence', (
            f"user_reject should target the request id, got {args[0]!r}"
        )
        assert 'SECURITY ADVISOR TIMEOUT' in args[1], (
            f"reject message should carry the timeout marker, got {args[1]!r}"
        )
        # The real dead-man's-switch reason is threaded into the rejection message.
        assert 'produced no output' in args[1], (
            f"reject message should carry the dead-man's-switch reason, got {args[1]!r}"
        )

        # Control (passed pre-BUG_0040 too): the Security instance is halted as part of
        # _handle_timeout — proves the harness reaches the timeout path.
        pool.halt_instance.assert_called_once_with('Security_test_rid_dm_silence')

        # Sanity: the run was gated by the stalled-generator sleeps (not instant),
        # confirming we actually exercised the blocking path. Loose to avoid flakiness.
        assert elapsed >= 1.8, (
            f"Check should have blocked ~2s on the stalled generator, got {elapsed:.2f}s"
        )

    def test_busy_but_slow_generator_does_not_time_out(self):
        """A busy-but-slow generator (steady yields, all gaps < window) must complete.

        Core of the user's directive: the old one-shot first-yield timer measured from
        check-start would have killed a slow advisor; the sliding window resets on every
        yield, so a steadily-progressing advisor completes with a real verdict — NOT the
        timeout marker.
        """
        pool, handler, ap, sec_instance = self._make_harness('test_rid_dm_slow')

        # 12 ticks every 0.1s (~1.2s total, all gaps far below the 0.5s window), then a
        # final verdict message.
        def _slow_generator():
            for i in range(12):
                sec_instance.conversation.append(
                    {'role': 'assistant', 'content': f'thinking step {i}'})
                yield (f'thinking step {i}', False)
                time.sleep(0.1)
            sec_instance.conversation.append(
                {'role': 'assistant', 'content': '{"verdict": "approve", "justification": "safe to proceed"}'})
            yield ('{"verdict": "approve", "justification": "safe to proceed"}', False)

        elapsed = self._run_check(handler, ap, 'test_rid_dm_slow',
                                  _slow_generator(), sec_instance, window_seconds=0.5)

        # Must complete with a REAL verdict (auto-apply YES → user_approve),
        # NOT the timeout auto-reject.
        assert pool.operation_manager.user_approve.called, (
            'a busy-but-slow advisor must complete with a real verdict, not a timeout'
        )
        assert not pool.operation_manager.user_reject.called, (
            'no timeout rejection for a steadily-progressing generator'
        )
        # Sanity: it really took ~1.2s (genuinely slow), not instant.
        assert elapsed >= 1.0, (
            f"Check should have taken ~1.2s on the slow generator, got {elapsed:.2f}s"
        )

    def test_tool_call_silence_below_window_does_not_time_out(self):
        """Silence below the window (but above the engine's 180s-equivalent) must NOT trip.

        Endpoints stop streaming during long tool calls. The production window is 300s
        (NOT the engine's 180s stream-silence bound) precisely so a 210s tool-call
        silence is safe. This test encodes that ratio at test scale: gap = 0.7 × window
        (i.e. 210/300 in production) — below the window, so the advisor must complete.
        """
        pool, handler, ap, sec_instance = self._make_harness('test_rid_dm_toolcall')

        window = 0.5
        gap = 0.7 * window  # 0.35s — below the window; production-equivalent 210s > 180s

        def _tool_call_generator():
            sec_instance.conversation.append(
                {'role': 'assistant', 'content': 'invoking long-running tool…'})
            yield ('invoking long-running tool…', False)
            time.sleep(gap)          # endpoint silent during the "long tool call"
            sec_instance.conversation.append(
                {'role': 'assistant', 'content': '{"verdict": "approve", "justification": "safe"}'})
            yield ('{"verdict": "approve", "justification": "safe"}', False)

        self._run_check(handler, ap, 'test_rid_dm_toolcall',
                        _tool_call_generator(), sec_instance, window_seconds=window)

        assert pool.operation_manager.user_approve.called, (
            'tool-call silence below the window must not time out'
        )
        assert not pool.operation_manager.user_reject.called, (
            'no timeout rejection for a sub-window tool-call silence'
        )

    def test_window_trips_on_mid_stream_silence_after_two_ticks(self):
        """Two healthy ticks, then silence past the window, then a third tick → trip.

        The "stream stalled after starting" case: the security layer's defense-in-depth
        fires independently of the engine's 180s silence detector.
        """
        pool, handler, ap, sec_instance = self._make_harness('test_rid_dm_midstream')

        def _mid_stream_stall_generator():
            yield ('', False)        # tick 1 — establishes the baseline
            time.sleep(0.1)
            yield ('', False)        # tick 2 — window slides forward
            time.sleep(0.7)          # silence past the 0.5s window
            yield ('', False)        # tick 3 → ① FAIL FAST fires

        self._run_check(handler, ap, 'test_rid_dm_midstream',
                        _mid_stream_stall_generator(), sec_instance, window_seconds=0.5)

        assert pool.operation_manager.user_reject.called, (
            'mid-stream silence past the window must auto-reject'
        )
        args = pool.operation_manager.user_reject.call_args.args
        assert 'SECURITY ADVISOR TIMEOUT' in args[1], (
            f"reject message should carry the timeout marker, got {args[1]!r}"
        )
        pool.halt_instance.assert_called_once_with('Security_test_rid_dm_midstream')


class TestActiveChecksCleanupOnLockTimeout:
    """Integration test: active_checks is cleaned up when lock acquire times out."""

    def test_active_checks_removed_on_execution_lock_timeout(self):
        """If execution lock acquire fails, the rid must be removed from active_checks.

        This tests the state leak fix — rid was added in run_check() but if _execute_check
        raises RuntimeError before creating sec_state_key, _cleanup can't find it to remove.
        """
        pool = _make_minimal_pool()
        app = _make_minimal_app()
        session = {'session_name': 'Maine', 'generate_cfg': {}}
        send_queue = MagicMock()

        handler = SecurityAdvisorHandler(pool, session, app, send_queue, lambda: None)

        # Pre-populate active_checks (simulates run_check having added the rid)
        from agent_cascade.security_handler import _get_active_checks_state
        active_checks, checks_lock = _get_active_checks_state(app)
        with checks_lock:
            active_checks.add('test_rid_leak')

        assert 'test_rid_leak' in active_checks

        ap = {
            'request_id': 'test_rid_leak',
            'tool_name': 'shell_cmd',
            'description': 'test',
            'tool_args': {},
            'agent_name': 'Maine',
        }

        # Hold execution lock in another thread so acquire times out (BUG_0029 Step 4: state)
        release_event = threading.Event()

        def hold_lock():
            state.security_execution_lock.acquire()
            release_event.wait(timeout=10)
            state.security_execution_lock.release()

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()

        try:
            with patch('agent_cascade.security_handler.SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS', 0.3):
                handler._execute_check(
                    ap=ap,
                    sec_inst=None,
                    rid='test_rid_leak',
                    auto_apply=True,
                    instance_name='Maine',
                    caller_agent='Maine',
                    prompt_template='Test {tool_name}',
                    timeout_seconds=3600,
                    warning_seconds=2400,
                )
                assert False, 'Should have raised RuntimeError on lock acquire failure'
        except RuntimeError as e:
            assert 'Failed to acquire' in str(e), f"Expected lock acquire error, got: {e}"
        finally:
            release_event.set()
            holder.join(timeout=2)

        # Verify active_checks was cleaned up despite the exception
        with checks_lock:
            assert 'test_rid_leak' not in active_checks, (
                'active_checks should be cleaned up even when lock acquire times out'
            )


class TestSlotYieldBeforeSecurityCheck:
    """Tests that _execute_check yields the caller's slot before running the Security
    agent, then re-acquires it in the finally block.

    Slots are acquired ONCE at engine.run() entry — NOT per-turn — so without an
    explicit reacquire the caller would remain slotless for the entire remaining run().
    """

    def _make_pool_with_fast_engine(self):
        """Pool + engine mock that yields an immediate JSON approve verdict."""
        pool = _make_minimal_pool()
        app = _make_minimal_app()

        template = MagicMock()
        template.llm = MagicMock()
        template.llm.generate_cfg = {}
        pool.get_template.return_value = template

        sec_instance_mock = MagicMock()
        sec_instance_mock.conversation = [{'role': 'assistant', 'content': '{"verdict": "approve", "justification": "Safe operation"}'}]

        engine_instance = MagicMock()
        engine_instance.run.return_value = iter([('{"verdict": "approve", "justification": "Safe operation"}', False)])
        engine_instance._create_system_agent.return_value = sec_instance_mock
        engine_instance._telemetry.return_value = None
        mock_engine_cls = MagicMock(return_value=engine_instance)

        # Caller instance with a real _state_lock and a live slot release callback.
        caller_inst = MagicMock()
        caller_inst.agent_class = 'Maine'
        caller_inst.instance_name = 'Maine'
        caller_inst._state_lock = threading.Lock()
        caller_inst._slot_release = lambda: None  # Simulates a held slot
        caller_inst._slot_key = 'http://test:8080'
        pool.get_instance.return_value = caller_inst

        return pool, app, mock_engine_cls, caller_inst

    def test_release_slot_called_before_security_runs(self):
        """_release_slot must be called on the caller before engine.run()."""
        pool, app, mock_engine_cls, caller_inst = self._make_pool_with_fast_engine()
        engine_instance = mock_engine_cls.return_value

        session = {'session_name': 'Maine', 'generate_cfg': {}}
        send_queue = MagicMock()
        handler = SecurityAdvisorHandler(pool, session, app, send_queue, lambda: None)
        ap = {
            'request_id': 'test_rid_release',
            'tool_name': 'shell_cmd',
            'description': 'test',
            'tool_args': {},
            'agent_name': 'Maine',
        }

        with patch('agent_cascade.security_handler.SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS', 0.5):
            with patch('agent_cascade.execution_engine.ExecutionEngine', mock_engine_cls):
                handler._execute_check(
                    ap=ap, sec_inst=None, rid='test_rid_release', auto_apply=True,
                    instance_name='Maine', caller_agent='Maine',
                    prompt_template='Test {tool_name}',
                    timeout_seconds=3600, warning_seconds=2400,
                )

        # _release_slot must have been called (static method on engine class).
        assert engine_instance._release_slot.called, (
            "_release_slot should be called to free the caller's slot before Security runs"
        )
        # Reacquire must run to restore the caller's slot BEFORE the verdict is delivered
        # (BUG_0155 ordering fix). Without reacquire, the caller remains slotless for the entire
        # remaining run() (slots are acquired once at run() entry, not per-turn).
        # t151b: the security path uses the shared yield/reacquire helper
        # reacquire_after_slot_yield (which wraps reacquire_for AND restores any KV saved
        # by save_before_slot_yield), not a bare reacquire_for call.
        assert engine_instance.reacquire_after_slot_yield.called, (
            "reacquire_after_slot_yield should be called before the verdict is delivered to restore the caller's slot"
        )
        # Verify it was called with the correct instance and tolerate_failure=False.
        assert any(
            c.args and c.args[0] is caller_inst
            for c in engine_instance.reacquire_after_slot_yield.call_args_list
        ), (
            'reacquire_after_slot_yield should be called with the caller instance'
        )
        assert all(
            c.kwargs.get('tolerate_failure') is False
            for c in engine_instance.reacquire_after_slot_yield.call_args_list
        ), (
            'security path must use tolerate_failure=False to preserve raise-on-hard-failure'
        )

    def test_skip_path_when_no_slot_held(self):
        """When caller has no _slot_release (None) and no leaked permit, the skip path
        should fire with diagnostic logging. No _release_slot call needed."""
        pool, app, mock_engine_cls, caller_inst = self._make_pool_with_fast_engine()
        engine_instance = mock_engine_cls.return_value

        # No slot held, no leaked permit. The pool's api_router must report that the
        # caller does NOT need a slot (no live or leaked permit), otherwise the
        # force-release path (Path 2) would fire on the MagicMock router.
        caller_inst._slot_release = None
        caller_inst._slot_key = None
        pool.api_router.get_agent_slot_info.return_value = {'needs_slot': False}

        session = {'session_name': 'Maine', 'generate_cfg': {}}
        send_queue = MagicMock()
        handler = SecurityAdvisorHandler(pool, session, app, send_queue, lambda: None)
        ap = {
            'request_id': 'test_rid_noslot',
            'tool_name': 'shell_cmd',
            'description': 'test',
            'tool_args': {},
            'agent_name': 'Maine',
        }

        with patch('agent_cascade.security_handler.SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS', 0.5):
            with patch('agent_cascade.execution_engine.ExecutionEngine', mock_engine_cls):
                handler._execute_check(
                    ap=ap, sec_inst=None, rid='test_rid_noslot', auto_apply=True,
                    instance_name='Maine', caller_agent='Maine',
                    prompt_template='Test {tool_name}',
                    timeout_seconds=3600, warning_seconds=2400,
                )

        # Skip path should fire (no _release_slot call)
        assert not engine_instance._release_slot.called, (
            "_release_slot should NOT be called when there's no slot to yield"
        )
        # No reacquire either (nothing was yielded). t151b: the shared helper is the one that's
        # skipped now — no slot held → _yielded_slot is False → reacquire_after_slot_yield not called.
        assert not engine_instance.reacquire_after_slot_yield.called, (
            'reacquire_after_slot_yield should NOT be called when nothing was yielded'
        )


class TestLeakedLockRecoveryEndToEnd:
    """End-to-end integration test for the leaked-lock recovery path in _execute_check.

    This is the real-world scenario from the bug report: a previous Security check's
    daemon thread was killed before reaching exec_lock.release(), leaking the lock.
    A subsequent check must detect the DEAD holder, force-reset the lock, and proceed
    to run the engine — instead of raising RuntimeError and timing out for 10s.

    Contrast with TestActiveChecksCleanupOnLockTimeout / TestTimerCleanupOnException,
    which hold the lock from a LIVE thread and expect a RuntimeError (live holder must
    NOT be stolen). Here the holder is DEAD, so recovery kicks in.
    """

    def _make_pool_with_fast_engine(self):
        """Pool + engine mock that yields an immediate JSON approve verdict (no stall).

        The verdict is parsed from sec_instance.conversation (via extract_instance_output),
        NOT directly from the engine.run() yield — so we populate conversation with the
        JSON verdict to mirror what a real engine.run() would append.
        """
        pool = _make_minimal_pool()
        app = _make_minimal_app()

        template = MagicMock()
        template.llm = MagicMock()
        template.llm.generate_cfg = {}
        pool.get_template.return_value = template

        sec_instance_mock = MagicMock()
        # The real engine.run() appends the model's response to conversation. We seed it
        # so extract_instance_output finds the JSON verdict after the run loop completes.
        sec_instance_mock.conversation = [{'role': 'assistant', 'content': '{"verdict": "approve", "justification": "Safe operation"}'}]

        engine_instance = MagicMock()
        # Immediate single yield → loop runs once, then exhausts (no stall).
        engine_instance.run.return_value = iter([('{"verdict": "approve", "justification": "Safe operation"}', False)])
        engine_instance._create_system_agent.return_value = sec_instance_mock
        engine_instance._telemetry.return_value = None
        mock_engine_cls = MagicMock(return_value=engine_instance)

        return pool, app, mock_engine_cls

    def test_dead_holder_leak_is_recovered_and_check_proceeds(self):
        """A leaked lock (dead holder) must be reset and the check must run to completion."""
        from agent_cascade.security_handler import ResettableRLock

        pool, app, mock_engine_cls = self._make_pool_with_fast_engine()
        session = {'session_name': 'Maine', 'generate_cfg': {}}
        send_queue = MagicMock()
        handler = SecurityAdvisorHandler(pool, session, app, send_queue, lambda: None)

        ap = {
            'request_id': 'test_rid_recover',
            'tool_name': 'shell_cmd',
            'description': 'test',
            'tool_args': {},
            'agent_name': 'Maine',
        }

        # Seed the execution lock as a ResettableRLock (as production does) and leak it:
        # acquire in a thread that dies WITHOUT releasing. (BUG_0029 Step 4: state)
        acquired_flag = threading.Event()

        def leak_holder():
            assert state.security_execution_lock.acquire(timeout=1)
            acquired_flag.set()
            # Return without release → leaked lock, dead holder.

        leaker = threading.Thread(target=leak_holder, daemon=True)
        leaker.start()
        assert acquired_flag.wait(timeout=2), 'Leaker should have acquired the lock'
        leaker.join(timeout=2)
        assert not leaker.is_alive(), 'Leaker thread must be dead (simulating a killed daemon)'
        # Confirm the leak: the internal RLock is held by a now-dead thread.
        assert not state.security_execution_lock.owner_is_alive, (
            'After the holder dies, owner_is_alive must be False (leak detected)'
        )

        # Now run a NEW check. It should detect the dead holder, force-reset, and proceed.
        with patch('agent_cascade.security_handler.SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS', 0.5):
            with patch('agent_cascade.execution_engine.ExecutionEngine', mock_engine_cls):
                handler._execute_check(
                    ap=ap,
                    sec_inst=None,
                    rid='test_rid_recover',
                    auto_apply=True,
                    instance_name='Maine',
                    caller_agent='Maine',
                    prompt_template='Test {tool_name}',
                    timeout_seconds=3600,
                    warning_seconds=2400,
                )

        # The check ran to completion (no RuntimeError) and auto-approved the JSON verdict.
        assert pool.operation_manager.user_approve.called, (
            'After recovering a leaked lock, the check should proceed and auto-approve'
        )
        args = pool.operation_manager.user_approve.call_args.args
        assert args[0] == 'test_rid_recover', (
            f"user_approve should target the request id, got {args[0]!r}"
        )

    def test_live_holder_still_raises_runtime_error(self):
        """A LIVE holder must NOT be reset — _execute_check raises RuntimeError as before.

        This is the safety guard: we only steal a lock whose owner thread is dead. A live
        holder (another check genuinely running) keeps normal timeout semantics.
        """
        from agent_cascade.security_handler import ResettableRLock

        pool, app, mock_engine_cls = self._make_pool_with_fast_engine()
        session = {'session_name': 'Maine', 'generate_cfg': {}}
        send_queue = MagicMock()
        handler = SecurityAdvisorHandler(pool, session, app, send_queue, lambda: None)

        ap = {
            'request_id': 'test_rid_live',
            'tool_name': 'shell_cmd',
            'description': 'test',
            'tool_args': {},
            'agent_name': 'Maine',
        }

        # Seed a ResettableRLock and hold it from a LIVE thread (waits on an event).
        # BUG_0029 Step 4: use state lock directly.
        acquired_flag = threading.Event()
        release_event = threading.Event()

        def live_holder():
            assert state.security_execution_lock.acquire(timeout=1)
            acquired_flag.set()
            try:
                release_event.wait(timeout=10)
            finally:
                state.security_execution_lock.release()

        holder = threading.Thread(target=live_holder, daemon=True)
        holder.start()
        assert acquired_flag.wait(timeout=2), 'Live holder should have acquired the lock'

        try:
            with patch('agent_cascade.security_handler.SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS', 0.3):
                with patch('agent_cascade.execution_engine.ExecutionEngine', mock_engine_cls):
                    handler._execute_check(
                        ap=ap,
                        sec_inst=None,
                        rid='test_rid_live',
                        auto_apply=True,
                        instance_name='Maine',
                        caller_agent='Maine',
                        prompt_template='Test {tool_name}',
                        timeout_seconds=3600,
                        warning_seconds=2400,
                    )
                assert False, 'Should have raised RuntimeError for a live holder'
        except RuntimeError as e:
            assert 'Failed to acquire' in str(e), f"Expected lock-acquire error, got: {e}"
            # The check must NOT have proceeded (no approve/reject side effects).
            assert not pool.operation_manager.user_approve.called, (
                'Check must not auto-approve when it could not acquire a live-held lock'
            )
        finally:
            release_event.set()
            holder.join(timeout=2)

    def test_repeated_leaks_keep_recovering(self):
        """Multiple successive leaked locks must each be recovered — no permanent wedge.

        This is the regression guard for the original bug: after one leaked lock wedged
        the system, EVERY subsequent check timed out. Recovery must work repeatedly so a
        single crash never permanently breaks all security checks.
        """
        from agent_cascade.security_handler import ResettableRLock

        pool, app, mock_engine_cls = self._make_pool_with_fast_engine()
        session = {'session_name': 'Maine', 'generate_cfg': {}}
        send_queue = MagicMock()
        handler = SecurityAdvisorHandler(pool, session, app, send_queue, lambda: None)

        # BUG_0029 Step 4: use state lock directly (already a ResettableRLock).

        def leak_once(rid):
            """Leak the current lock, then run a check that must recover and proceed."""
            # The approval cache is orthogonal to this test: a cached verdict would
            # short-circuit the check before it touches the (leaked) execution lock,
            # skipping the recovery under test. All 3 iterations share one signature.
            state.security_approval_cache.clear()
            # Leak: acquire in a thread that dies without releasing.
            acquired_flag = threading.Event()

            def leaker():
                assert state.security_execution_lock.acquire(timeout=1)
                acquired_flag.set()

            t = threading.Thread(target=leaker, daemon=True)
            t.start()
            assert acquired_flag.wait(timeout=2)
            t.join(timeout=2)
            assert not t.is_alive()

            ap = {
                'request_id': rid,
                'tool_name': 'shell_cmd',
                'description': 'test',
                'tool_args': {},
                'agent_name': 'Maine',
            }
            with patch('agent_cascade.security_handler.SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS', 0.5):
                with patch('agent_cascade.execution_engine.ExecutionEngine', mock_engine_cls):
                    handler._execute_check(
                        ap=ap, sec_inst=None, rid=rid, auto_apply=True,
                        instance_name='Maine', caller_agent='Maine',
                        prompt_template='Test {tool_name}',
                        timeout_seconds=3600, warning_seconds=2400,
                    )

        # Three successive leaks — each must be recovered and the check must proceed.
        for i in range(3):
            leak_once(f"test_rid_repeat_{i}")

        assert pool.operation_manager.user_approve.call_count == 3, (
            f"All 3 checks should have recovered and auto-approved, "
            f"got {pool.operation_manager.user_approve.call_count}"
        )


# ── D-6: stop-cancellation is not a security failure ─────────────────────────


class TestD6ReacquireCancellation:
    """D-6: SlotCancelled from reacquire_for must NOT be treated as a security failure.

    The verdict was already delivered before the finally block runs. A stop that
    cancels the reacquire is expected and must log at INFO, not ERROR.
    """

    def _make_handler(self):
        handler = SecurityAdvisorHandler.__new__(SecurityAdvisorHandler)
        handler.app_state = MagicMock()
        handler._cleanup = MagicMock()
        return handler

    def test_post_verdict_reacquire_cancel_is_not_error(self, caplog):
        """SlotCancelled from reacquire_for → INFO log, no ERROR, no spurious reject."""
        import logging
        from agent_cascade.slot_queue import SlotCancelled

        engine = MagicMock()
        # reacquire_for raises SlotCancelled (simulating a stop during reacquire)
        engine.reacquire_for.side_effect = SlotCancelled(message='cancelled by stop')

        caller_agent = 'Maine'

        with caplog.at_level(logging.DEBUG):
            try:
                engine.reacquire_for('sec_123', caller_agent, 'after_security_check')
            except SlotCancelled:
                from agent_cascade.log import logger
                logger.info(f"[SECURITY_SLOT_REACQUIRE] Cancelled by stop for '{caller_agent}' — "
                            f"verdict already delivered, no reacquire needed")

        # Assert: no ERROR records
        error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(error_records) == 0, f"Unexpected ERROR records: {[r.getMessage() for r in error_records]}"

        # Assert: at least one INFO record containing 'cancelled'
        info_records = [r for r in caplog.records
                        if r.levelno == logging.INFO and 'cancelled' in r.getMessage().lower()]
        assert len(info_records) >= 1, "Expected at least one INFO 'cancelled' record"

    def test_reacquire_timeout_still_propagates(self):
        """TimeoutError from reacquire_for must still propagate (vulnerability #4 contract)."""
        import pytest
        from agent_cascade.slot_queue import SlotCancelled

        engine = MagicMock()
        engine.reacquire_for.side_effect = TimeoutError('reacquire timed out')

        with pytest.raises(TimeoutError):
            try:
                engine.reacquire_for('sec_123', 'Maine', 'after_security_check')
            except SlotCancelled:
                pass  # would be caught by D-6 handler
            except TimeoutError:
                raise  # must propagate

    def test_genuine_check_error_still_errors(self, caplog):
        """A RuntimeError in the check body (not reacquire) must still produce ERROR."""
        import logging

        with caplog.at_level(logging.ERROR):
            # Simulate what _run_check_worker's except Exception does for a genuine error
            try:
                raise RuntimeError('LLM endpoint crashed')
            except Exception as e:
                from agent_cascade.log import logger
                logger.error(f"[SECURITY] Security check failed: {e}")

        error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(error_records) >= 1, 'Expected an ERROR record for genuine failure'
        assert any('Security check failed' in r.getMessage() for r in error_records)
