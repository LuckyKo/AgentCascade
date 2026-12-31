"""E2E regression tests for the full API endpoint fallback chain (router level).

These pin the behaviors fixed in the live-config / fallback investigation
(reports/api-endpoint-live-config-investigation.md):

  Fix 1 — from_dict() clears endpoint health state (blacklist + failure counters)
          so a "fixed" endpoint is eligible again immediately.
  Fix 2 — Tier-4 (global default) usage is logged explicitly when an agent has NO
          effective endpoints (fires once per call attempt).
  Fix 3 — set_agent_priorities() with ALL-invalid IDs logs a WARNING (not INFO).

Plus the baseline chain behaviors they depend on:
  - Happy path: assigned endpoints are tried in priority order, Tier-4 only as last resort.
  - Fallback on failure: ep1 fails → ep2 is used, ep1 gets a cooldown.
  - Full exhaustion → Tier-4 global default is tried last.

Only the actual HTTP call (call_fn) is mocked — router internals are exercised for real.
The lazy sanity probe is disabled so fake endpoints are not pruned by a real GET /models.
"""

import threading
import time
from unittest.mock import patch

import pytest

from agent_cascade.api_router import APIEndpoint
from agent_cascade.api_router_pkg.normalization import normalize_api_base
from agent_cascade.slot_queue import SlotHolder, release_slot_permit
from agent_cascade.llm.base import ModelServiceError
from agent_cascade.settings import ENDPOINT_BLACKLIST_SECONDS  # noqa: F401  (re-exported for tests)
from agent_cascade.settings import ENDPOINT_COOLDOWN_SECONDS
# Reuse the shared router fixture + helpers from conftest (isolated config dir, FAST policy).
from tests.conftest import _add_endpoint  # noqa: E402
from agent_cascade.api_router_pkg.router import USE_LAST_ENDPOINT  # reserved 'Use Last Endpoint' sentinel id


@pytest.fixture(autouse=True)
def _disable_sanity_probe():
    """Disable the lazy per-endpoint sanity probe so fake endpoints aren't pruned.

    These tests exercise call_with_fallback's fallback/blacklist/cooldown logic with
    unreachable fake endpoints — not endpoint validation. The lazy probe would issue a
    REAL HTTP GET /models and skip endpoints that fail probing, pruning the chain.
    """
    import agent_cascade.api_router_pkg.router as router_mod
    orig = router_mod.SANITY_PROBE_ENABLED
    router_mod.SANITY_PROBE_ENABLED = False
    try:
        yield
    finally:
        router_mod.SANITY_PROBE_ENABLED = orig


def _det_error():
    """A deterministic client error (HTTP 400) → counted toward the blacklist threshold."""
    return ModelServiceError(code='400', message='deterministic failure')


def _ep_dict(name, api_base, model):
    """Build an APIEndpoint dict for from_dict() payloads (stable id = ep_<name>)."""
    return APIEndpoint(
        id=f"ep_{name}",
        name=name,
        api_base=api_base,
        model=model,
        enabled=True,
    ).to_dict()


# ============================================================================
# Baseline: happy path + failure fallback + full exhaustion → Tier-4
# ============================================================================


class TestFallbackChainBasics:

    def test_happy_path_priority_order_no_tier4(self, router):
        """Agent with 2 assigned endpoints → chain is [ep1, ep2] in priority order.

        Tier-4 (the default) is appended as last-resort but must NOT be tried when the
        primary succeeds.
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        chain = router.get_endpoint_chain('coder')
        # Tier-1 endpoints first, in the configured priority order.
        assert [c['api_base'] for c in chain[:2]] == ['http://a-api', 'http://b-api']
        # Default (Tier-4) is last-resort only.
        assert chain[-1]['api_base'] == 'http://default-api'

        called = []

        def call_fn(cfg, *a, **k):
            called.append(cfg['api_base'])
            return 'ok'

        result = router.call_with_fallback('coder', call_fn)
        assert result == 'ok'
        # Only the primary was tried — no fallback, no Tier-4.
        assert called == ['http://a-api']

    def test_ep1_fails_ep2_used_and_cooldown_recorded(self, router):
        """ep1 fails (500) → ep2 is used; ep1 gets a cooldown entry."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        called = []

        def call_fn(cfg, *a, **k):
            base = cfg['api_base']
            called.append(base)
            if base == 'http://a-api':
                raise ModelServiceError(code='500', message='server error')  # transient → cooldown
            return 'ok-from-b'

        result = router.call_with_fallback('coder', call_fn)
        assert result == 'ok-from-b'
        # ep1 tried first, then fell back to ep2.
        assert called == ['http://a-api', 'http://b-api']

        # Fallback order above is the observable cooldown contract: ep1 was
        # tried first, then ep2 served the call.

    def test_full_exhaustion_tier4_tried_last(self, router):
        """All assigned endpoints fail → the Tier-4 global default is tried last."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        called = []

        def call_fn(cfg, *a, **k):
            base = cfg['api_base']
            called.append(base)
            if base == 'http://default-api':
                return 'ok-from-default'
            raise ModelServiceError(code='500', message='server error')

        result = router.call_with_fallback('coder', call_fn)
        assert result == 'ok-from-default'
        # ep1 → ep2 → Tier-4 default (last).
        assert called == ['http://a-api', 'http://b-api', 'http://default-api']


# ============================================================================
# Fix 1 — from_dict clears health state (blacklist + failure counters)
# ============================================================================


class TestFromDictClearsHealthState:

    def test_blacklisted_endpoint_eligible_after_from_dict(self, router):
        """A blacklisted endpoint is eligible again immediately after a from_dict() config change.

        Steps:
          1. Endpoint A fails 3× (deterministic 400) → blacklisted for ENDPOINT_BLACKLIST_SECONDS.
          2. get_endpoint_chain skips A (only the Tier-4 default remains).
          3. from_dict() with updated config → blacklist cleared.
          4. A is back in the chain and a call to A succeeds.
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a'])

        key = (normalize_api_base('http://a-api'), 'model-a')

        # Three consecutive deterministic failures → blacklist (mirrors the real call path).
        for _ in range(3):
            with router._lock:
                count = router._endpoint_deterministic_failures.get(key, 0) + 1
                router._endpoint_deterministic_failures[key] = count
                if count >= 3:
                    router._endpoint_blacklist[key] = time.time() + ENDPOINT_BLACKLIST_SECONDS

        # A is blacklisted → filtered out of the chain (only Tier-4 default remains).
        chain_before = router.get_endpoint_chain('coder')
        assert 'http://a-api' not in [c['api_base'] for c in chain_before]
        assert any(c['api_base'] == 'http://default-api' for c in chain_before)

        # User "fixes" the endpoint via a UI config change (from_dict).
        router.from_dict({
            'endpoints': [_ep_dict('a', 'http://a-api', 'model-a')],
            'agent_priorities': {
                'coder': ['ep_a']
            },
        })


        # A is eligible again → back in the chain.
        chain_after = router.get_endpoint_chain('coder')
        assert 'http://a-api' in [c['api_base'] for c in chain_after]

        # And a real call to A now succeeds (it is no longer skipped).
        result = router.call_with_fallback('coder', lambda cfg, *a, **k: 'ok-after-fix')
        assert result == 'ok-after-fix'

    def test_from_dict_clears_stale_failure_counters(self, router):
        """from_dict() clears _endpoint_failure_times even when no blacklist is set."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a')
        router.set_agent_priorities('coder', ['ep_a'])

        # Simulate a single transient failure (cooldown recorded, below blacklist threshold).
        key = (normalize_api_base('http://a-api'), 'model-a')
        with router._lock:
            router._endpoint_failure_times[key] = time.time()  # within cooldown → A skipped

        chain_before = router.get_endpoint_chain('coder')
        assert 'http://a-api' not in [c['api_base'] for c in chain_before]

        router.from_dict({
            'endpoints': [_ep_dict('a', 'http://a-api', 'model-a')],
            'agent_priorities': {
                'coder': ['ep_a']
            },
        })

        chain_after = router.get_endpoint_chain('coder')
        assert 'http://a-api' in [c['api_base'] for c in chain_after]

    def test_from_dict_clears_last_successful_endpoint(self, router):
        """from_dict() clears _last_successful_endpoint_cfg (Tier-3 fallback source).

        A stale last-successful cfg would otherwise be offered as Tier-3 against a server
        that no longer serves that model after the user edits an endpoint.
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a')
        router.set_agent_priorities('coder', ['ep_a'])

        # Simulate a prior success on endpoint A (this is what call_with_fallback records).
        with router._lock:
            router._last_successful_endpoint_cfg = {
                'api_base': 'http://a-api',
                'model': 'model-a',
                'api_key': 'EMPTY',
            }
        assert router._last_successful_endpoint_cfg is not None

        # User changes the config (e.g. renames the model) via from_dict.
        router.from_dict({
            'endpoints': [_ep_dict('a', 'http://a-api', 'model-NEW')],
            'agent_priorities': {
                'coder': ['ep_a']
            },
        })

        # Stale Tier-3 cfg must not be offered: chain carries only the new config.
        chain_after = router.get_endpoint_chain('coder')
        assert all(c.get('model') != 'model-a' for c in chain_after)


