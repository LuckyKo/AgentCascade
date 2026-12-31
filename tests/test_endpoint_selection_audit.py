"""Regression tests for the endpoint selection / fallback audit (BUG_0772..0776).

These pin the invariants that previous code violated:

- Config load paths prune invalid endpoint IDs and never mark sentinel-only agents
  Tier-3 eligible (BUG_0772).
- Endpoint update/remove clears stale health/Tier-3/committed state, and Tier-3
  requires an exact enabled identity match (base + model + api_key) (BUG_0773).
- The fallback chain appends Tier-4 only when configured and not duplicated, rotates
  non-default tiers before filtering, never promotes Tier-4, and logs Tier-4 identity
  accurately (BUG_0774).
- Preferred endpoints are prepended only when eligible, dedup on normalized identity,
  inject the general token limit, and sync the sticky slot to the actual call endpoint;
  disabled weak/strong endpoints are rejected by tiered routing (BUG_0775).
- Effective concurrency, slot info, and max-token resolution share the same canonical
  chain/cursor/preferred resolver; call settings ignore disabled endpoints (BUG_0776).
"""

import json
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import agent_cascade.api_router_pkg.router as router_mod
from agent_cascade.api_integration_pkg.tokens import _resolve_max_tokens
from agent_cascade.api_router import APIEndpoint
from agent_cascade.api_router_pkg.normalization import normalize_api_base
from agent_cascade.api_router_pkg.router import USE_LAST_ENDPOINT
from agent_cascade.engine.helpers import _inner_loop_endpoint_head
from agent_cascade.llm_router import STRONG, decide


@pytest.fixture(autouse=True)
def _disable_sanity_probe():
    """Fake endpoints are never probed over the network in these tests."""
    orig = router_mod.SANITY_PROBE_ENABLED
    router_mod.SANITY_PROBE_ENABLED = False
    try:
        yield
    finally:
        router_mod.SANITY_PROBE_ENABLED = orig


def _add_ep(router, name, api_base, model='test-model', **kwargs):
    ep = APIEndpoint(
        id=f'ep_{name}',
        name=name,
        api_base=api_base,
        model=model,
        **kwargs,
    )
    return router.add_endpoint(ep)


class _FakeInstance:
    """Minimal sticky-slot instance (sync_sticky_slot contract)."""

    def __init__(self, name='inst1', agent_class='coder'):
        self.instance_name = name
        self.agent_class = agent_class
        self._state_lock = threading.RLock()
        self._slot_key = None
        self._slot_release = None


class _FakePool:
    """Minimal pool exposing get_instance for call_with_fallback / memo lookups."""

    def __init__(self, instances=()):
        self._instances = {i.instance_name: i for i in instances}
        self.terminated_instances = set()
        self.stopped = False

    def get_instance(self, name):
        return self._instances.get(name)


# ============================================================================
# BUG_0772 - priority load pruning + sentinel-only Tier-3 eligibility
# ============================================================================

class TestPriorityLoadValidation:

    def test_from_dict_drops_invalid_ids_and_keeps_sentinel_only_out_of_tier3(self, router, caplog):
        _add_ep(router, 'a', 'http://a-api', model='model-a')
        payload = {
            'endpoints': [router.endpoints['ep_a'].to_dict()],
            'agent_priorities': {
                'coder': ['ep_a', 'ep_deleted'],
                'researcher': ['ep_deleted'],
                'security': [USE_LAST_ENDPOINT],
            },
        }

        with caplog.at_level(logging.WARNING, logger='agent_cascade_logger'):
            router.from_dict(payload)

        assert router.agent_priorities == {
            'coder': ['ep_a'],
            'security': [USE_LAST_ENDPOINT],
        }
        assert router._agent_types_with_priorities == {'coder'}
        warnings = [r.getMessage() for r in caplog.records
                    if r.levelno == logging.WARNING and 'invalid endpoint ID' in r.getMessage()]
        assert warnings, 'dropping invalid priority IDs must be logged'

    def test_load_filters_invalid_ids_and_sentinel_only_tier3(self, router, caplog):
        _add_ep(router, 'a', 'http://a-api', model='model-a')
        raw = {
            'endpoints': [router.endpoints['ep_a'].to_dict()],
            'agent_priorities': {
                'coder': ['ep_a', 'ep_gone'],
                'researcher': ['ep_gone'],
                'security': [USE_LAST_ENDPOINT],
            },
            'agent_types_with_priorities': ['coder', 'researcher', 'security'],
        }
        router._config_path.write_text(json.dumps(raw), encoding='utf-8')

        with caplog.at_level(logging.WARNING, logger='agent_cascade_logger'):
            router._load()

        assert router.agent_priorities == {
            'coder': ['ep_a'],
            'security': [USE_LAST_ENDPOINT],
        }
        assert router._agent_types_with_priorities == {'coder'}
        assert any('invalid endpoint ID' in r.getMessage() for r in caplog.records)


