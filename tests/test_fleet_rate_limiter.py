"""Tests for fleet-level shared rate limiter (anti-thundering-herd).

Covers:
- Default-OFF byte-identity (legacy _endpoint_call_history preserved)
- Reservation-based RPM token bucket with staggered waits (no expiry stampede)
- Normalized api_base sharing (localhost / 127.0.0.1 / trailing slash)
- Cooperative HTTP 429 cooldown + Retry-After + stagger across parallel agents
- Single-agent (concurrency_limit 0 / 1) no-op invariant
- Optional aggregate TPM pre-throttle, single-request overdraft safety, and reconciliation
- Cancellation refund on AgentTerminatedError
- Failover to next endpoint when fleet wait exceeds FLEET_RATE_LIMIT_MAX_WAIT_SECONDS
- APIEndpoint.rate_limit_tpm persistence & cleanup on remove_endpoint / from_dict
"""

import os
import threading
from unittest.mock import patch

import pytest

from agent_cascade import settings
from agent_cascade.api_router import APIEndpoint, APIRouter
from agent_cascade.api_router_pkg.fleet_limiter import FleetRateLimiter, FleetRateLimitWaitExceeded
from agent_cascade.exceptions import AgentTerminatedError
from agent_cascade.llm.base import ModelServiceError


@pytest.fixture(autouse=True)
def _disable_sanity_probe():
    import agent_cascade.api_router_pkg.router as router_mod
    orig = router_mod.SANITY_PROBE_ENABLED
    router_mod.SANITY_PROBE_ENABLED = False
    try:
        with patch.object(APIRouter, 'pre_validate_endpoint_chain', lambda self, chain, **kw: chain):
            yield
    finally:
        router_mod.SANITY_PROBE_ENABLED = orig


@pytest.fixture
def router(tmp_path_factory):
    test_config_dir = str(tmp_path_factory.mktemp('fleet_rl_test'))
    with patch.dict(os.environ, {'AGENT_CASCADE_TEST_CONFIG_DIR': test_config_dir}):
        yield APIRouter(default_llm_cfg={
            'api_base': 'http://default-api/v1',
            'model': 'default-model',
            'max_tokens': 2048,
        })


class _FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self.now += seconds
            return self.now


def _make_429_error(retry_after=None):
    class _FakeResp:
        def __init__(self, headers):
            self.headers = headers

    inner = Exception('rate limit exceeded (429)')
    if retry_after is not None:
        inner.response = _FakeResp({'Retry-After': str(retry_after)})
    return ModelServiceError(exception=inner, code='429', message='Too Many Requests')