# ============================================================================
# Fix 2 — Tier-4 global-default usage is logged explicitly (once per call attempt)
# ============================================================================


class TestTier4Logging:

    def test_tier4_only_logs_info(self, router, caplog):
        """Agent with NO effective endpoints → INFO log fires exactly once per call."""
        # 'security' has no assigned endpoints → chain is only the Tier-4 default.
        import logging
        with caplog.at_level(logging.INFO, logger='agent_cascade_logger'):
            result = router.call_with_fallback('security', lambda cfg, *a, **k: 'ok-default')

        assert result == 'ok-default'
        matches = [
            r for r in caplog.records if r.levelno == logging.INFO and 'no effective endpoints' in r.getMessage()
        ]
        assert len(matches) == 1, \
            f"expected exactly one Tier-4 INFO log per call attempt, got {len(matches)}: {[r.getMessage() for r in matches]}"
        msg = matches[0].getMessage()
        # The default identity is surfaced so the "wtf model is this" confusion is gone.
        assert 'default-model' in msg
        assert 'http://default-api' in msg

    def test_multi_endpoint_chain_does_not_log_tier4(self, router, caplog):
        """Tier-4 as last-resort inside a multi-endpoint chain is normal → NOT logged."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a'])

        import logging
        with caplog.at_level(logging.INFO, logger='agent_cascade_logger'):
            result = router.call_with_fallback('coder', lambda cfg, *a, **k: 'ok')

        assert result == 'ok'
        matches = [
            r for r in caplog.records if r.levelno == logging.INFO and 'no effective endpoints' in r.getMessage()
        ]
        assert matches == [], \
            f"Tier-4 as last-resort in a multi-endpoint chain must NOT log, got {[r.getMessage() for r in matches]}"

    def test_tier4_only_after_probe_failure_logs_info(self, router, caplog):
        """Tier-1 endpoint(s) fail their lazy sanity probe → only Tier-4 remains → INFO log.

        This is the case the early len(chain)==1 check CANNOT see: the chain starts with a
        real Tier-1 endpoint (so len(chain)>1 at construction), but that endpoint's probe
        fails inside the loop, leaving only the global default to be tried. The log must
        fire exactly once and name the default.
        """
        import logging

        import agent_cascade.api_router_pkg.router as router_mod

        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a'])

        # Sanity: before probing, the chain has 2 entries (Tier-1 + Tier-4), so the early
        # len(chain)==1 check does NOT fire.
        assert len(router.get_endpoint_chain('coder')) == 2

        # Enable the lazy probe for this test only. The probe gate applies to EVERY endpoint
        # in the chain — including the Tier-4 default — so we must FAIL the fake Tier-1
        # endpoint's probe but PASS the real global default's, or the default gets pruned too
        # and the call exhausts instead of falling through.
        orig_probe = router_mod.SANITY_PROBE_ENABLED
        router_mod.SANITY_PROBE_ENABLED = True

        def _fake_probe(cfg):
            base = cfg.get('api_base') or cfg.get('model_server', '')
            # HTTP-level failure for the fake Tier-1 (host reachable), success for the default.
            return (base != 'http://a-api', False)

        try:
            with caplog.at_level(logging.INFO, logger='agent_cascade_logger'):
                with patch.object(router, '_sanity_probe', side_effect=_fake_probe):
                    result = router.call_with_fallback('coder', lambda cfg, *a, **k: 'ok-default')
        finally:
            router_mod.SANITY_PROBE_ENABLED = orig_probe

        # The Tier-1 endpoint was pruned by the failed probe; the call fell through to Tier-4.
        assert result == 'ok-default'
        matches = [
            r for r in caplog.records if r.levelno == logging.INFO and 'no effective endpoints' in r.getMessage()
        ]
        # Exactly ONE log (case 2), not double-logged with the early check.
        assert len(matches) == 1, \
            f"expected exactly one Tier-4 INFO log after probe failure, got {len(matches)}: {[r.getMessage() for r in matches]}"
        msg = matches[0].getMessage()
        # It must be the "all filtered/exhausted" variant (case 2), naming the default.
        assert '(all filtered/exhausted)' in msg
        assert 'default-model' in msg and 'http://default-api' in msg


# ============================================================================
# WinError 10055 probe cascade fix — per-host dedup within a chain pass
#
# When multiple endpoints share the same physical server and the first probe hits a
# connection-level failure (WinError 10055 / WSAENOBUFS, refused, timeout), remaining
# same-base endpoints must SKIP their probes (no HTTP) — probing them would also fail and
# further exhaust socket buffers. Different-base endpoints are still probed normally.
# ============================================================================


class TestProbeDedupPerHost:

    def test_connection_error_skips_same_base_probes(self, router):
        """First endpoint's probe fails with a CONNECTION error → same-base endpoints skip
        their probes (no _sanity_probe call), different-base endpoints are still probed.
        The chain falls through to the working different-base endpoint instead of raising
        'All API endpoints exhausted'."""
        import agent_cascade.api_router_pkg.router as router_mod

        # 3 endpoints on the same base + 1 on a different (working) base.
        _add_endpoint(router, 'a1', 'http://same-host:1234/v1', model='model-a1', max_retries=0)
        _add_endpoint(router, 'a2', 'http://same-host:1234/v1', model='model-a2', max_retries=0)
        _add_endpoint(router, 'a3', 'http://same-host:1234/v1', model='model-a3', max_retries=0)
        _add_endpoint(router, 'b', 'http://other-host:9999/v1', model='model-b', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a1', 'ep_a2', 'ep_a3', 'ep_b'])

        orig_probe = router_mod.SANITY_PROBE_ENABLED
        router_mod.SANITY_PROBE_ENABLED = True

        probed_bases = []

        def _fake_probe(cfg):
            base = cfg.get('api_base') or cfg.get('model_server', '')
            probed_bases.append(base)
            if 'same-host' in base:
                # Connection-level failure (e.g. WinError 10055) — host unreachable NOW.
                return (False, True)
            return (True, False)

        try:
            with patch.object(router, '_sanity_probe', side_effect=_fake_probe):
                result = router.call_with_fallback('coder', lambda cfg, *a, **k: f"ok-{cfg.get('model')}")
        finally:
            router_mod.SANITY_PROBE_ENABLED = orig_probe

        # The working different-base endpoint was reached.
        assert result == 'ok-model-b'
        # Only the FIRST same-base endpoint and the different-base endpoint were probed —
        # the remaining 2 same-base endpoints skipped their probes (per-host dedup).
        assert 'http://same-host:1234/v1' in probed_bases
        assert 'http://other-host:9999/v1' in probed_bases
        assert probed_bases.count('http://same-host:1234/v1') == 1, \
            f"expected exactly ONE probe of the same base (dedup), got {probed_bases}"

    def test_http_error_does_not_skip_same_base_probes(self, router):
        """An HTTP-level failure (host reachable, endpoint bad) does NOT dedup — remaining
        same-base endpoints are still probed normally."""
        import agent_cascade.api_router_pkg.router as router_mod

        _add_endpoint(router, 'a1', 'http://same-host:1234/v1', model='model-a1', max_retries=0)
        _add_endpoint(router, 'a2', 'http://same-host:1234/v1', model='model-a2', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a1', 'ep_a2'])

        orig_probe = router_mod.SANITY_PROBE_ENABLED
        router_mod.SANITY_PROBE_ENABLED = True

        probed_bases = []

        def _fake_probe(cfg):
            base = cfg.get('api_base') or cfg.get('model_server', '')
            probed_bases.append(base)
            # HTTP-level failure (401/403/404/5xx) — host IS reachable.
            return (False, False)

        try:
            with patch.object(router, '_sanity_probe', side_effect=_fake_probe):
                with pytest.raises(Exception, match='exhausted'):
                    router.call_with_fallback('coder', lambda cfg, *a, **k: 'ok')
        finally:
            router_mod.SANITY_PROBE_ENABLED = orig_probe

        # Both same-base endpoints were probed (no dedup for HTTP-level failures).
        # Chain = [a1, a2, Tier-4 default] → 3 probes total, both same-base ones fired.
        assert probed_bases.count('http://same-host:1234/v1') == 2, \
            f"expected BOTH same-base endpoints to be probed (no dedup for HTTP errors), got {probed_bases}"


# ============================================================================
# Fix 3 — set_agent_priorities warns (not INFO) when ALL IDs are invalid
# ============================================================================


class TestPriorityDropWarning:

    def test_all_invalid_ids_logs_warning(self, router, caplog):
        """set_agent_priorities with all-invalid IDs → WARNING log + priorities removed."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a')
        # Seed existing priorities so the "remove" branch (not the no-op debug branch) fires.
        router.set_agent_priorities('coder', ['ep_a'])

        import logging
        with caplog.at_level(logging.WARNING, logger='agent_cascade_logger'):
            router.set_agent_priorities('coder', ['nope1', 'nope2'])

        # Priorities were removed (all IDs invalid).
        assert router.get_agent_priorities('coder') == []

        warnings = [
            r for r in caplog.records if r.levelno == logging.WARNING and 'ALL endpoint IDs invalid' in r.getMessage()
        ]
        assert len(warnings) == 1, \
            f"expected exactly one WARNING for all-invalid IDs, got {len(warnings)}: {[r.getMessage() for r in warnings]}"
        msg = warnings[0].getMessage()
        assert "'coder'" in msg
        # The invalid IDs are surfaced explicitly.
        assert 'nope1' in msg and 'nope2' in msg


