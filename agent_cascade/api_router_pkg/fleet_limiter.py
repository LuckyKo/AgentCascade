"""Fleet-level shared rate limiter keyed by normalized api_base.

Provides cooperative, anti-thundering-herd pacing across parallel agents
targeting the same physical endpoint:
  - Reservation-based RPM token bucket (eliminates 60s expiry stampedes).
  - Optional aggregate TPM token bucket with single-request overdraft safety
    and post-call actual usage reconciliation.
  - Shared reactive HTTP 429 cooldown (honouring Retry-After) with per-waiter
    stagger so N concurrent agents do not emit N simultaneous 429 waves.

All sleeps use ``_interruptible_sleep`` and refund unused reservations if the
caller is cancelled mid-wait.
"""

import random
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple

from agent_cascade import settings
from agent_cascade.api_router_pkg.helpers import _interruptible_sleep
from agent_cascade.api_router_pkg.normalization import normalize_api_base
from agent_cascade.exceptions import AgentTerminatedError


class _AppLoggerProxy:
    """Late-bound delegate to agent_cascade.log.logger (same pattern as router/scheduler)."""
    __slots__ = ()

    def __getattr__(self, name):
        from agent_cascade.log import logger as _live
        return getattr(_live, name)


logger = _AppLoggerProxy()


class FleetRateLimitWaitExceeded(RuntimeError):
    """Raised when the required fleet rate-limit wait exceeds the configured wait cap."""

    def __init__(self, wait_seconds: float, cap_seconds: float):
        self.wait_seconds = wait_seconds
        self.cap_seconds = cap_seconds
        super().__init__(
            f"Fleet rate limit wait {wait_seconds:.1f}s exceeds cap {cap_seconds:.1f}s"
        )


@dataclass
class FleetReservation:
    """Tracks one pre-flight reservation so cancellations can refund and TPM can reconcile."""
    base_key: str
    rpm_cost: float = 0.0
    tpm_cost: float = 0.0
    wait_seconds: float = 0.0
    reconciled: bool = False


class _TokenBucket:
    """Reservation-capable continuous token bucket using a monotonic clock."""

    __slots__ = ('per_min', 'burst_fraction', 'rate', 'capacity', '_tokens', '_last')

    def __init__(self, per_min: float, burst_fraction: float, now: float):
        self.per_min = float(per_min)
        self.burst_fraction = float(burst_fraction)
        self.rate = self.per_min / 60.0
        self.capacity = max(1.0, self.per_min * self.burst_fraction)
        self._tokens = self.capacity
        self._last = now

    def reconfigure(self, per_min: float, burst_fraction: float, now: float) -> None:
        """Update rate/capacity when endpoint settings change without losing refill continuity."""
        per_min_f = float(per_min)
        burst_f = float(burst_fraction)
        if per_min_f == self.per_min and burst_f == self.burst_fraction:
            return
        self._refill(now)
        self.per_min = per_min_f
        self.burst_fraction = burst_f
        self.rate = self.per_min / 60.0
        self.capacity = max(1.0, self.per_min * self.burst_fraction)
        if self._tokens > self.capacity:
            self._tokens = self.capacity

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self._last)
        if elapsed > 0.0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._last = now

    def reserve(self, cost: float, now: float, allow_overdraft_once: bool = False) -> Tuple[float, float]:
        """Atomically debit ``cost`` tokens and return ``(wait_seconds, debited_cost)``.

        When ``_tokens`` drops below 0, the caller receives a staggered wait equal to the
        time needed to repay the deficit, preventing synchronized wake-up stampedes.
        If ``allow_overdraft_once`` is True and the bucket is currently positive
        (``_tokens > 0``) while ``cost > _tokens``, the single large request fires
        immediately and carries the debt into subsequent calls (avoids deadlock when
        a single prompt exceeds ``per_min``).
        """
        self._refill(now)
        if cost <= 0.0:
            return (0.0, 0.0)
        if allow_overdraft_once and self._tokens > 0.0 and cost > self._tokens:
            self._tokens -= cost
            return (0.0, cost)
        self._tokens -= cost
        if self._tokens >= 0.0:
            return (0.0, cost)
        wait = (-self._tokens) / self.rate
        return (wait, cost)

    def refund(self, amount: float, now: float) -> None:
        """Return unused reserved tokens when a caller aborts before sending HTTP."""
        if amount <= 0.0:
            return
        self._refill(now)
        self._tokens = min(self.capacity, self._tokens + amount)

    def drain_on_429(self, now: float) -> None:
        """Eliminate any positive burst balance so post-429 traffic ramps smoothly."""
        self._refill(now)
        if self._tokens > 0.0:
            self._tokens = 0.0

    def reconcile(self, delta: float, now: float) -> None:
        """Adjust balance by ``delta = actual - estimated`` after usage arrives."""
        if delta == 0.0:
            return
        self._refill(now)
        self._tokens = max(-self.capacity, min(self.capacity, self._tokens - delta))


