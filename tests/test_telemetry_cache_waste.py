"""Cache-waste diagnosis telemetry (borrow-audit #7).

Covers the per-instance prev-snapshot miss detector added to TelemetryCollector:
  * the missed-token formula  ``missed = min(prev_prompt, cur_prompt) - cached``
  * the STICKY reported_cache guard that keeps a never-reports-cache provider
    (e.g. a backend that omits cached_tokens) from being miscounted as waste,
  * the noise-floor threshold,
  * the root-cause tags (cold_start / model_change / other),
  * the compression reset (post-compression smaller prompt must NOT count),
  * session + per-config waste totals,
  * the optional $-cost gated on MODEL_PRICING.

Mirrors the fixture + call style of tests/test_telemetry.py.
"""

import pytest

import agent_cascade.telemetry as telemetry_module
from agent_cascade.telemetry import TelemetryCollector


@pytest.fixture
def collector(tmp_path):
    """A fresh TelemetryCollector writing into an isolated temp dir."""
    return TelemetryCollector(log_dir=str(tmp_path), instance_id='cache_waste_test')


def _classify(collector, inst, prompt, cached, model='m'):
    """Drive one classified LLM call (start → usage → end) on ``collector``."""
    collector.record_llm_call_start(inst, model=model)
    collector.record_token_usage(inst, prompt_tokens=prompt, completion_tokens=1,
                                  details={'cached_tokens': cached})
    collector.record_llm_call_end(inst)


def _wasted_events(collector):
    return [e for e in collector.events
            if e.get('type') == 'llm_call' and 'waste_root_cause' in e]