# ============================================================================
# BUG_0773 - endpoint mutations clear stale state; Tier-3 requires full identity
# ============================================================================

class TestEndpointMutationHealthCleanup:

    def _seed_state(self, router, ep_id):
        ep = router.endpoints[ep_id]
        ident = router._endpoint_identity(ep)
        base = ep.api_base
        with router._lock:
            router._endpoint_blacklist[ident] = time.time() + 1000
            router._endpoint_failure_times[ident] = time.time()
            router._endpoint_deterministic_failures[ident] = 2
            router._last_successful_endpoint_cfg = {
                'api_base': base, 'model': ep.model, 'api_key': ep.api_key,
            }
            router._instance_committed_endpoint['inst1'] = ident
            router._instance_held_endpoint['inst1'] = ident
            router._endpoint_call_history[base] = [time.time()]
        key = normalize_api_base(base)
        router._fleet_limiter._get_state(key)
        return ident, key

    def test_update_endpoint_clears_stale_health_and_tier3_state(self, router):
        ep_id = _add_ep(router, 'a', 'http://a-api', model='model-a')
        ident, fleet_key = self._seed_state(router, ep_id)

        assert router.update_endpoint(ep_id, {'model': 'model-b'})

        with router._lock:
            assert ident not in router._endpoint_blacklist
            assert ident not in router._endpoint_failure_times
            assert ident not in router._endpoint_deterministic_failures
            assert router._last_successful_endpoint_cfg is None
            assert 'inst1' not in router._instance_committed_endpoint
            assert 'inst1' not in router._instance_held_endpoint
            assert 'http://a-api' not in router._endpoint_call_history
        assert fleet_key not in router._fleet_limiter._states

    def test_remove_endpoint_clears_stale_health_and_tier3_state(self, router):
        ep_id = _add_ep(router, 'a', 'http://a-api', model='model-a')
        ident, fleet_key = self._seed_state(router, ep_id)

        assert router.remove_endpoint(ep_id)

        with router._lock:
            assert ident not in router._endpoint_blacklist
            assert ident not in router._endpoint_failure_times
            assert ident not in router._endpoint_deterministic_failures
            assert router._last_successful_endpoint_cfg is None
            assert 'inst1' not in router._instance_committed_endpoint
            assert 'inst1' not in router._instance_held_endpoint
        assert fleet_key not in router._fleet_limiter._states

    def test_remove_endpoint_preserves_shared_base_and_sibling_health_state(self, router):
        ep1 = _add_ep(router, 'a1', 'http://shared-api/v1', model='model-a', api_key='k1')
        ep2 = _add_ep(router, 'a2', 'http://shared-api/v1/', model='model-a', api_key='k2')
        ep3 = _add_ep(router, 'b', 'http://shared-api/v1', model='model-b', api_key='k3')
        ident_a, fleet_key = self._seed_state(router, ep1)
        assert ep2 in router.endpoints and ep3 in router.endpoints

        assert router.remove_endpoint(ep1)

        with router._lock:
            assert ident_a in router._endpoint_blacklist
            assert ident_a in router._endpoint_failure_times
            assert ident_a in router._endpoint_deterministic_failures
            assert router._last_successful_endpoint_cfg is not None
            assert router._instance_committed_endpoint.get('inst1') == ident_a
            assert router._instance_held_endpoint.get('inst1') == ident_a
            assert 'http://shared-api/v1' in router._endpoint_call_history
        assert fleet_key in router._fleet_limiter._states

    def test_tier3_rejects_mismatched_model_and_api_key(self, router):
        own_id = _add_ep(router, 'own', 'http://own-api', model='own-model',
                         enabled=False)
        recovery_id = _add_ep(router, 'recovery', 'http://recovery-api',
                              model='recovery-model', api_key='key-good')
        router.set_agent_priorities('coder', [own_id])

        def _bases():
            return [c['api_base'] for c in router.get_endpoint_chain('coder')]

        # Same base but old model -> must not be offered against the edited endpoint.
        with router._lock:
            router._last_successful_endpoint_cfg = {
                'api_base': 'http://recovery-api',
                'model': 'old-model',
                'api_key': 'key-good',
            }
        assert 'http://recovery-api' not in _bases()

        # Same base+model but old api_key -> rejected too.
        with router._lock:
            router._last_successful_endpoint_cfg = {
                'api_base': 'http://recovery-api',
                'model': 'recovery-model',
                'api_key': 'key-stale',
            }
        assert 'http://recovery-api' not in _bases()

        # Exact identity of the enabled endpoint -> Tier-3 allowed.
        assert recovery_id in router.endpoints
        with router._lock:
            router._last_successful_endpoint_cfg = {
                'api_base': 'http://recovery-api',
                'model': 'recovery-model',
                'api_key': 'key-good',
            }
        assert 'http://recovery-api' in _bases()