class TestFleetLimiterUnit:
    """Deterministic unit tests for FleetRateLimiter using injected clock/sleep."""

    def test_staggered_rpm_reservations_prevent_wakeup_stampede(self, monkeypatch):
        """After initial burst is spent, N callers reserve distinct staggered wait times."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_BURST_FRACTION', 1.0)
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_MAX_WAIT_SECONDS', 120.0)

        clock = _FakeClock()
        slept = []

        def fake_sleep(dur, pool, inst_name):
            slept.append(dur)

        limiter = FleetRateLimiter(clock=clock, sleep_fn=fake_sleep)
        # 60 rpm = 1 req/s, burst=1 when burst_fraction=0.0 -> clamped to 1
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_BURST_FRACTION', 0.0)

        # First call consumes the 1 burst token immediately (no sleep).
        limiter.acquire_slot('http://api.example/v1', rate_limit_rpm=60)
        assert slept == []

        # Next 4 calls arrive at the same instant: must receive staggered waits 1s, 2s, 3s, 4s.
        for _ in range(4):
            limiter.acquire_slot('http://api.example/v1', rate_limit_rpm=60)

        assert slept == pytest.approx([1.0, 2.0, 3.0, 4.0])

    def test_normalized_api_base_shares_bucket(self, monkeypatch):
        """localhost / 127.0.0.1 / trailing slash map to the same fleet bucket."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_BURST_FRACTION', 0.0)
        clock = _FakeClock()
        slept = []
        limiter = FleetRateLimiter(clock=clock, sleep_fn=lambda d, p, i: slept.append(d))

        limiter.acquire_slot('http://localhost:1234/v1/', rate_limit_rpm=60)
        limiter.acquire_slot('http://127.0.0.1:1234/v1', rate_limit_rpm=60)

        assert slept == pytest.approx([1.0])

    def test_429_sets_shared_cooldown_with_retry_after_and_stagger(self, monkeypatch):
        """One 429 with Retry-After puts all callers on staggered cooperative wait."""
        monkeypatch.setattr(settings, 'FLEET_429_BASE_COOLDOWN_SECONDS', 2.0)
        monkeypatch.setattr(settings, 'FLEET_429_MAX_COOLDOWN_SECONDS', 60.0)
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_STAGGER_SECONDS', 0.25)
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_MAX_WAIT_SECONDS', 120.0)

        clock = _FakeClock()
        slept = []
        limiter = FleetRateLimiter(clock=clock, sleep_fn=lambda d, p, i: slept.append(d))

        delay = limiter.notify_rate_limited('http://shared/v1', _make_429_error(retry_after=5), attempt=0)
        assert delay == pytest.approx(5.0)

        # Three sibling agents check the gate immediately: staggered 5.0, 5.25, 5.5s.
        for _ in range(3):
            limiter.acquire_slot('http://shared/v1', rate_limit_rpm=0)
        assert slept == pytest.approx([5.0, 5.25, 5.5])

        # Once clock advances past cooldown, no sleep occurs.
        clock.advance(6.0)
        slept.clear()
        limiter.acquire_slot('http://shared/v1', rate_limit_rpm=0)
        assert slept == []

    def test_single_agent_is_noop_for_fleet_cooldown(self, monkeypatch):
        """concurrency=1 / single_agent=True never triggers fleet 429 cooldown or stagger."""
        monkeypatch.setattr(settings, 'FLEET_429_BASE_COOLDOWN_SECONDS', 5.0)
        clock = _FakeClock()
        slept = []
        limiter = FleetRateLimiter(clock=clock, sleep_fn=lambda d, p, i: slept.append(d))

        assert limiter.notify_rate_limited('http://solo/v1', _make_429_error(retry_after=5), single_agent=True) == 0.0
        limiter.acquire_slot('http://solo/v1', rate_limit_rpm=0, single_agent=True)
        assert slept == []

    def test_tpm_prethrottle_overdraft_and_reconciliation(self, monkeypatch):
        """TPM bucket paces requests, allows single huge prompt overdraft, and reconciles actual usage."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_MAX_WAIT_SECONDS', 0.0)
        clock = _FakeClock()
        slept = []
        limiter = FleetRateLimiter(clock=clock, sleep_fn=lambda d, p, i: slept.append(d))

        # 6000 TPM = 100 tokens/sec.
        # 1) Single giant 9000-token request when bucket has 6000 tokens -> allowed via overdraft once.
        limiter.acquire_slot('http://tpm/v1', rate_limit_tpm=6000, est_tokens=9000)
        assert slept == []  # Deficit = -3000 tokens; no wait on the first giant request.

        # 2) Next 1000-token request sees -3000 tokens -> goes to -4000 -> waits 4000 / 100 = 40s.
        limiter.acquire_slot('http://tpm/v1', rate_limit_tpm=6000, est_tokens=1000)
        assert slept == pytest.approx([40.0])

        # 3) Reconciliation: suppose second call actually used 2000 tokens (1000 extra completion tokens).
        slept.clear()
        limiter.reconcile_thread_usage('http://tpm/v1', 2000)
        # Re-calling reconcile_thread_usage is idempotent (only adjusts once per reservation).
        limiter.reconcile_thread_usage('http://tpm/v1', 99999)

        # Next 500-token call sees -5000 - 500 = -5500 -> waits 55s.
        limiter.acquire_slot('http://tpm/v1', rate_limit_tpm=6000, est_tokens=500)
        assert slept == pytest.approx([55.0])

    def test_cancellation_refunds_reserved_tokens(self, monkeypatch):
        """AgentTerminatedError mid-sleep refunds reserved tokens so survivors aren't starved."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_BURST_FRACTION', 0.0)
        clock = _FakeClock()

        def aborting_sleep(dur, pool, inst_name):
            raise AgentTerminatedError(inst_name or 'cancelled')

        limiter = FleetRateLimiter(clock=clock, sleep_fn=aborting_sleep)
        # Spend initial 1-token burst.
        limiter.acquire_slot('http://cancel/v1', rate_limit_rpm=60)

        # Second caller blocks and gets cancelled -> must refund its 1-token reservation.
        with pytest.raises(AgentTerminatedError):
            limiter.acquire_slot('http://cancel/v1', rate_limit_rpm=60, instance_name='victim')

        # Third caller arrives: bucket should still be at 0 (not -1), so wait is 1.0s, not 2.0s.
        slept = []
        limiter._sleep_fn = lambda d, p, i: slept.append(d)
        limiter.acquire_slot('http://cancel/v1', rate_limit_rpm=60)
        assert slept == pytest.approx([1.0])

    def test_max_wait_cap_raises_and_refunds(self, monkeypatch):
        """Wait exceeding FLEET_RATE_LIMIT_MAX_WAIT_SECONDS raises FleetRateLimitWaitExceeded without leaking."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_BURST_FRACTION', 0.0)
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_MAX_WAIT_SECONDS', 0.5)
        clock = _FakeClock()
        limiter = FleetRateLimiter(clock=clock, sleep_fn=lambda d, p, i: None)

        limiter.acquire_slot('http://cap/v1', rate_limit_rpm=60)  # 1 req/s -> next wait = 1.0s > 0.5s cap
        with pytest.raises(FleetRateLimitWaitExceeded):
            limiter.acquire_slot('http://cap/v1', rate_limit_rpm=60)

        # After 1s, bucket recovered because the failed reservation refunded its token.
        clock.advance(1.0)
        limiter.acquire_slot('http://cap/v1', rate_limit_rpm=60)


class TestAPIRouterFleetIntegration:
    """Integration tests through APIRouter.call_with_fallback."""

    def test_default_off_preserves_legacy_deque_path(self, router, monkeypatch):
        """When FLEET_RATE_LIMIT_ENABLED is False, legacy _endpoint_call_history is used."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_ENABLED', False)
        ep = APIEndpoint(
            id='ep_legacy', name='legacy', api_base='http://legacy-api/v1',
            model='m1', concurrency_limit=-1, rate_limit_rpm=10,
        )
        router.add_endpoint(ep)
        router.set_agent_priorities('coder', ['ep_legacy'])

        res = router.call_with_fallback('coder', lambda cfg, *a, **k: 'ok')
        assert res == 'ok'
        assert 'http://legacy-api/v1' in router._endpoint_call_history
        assert len(router._endpoint_call_history['http://legacy-api/v1']) == 1

    def test_parallel_agents_cooperative_429_backoff(self, router, monkeypatch):
        """N parallel agents hit 429 once cooperatively instead of N independent 429 waves."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_ENABLED', True)
        monkeypatch.setattr(settings, 'FLEET_429_BASE_COOLDOWN_SECONDS', 0.2)
        monkeypatch.setattr(settings, 'FLEET_429_MAX_COOLDOWN_SECONDS', 10.0)
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_STAGGER_SECONDS', 0.05)
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_MAX_WAIT_SECONDS', 20.0)

        ep = APIEndpoint(
            id='ep_fleet', name='fleet', api_base='http://fleet-api/v1',
            model='m1', concurrency_limit=-1, max_retries=2, rate_limit_rpm=0,
        )
        router.add_endpoint(ep)
        router.set_agent_priorities('coder', ['ep_fleet'])

        recorded_sleeps = []
        sleep_lock = threading.Lock()
        clock = _FakeClock()
        # Hold fake sleeps briefly until all 4 threads have entered acquire_slot / backoff
        # so the clock doesn't advance before siblings observe the active shared cooldown.
        cooldown_active = threading.Event()
        waiters_entered = threading.Event()
        waiter_count = {'n': 0}

        def fake_sleep(dur, pool, inst_name):
            with sleep_lock:
                recorded_sleeps.append(dur)
                waiter_count['n'] += 1
                if waiter_count['n'] == 1:
                    cooldown_active.set()
                if waiter_count['n'] >= 4:
                    waiters_entered.set()
            waiters_entered.wait(timeout=2.0)
            clock.advance(dur)

        router._fleet_limiter._clock = clock
        router._fleet_limiter._sleep_fn = fake_sleep

        # Agent 0 hits HTTP 429 (Retry-After: 3) on its first call; once it enters backoff
        # (cooldown_active is set), Agents 1..3 start and must cooperatively wait on the
        # shared cooldown instead of firing into the rate-limited endpoint.
        agent0_calls = {'n': 0}
        calls_while_cooling = {'n': 0}
        calls_lock = threading.Lock()

        def agent0_call(cfg, *a, **k):
            agent0_calls['n'] += 1
            if agent0_calls['n'] == 1:
                raise _make_429_error(retry_after=3)
            return 'ok_0'

        def sibling_call(cfg, *a, **k):
            with calls_lock:
                calls_while_cooling['n'] += 1
            return 'ok'

        results = []
        errors = []

        def run_agent0():
            try:
                results.append(router.call_with_fallback('coder', agent0_call))
            except Exception as exc:
                errors.append(exc)

        def run_sibling():
            try:
                assert cooldown_active.wait(timeout=2.0)
                results.append(router.call_with_fallback('coder', sibling_call))
            except Exception as exc:
                errors.append(exc)

        with patch('agent_cascade.api_router_pkg.router._interruptible_sleep', side_effect=fake_sleep):
            threads = [threading.Thread(target=run_agent0)] + [
                threading.Thread(target=run_sibling) for _ in range(3)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

        assert not errors
        assert len(results) == 4
        assert calls_while_cooling['n'] == 3
        # All 4 threads (Agent 0 retry backoff + 3 siblings at acquire_slot) slept >= 3.0s
        # cooperatively, with stagger across the siblings.
        assert len(recorded_sleeps) == 4
        assert all(s >= 3.0 for s in recorded_sleeps), f"Expected shared >=3.0s sleeps, got {recorded_sleeps}"
        assert len(set(round(s, 4) for s in recorded_sleeps)) >= 3, f"Expected staggered sleeps, got {recorded_sleeps}"

    def test_excessive_fleet_wait_falls_back_to_next_endpoint(self, router, monkeypatch):
        """When primary's fleet wait exceeds FLEET_RATE_LIMIT_MAX_WAIT_SECONDS, router cascades."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_ENABLED', True)
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_MAX_WAIT_SECONDS', 1.0)
        monkeypatch.setattr(settings, 'FLEET_429_BASE_COOLDOWN_SECONDS', 5.0)

        ep1 = APIEndpoint(
            id='ep_primary', name='primary', api_base='http://primary-api/v1',
            model='m1', concurrency_limit=-1, max_retries=1,
        )
        ep2 = APIEndpoint(
            id='ep_backup', name='backup', api_base='http://backup-api/v1',
            model='m2', concurrency_limit=-1, max_retries=0,
        )
        router.add_endpoint(ep1)
        router.add_endpoint(ep2)
        router.set_agent_priorities('coder', ['ep_primary', 'ep_backup'])

        # Primary has an active 10s 429 cooldown (> 1.0s max wait cap).
        router._fleet_limiter.notify_rate_limited(
            'http://primary-api/v1', _make_429_error(retry_after=10), attempt=0
        )

        called_bases = []

        def track(cfg, *a, **k):
            called_bases.append(cfg.get('api_base'))
            return 'from_backup'

        res = router.call_with_fallback('coder', track)
        assert res == 'from_backup'
        assert called_bases == ['http://backup-api/v1']

    def test_single_agent_concurrency_1_bypasses_fleet_429_cooldown(self, router, monkeypatch):
        """At concurrency_limit=1, fleet 429 cooldown is a no-op (single-agent unchanged)."""
        monkeypatch.setattr(settings, 'FLEET_RATE_LIMIT_ENABLED', True)
        monkeypatch.setattr(settings, 'FLEET_429_BASE_COOLDOWN_SECONDS', 10.0)

        ep = APIEndpoint(
            id='ep_solo', name='solo', api_base='http://solo-api/v1',
            model='m1', concurrency_limit=1, max_retries=1,
        )
        router.add_endpoint(ep)
        router.set_agent_priorities('coder', ['ep_solo'])

        attempts = [0]

        def fail_once_429(cfg, *a, **k):
            attempts[0] += 1
            if attempts[0] == 1:
                raise _make_429_error(retry_after=0.05)
            return 'ok'

        with patch('agent_cascade.api_router_pkg.router._interruptible_sleep'):
            res = router.call_with_fallback('coder', fail_once_429)

        assert res == 'ok'
        assert attempts[0] == 2
        # Fleet cooldown state must NOT have been tripped for concurrency_limit=1.
        state = router._fleet_limiter._states.get('http://solo-api/v1')
        assert state is None or state.cooldown_until == 0.0

    def test_rate_limit_tpm_roundtrip_and_cleanup(self, router):
        """rate_limit_tpm persists through to_dict/from_dict and clear() runs on remove_endpoint."""
        ep = APIEndpoint(
            id='ep_tpm', name='tpm_ep', api_base='http://tpm-api/v1',
            model='m1', concurrency_limit=-1, rate_limit_rpm=60, rate_limit_tpm=50000,
        )
        router.add_endpoint(ep)
        router._fleet_limiter.notify_rate_limited('http://tpm-api/v1', _make_429_error(retry_after=1))
        assert 'http://tpm-api/v1' in router._fleet_limiter._states

        payload = router.to_dict()
        assert payload['endpoints'][0]['rate_limit_tpm'] == 50000

        router.from_dict(payload)
        assert router.endpoints['ep_tpm'].rate_limit_tpm == 50000
        assert router._fleet_limiter._states == {}

        router._fleet_limiter.notify_rate_limited('http://tpm-api/v1', _make_429_error(retry_after=1))
        assert 'http://tpm-api/v1' in router._fleet_limiter._states
        router.remove_endpoint('ep_tpm')
        assert 'http://tpm-api/v1' not in router._fleet_limiter._states