class TestCacheWasteDetection:

    # 1. first call (no prev) → cold_start waste (the full uncached re-prefill).
    def test_first_call_is_cold_start_waste(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=0)
        s = collector.get_session_summary()
        assert s['llm_wasted_tokens'] == 5000
        assert s['llm_waste_count'] == 1
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'cold_start'
        assert evs[0]['wasted_tokens'] == 5000

    # 2. hit (high cached) → low missed (below noise floor, not counted).
    def test_high_cache_hit_is_below_noise_floor(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=4000)  # baseline, reported_cache True
        _classify(collector, 'inst', prompt=5000, cached=4500)  # missed = 500 < 1024 → not counted
        s = collector.get_session_summary()
        assert s['llm_waste_count'] == 0
        assert s['llm_wasted_tokens'] == 0

    # 3. total miss (prev reported cache, cached=0) → counted.
    def test_total_miss_after_reporting_baseline_is_counted(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=4000)  # reported_cache becomes True
        _classify(collector, 'inst', prompt=5000, cached=0)     # missed = 5000 > 1024 → counted
        s = collector.get_session_summary()
        assert s['llm_waste_count'] == 1
        assert s['llm_wasted_tokens'] == 5000
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['wasted_tokens'] == 5000

    # 4. provider never reports (prev cached=0, cur cached=0) → differential NOT counted.
    #    Sticky reported_cache rule: a backend that omits cached_tokens entirely
    #    must never be blamed for "wasting" its (never-claimed) cache on a
    #    differential miss. (The first call is still a counted cold_start — a
    #    genuine first prefill — so expect exactly 1 event here, BUG_0281.)
    def test_never_reporting_provider_differential_is_not_counted(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=0)  # cold_start → counted (5000)
        _classify(collector, 'inst', prompt=5000, cached=0)  # sticky guard excludes → no 2nd waste
        s = collector.get_session_summary()
        assert s['llm_waste_count'] == 1  # only the cold_start
        assert s['llm_wasted_tokens'] == 5000

    # 5. missed <= noise floor → not counted (boundary is strictly >).
    def test_miss_at_noise_floor_is_not_counted(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=4000)
        # missed = 5000 - 3976 = 1024, exactly the floor → not > floor → not counted.
        _classify(collector, 'inst', prompt=5000, cached=3976)
        s = collector.get_session_summary()
        assert s['llm_waste_count'] == 0

    # 6. model change → root_cause='model_change'.
    def test_model_change_tags_root_cause(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=4000, model='A')
        _classify(collector, 'inst', prompt=5000, cached=0, model='B')
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'model_change'

    # 7. same model, large idle gap, prev reported, cached=0 → root_cause='other'.
    #    (The no-signal 'idle_ttl' eviction heuristic was retired — idle time is not an
    #    eviction signal; llama.cpp has no wall-clock KV eviction.)
    def test_large_idle_gap_same_model_tags_other(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=4000, model='A')
        # Push prev timestamp back by >5 min to re-create the old "idle_ttl" scenario.
        collector._cache_scan_state['inst']['prev_ts_ms'] -= (300_000 + 1000)
        _classify(collector, 'inst', prompt=5000, cached=0, model='A')
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'other'   # was 'idle_ttl'
        assert evs[0]['idle_ms'] > 300_000             # idle_ms measurement preserved

    def test_idle_ttl_root_cause_is_never_emitted(self, collector):
        # Drive a mix of calls including a large-idle same-model miss.
        _classify(collector, 'inst', prompt=5000, cached=4000, model='A')
        collector._cache_scan_state['inst']['prev_ts_ms'] -= (300_000 + 1000)
        _classify(collector, 'inst', prompt=5000, cached=0, model='A')
        assert all(e.get('waste_root_cause') != 'idle_ttl' for e in _wasted_events(collector))

    # 8. same model, idle<=TTL, cached=0, prev reported → root_cause='other'.
    def test_same_model_active_cache_miss_tags_other(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=4000, model='A')
        _classify(collector, 'inst', prompt=5000, cached=0, model='A')
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'other'

    # 9. compression resets prev → post-compression smaller prompt NOT counted
    #    (the qwen3.8-flash Compressor 0%-hit scenario).
    def test_compression_resets_baseline(self, collector):
        _classify(collector, 'inst', prompt=5000, cached=4000)
        # Without the reset, this smaller cached=0 prompt would count as
        # min(5000,3000)-0 = 3000 tokens of waste.
        collector.record_compression('inst', fraction=0.5, tokens_before=5000, tokens_after=3000)
        _classify(collector, 'inst', prompt=3000, cached=0)
        s = collector.get_session_summary()
        assert s['llm_waste_count'] == 0
        assert s['llm_wasted_tokens'] == 0

    # 10. session + per-config counters accumulate.
    def test_session_and_per_config_counters_accumulate(self, collector):
        fp = TelemetryCollector.fingerprint_config(model='m')
        # Open a turn (creates the config row and lets record_llm_call_start
        # snapshot the fingerprint) but do NOT end it before the calls, so each
        # call attributes to the fp.
        collector.record_turn_start('inst', config_fingerprint=fp,
                                    config_description={'model': 'm'})
        _classify(collector, 'inst', prompt=5000, cached=4000)  # baseline, no waste
        _classify(collector, 'inst', prompt=5000, cached=0)     # +5000
        _classify(collector, 'inst', prompt=5000, cached=0)     # +5000
        s = collector.get_session_summary()
        assert s['llm_waste_count'] == 2
        assert s['llm_wasted_tokens'] == 10000

        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert cfgs[fp]['waste_count'] == 2
        assert cfgs[fp]['wasted_tokens'] == 10000
        # Existing hit/miss fields must still reconcile (no regression).
        assert cfgs[fp]['cache_hits'] == 1
        assert cfgs[fp]['cache_misses'] == 2

    # 10b. BUG_0273 Option A: cache counters follow the resolved endpoint.
    def test_cache_counters_follow_endpoint_not_model_fp(self, collector):
        """With a resolved endpoint threaded, cache hits/misses land in the endpoint
        key; the model-only fp row aggregates that endpoint's buckets (BUG_0338
        bridge) so its CACHE column reflects the model's real cache behavior."""
        fp = TelemetryCollector.fingerprint_config(model='m')
        collector.record_turn_start('inst', config_fingerprint=fp,
                                    config_description={'model': 'm'})
        ck = TelemetryCollector.cache_attribution_key('http://last/v1', 'm')
        for cached in (10000, 0):  # 1 hit + 1 miss, both resolved to the endpoint
            collector.record_llm_call_start('inst', model='m', cache_key=ck)
            collector.record_token_usage('inst', prompt_tokens=10000,
                                         completion_tokens=1,
                                         details={'cached_tokens': cached})
            collector.record_llm_call_end('inst')
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        attrib = {r['cache_key']: r for r in collector.get_cache_attribution()}
        # BUG_0338 bridge: the model row now sums its per-endpoint buckets, so it
        # reflects the resolved endpoint's real cache behavior (1 hit + 1 miss).
        assert cfgs[fp]['cache_hits'] == 1
        assert cfgs[fp]['cache_misses'] == 1
        # The resolved endpoint's own bucket carries the split (authoritative view).
        assert attrib[ck]['cache_hits'] == 1
        assert attrib[ck]['cache_misses'] == 1

    # 10c. BUG_0338 bridge: the model row sums ALL of its per-endpoint buckets.
    def test_model_row_aggregates_all_endpoint_buckets(self, collector):
        """A model served from two endpoints: the A/B row's cache column must equal
        the sum of BOTH endpoint buckets (not just one, and not 0/0)."""
        fp = TelemetryCollector.fingerprint_config(model='m')
        collector.record_turn_start('inst', config_fingerprint=fp,
                                    config_description={'model': 'm'})
        ck_a = TelemetryCollector.cache_attribution_key('http://a/v1', 'm')
        ck_b = TelemetryCollector.cache_attribution_key('http://b/v1', 'm')
        # 2 hits on endpoint A, 1 hit + 1 miss on endpoint B.
        for ck, cached in ((ck_a, 10000), (ck_a, 10000), (ck_b, 10000), (ck_b, 0)):
            collector.record_llm_call_start('inst', model='m', cache_key=ck)
            collector.record_token_usage('inst', prompt_tokens=10000,
                                         completion_tokens=1,
                                         details={'cached_tokens': cached})
            collector.record_llm_call_end('inst')
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        # Bridged: 3 hits + 1 miss across both endpoints.
        assert cfgs[fp]['cache_hits'] == 3
        assert cfgs[fp]['cache_misses'] == 1
        # Hit ratio reconciles with the session-level formula.
        assert cfgs[fp]['cache_hit_ratio'] == round(3 / 4, 3)

    # 10d. BUG_0338 bridge: a cold-start call (no cache_key, no cached tokens) is a
    # miss on the model-only fallback bucket → the bridged row shows 0 hits / 1 miss.
    def test_model_row_cold_start_is_a_miss(self, collector):
        """An LLM call with no resolved endpoint (no cache_key) and no cached tokens
        classifies as a miss on the model-only fallback bucket; the bridged A/B row
        reflects it (0 hits / 1 miss), not a fabricated 0/0."""
        fp = TelemetryCollector.fingerprint_config(model='m')
        collector.record_turn_start('inst', config_fingerprint=fp,
                                    config_description={'model': 'm'})
        collector.record_llm_call_start('inst', model='m')  # no cache_key → fallback bucket
        collector.record_token_usage('inst', prompt_tokens=100, completion_tokens=1)
        collector.record_llm_call_end('inst')
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert cfgs[fp]['cache_hits'] == 0
        assert cfgs[fp]['cache_misses'] == 1
        assert cfgs[fp]['cache_hit_ratio'] == 0.0

    # 11. optional cost: with pricing dict → computed; without → absent.
    def test_optional_cost_gated_on_pricing(self, collector, monkeypatch):
        monkeypatch.setattr(
            telemetry_module, 'MODEL_PRICING',
            {'m': {'input_per_m': 3.0, 'cache_read_per_m': 0.3}},
        )
        _classify(collector, 'inst', prompt=5000, cached=4000)
        _classify(collector, 'inst', prompt=5000, cached=0)  # missed=5000 → cost=5000*2.7/1e6
        s = collector.get_session_summary()
        assert 'llm_wasted_cost' in s
        assert s['llm_wasted_cost'] == round(5000 * (3.0 - 0.3) / 1e6, 6)

    # 11b. without pricing the cost key is absent (token waste is the default).
    def test_cost_absent_without_pricing(self, collector, monkeypatch):
        monkeypatch.setattr(telemetry_module, 'MODEL_PRICING', {})
        _classify(collector, 'inst', prompt=5000, cached=4000)
        _classify(collector, 'inst', prompt=5000, cached=0)
        s = collector.get_session_summary()
        assert 'llm_wasted_cost' not in s
        # Token waste is still measured provider-agnostically.
        assert s['llm_wasted_tokens'] == 5000
        assert s['llm_waste_count'] == 1