# ============================================================================
# BUG_0774 - Tier-4 append/dedup, cursor ordering, visibility logging
# ============================================================================

class TestChainBuilderInvariants:

    def test_empty_default_is_not_appended(self, router):
        _add_ep(router, 'a', 'http://a-api', model='model-a')
        router.set_agent_priorities('coder', ['ep_a'])
        router.default_llm_cfg = {}

        chain = router.get_endpoint_chain('coder')
        assert [c['api_base'] for c in chain] == ['http://a-api']

    def test_default_already_in_chain_is_not_duplicated(self, router):
        # Endpoint matches the fixture's global default (default-api / default-model).
        _add_ep(router, 'a', 'http://default-api', model='default-model')
        router.set_agent_priorities('coder', ['ep_a'])

        chain = router.get_endpoint_chain('coder')
        assert len(chain) == 1
        assert chain[0]['api_base'] == 'http://default-api'

    def test_pool_size_empty_default_counts_all_rotating_endpoints(self, router):
        _add_ep(router, 'a', 'http://a-api', model='model-a')
        _add_ep(router, 'b', 'http://b-api', model='model-b')
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])
        router.default_llm_cfg = {}

        chain = router.get_endpoint_chain('coder')
        assert len(chain) == 2
        assert router.get_endpoint_pool_size('inst1', 'coder') == 2

    def test_pool_size_duplicate_default_counts_all_rotating_endpoints(self, router):
        # One rotating endpoint duplicates the fixture's global default
        # (default-api / default-model), so Tier 4 is deduped out of the chain.
        _add_ep(router, 'a', 'http://default-api', model='default-model')
        _add_ep(router, 'b', 'http://b-api', model='model-b')
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        chain = router.get_endpoint_chain('coder')
        assert len(chain) == 2
        assert router.get_endpoint_pool_size('inst1', 'coder') == 2

    def test_pool_size_tier4_appended_excludes_default(self, router):
        _add_ep(router, 'a', 'http://a-api', model='model-a')
        _add_ep(router, 'b', 'http://b-api', model='model-b')
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        chain = router.get_endpoint_chain('coder')
        assert len(chain) == 3
        assert router.get_endpoint_pool_size('inst1', 'coder') == len(chain) - 1

    def test_pool_size_duplicate_default_is_cursor_independent(self, router):
        # Rotating endpoint 0 matches global default, so Tier 4 is deduped out.
        # Advancing the cursor moves that endpoint to chain[-1], which must NOT
        # shrink pool_size from 2 to 1.
        _add_ep(router, 'a', 'http://default-api', model='default-model')
        _add_ep(router, 'b', 'http://b-api', model='model-b')
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        assert router.get_endpoint_pool_size('inst1', 'coder') == 2
        router.advance_instance_endpoint('inst1')
        assert router.get_endpoint_chain('coder', instance_name='inst1')[-1]['api_base'] == 'http://default-api'
        assert router.get_endpoint_pool_size('inst1', 'coder') == 2

    def test_single_tier_cursor_promotes_default_for_failover(self, router):
        _add_ep(router, 'a', 'http://a-api', model='model-a')
        router.set_agent_priorities('coder', ['ep_a'])
        with router._lock:
            router._instance_endpoint_position['inst1'] = 1

        chain = router.get_endpoint_chain('coder', instance_name='inst1')
        assert [c['api_base'] for c in chain] == ['http://default-api', 'http://a-api']

    def test_rotation_happens_before_cooldown_filtering(self, router, monkeypatch):
        monkeypatch.setattr(router_mod, 'ENDPOINT_COOLDOWN_SECONDS', 60)
        a = _add_ep(router, 'a', 'http://a-api', model='model-a')
        _add_ep(router, 'b', 'http://b-api', model='model-b')
        _add_ep(router, 'c', 'http://c-api', model='model-c')
        router.set_agent_priorities('coder', [a, 'ep_b', 'ep_c'])
        with router._lock:
            router._instance_endpoint_position['inst1'] = 1
            router._endpoint_failure_times[router._endpoint_identity(router.endpoints[a])] = time.time()

        chain = router.get_endpoint_chain('coder', instance_name='inst1')
        bases = [c['api_base'] for c in chain]
        assert bases[0] == 'http://b-api', f'cursor target b must stay head after a filtered: {bases}'
        assert 'http://c-api' in bases
        assert 'http://a-api' not in bases

    def test_tier4_visibility_ignores_non_default_single_entry(self, router, caplog):
        """len(chain)==1 with a real endpoint (no global default) must not log Tier-4 use."""
        _add_ep(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a'])
        router.default_llm_cfg = {}

        with caplog.at_level(logging.INFO, logger='agent_cascade_logger'):
            result = router.call_with_fallback('coder', lambda cfg, *a, **k: 'ok')

        assert result == 'ok'
        msgs = [r.getMessage() for r in caplog.records
                if r.levelno == logging.INFO and 'no effective endpoints' in r.getMessage()]
        assert msgs == [], f'no Tier-4 log expected when default is absent/not used: {msgs}'

    def test_probe_failure_logs_global_default_only_when_it_is_remaining(self, router, caplog):
        """After a probe failure with no global default, the remaining non-default entry
        must not be mislabeled as the global default."""
        _add_ep(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        _add_ep(router, 'b', 'http://b-api', model='model-b', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])
        router.default_llm_cfg = {}

        def _fake_probe(cfg):
            base = cfg.get('api_base') or cfg.get('model_server', '')
            return (base != 'http://a-api', False)

        with patch.object(router_mod, 'SANITY_PROBE_ENABLED', True), \
                patch.object(router, '_sanity_probe', side_effect=_fake_probe), \
                caplog.at_level(logging.INFO, logger='agent_cascade_logger'):
            result = router.call_with_fallback('coder', lambda cfg, *a, **k: 'ok-b')

        assert result == 'ok-b'
        msgs = [r.getMessage() for r in caplog.records
                if r.levelno == logging.INFO and 'using global default' in r.getMessage()]
        assert msgs == [], f'misleading global-default log: {msgs}'


# ============================================================================
# BUG_0775 - preferred endpoint guards, llm_router disabled targets, slot sync
# ============================================================================

class TestPreferredEndpointGuards:

    @pytest.mark.parametrize('reason', ['disabled', 'blacklisted', 'cooling'])
    def test_ineligible_preferred_not_prepended(self, router, caplog, monkeypatch, reason):
        monkeypatch.setattr(router_mod, 'ENDPOINT_COOLDOWN_SECONDS', 60)
        pe_id = _add_ep(router, 'pe', 'http://pe-api', model='pe-model', max_retries=0)
        _add_ep(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a'])

        if reason == 'disabled':
            router.update_endpoint(pe_id, {'enabled': False})
        else:
            ident = router._endpoint_identity(router.endpoints[pe_id])
            with router._lock:
                if reason == 'blacklisted':
                    router._endpoint_blacklist[ident] = time.time() + 1000
                else:
                    router._endpoint_failure_times[ident] = time.time()

        called = []

        def call_fn(cfg, *a, **k):
            called.append(cfg['api_base'])
            return 'ok'

        with caplog.at_level(logging.WARNING, logger='agent_cascade_logger'):
            result = router.call_with_fallback(
                'coder', call_fn, preferred_endpoint_id=pe_id)

        assert result == 'ok'
        assert called[0] == 'http://a-api'
        assert 'http://pe-api' not in called
        assert any('not eligible' in r.getMessage() for r in caplog.records)

    def test_preferred_injects_general_token_limit_and_dedups_normalized(self, router):
        router.default_llm_cfg = {
            'api_base': 'http://default-api',
            'model': 'default-model',
            'max_input_tokens': 4096,
        }
        pe_id = _add_ep(router, 'pe', 'http://a-api/v1/', model='model-a',
                        max_retries=0, max_input_tokens=0)
        _add_ep(router, 'a', 'http://a-api/v1', model='model-a', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a'])

        pe_cfg = router.get_preferred_endpoint_cfg(pe_id)
        assert pe_cfg is not None
        assert pe_cfg['max_input_tokens'] == 4096

        # Preferred wins over the endpoint-specific limit only when it has one; the
        # general limit is injected only when the endpoint limit is <= 0.
        router.update_endpoint(pe_id, {'max_input_tokens': 777})
        assert router.get_preferred_endpoint_cfg(pe_id)['max_input_tokens'] == 777

        calls = []

        def call_fn(cfg, *a, **k):
            base = normalize_api_base(cfg.get('api_base') or cfg.get('model_server', ''))
            calls.append(base)
            if base == 'http://a-api/v1':
                raise RuntimeError('preferred/assigned failed')
            return 'ok-default'

        result = router.call_with_fallback(
            'coder', call_fn, preferred_endpoint_id=pe_id)
        assert result == 'ok-default'
        assert calls.count('http://a-api/v1') == 1, \
            f'normalized duplicate must not be tried twice: {calls}'

    def test_inner_loop_head_ignores_disabled_preferred(self, router):
        pe_id = _add_ep(router, 'pe', 'http://pe-api', model='pe-model')
        _add_ep(router, 'a', 'http://a-api', model='model-a')
        router.set_agent_priorities('coder', ['ep_a'])
        router.update_endpoint(pe_id, {'enabled': False})

        label = _inner_loop_endpoint_head(
            router, 'coder', 'inst1', preferred_endpoint_id=pe_id)
        assert label == 'model-a@http://a-api'

    def test_preferred_call_syncs_sticky_slot_to_preferred_pool(self, router):
        _add_ep(router, 'seq', 'http://127.0.0.1:9/v1', model='seq-model',
                concurrency_limit=0, max_retries=0)
        pe_id = _add_ep(router, 'par', 'http://127.0.0.1:10/v1', model='par-model',
                        concurrency_limit=4, max_retries=0)
        router.default_llm_cfg = {}
        router.set_agent_priorities('coder', ['ep_seq'])
        inst = _FakeInstance('inst-pref')
        router._pool = _FakePool([inst])

        try:
            result = router.call_with_fallback(
                'coder', lambda cfg, *a, **k: 'ok',
                preferred_endpoint_id=pe_id,
                agent_instance_name='inst-pref')
            assert result == 'ok'
            assert inst._slot_key == normalize_api_base('http://127.0.0.1:10/v1'), \
                f'sticky slot must follow the preferred endpoint: {inst._slot_key!r}'
        finally:
            if inst._slot_release is not None:
                inst._slot_release()

    def test_unlimited_preferred_call_drops_shared_slot(self, router):
        _add_ep(router, 'seq', 'http://127.0.0.1:9/v1', model='seq-model',
                concurrency_limit=0, max_retries=0)
        pe_id = _add_ep(router, 'unlim', 'http://127.0.0.1:11/v1', model='unlim-model',
                        concurrency_limit=-1, max_retries=0)
        router.default_llm_cfg = {}
        router.set_agent_priorities('coder', ['ep_seq'])
        inst = _FakeInstance('inst-unlim')
        router._pool = _FakePool([inst])
        shared_key = router.scheduler.get_slot_info('http://127.0.0.1:9/v1', 0)['slot_key']

        try:
            router.call_with_fallback(
                'coder', lambda cfg, *a, **k: 'ok',
                agent_instance_name='inst-unlim')
            assert inst._slot_key == shared_key

            result = router.call_with_fallback(
                'coder', lambda cfg, *a, **k: 'ok',
                preferred_endpoint_id=pe_id,
                agent_instance_name='inst-unlim')
            assert result == 'ok'
            assert inst._slot_key is None, \
                f'unlimited preferred call must drop the shared slot: {inst._slot_key!r}'
        finally:
            if inst._slot_release is not None:
                inst._slot_release()

    def test_disabled_weak_endpoint_degrades_to_strong(self):
        ep = SimpleNamespace(enabled=False, vision_enabled=True, max_input_tokens=128000)
        pool = SimpleNamespace(
            settings=SimpleNamespace(
                tiered_routing_enabled=True,
                weak_model='cheap-model',
                strong_model='',
                weak_endpoint_id='ep_weak',
                strong_endpoint_id=None,
                tier_threshold=0.55,
                tier_class_weights='Compressor:0.2,Coder:0.65,Security:0.8',
                effort_level='low',
            ),
            api_router=SimpleNamespace(get_endpoint=lambda eid: ep if eid == 'ep_weak' else None),
        )
        inst = SimpleNamespace(agent_class='Compressor', routed_tier=None,
                               auto_effort_score=None, effort_level_override=None)
        d = decide(inst, [{'role': 'user', 'content': 'hi'}], pool)
        assert d.tier == STRONG
        assert d.reason == 'config_missing'
        assert d.endpoint_id is None

    def test_disabled_strong_endpoint_degrades_to_strong_model_swap(self):
        ep = SimpleNamespace(enabled=False, vision_enabled=True, max_input_tokens=128000)
        pool = SimpleNamespace(
            settings=SimpleNamespace(
                tiered_routing_enabled=True,
                weak_model='cheap-model',
                strong_model='strong-model',
                weak_endpoint_id=None,
                strong_endpoint_id='ep_strong',
                tier_threshold=0.55,
                tier_class_weights='Compressor:0.2,Coder:0.65,Security:0.8',
                effort_level='ultra',
            ),
            api_router=SimpleNamespace(get_endpoint=lambda eid: ep if eid == 'ep_strong' else None),
        )
        inst = SimpleNamespace(agent_class='Security', routed_tier=None,
                               auto_effort_score=None, effort_level_override=None)
        d = decide(inst, [{'role': 'user', 'content': 'x' * 30000}], pool)
        assert d.tier == STRONG
        assert d.endpoint_id is None
        assert d.model_override == 'strong-model'


# ============================================================================
# BUG_0776 - canonical effective concurrency / slot / max-token resolution
# ============================================================================

class TestCanonicalEffectiveResolution:

    def test_cursor_rotation_agrees_across_resolvers(self, router):
        _add_ep(router, 'a', 'http://a-api', model='model-a',
                concurrency_limit=0, max_input_tokens=1000)
        _add_ep(router, 'b', 'http://b-api', model='model-b',
                concurrency_limit=4, max_input_tokens=2000)
        router.default_llm_cfg = {
            'api_base': 'http://default-api',
            'model': 'default-model',
            'max_input_tokens': 3000,
        }
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

        info0 = router.get_effective_slot_info('coder', instance_name='inst1')
        assert info0['concurrency_limit'] == 0
        assert info0['is_sequential'] is True
        assert router.get_effective_concurrency('coder', instance_name='inst1') == 0
        assert router.get_agent_slot_info('coder', instance_name='inst1') == info0
        assert router.get_effective_max_tokens('coder', instance_name='inst1') == 1000

        assert router.advance_instance_endpoint('inst1') == 1
        info1 = router.get_effective_slot_info('coder', instance_name='inst1')
        assert info1['concurrency_limit'] == 4
        assert info1['is_sequential'] is False
        assert info1['slot_key'] == normalize_api_base('http://b-api')
        assert router.get_effective_concurrency('coder', instance_name='inst1') == 4
        assert router.get_agent_slot_info('coder', instance_name='inst1') == info1
        assert router.get_effective_max_tokens('coder', instance_name='inst1') == 2000

    def test_tier3_header_agrees_for_concurrency_and_max_tokens(self, router):
        own_id = _add_ep(router, 'own', 'http://own-api', model='own-model',
                         enabled=False, concurrency_limit=0, max_input_tokens=111)
        _add_ep(router, 'recovery', 'http://recovery-api', model='recovery-model',
                concurrency_limit=4, max_input_tokens=1500)
        router.set_agent_priorities('coder', [own_id])
        with router._lock:
            router._last_successful_endpoint_cfg = {
                'api_base': 'http://recovery-api',
                'model': 'recovery-model',
                'api_key': 'EMPTY',
                'max_input_tokens': 1500,
            }

        info = router.get_effective_slot_info('coder')
        assert info['concurrency_limit'] == 4
        assert info['slot_key'] == normalize_api_base('http://recovery-api')
        assert router.get_effective_concurrency('coder') == 4
        assert router.get_effective_max_tokens('coder') == 1500

    def test_memoized_preferred_endpoint_used_when_instance_supplied(self, router):
        _add_ep(router, 'a', 'http://a-api', model='model-a',
                concurrency_limit=0, max_input_tokens=1000)
        pe_id = _add_ep(router, 'pe', 'http://pe-api', model='pe-model',
                        concurrency_limit=4, max_input_tokens=777)
        router.default_llm_cfg = {
            'api_base': 'http://default-api',
            'model': 'default-model',
            'max_input_tokens': 3000,
        }
        router.set_agent_priorities('coder', ['ep_a'])
        inst = SimpleNamespace(instance_name='inst-pref', agent_class='coder',
                               _preferred_endpoint_id=pe_id)
        router._pool = _FakePool([inst])

        info = router.get_effective_slot_info('coder', instance_name='inst-pref')
        assert info['concurrency_limit'] == 4
        assert info['slot_key'] == normalize_api_base('http://pe-api')
        assert router.get_effective_concurrency('coder', instance_name='inst-pref') == 4
        assert router.get_effective_max_tokens('coder', instance_name='inst-pref') == 777

    def test_call_settings_match_ignores_disabled_endpoint(self, router):
        _add_ep(router, 'disabled', 'http://cfg-api', model='model-cfg',
                enabled=False, max_retries=0)
        _add_ep(router, 'enabled', 'http://cfg-api', model='model-cfg',
                enabled=True, max_retries=2)
        router.default_llm_cfg = {}
        router.set_agent_priorities('coder', ['ep_enabled'])
        attempts = []

        def call_fn(cfg, *a, **k):
            attempts.append(1)
            raise RuntimeError('boom')

        with pytest.raises(RuntimeError):
            router.call_with_fallback('coder', call_fn)

        assert len(attempts) == 3, \
            f'disabled endpoint must not supply max_retries=0; got {len(attempts)} attempts'

    def test_resolve_max_tokens_forwards_instance_and_preferred(self):
        captured = {}

        class _RouterSpy:
            def get_effective_max_tokens(self, agent_class, **kwargs):
                captured['agent_class'] = agent_class
                captured.update(kwargs)
                return 1234

        pool = SimpleNamespace(api_router=_RouterSpy(), templates={})
        inst = SimpleNamespace(agent_class='Coder', instance_name='inst-tok',
                               _preferred_endpoint_id='ep_pref')
        assert _resolve_max_tokens(pool, inst) == 1234
        assert captured == {
            'agent_class': 'coder',
            'instance_name': 'inst-tok',
            'preferred_endpoint_id': 'ep_pref',
        }