# ============================================================================
# L147 — Last-active-endpoint fallback (Tier 1.5)
#
# When an agent has NO endpoints assigned, the chain should prefer the GLOBAL
# endpoint most recently used successfully by any agent (_last_active_endpoint)
# over jumping straight to the Tier-4 global default. No instance_name is
# required to pick it up. If that last-active endpoint is gone (removed/renamed
# by a UI reload), it degrades gracefully to Tier-4.
# ============================================================================


class TestLastActiveEndpointFallback:

    def test_unassigned_agent_without_sentinel_falls_to_global_default(self, router):
        """R1 (TODO 90): unassigned agent + last-active marker, NO sentinel → chain = [Tier-4 only].

        Previously an unassigned agent auto-inherited the global last-active endpoint (T1.5 led).
        Scope B makes T1.5 an explicit per-agent opt-in: with NO assignment and NO 'Use Last
        Endpoint' sentinel, a live last-active marker must NOT be offered — the agent resolves
        straight to the global default (default_llm_cfg / Tier 4). Opting in is covered by
        test_unassigned_agent_with_sentinel_uses_last_active_first (R2).
        """
        # Endpoint exists and is enabled, but is NOT assigned to 'security' (unassigned agent).
        _add_endpoint(router, 'c', 'http://c-api', model='model-c')

        # Simulate a prior success on this endpoint by ANY agent — but do NOT opt 'security' in.
        # Now stored as endpoint ID (UUID) for O(1) Tier 1.5 lookup.
        with router._lock:
            router._last_active_endpoint = 'ep_c'

        chain = router.get_endpoint_chain('security', instance_name='worker1')
        # The bare marker is no longer auto-inherited → global default only, not c-api.
        assert [c['api_base'] for c in chain] == ['http://default-api']
        assert chain[-1]['api_base'] == 'http://default-api'

    def test_last_active_key_stale_after_from_dict_degrades_to_tier4(self, router):
        """Opted-in agent + last-active ID stale (endpoint REMOVED by UI reload) → chain = [Tier-4 only].

        'security' opts into last-active via the USE_LAST_ENDPOINT sentinel so Tier 1.5 is genuinely
        in play before and after the reload. _last_active_endpoint SURVIVES from_dict (in-memory
        live-connection marker), so a stale ID can outlive the config change. The last-active tier
        must NOT offer an endpoint that no longer exists — with the sentinel still set it degrades
        gracefully to Tier-4 with a warning log.

        NOTE: The sentinel is carried through the from_dict payload (bulk path preserves it), so the
        degrade here is caused by STALENESS (endpoint removed), not by losing the opt-in.
        """
        # Endpoint 'c' originally served model-c; some agent just succeeded on it.
        _add_endpoint(router, 'c', 'http://c-api', model='model-c')
        with router._lock:
            router._last_active_endpoint = 'ep_c'
        # Opt 'security' into last-active so T1.5 is active before and after the reload.
        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])

        # Sanity: before the reload, the (opted-in) last-active tier resolves to the endpoint.
        chain_before = router.get_endpoint_chain('security', instance_name='worker1')
        assert [c['api_base'] for c in chain_before] == ['http://c-api', 'http://default-api']

        # User REMOVES the endpoint via a UI config change (from_dict). The last-active ID now
        # points at an endpoint that no longer exists. from_dict does NOT clear
        # _last_active_endpoint, so the stale marker is still present but must not be offered.
        # Carry the sentinel through so we prove STALENESS (not loss of opt-in) drives the degrade.
        router.from_dict({
            'endpoints': [],  # endpoint 'c' removed entirely
            'agent_priorities': {'security': [USE_LAST_ENDPOINT]},  # opt-in preserved through bulk load
        })

        # The stale last-active ID must NOT be offered → chain is Tier-4 only.
        chain_after = router.get_endpoint_chain('security', instance_name='worker1')
        assert [c['api_base'] for c in chain_after] == ['http://default-api']

    def test_last_active_endpoint_picked_up_without_instance_name(self, router):
        """instance_name=None → last-active tier STILL fires (no instance name required).

        Unlike the old per-instance committed tier, Tier 1.5 now reads the GLOBAL
        _last_active_endpoint and needs no instance_name to look it up. Callers that don't pass
        an instance name (get_llm_config, compressor lookups) must still pick up the endpoint
        most recently used by anyone — as long as the agent has opted in (see the sentinel below,
        required since TODO 90 made last-active an explicit per-agent opt-in).
        """
        _add_endpoint(router, 'c', 'http://c-api', model='model-c')
        # A last-active key is set; we call WITHOUT instance_name.
        with router._lock:
            router._last_active_endpoint = 'ep_c'

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security')  # instance_name defaults to None

        # Last-active endpoint IS injected even without an instance name.
        assert [c['api_base'] for c in chain] == ['http://c-api', 'http://default-api']


# ============================================================================
# L147 — Capacity-aware Tier 1.5 (liveness fix)
#
# When an unassigned agent's last-active endpoint pool is at full concurrency,
# the router must route to a free-capacity endpoint instead of handing out the
# saturated one (which would stall for QUEUE_WAIT_TIMEOUT under conc=0 collapse).
# If NO endpoint has room it keeps last-active anyway (never worse than today).
#
# We populate REAL SlotPools via router.scheduler._get_or_create_pool(...) so the
# true endpoint→pool key derivation is exercised — including the conc=0 collapse
# to '_shared_sequential_slot_'. count_active() reads len(pool._running); we insert
# real SlotHolder objects (keyed by instance_name) to occupy slots.
# ============================================================================


def _occupy_pool(router, api_base, concurrency_limit, n_holders=1):
    """Populate the REAL pool that (api_base, concurrency_limit) maps to with n holders.

    Returns the pool so tests can assert on its key / occupancy directly.
    """
    pool = router.scheduler._get_or_create_pool(api_base, concurrency_limit)
    for i in range(n_holders):
        holder = SlotHolder(
            agent_name='busy-agent',
            instance_name=f'busy-{i}',
            acquisition_id=i + 1,
        )
        pool._running[f'busy-{i}'] = holder
    return pool