class TestDetectCacheWastePure:
    """The detector is pure and total — verify it in isolation."""

    def test_cold_start_when_no_prev(self):
        # A first call (no baseline) is a cold start — the full uncached re-prefill
        # is counted (BUG_0281).
        r = TelemetryCollector.detect_cache_waste(None, 5000, 0, 'm', 1000.0)
        assert r == {'missed': 5000, 'root_cause': 'cold_start', 'idle_ms': 0.0}

    def test_post_compression_marker_is_not_waste(self):
        # A post-compression fresh baseline is NOT waste (the re-prefill is a
        # necessary consequence of the compression, BUG_0281).
        prev = {'prev_prompt_tokens': 0, 'prev_ts_ms': 0, 'prev_model': '',
                'reported_cache': False, 'post_compression': True}
        assert TelemetryCollector.detect_cache_waste(prev, 3000, 0, 'm', 1000.0) is None

    def test_none_when_no_prompt(self):
        prev = {'prev_prompt_tokens': 5000, 'prev_ts_ms': 0, 'prev_model': 'm',
                'reported_cache': True}
        assert TelemetryCollector.detect_cache_waste(prev, 0, 0, 'm', 100.0) is None

    def test_bad_input_degrades_to_none(self):
        # Must never raise on malformed values (mirrors classify_cache_hit).
        assert TelemetryCollector.detect_cache_waste('junk', 'junk', 'junk', None, 'x') is None