class _EndpointFleetState:
    """Shared rate-limit and 429-cooldown state for one normalized ``api_base``."""

    __slots__ = ('lock', 'rpm_bucket', 'tpm_bucket', 'cooldown_until',
                 'cooldown_stagger_seq', 'consecutive_429')

    def __init__(self):
        self.lock = threading.Lock()
        self.rpm_bucket: Optional[_TokenBucket] = None
        self.tpm_bucket: Optional[_TokenBucket] = None
        self.cooldown_until: float = 0.0
        self.cooldown_stagger_seq: int = 0
        self.consecutive_429: int = 0


def _retry_after_seconds(error: Exception) -> Optional[float]:
    """Parse ``Retry-After`` header from an HTTP error or its wrapped ``.exception``."""
    from agent_cascade.api_router_pkg.router import _retry_after_seconds as _router_retry_after
    return _router_retry_after(error)


class FleetRateLimiter:
    """Process-wide cooperative rate limiter keyed by normalized ``api_base``."""

    def __init__(
        self,
        clock: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float, object, Optional[str]], None]] = None,
    ):
        self._clock: Callable[[], float] = clock or time.monotonic
        self._sleep_fn = sleep_fn or _interruptible_sleep
        self._lock = threading.Lock()
        self._states: Dict[str, _EndpointFleetState] = {}
        self._thread_reservations: Dict[int, FleetReservation] = {}

    def _get_state(self, base_key: str) -> _EndpointFleetState:
        with self._lock:
            state = self._states.get(base_key)
            if state is None:
                state = _EndpointFleetState()
                self._states[base_key] = state
            return state

    def clear(self, api_base: Optional[str] = None) -> None:
        """Clear fleet limiter state for one ``api_base`` (or all bases when None)."""
        with self._lock:
            if api_base is None:
                self._states.clear()
                self._thread_reservations.clear()
            else:
                key = normalize_api_base(api_base)
                self._states.pop(key, None)
                stale_tids = [
                    tid for tid, res in self._thread_reservations.items()
                    if res.base_key == key
                ]
                for tid in stale_tids:
                    del self._thread_reservations[tid]

    def acquire_slot(
        self,
        api_base: str,
        rate_limit_rpm: int = 0,
        rate_limit_tpm: int = 0,
        est_tokens: int = 0,
        pool=None,
        instance_name: Optional[str] = None,
        single_agent: bool = False,
        endpoint_name: str = 'unknown',
    ) -> FleetReservation:
        """Reserve fleet capacity for one attempt on ``api_base`` and wait cooperatively if needed.

        When ``single_agent`` is True (``concurrency_limit in (0, 1)``), shared fleet
        429 cooldown and stagger are bypassed; explicit ``rate_limit_rpm`` /
        ``rate_limit_tpm`` caps still apply if configured.
        """
        base_key = normalize_api_base(api_base)
        rpm = max(0, int(rate_limit_rpm or 0))
        tpm = max(0, int(rate_limit_tpm or 0))
        tokens_cost = max(0, int(est_tokens or 0)) if tpm > 0 else 0

        if single_agent and rpm <= 0 and tpm <= 0:
            return FleetReservation(base_key=base_key)

        state = self._get_state(base_key)
        burst_frac = max(0.0, min(1.0, float(settings.FLEET_RATE_LIMIT_BURST_FRACTION)))
        stagger_step = max(0.0, float(settings.FLEET_RATE_LIMIT_STAGGER_SECONDS))
        max_wait_cap = max(0.0, float(settings.FLEET_RATE_LIMIT_MAX_WAIT_SECONDS))

        rpm_cost = 0.0
        tpm_cost = 0.0
        total_wait = 0.0
        cooldown_wait = 0.0

        with state.lock:
            now = self._clock()

            # Shared reactive 429 cooldown gate (skipped for single-agent endpoints).
            if not single_agent and now < state.cooldown_until:
                stagger = state.cooldown_stagger_seq * stagger_step
                state.cooldown_stagger_seq += 1
                cooldown_wait = (state.cooldown_until - now) + stagger
            elif now >= state.cooldown_until:
                state.cooldown_stagger_seq = 0

            # RPM token bucket.
            rpm_wait = 0.0
            if rpm > 0:
                if state.rpm_bucket is None:
                    state.rpm_bucket = _TokenBucket(rpm, burst_frac, now)
                else:
                    state.rpm_bucket.reconfigure(rpm, burst_frac, now)
                rpm_wait, rpm_cost = state.rpm_bucket.reserve(1.0, now, allow_overdraft_once=False)
            else:
                state.rpm_bucket = None

            # TPM token bucket (pre-throttle by estimated prompt tokens).
            tpm_wait = 0.0
            if tpm > 0:
                if state.tpm_bucket is None:
                    state.tpm_bucket = _TokenBucket(tpm, 1.0, now)
                else:
                    state.tpm_bucket.reconfigure(tpm, 1.0, now)
                if tokens_cost > 0:
                    tpm_wait, tpm_cost = state.tpm_bucket.reserve(
                        float(tokens_cost), now, allow_overdraft_once=True
                    )
            else:
                state.tpm_bucket = None

            total_wait = max(cooldown_wait, rpm_wait, tpm_wait)

            if max_wait_cap > 0.0 and total_wait > max_wait_cap:
                if state.rpm_bucket is not None and rpm_cost > 0.0:
                    state.rpm_bucket.refund(rpm_cost, now)
                if state.tpm_bucket is not None and tpm_cost > 0.0:
                    state.tpm_bucket.refund(tpm_cost, now)
                raise FleetRateLimitWaitExceeded(total_wait, max_wait_cap)

        if total_wait > 0.0:
            logger.debug(
                f"[FleetRateLimiter] Throttling '{endpoint_name}' @ {api_base}: "
                f"waiting {total_wait:.2f}s (cooldown={cooldown_wait:.2f}s, "
                f"rpm_wait={rpm_wait:.2f}s, tpm_wait={tpm_wait:.2f}s)"
            )
            try:
                self._sleep_fn(total_wait, pool, instance_name)
            except AgentTerminatedError:
                with state.lock:
                    refund_now = self._clock()
                    if state.rpm_bucket is not None and rpm_cost > 0.0:
                        state.rpm_bucket.refund(rpm_cost, refund_now)
                    if state.tpm_bucket is not None and tpm_cost > 0.0:
                        state.tpm_bucket.refund(tpm_cost, refund_now)
                raise

        reservation = FleetReservation(
            base_key=base_key,
            rpm_cost=rpm_cost,
            tpm_cost=tpm_cost,
            wait_seconds=total_wait,
        )
        if tpm > 0:
            tid = threading.get_ident()
            with self._lock:
                self._thread_reservations[tid] = reservation
        return reservation

    def notify_rate_limited(
        self,
        api_base: str,
        error: Exception,
        attempt: int = 0,
        single_agent: bool = False,
    ) -> float:
        """Record an HTTP 429 on ``api_base`` and set a shared cooperative cooldown.

        Returns the shared cooldown delay in seconds for the triggering caller, or
        ``0.0`` when ``single_agent`` is True (no-op for concurrency-1 endpoints).
        """
        if single_agent:
            return 0.0

        base_key = normalize_api_base(api_base)
        state = self._get_state(base_key)

        ra = _retry_after_seconds(error)
        base_cd = max(0.0, float(settings.FLEET_429_BASE_COOLDOWN_SECONDS))
        max_cd = max(0.0, float(settings.FLEET_429_MAX_COOLDOWN_SECONDS))
        deadline_cap = max(0.0, float(settings.LLM_CALL_DEADLINE_SECONDS))

        with state.lock:
            now = self._clock()
            state.consecutive_429 += 1
            exp_cd = base_cd * (2 ** min(max(0, attempt), 4)) if base_cd > 0.0 else 0.0
            if exp_cd > 0.0:
                # Full-jitter spread around [0.5 * exp_cd, exp_cd] to avoid synchronized waves.
                jittered = random.uniform(0.5 * exp_cd, exp_cd)
            else:
                jittered = 0.0

            delay = max(ra if ra is not None else 0.0, jittered)
            if max_cd > 0.0:
                delay = min(delay, max_cd)
            if deadline_cap > 0.0:
                delay = min(delay, deadline_cap)

            if delay > 0.0:
                target_until = now + delay
                if target_until > state.cooldown_until:
                    state.cooldown_until = target_until
                    state.cooldown_stagger_seq = 0
                effective_delay = max(0.0, state.cooldown_until - now)
            else:
                effective_delay = 0.0

            if state.rpm_bucket is not None:
                state.rpm_bucket.drain_on_429(now)
            if state.tpm_bucket is not None:
                state.tpm_bucket.drain_on_429(now)

        if effective_delay > 0.0:
            logger.warning(
                f"[FleetRateLimiter] HTTP 429 on {base_key}: shared fleet cooldown "
                f"{effective_delay:.2f}s (Retry-After={ra})"
            )
        return effective_delay

    def notify_success(self, api_base: str) -> None:
        """Reset consecutive 429 counter on successful call."""
        base_key = normalize_api_base(api_base)
        with self._lock:
            state = self._states.get(base_key)
        if state is None:
            return
        with state.lock:
            state.consecutive_429 = 0

    def reconcile_tokens(self, api_base: str, estimated_tokens: int, actual_tokens: int) -> None:
        """Reconcile TPM bucket with actual ``prompt_tokens + completion_tokens``."""
        base_key = normalize_api_base(api_base)
        with self._lock:
            state = self._states.get(base_key)
        if state is None:
            return
        delta = float(actual_tokens - estimated_tokens)
        if delta == 0.0:
            return
        with state.lock:
            if state.tpm_bucket is not None:
                state.tpm_bucket.reconcile(delta, self._clock())

    def reconcile_thread_usage(self, api_base: str, actual_tokens: int) -> None:
        """Reconcile the calling thread's active TPM reservation once when usage arrives."""
        tid = threading.get_ident()
        base_key = normalize_api_base(api_base)
        with self._lock:
            res = self._thread_reservations.get(tid)
            if res is None or res.reconciled or res.base_key != base_key:
                return
            res.reconciled = True
            self._thread_reservations.pop(tid, None)
        self.reconcile_tokens(api_base, int(res.tpm_cost), int(actual_tokens))

    def clear_thread_reservation(self) -> None:
        """Drop any pending thread reservation (e.g. after a failed attempt)."""
        tid = threading.get_ident()
        with self._lock:
            self._thread_reservations.pop(tid, None)