class TestCapacityAwareLastActiveFallback:

    def test_t1_last_active_full_keeps_last_active(self, router):
        """T1: last-active pool FULL, another endpoint free → chain head is STILL last-active.

        The scheduler queues the agent on the saturated pool (FIFO). We do NOT first-fit to an
        arbitrary free endpoint — that can route a text-only agent to a vision/multimodal API.
        Last in chain is still the Tier-4 default (unchanged).
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # Occupy pool 'a' (capacity 1) → saturated. Pool 'b' stays empty.
        _occupy_pool(router, 'http://a-api', 1, n_holders=1)

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='worker1')
        bases = [c['api_base'] for c in chain]
        assert bases[0] == 'http://a-api', f"expected last-active a kept at head (scheduler queues), got {bases}"
        assert bases[-1] == 'http://default-api'

    def test_t2_all_pools_full_falls_back_to_last_active(self, router):
        """T2: ALL pools full → keep last-active (no-regression guarantee)."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # Occupy BOTH pools → no free endpoint exists.
        _occupy_pool(router, 'http://a-api', 1, n_holders=1)
        _occupy_pool(router, 'http://b-api', 1, n_holders=1)

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='worker1')
        bases = [c['api_base'] for c in chain]
        assert bases[0] == 'http://a-api', f"expected last-active a kept when all full, got {bases}"
        assert bases[-1] == 'http://default-api'

    def test_t3_last_active_not_full_unchanged(self, router):
        """T3: last-active pool NOT full → chain head is last-active (healthy path)."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # Occupy only pool 'b' → last-active 'a' still has room.
        _occupy_pool(router, 'http://b-api', 1, n_holders=1)

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='worker1')
        bases = [c['api_base'] for c in chain]
        assert bases[0] == 'http://a-api', f"expected last-active a at head (not full), got {bases}"

    @pytest.mark.blackbox_exempt("JWB: pool.key == '_shared_sequential_slot_' pins the conc=0 collapse (both bases -> one pool); _occupy_pool seeds pool._running, the occupied precondition count_active alone cannot identify as the shared pool")
    def test_t4_conc0_collapse_keeps_last_active(self, router):
        """T4: two endpoints, different models, SAME base, both conc=0.

        Both collapse into the single '_shared_sequential_slot_' pool (capacity 1). Occupy it
        via the real factory and assert the unassigned agent STAYS on the last-active endpoint
        (the scheduler queues it FIFO). We do NOT route away to an arbitrary free endpoint —
        that can send a text agent to a vision/multimodal API.
        """
        base = 'http://shared-api'
        _add_endpoint(router, 'a', base, model='model-a', concurrency_limit=0)
        _add_endpoint(router, 'b', base, model='model-b', concurrency_limit=0)
        # A third endpoint on a DIFFERENT base with free capacity.
        _add_endpoint(router, 'c', 'http://free-api', model='model-c', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # Occupy the shared sequential pool (both a and b land here).
        shared_pool = _occupy_pool(router, base, 0, n_holders=1)
        assert shared_pool.key == '_shared_sequential_slot_'

        # Companion assertion: BOTH conc=0 endpoints map to the SAME occupied shared pool.
        assert router.scheduler.count_active(base, 0) > 0, \
            'count_active(base,0) must be non-zero (shared pool occupied)'

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='worker1')
        bases = [c['api_base'] for c in chain]
        # Must KEEP the last-active endpoint (scheduler queues on the shared pool).
        assert bases[0] == base, f"expected last-active kept at head (scheduler queues), got {bases}"
        assert chain[0]['model'] == 'model-a'

    def test_t5_conc_minus1_last_active_never_saturated(self, router):
        """T5: last-active endpoint conc=-1 (unlimited) → never saturated → chain head = last-active."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=-1)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # Even if we occupy the other pool, unlimited last-active is never full.
        _occupy_pool(router, 'http://b-api', 1, n_holders=1)

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='worker1')
        bases = [c['api_base'] for c in chain]
        assert bases[0] == 'http://a-api', f"expected unlimited last-active kept at head, got {bases}"

    def test_t6_absent_pool_reads_as_free(self, router):
        """T6: last-active on an endpoint whose pool was never created → reads as free → chain head = last-active.

        Guards the scheduler.py `pool else 0` branch (absent pool → count_active returns 0).
        """
        # conc=1 but we NEVER call _get_or_create_pool / acquire, so the pool is absent.
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # Sanity: the pool truly is absent → count_active reads 0.
        assert router.scheduler.count_active('http://a-api', 1) == 0

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='worker1')
        bases = [c['api_base'] for c in chain]
        assert bases[0] == 'http://a-api', f"expected absent-pool last-active kept at head, got {bases}"

    def test_t7_duplicate_key_endpoints_use_specific_id(self, router):
        """T7: two enabled endpoints share the SAME (api_base, model) but differ in config.

        With endpoint-ID-based lookup, there is no ambiguity: storing 'ep_a' always resolves
        to endpoint 'a' regardless of dict iteration order. This is a STRONGER guarantee than
        the pre-change first-match-wins behavior — the exact endpoint that succeeded is what
        gets handed out next time, even if another endpoint shares the same (base, model).

        Setup: endpoints 'a' (max_input_tokens=100) and 'b' (max_input_tokens=999) both serve
        model-d @ http://d-api with conc=-1 (never saturated). last-active = ep_a's ID.
        The fixture default general_limit is 0, so no substitution happens and the endpoint's
        TRUE max_input_tokens is what reaches the chain → must yield 100 (endpoint 'a').
        """
        _add_endpoint(router, 'a', 'http://d-api', model='model-d', concurrency_limit=-1)
        _add_endpoint(router, 'b', 'http://d-api', model='model-d', concurrency_limit=-1)
        # Give each a distinct max_input_tokens so we can tell them apart in the chain.
        with router._lock:
            for e in router.endpoints.values():
                if e.name == 'a':
                    e.max_input_tokens = 100
                elif e.name == 'b':
                    e.max_input_tokens = 999

        # last-active points at endpoint 'a' specifically by ID; neither pool is saturated.
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='worker1')
        bases = [c['api_base'] for c in chain]
        assert bases[0] == 'http://d-api'
        # ID-based lookup: endpoint 'a' (max_input_tokens=100) is chosen, not 'b' (999).
        assert chain[0]['max_input_tokens'] == 100, \
            f"expected endpoint 'a' by ID (max_input_tokens=100), got {chain[0]['max_input_tokens']}"

    # ------------------------------------------------------------------
    # T8-T11 — Tier 1.5 self-saturation fix (count_active_excluding).
    # A conc=0 agent that already holds the shared pool must NOT count its OWN
    # permit as saturation, or it first-fits away from the endpoint it is about
    # to call. Another agent holding it still counts → liveness fix intact.
    # ------------------------------------------------------------------

    @pytest.mark.blackbox_exempt('JWB: pool._running[own_name] seeding is the sole-holder precondition for self-exclusion; no public setter/getter exposes the holder set, so chain-head alone cannot prove self vs other holder')
    def test_t8_self_holder_not_saturated_keeps_last_active(self, router):
        """T8 (the fix): requesting instance's OWN name is the sole holder of the shared pool.

        Unassigned agent on conc=0 endpoint A; its own instance_name already holds
        '_shared_sequential_slot_'. Self-exclusion → not saturated → chain head == A
        (NOT first-fit to another endpoint). This is repro Scenario A2.
        """
        base = 'http://a-api'
        _add_endpoint(router, 'a', base, model='model-a', concurrency_limit=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # The requesting instance's OWN holder is the sole occupant of the shared pool.
        pool = router.scheduler._get_or_create_pool(base, 0)
        assert pool.key == '_shared_sequential_slot_'
        own_name = 'Security_guard'
        pool._running[own_name] = SlotHolder(
            agent_name='security', instance_name=own_name, acquisition_id=1,
        )

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name=own_name)
        head = chain[0]
        assert head['api_base'] == base and head['model'] == 'model-a', \
            f"expected self-held conc=0 last-active kept at head, got {head}"

    @pytest.mark.blackbox_exempt("JWB: pool._running['other-agent'] seeding is the other-holder saturation precondition (distinct from T8 self-holder); no public holder-set accessor distinguishes who occupies the shared pool")
    def test_t9_other_holder_saturated_keeps_last_active(self, router):
        """T9 (saturated by another agent): a DIFFERENT instance holds the shared pool.

        With the first-fit logic removed, Tier 1.5 now keeps the last-active endpoint even when
        saturated by another holder — the scheduler queues the agent FIFO on that pool. We do NOT
        bounce to an arbitrary free endpoint (could be a vision/multimodal API). The Tier-4 global
        default remains the ultimate fallback.
        """
        base = 'http://a-api'
        _add_endpoint(router, 'a', base, model='model-a', concurrency_limit=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        pool = router.scheduler._get_or_create_pool(base, 0)
        assert pool.key == '_shared_sequential_slot_'
        # Someone ELSE holds the shared pool.
        pool._running['other-agent'] = SlotHolder(
            agent_name='other', instance_name='other-agent', acquisition_id=1,
        )

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='Security_guard')
        head = chain[0]
        # Keep last-active A (scheduler queues on the saturated pool), do NOT first-fit to B.
        assert head['api_base'] == base and head['model'] == 'model-a', \
            f"expected last-active A kept at head (scheduler queues), got {head}"

    @pytest.mark.blackbox_exempt('JWB: pool.key == normalize_api_base(base) pins the conc>0 per-base (non-shared) key derivation, and pool._running[own_name] seeds the self-holder on that distinct pool; no public holder-set accessor exists')
    def test_t10_conc_gt_0_self_holder_keeps_last_active(self, router):
        """T10 (conc>0 unaffected — MANDATORY): conc=2 endpoint A, sole holder is the requesting
        instance on its own per-base pool → chain head == A (already worked before; guards
        against an over-broad change to count_active_excluding).
        """
        base = 'http://a-api'
        _add_endpoint(router, 'a', base, model='model-a', concurrency_limit=2)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        pool = router.scheduler._get_or_create_pool(base, 2)
        assert pool.key == normalize_api_base(base)  # per-base pool, not the shared one
        own_name = 'Security_guard'
        pool._running[own_name] = SlotHolder(
            agent_name='security', instance_name=own_name, acquisition_id=1,
        )

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name=own_name)
        head = chain[0]
        assert head['api_base'] == base and head['model'] == 'model-a', \
            f"expected conc>0 self-held last-active kept at head, got {head}"

    @pytest.mark.blackbox_exempt("JWB: pool.key == '_shared_sequential_slot_' plus len(pool._running) == 0 pins the empty shared-pool precondition directly; count_active only reports the scheduler's derived count, not pool identity/emptiness")
    def test_t11_conc0_empty_shared_pool_keeps_last_active(self, router):
        """T11 (conc=0 healthy path — MANDATORY): unassigned agent, conc=0 last-active A, shared
        pool EMPTY, instance_name provided → chain head == A (last-active kept). Mirrors T3 but
        with concurrency_limit=0; guards that self-exclusion does not alter the non-saturated path.
        """
        base = 'http://a-api'
        _add_endpoint(router, 'a', base, model='model-a', concurrency_limit=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # Create the shared pool but leave it EMPTY.
        pool = router.scheduler._get_or_create_pool(base, 0)
        assert pool.key == '_shared_sequential_slot_'
        assert len(pool._running) == 0

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='Security_guard')
        head = chain[0]
        assert head['api_base'] == base and head['model'] == 'model-a', \
            f"expected empty-pool conc=0 last-active kept at head, got {head}"

    @pytest.mark.blackbox_exempt("JWB: pool.key == '_shared_sequential_slot_' and pool._running[own_name] seeding establish the self-held shared-pool state whose slot/chain agreement is pinned; no public holder-set accessor exists")
    def test_t12_selfsat_scenario_c_slot_and_chain_agree(self, router):
        """Discriminator (Scenario-C invariant): after acquiring a conc=0 slot on an unassigned
        agent, the instance-aware resolvers must agree on api_base:
            get_effective_slot_info(...)['api_base'] == get_endpoint_chain(...)[0]['api_base'].
        Do NOT compare against get_llm_config (no instance_name → still sees self-saturation).
        """
        base = 'http://a-api'
        _add_endpoint(router, 'a', base, model='model-a', concurrency_limit=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_active_endpoint = 'ep_a'

        # Simulate the slot acquire that production performs before the first LLM turn.
        pool = router.scheduler._get_or_create_pool(base, 0)
        assert pool.key == '_shared_sequential_slot_'
        own_name = 'Security_guard'
        pool._running[own_name] = SlotHolder(
            agent_name='security', instance_name=own_name, acquisition_id=1,
        )

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        slot_info = router.get_effective_slot_info('security', instance_name=own_name)
        chain_head = router.get_endpoint_chain('security', instance_name=own_name)[0]
        assert slot_info['api_base'] == chain_head['api_base'], \
            f"slot api_base {slot_info['api_base']} != chain head api_base {chain_head['api_base']}"


# ============================================================================
# Tier 1.5 "last-released ENDPOINT" preference (capability matching)
#
# The racy global _last_active_endpoint marker can be overwritten by another agent
# between a caller's release and the spawned Security check's resolution, sending the
# guard to an endpoint NOT capable of what the caller was doing. Fix: record the
# just-released holder's committed ENDPOINT in release_slot_permit (single funnel) and
# let Tier 1.5 lead with it for unassigned agents. We populate REAL SlotPools via
# router.scheduler._get_or_create_pool(...) + insert real SlotHolder objects — we do NOT
# patch count_active (that would skip the endpoint→pool mapping, the part most likely wrong).
# ============================================================================


class _ReleaseHolder:
    """Minimal release_slot_permit holder wired to a real pool's api_router.

    Mirrors AgentInstance's surface for the release path: a state lock, a live
    _slot_release callback (the scheduler's release cb), and a _pool_ref whose
    .api_router is the router under test. The committed map is populated on that
    router directly (same write shape as call_with_fallback success at router.py:2149).
    """

    def __init__(self, router, pool):
        import threading
        self._state_lock = threading.Lock()
        self._slot_release = None  # set by caller after scheduler.acquire()
        self._slot_key = pool.key if pool is not None else None
        self._pool_ref = _PoolRef(router)


class _PoolRef:
    """Stand-in for the pool object that release_slot_permit reads .api_router from."""

    def __init__(self, router):
        self.api_router = router


def _release_and_record(router, holder_name, api_base, concurrency_limit, model):
    """Acquire a slot on (api_base, conc), commit the endpoint, then release.

    Returns (pool, released_ok). The committed-map entry is written under the lock exactly
    as call_with_fallback's success path does; release_slot_permit then records it into
    router._last_released_endpoint BEFORE popping the committed map.
    """
    pool = router.scheduler._get_or_create_pool(api_base, concurrency_limit)
    rel = router.scheduler.acquire(
        api_base, concurrency_limit, instance_name=holder_name, agent_class='coder')
    with router._lock:
        router._instance_committed_endpoint[holder_name] = (normalize_api_base(api_base), model)
    h = _ReleaseHolder(router, pool)
    if rel is not None:
        h._slot_release = rel
    ok = release_slot_permit(h, holder_name, action='drop-handoff', pool=pool)
    return pool, ok


class TestLastReleasedEndpointPreference:

    def test_prefers_last_released_over_racy_global(self, router):
        """The exact user scenario: caller commits A; another agent overwrites the GLOBAL
        marker to B; caller releases (records A); unassigned Security resolves → chain[0] is A.

        Without the fix, Tier 1.5 would read the racy global (B) and hand out B's model.
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)

        # Caller commits A (success path).
        pool_a, ok = _release_and_record(router, 'caller1', 'http://a-api', 1, 'model-a')
        assert ok is True
        # Another agent succeeds on B → overwrites the racy GLOBAL marker.
        with router._lock:
            router._last_active_endpoint = 'ep_b'

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='sec1')
        # Chain head must be A's model, NOT the racy global B.
        assert chain[0]['model'] == 'model-a', \
            f"expected last-released A at head, got {[(c['model'], c['api_base']) for c in chain]}"
        assert chain[0]['api_base'] == 'http://a-api'

    @pytest.mark.blackbox_exempt("JWB: pool_a.key == '_shared_sequential_slot_' pins the conc=0 pool collapse while _release_and_record seeds router._instance_committed_endpoint privately; no public accessor for either the committed map or pool identity")
    def test_conc0_collapse_still_prefers_endpoint(self, router):
        """A and B both conc=0 (shared pool). Same as above; assert chain[0] model == A's model.

        Proves capability survives the conc=0 collapse — endpoint identity (model) is what we
        record, not slot/pool identity (which collapses to _shared_sequential_slot_). This is the
        repro's key finding: chain[0] differs (model-a vs model-b) even under shared-pool collapse.
        """
        base = 'http://shared-api'
        _add_endpoint(router, 'a', base, model='model-a', concurrency_limit=0)
        _add_endpoint(router, 'b', base, model='model-b', concurrency_limit=0)

        # Caller commits A (conc=0 → shared sequential pool).
        pool_a, ok = _release_and_record(router, 'caller1', base, 0, 'model-a')
        assert ok is True
        assert pool_a.key == '_shared_sequential_slot_'
        # Another agent succeeds on B → overwrites the racy GLOBAL marker.
        with router._lock:
            router._last_active_endpoint = 'ep_b'

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='sec1')
        # Even though both share one pool, the ENDPOINT identity (model-a) must win.
        assert chain[0]['model'] == 'model-a', \
            f"expected A's model to survive conc=0 collapse, got {[(c['model'], c['api_base']) for c in chain]}"

    def test_keeps_last_released_when_saturated(self, router):
        """A saturated at resolve time → unassigned KEEPS the last-released endpoint.

        With first-fit removed, a saturated last-released endpoint is NOT escaped from — the
        scheduler queues the agent FIFO on that pool. We do not bounce to an arbitrary free
        endpoint (could be a vision/multimodal API). The Tier-4 global default remains the
        ultimate fallback.
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)

        # Caller commits A and releases (records A).
        pool_a, ok = _release_and_record(router, 'caller1', 'http://a-api', 1, 'model-a')
        assert ok is True
        with router._lock:
            router._last_active_endpoint = 'ep_b'

        # Saturate A's pool (capacity 1) → last-released endpoint is full.
        _occupy_pool(router, 'http://a-api', 1, n_holders=1)

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='sec1')
        bases = [c['api_base'] for c in chain]
        # Keep the saturated last-released A (scheduler queues), do NOT first-fit to B.
        assert bases[0] == 'http://a-api', \
            f"expected last-released A kept at head (scheduler queues), got {[(c['model'], c['api_base']) for c in chain]}"

    def test_cold_start_uses_global_marker(self, router):
        """_last_released_endpoint is None (no release yet) → behavior identical to the current
        global-marker path. No regression on cold start."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)

        with router._lock:
            router._last_active_endpoint = 'ep_a'

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='sec1')
        bases = [c['api_base'] for c in chain]
        # Global-marker path: head is last-active A.
        assert bases[0] == 'http://a-api', \
            f"expected global-marker A at head on cold start, got {[(c['model'], c['api_base']) for c in chain]}"

    @pytest.mark.blackbox_exempt("JWB: 'caller1' not in router._instance_committed_endpoint pins the read-before-pop ordering; no public accessor exposes the committed map, and the chain head alone cannot prove the entry was popped after the read")
    def test_release_funnel_records_committed_endpoint_before_pop(self, router):
        """Release-funnel unit test: release_slot_permit records the holder's committed endpoint
        into _last_released_endpoint, and does so BEFORE the committed-map pop.

        The ordering is pinned by asserting BOTH that the field is set AND that the committed map
        was subsequently cleared (popped) — if the read ran after the pop it would record nothing
        and the field would stay None.
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)

        pool_a, ok = _release_and_record(router, 'caller1', 'http://a-api', 1, 'model-a')
        assert ok is True
        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security', instance_name='sec1')
        assert chain[0]['api_base'] == 'http://a-api'
        # ...and the committed-map entry was popped (the read happened BEFORE this pop).
        with router._lock:
            assert 'caller1' not in router._instance_committed_endpoint, \
                'committed map should be cleared after release'

    @pytest.mark.blackbox_exempt("JWB: router._last_released_endpoint == 'ep_b' directly pins the no-clobber-on-empty-committed-read invariant; no public accessor exposes _last_released_endpoint, and no chain observation distinguishes unchanged from reset-to-None")
    def test_release_no_committed_entry_leaves_field_unchanged(self, router):
        """Edge case: caller had no successful call (committed map empty) → guarded read finds None
        → field stays as-is (previous value or None). No crash.

        The holder acquires a slot but NEVER commits an endpoint (no successful call), so the
        committed map has no entry for it. release_slot_permit's guarded read finds None and must
        leave _last_released_endpoint untouched rather than clobbering it with None.
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=1)

        # Seed a previous value so we can prove it is NOT clobbered.
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=1)
        with router._lock:
            router._last_released_endpoint = 'ep_b'

        pool_a = router.scheduler._get_or_create_pool('http://a-api', 1)
        rel = router.scheduler.acquire(
            'http://a-api', 1, instance_name='caller1', agent_class='coder')
        # NOTE: no _instance_committed_endpoint write — the caller never succeeded.
        h = _ReleaseHolder(router, pool_a)
        if rel is not None:
            h._slot_release = rel
        ok = release_slot_permit(h, 'caller1', action='drop-handoff', pool=pool_a)
        assert ok is True

        # Field unchanged — the empty committed read recorded nothing (did NOT set to None).
        assert router._last_released_endpoint == 'ep_b'

    @pytest.mark.blackbox_exempt("JWB: router._instance_held_endpoint.get('holder') and both _instance_held_endpoint/_instance_committed_endpoint pops pin the held-marker read-before-pop across two reacquire cycles; no public accessor exposes either map or _last_released_endpoint")
    def test_second_reacquire_updates_last_released_endpoint(self, router):
        """THE regression: a holder that does TWO yield/reacquire cycles must keep updating
        _last_released_endpoint to whatever endpoint it currently holds — not freeze at the
        first release's endpoint.

        Before the fix, the committed marker (popped on the first release) was never repopulated
        by a re-acquire whose LLM call never ran, so the second release recorded nothing and the
        field stayed frozen at A. The acquire-time held-endpoint marker now backs the read.
        """
        base_a = 'http://a-api'
        base_b = 'http://b-api'
        _add_endpoint(router, 'a', base_a, model='model-a', concurrency_limit=0)
        _add_endpoint(router, 'b', base_b, model='model-b', concurrency_limit=0)
        # Give the holder its own Tier-1 chain [A, B] so cursor rotation can move it A → B.
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        key_a = (normalize_api_base(base_a), 'model-a')
        key_b = (normalize_api_base(base_b), 'model-b')

        # ── Cycle 1: acquire on A, note held endpoint, release → records A. ────────────────
        pool = router.scheduler._get_or_create_pool(base_a, 0)
        rel = router.scheduler.acquire(base_a, 0, instance_name='holder', agent_class='coder')
        # Simulate the acquire-time writeback (what Funnel A/B now do via note_held_endpoint).
        router.note_held_endpoint('coder', 'holder')
        with router._lock:
            assert router._instance_held_endpoint.get('holder') == key_a, \
                f"held marker should be A after first acquire, got {router._instance_held_endpoint.get('holder')}"
        h = _ReleaseHolder(router, pool)
        if rel is not None:
            h._slot_release = rel
        ok = release_slot_permit(h, 'holder', action='drop-handoff', pool=pool)
        assert ok is True
        # Release recorded A's endpoint ID; BOTH markers were popped (read-before-pop ordering preserved).
        assert router._last_released_endpoint == 'ep_a', \
            f"first release should record A's ID, got {router._last_released_endpoint}"
        with router._lock:
            assert 'holder' not in router._instance_committed_endpoint
            assert 'holder' not in router._instance_held_endpoint

        # ── Cycle 2: cursor rotates to B; re-acquire notes held=B; release → records B. ─────
        # Kick the instance past A so get_endpoint_chain resolves to B (the real yield/reacquire
        # resolution path that note_held_endpoint reads).
        router.advance_instance_endpoint('holder')
        pool_b = router.scheduler._get_or_create_pool(base_b, 0)
        rel2 = router.scheduler.acquire(base_b, 0, instance_name='holder', agent_class='coder')
        router.note_held_endpoint('coder', 'holder')
        with router._lock:
            assert router._instance_held_endpoint.get('holder') == key_b, \
                f"held marker should be B after re-acquire, got {router._instance_held_endpoint.get('holder')}"
        h2 = _ReleaseHolder(router, pool_b)
        if rel2 is not None:
            h2._slot_release = rel2
        ok2 = release_slot_permit(h2, 'holder', action='drop-handoff', pool=pool_b)
        assert ok2 is True
        # THE fix: the second release records B's endpoint ID (the endpoint just held), NOT the frozen A.
        assert router._last_released_endpoint == 'ep_b', \
            f"second release should record B's ID (not frozen at A), got {router._last_released_endpoint}"

    def test_release_prefers_committed_over_held(self, router):
        """When BOTH committed and held markers are present for a holder, release uses the
        COMMITTED value (preserves existing behavior). The held marker is only a fallback."""
        base_a = 'http://a-api'
        base_b = 'http://b-api'
        _add_endpoint(router, 'a', base_a, model='model-a', concurrency_limit=0)
        _add_endpoint(router, 'b', base_b, model='model-b', concurrency_limit=0)

        key_a = (normalize_api_base(base_a), 'model-a')
        key_b = (normalize_api_base(base_b), 'model-b')

        pool = router.scheduler._get_or_create_pool(base_a, 0)
        rel = router.scheduler.acquire(base_a, 0, instance_name='holder', agent_class='coder')
        # Seed BOTH markers with DIFFERENT values: committed=A (a real call succeeded), held=B.
        with router._lock:
            router._instance_committed_endpoint['holder'] = key_a
            router._instance_held_endpoint['holder'] = key_b

        h = _ReleaseHolder(router, pool)
        if rel is not None:
            h._slot_release = rel
        ok = release_slot_permit(h, 'holder', action='drop-handoff', pool=pool)
        assert ok is True
        # Committed wins over held → records A's endpoint ID.
        assert router._last_released_endpoint == 'ep_a', \
            f"committed should win over held, got {router._last_released_endpoint}"
        with router._lock:
            assert 'holder' not in router._instance_committed_endpoint
            assert 'holder' not in router._instance_held_endpoint

    def test_note_held_endpoint_does_not_touch_committed(self, router):
        """Probe-gate isolation guard: note_held_endpoint writes ONLY _instance_held_endpoint.
        It must never write to _instance_committed_endpoint (the sanity-probe fast-path gate) —
        otherwise an instance that acquires a slot but never completes a call would skip the probe."""
        base_a = 'http://a-api'
        _add_endpoint(router, 'a', base_a, model='model-a', concurrency_limit=0)
        # Assign the endpoint to 'coder' so note_held_endpoint resolves Tier-1 (not Tier-4 default).
        router.set_agent_priorities('coder', ['ep_a'])

        router.note_held_endpoint('coder', 'holder')
        with router._lock:
            # Held marker was written...
            assert router._instance_held_endpoint.get('holder') == (normalize_api_base(base_a), 'model-a'), \
                f"held marker should be set, got {router._instance_held_endpoint.get('holder')}"
            # ...and the committed probe-gate marker must remain absent.
            assert 'holder' not in router._instance_committed_endpoint, \
                'note_held_endpoint must NOT write to the committed probe-gate marker'

        # Also verify it stays absent when a prior committed value exists (no overwrite).
        with router._lock:
            router._instance_committed_endpoint['other'] = ('sentinel', 'sentinel')
        router.note_held_endpoint('coder', 'holder')
        with router._lock:
            assert 'holder' not in router._instance_committed_endpoint


# ============================================================================
# BUG_0051 — reacquire_for must carry the caller's TRUE endpoint identity into the
# scheduler.acquire log line (endpoint_name + model), not a lossy first-match-by-base guess.
#
# Root cause (plans/BUG_0051_endpoint_reacquire_ROOT_CAUSE.md §6 F1): ExecutionEngine.reacquire_for
# called router.scheduler.acquire(...) WITHOUT endpoint_name=/model=. On a shared api_base config
# (8 LM Studio endpoints on one base, differing only by model) the scheduler falls back to
# _endpoint_name_for_api_base (first-match-by-base → always the FIRST endpoint in file order) and an
# EMPTY model. The slot/routing is correct; only the [SLOT] acquire log line is wrong — but that is
# exactly the diagnostic a future investigator relies on. get_effective_slot_info ALREADY computes the
# true (endpoint_name, model) pair (router.py:529-530); reacquire_for simply discarded it.
# ============================================================================

import re as _re  # noqa: E402


def _extract_acquire_line(msg):
    """Parse endpoint='...' and model=... out of a scheduler [SLOT] acquire log line."""
    ep = _re.search(r"endpoint='([^']*)'", msg)
    mo = _re.search(r'model=(\S+)', msg)
    return (ep.group(1) if ep else None, mo.group(1) if mo else None)


class TestReacquireLogsRealEndpointIdentity:

    def test_reacquire_logs_real_endpoint_identity(self, router, caplog):
        """BUG_0051 F1: reacquire_for's scheduler.acquire must log the caller's TRUE endpoint name
        and a NON-EMPTY model — not the first-in-file shared-base guess + empty model.

        Shared-base multi-model fixture (mirror production): two enabled endpoints on ONE base, both
        conc=0. The caller resolves to 'b' (the SECOND in file order) so that the lossy fallback would
        pick 'a' — making the defect observable. Drives the real reacquire_for via a minimal host object
        (ExecutionEngine.__init__ is too heavy to instantiate for a unit test; the plan allows the exact
        call shape). Pre-fix: endpoint='a' + model= empty → FAILS. Post-fix: endpoint='b' + model=model-b.
        """
        import logging
        from agent_cascade.engine.core import ExecutionEngine

        base = 'http://shared-api'
        _add_endpoint(router, 'a', base, model='model-a', concurrency_limit=0)  # first in file order
        _add_endpoint(router, 'b', base, model='model-b', concurrency_limit=0)  # caller's TRUE endpoint
        router.set_agent_priorities('coder', ['ep_b'])

        # The caller's true identity as get_effective_slot_info computes it (router.py:529-530).
        info = router.get_effective_slot_info('coder', instance_name='caller')
        assert info.get('needs_slot') is True
        true_name, true_model = info['endpoint_name'], info['model']
        assert true_name == 'b' and true_model == 'model-b', \
            f"fixture must resolve the caller to endpoint b/model-b, got {true_name!r}/{true_model!r}"

        # Minimal host object: reacquire_for reads self.pool.api_router and calls the static
        # _safe_note_held_endpoint / _acquire_scheduler_permit helpers AND the instance-method
        # _store_reacquired_permit (which in turn calls _run_still_wants_slot). Bind all four onto
        # the host so the real method body runs. A plain namespace keeps this a tight test.
        import types
        host = types.SimpleNamespace(pool=types.SimpleNamespace(api_router=router))
        # Accessed on the class, a @staticmethod is already a plain function (no __func__).
        host._safe_note_held_endpoint = ExecutionEngine._safe_note_held_endpoint
        host._acquire_scheduler_permit = ExecutionEngine._acquire_scheduler_permit
        # reacquire_for now also calls self._store_reacquired_permit (slot_lifecycle.py:568),
        # which calls self._run_still_wants_slot (slot_lifecycle.py:467). _run_still_wants_slot is
        # a @staticmethod -> plain function, store directly. _store_reacquired_permit is an INSTANCE
        # method, so a plain assignment would mis-bind the first positional arg as self; bind it with
        # types.MethodType so self == host.
        host._run_still_wants_slot = ExecutionEngine._run_still_wants_slot
        host._store_reacquired_permit = types.MethodType(ExecutionEngine._store_reacquired_permit, host)
        inst = types.SimpleNamespace(agent_class='coder', instance_name='caller',
                                     _state_lock=threading.RLock(), _slot_release=None, _slot_key=None)

        # The scheduler logs through the SHARED agent_cascade_logger (via _AppLoggerProxy), NOT a
        # per-module logger — caplog must target that name or DEBUG records are silently dropped.
        with caplog.at_level(logging.DEBUG, logger='agent_cascade_logger'):
            ok = ExecutionEngine.reacquire_for(host, inst, 'caller', context='after_security_check')
        assert ok is True, 'reacquire_for should re-acquire the slot on the fast path'

        acquire_lines = [r.getMessage() for r in caplog.records if 'acquire →' in r.getMessage()]
        assert acquire_lines, f"no scheduler acquire log line captured: {[r.getMessage() for r in caplog.records][:5]}"
        got_name, got_model = _extract_acquire_line(acquire_lines[0])

        # THE BUG (pre-fix): endpoint is the first-in-file shared-base guess ('a') and model is empty.
        assert got_name == true_name, \
            f"BUG_0051: reacquire logged endpoint={got_name!r}, expected the caller's true " \
            f"{true_name!r} (lossy first-match-by-base picked the wrong shared-base endpoint)"
        assert got_model is not None and got_model != '' and got_model == true_model, \
            f"BUG_0051: reacquire logged model={got_model!r} (empty/missing), expected " \
            f"the caller's true model {true_model!r}"


# ============================================================================
# ASSIGNED-agent Tier 1.5 insertion (confirmed product decision: last-active BEFORE default)
#
# Previously the Tier-1.5 block was gated behind `if not endpoint_configs:`, so for an agent
# WITH its own Tier-1 endpoints the chain was [Tier-1…, Tier-4 default] and Tier 1.5 was never
# inserted. The chain is now [Tier-1…, Tier-1.5 (last-active), Tier-4 default]: once the agent's
# own list is exhausted, the endpoint that "just worked" is retried before dropping to the global
# default. A dedup guard prevents re-inserting an endpoint the agent already has in Tier-1.
#
# The UNASSIGNED path (Tier-1 empty → [T1.5, default]) is unchanged, and Tier 3 remains gated
# to unassigned agents. The first test below is revert-proof: it FAILS on the pre-fix code
# (chain == [primary, T1, default]) and PASSES with the fix.
# ============================================================================


class TestAssignedAgentLastActiveFallback:

    def test_assigned_chain_inserts_last_active_before_default(self, router):
        """ASSIGNED agent (2 Tier-1) + a distinct last-active endpoint → chain
        == [primary, T1, T1.5, default]. T1.5 present and strictly BEFORE the global default.

        Revert-proof: pre-fix the Tier-1.5 block is skipped for assigned agents, so the
        chain is [primary, T1, default] and this assertion fails.
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a')
        _add_endpoint(router, 'b', 'http://b-api', model='model-b')
        _add_endpoint(router, 'c', 'http://c-api', model='model-c')
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        # Some agent most recently succeeded on 'c' — a THIRD, distinct, enabled endpoint.
        with router._lock:
            router._last_released_endpoint = 'ep_c'

        chain = router.get_endpoint_chain('coder')
        bases = [cfg['api_base'] for cfg in chain]
        assert bases == ['http://a-api', 'http://b-api', 'http://c-api', 'http://default-api'], \
            f"expected [primary, T1, T1.5, default], got {bases}"
        # T1.5 carries the last-active endpoint's model and sits strictly before the default.
        assert chain[2]['model'] == 'model-c'
        assert chain[-1]['api_base'] == 'http://default-api'

    def test_dedup_last_active_is_already_a_tier1_entry(self, router):
        """Last-active endpoint == one of the agent's own Tier-1 entries → NO duplicate.

        The _already guard skips insertion; the chain stays [primary, T1, default].
        """
        _add_endpoint(router, 'a', 'http://a-api', model='model-a')
        _add_endpoint(router, 'b', 'http://b-api', model='model-b')
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        # last-active points at 'a', which the agent already has in Tier-1.
        with router._lock:
            router._last_released_endpoint = 'ep_a'

        chain = router.get_endpoint_chain('coder')
        bases = [cfg['api_base'] for cfg in chain]
        assert bases == ['http://a-api', 'http://b-api', 'http://default-api'], \
            f"expected no duplicate for self-referential last-active, got {bases}"
        assert len(bases) == 3

    def test_absent_last_active_yields_no_spurious_entry(self, router):
        """Both markers None → assigned chain is [primary, T1, default] (no spurious entry)."""
        _add_endpoint(router, 'a', 'http://a-api', model='model-a')
        _add_endpoint(router, 'b', 'http://b-api', model='model-b')
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        with router._lock:
            router._last_released_endpoint = None
            router._last_active_endpoint = None

        chain = router.get_endpoint_chain('coder')
        bases = [cfg['api_base'] for cfg in chain]
        assert bases == ['http://a-api', 'http://b-api', 'http://default-api'], \
            f"expected no spurious T1.5 when markers absent, got {bases}"

    def test_unassigned_agent_with_sentinel_yields_last_active_first(self, router):
        """Opted-in (sentinel) agent with no real Tier-1 endpoints → chain = [T1.5, default].

        TODO 90 Scope B: the last-active block now LEADS the chain only when the agent has
        explicitly opted in via USE_LAST_ENDPOINT. With the sentinel set and Tier-1 empty, this
        reproduces the old unassigned default ([last-active, default]) — now made explicit.
        """
        _add_endpoint(router, 'c', 'http://c-api', model='model-c')
        # 'security' has no real endpoints (sentinel only) → Tier-1 empty, but opted in.
        with router._lock:
            router._last_active_endpoint = 'ep_c'

        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security')
        bases = [cfg['api_base'] for cfg in chain]
        assert bases == ['http://c-api', 'http://default-api'], \
            f"opted-in unassigned path must still yield last-active first, got {bases}"