class TestLlmCallEventCarriesCacheStatus:
    """Producer side of dna_cohort.cache_hit_ratio: the persisted llm_call event
    must carry cache_status (hit/miss) so the cohort pooler can measure cache
    discipline. Drives the REAL record_token_usage -> record_llm_call_end path
    (not an injected value), which is the only way to prove the producer works."""

    def test_hit_and_miss_persisted_and_not_reported_when_unclassified(self, collector):
        _classify(collector, 'hit_inst', prompt=5000, cached=4000)   # hit (>=5% floor)
        _classify(collector, 'miss_inst', prompt=5000, cached=0)     # miss (no cache share)
        # Unclassified: start -> end with NO usage -> never cache-classified.
        collector.record_llm_call_start('raw_inst', model='m')
        collector.record_llm_call_end('raw_inst')
        by_inst = {e['instance']: e for e in collector.events
                   if e.get('type') == 'llm_call'}
        assert by_inst['hit_inst']['cache_status'] == 'hit'
        assert by_inst['miss_inst']['cache_status'] == 'miss'
        # BUG_0527: unclassified call now carries an explicit 'not_reported' marker
        # so JSONL consumers can distinguish "engine didn't report usage" from
        # "genuinely 0 cached" (pre-feature records still have no key).
        assert by_inst['raw_inst']['cache_status'] == 'not_reported'