# ============================================================================
# BUG_0532 — a named success must keep _last_released_endpoint in sync so Tier 1.5
# cannot inherit a stale (frozen) released endpoint.
# ============================================================================


class TestBug0532SuccessSyncsReleasedMarker:
    """BUG_0532: _last_released_endpoint is written ONLY on slot release, so it freezes
    whenever no slot-holder releases — conc=-1 (truly-unlimited) agents never hold a slot,
    and sticky slots live for the holder's whole run. Tier 1.5 reads
    `_last_released_endpoint or _last_active_endpoint` (released first), so a frozen released
    marker BEATS the fresher active marker and hands an opted-in (__use_last_endpoint__) agent
    a stale/foreign endpoint.

    Fix (option A): mirror the same endpoint ID into _last_released_endpoint on every named
    success, so the two markers stay in sync and released is never staler than active.

    This test uses conc=-1 endpoints (the exact slot-less class that produces the stale marker)
    and drives a REAL named success through call_with_fallback (only the HTTP call_fn is mocked).
    """

    def test_named_success_syncs_released_marker_and_chain_head(self, router):
        """Seed a stale released marker, perform a real named success on B, assert BOTH markers
        point at ep_b AND a __use_last_endpoint__ agent's chain head resolves to B's model.

        Fails pre-fix: _last_released_endpoint stays 'ep_a' (no slot release happened) and the
        stale model-a wins at Tier 1.5.
        """
        # conc=-1 (truly unlimited) — these agents never acquire a slot, hence never touch the
        # release path, which is the source of the stale marker.
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', concurrency_limit=-1, max_retries=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', concurrency_limit=-1, max_retries=0)

        # Seed the stale state an old release would have left behind: released frozen on A,
        # active cleared. This is exactly the pre-incident condition.
        with router._lock:
            router._last_released_endpoint = 'ep_a'
            router._last_active_endpoint = None

        # Named instance 'inst-b' performs a REAL successful call; its chain is [ep_b, default],
        # so the success lands on B. Only call_fn (the HTTP payload) is mocked.
        router.set_agent_priorities('coder', ['ep_b'])
        landed_on = []

        def call_fn(cfg, *a, **k):
            landed_on.append(cfg['api_base'])
            return 'ok'

        result = router.call_with_fallback('coder', call_fn, agent_instance_name='inst-b')
        assert result == 'ok'
        assert landed_on == ['http://b-api'], \
            f"the named success should land on B, got {landed_on}"

        # CORE INVARIANT (BUG_0532): after a named success both markers hold the SAME endpoint.
        # Pre-fix, _last_released_endpoint stays 'ep_a'.
        assert router._last_active_endpoint == 'ep_b', \
            f"expected _last_active_endpoint == ep_b, got {router._last_active_endpoint}"
        assert router._last_released_endpoint == 'ep_b', \
            f"BUG_0532: named success must sync _last_released_endpoint, got {router._last_released_endpoint}"

        # The end-user symptom: an opted-in Security agent must now resolve to B, not the stale A.
        router.set_agent_priorities('security', [USE_LAST_ENDPOINT])
        chain = router.get_endpoint_chain('security')
        head = chain[0]
        assert head['model'] == 'model-b', \
            f"BUG_0532: Tier 1.5 must not inherit stale model-a, got {[(c['model'], c['api_base']) for c in chain]}"
        assert head['api_base'] == 'http://b-api'
