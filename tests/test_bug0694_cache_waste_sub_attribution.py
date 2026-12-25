"""BUG_0694 — Sub-attribution of the cache-waste ``other`` bucket.

Covers the pure additive telemetry added to split the honest "unknown gap"
``root_cause='other'`` into ``conv0_drift`` / ``tool_schema_drift`` /
``history_growth`` using content hashes of ``conversation[0]`` and the
tool-schema block:

  * the hash helper (determinism + dict key-order invariance + absent inputs),
  * each sub-cause fires on a hash-only change,
  * a missing hash on either side keeps the legacy ``'other'``,
  * ``model_change`` beats any drift, ``cold_start`` is unchanged,
  * the end-to-end wiring through ``record_llm_call_start`` → the persisted
    ``waste_root_cause`` field, including default-off (no hashes → ``'other'``).

Mirrors the fixture + call style of tests/test_telemetry_cache_waste.py.
"""

import pytest

from agent_cascade.llm.schema import SYSTEM, Message
from agent_cascade.telemetry import TelemetryCollector, compute_prefix_hashes


# ── Hash helper (pure) ────────────────────────────────────────────────────────

class TestComputePrefixHashes:

    def test_returns_two_hex_digests_for_real_inputs(self):
        msg = Message(role=SYSTEM, content='You are helpful.')
        funcs = [{'name': 'shell', 'parameters': {'type': 'object'}}]
        conv0, tool = compute_prefix_hashes(msg, funcs)
        assert conv0 is not None and tool is not None
        # 64-hex sha256
        assert len(conv0) == 64 and all(c in '0123456789abcdef' for c in conv0)
        assert len(tool) == 64 and all(c in '0123456789abcdef' for c in tool)

    def test_deterministic_across_repeated_calls(self):
        msg = Message(role=SYSTEM, content='stable prefix')
        funcs = [{'name': 'a', 'description': 'd'}, {'name': 'b'}]
        assert compute_prefix_hashes(msg, funcs) == compute_prefix_hashes(msg, funcs)

    def test_stable_under_dict_key_order_variation(self):
        funcs_a = [{'name': 'shell', 'parameters': {'x': 1, 'y': 2}}]
        funcs_b = [{'parameters': {'y': 2, 'x': 1}, 'name': 'shell'}]  # keys reordered
        assert compute_prefix_hashes(None, funcs_a)[1] == compute_prefix_hashes(None, funcs_b)[1]

    def test_absent_inputs_yield_none(self):
        # No first message and no tool block → both None (legacy callers stay off).
        assert compute_prefix_hashes(None, None) == (None, None)
        assert compute_prefix_hashes(None, []) == (None, None)
        # Message present but tools empty → conv0 hash, tool None.
        conv0, tool = compute_prefix_hashes(Message(role=SYSTEM, content='x'), [])
        assert conv0 is not None and tool is None

    def test_content_change_changes_hash(self):
        funcs = [{'name': 'a', 'parameters': {'k': 'v1'}}]
        h1 = compute_prefix_hashes(None, funcs)[1]
        h2 = compute_prefix_hashes(None, [{'name': 'a', 'parameters': {'k': 'v2'}}])[1]
        assert h1 != h2


# ── detect_cache_waste sub-classifier (pure staticmethod) ─────────────────────

def _prev(conv0='c0', tool='t1', model='m', prompt=5000, reported=True):
    """A populated prev snapshot carrying both prefix hashes."""
    return {
        'prev_prompt_tokens': prompt,
        'prev_ts_ms': 0,
        'prev_model': model,
        'reported_cache': reported,
        'conv0_hash': conv0,
        'tool_schema_hash': tool,
    }


class TestDetectCacheWasteSubAttribution:

    def test_conv0_change_tags_conv0_drift(self):
        # conversation[0] hash differs, tool hash stable → conv0_drift (wins over tool).
        r = TelemetryCollector.detect_cache_waste(
            _prev(), 5000, 0, 'm', 100.0, conv0_hash='c0_new', tool_schema_hash='t1')
        assert r['root_cause'] == 'conv0_drift'

    def test_tool_change_tags_tool_schema_drift(self):
        # conv0 hash stable, tool hash differs → tool_schema_drift.
        r = TelemetryCollector.detect_cache_waste(
            _prev(), 5000, 0, 'm', 100.0, conv0_hash='c0', tool_schema_hash='t1_new')
        assert r['root_cause'] == 'tool_schema_drift'

    def test_prefix_stable_still_busted_is_history_growth(self):
        # Both hashes unchanged but a real bust happened → history_growth.
        r = TelemetryCollector.detect_cache_waste(
            _prev(), 5000, 0, 'm', 100.0, conv0_hash='c0', tool_schema_hash='t1')
        assert r['root_cause'] == 'history_growth'

    def test_conv0_drift_beats_tool_drift(self):
        # Both changed → conv0_drift (priority order in the classifier).
        r = TelemetryCollector.detect_cache_waste(
            _prev(), 5000, 0, 'm', 100.0, conv0_hash='c0_new', tool_schema_hash='t1_new')
        assert r['root_cause'] == 'conv0_drift'

    @pytest.mark.parametrize('cur_conv0,cur_tool', [
        ('', 't1'),        # current conv0 missing
        ('c0', ''),        # current tool missing
    ])
    def test_current_missing_hash_falls_back_to_other(self, cur_conv0, cur_tool):
        r = TelemetryCollector.detect_cache_waste(
            _prev(), 5000, 0, 'm', 100.0, conv0_hash=cur_conv0, tool_schema_hash=cur_tool)
        assert r['root_cause'] == 'other'

    @pytest.mark.parametrize('prev_conv0,prev_tool', [
        ('', 't1'),        # prev conv0 missing
        ('c0', ''),        # prev tool missing
    ])
    def test_prev_missing_hash_falls_back_to_other(self, prev_conv0, prev_tool):
        r = TelemetryCollector.detect_cache_waste(
            _prev(conv0=prev_conv0, tool=prev_tool), 5000, 0, 'm', 100.0,
            conv0_hash='c0_new', tool_schema_hash='t1_new')
        assert r['root_cause'] == 'other'

    def test_model_change_beats_drift(self):
        # Different model (and a conv0 change) → model_change, precedence preserved.
        r = TelemetryCollector.detect_cache_waste(
            _prev(model='m'), 5000, 0, 'other_model', 100.0,
            conv0_hash='c0_new', tool_schema_hash='t1_new')
        assert r['root_cause'] == 'model_change'

    def test_cold_start_unchanged(self):
        # No prev baseline → cold_start regardless of the (irrelevant) hashes.
        r = TelemetryCollector.detect_cache_waste(
            None, 5000, 0, 'm', 100.0, conv0_hash='c0', tool_schema_hash='t1')
        assert r == {'missed': 5000, 'root_cause': 'cold_start', 'idle_ms': 0.0}

    def test_legacy_prev_without_hash_keys_is_other(self):
        # Backward compat: a prev snapshot written before this change carries no
        # hash keys at all → the current call, even if it carries hashes, stays other.
        prev = {'prev_prompt_tokens': 5000, 'prev_ts_ms': 0, 'prev_model': 'm',
                'reported_cache': True}
        r = TelemetryCollector.detect_cache_waste(
            prev, 5000, 0, 'm', 100.0, conv0_hash='c0', tool_schema_hash='t1')
        assert r['root_cause'] == 'other'

    # ── BUG_0700: tool-less agents (empty tool block on BOTH sides) ──────────

    def test_tool_less_stable_prefix_is_history_growth(self):
        # active_functions == [] → compute_prefix_hashes yields an empty tool hash on
        # both sides. An empty tool block is byte-stable, so a conv0-equal bust is
        # history_growth — NOT the old plain 'other'.
        r = TelemetryCollector.detect_cache_waste(
            _prev(conv0='c0', tool=''), 5000, 0, 'm', 100.0,
            conv0_hash='c0', tool_schema_hash='')
        assert r['root_cause'] == 'history_growth'

    def test_tool_less_conv0_change_is_conv0_drift(self):
        # Tool-less, conv0 changed → conv0_drift. Reachable now; the BUG_0694 gate kept
        # these agents in 'other' even for a genuine conv0 change.
        r = TelemetryCollector.detect_cache_waste(
            _prev(conv0='c0', tool=''), 5000, 0, 'm', 100.0,
            conv0_hash='c0_new', tool_schema_hash='')
        assert r['root_cause'] == 'conv0_drift'

    @pytest.mark.parametrize('prev_tool,cur_tool', [
        ('', 't1_new'),   # prev tool-less, current carries a tool hash
        ('t1', ''),       # prev carries a tool hash, current is tool-less
    ])
    def test_tool_hash_on_only_one_side_stays_other(self, prev_tool, cur_tool):
        # An asymmetric tool state is NOT comparable — keep the legacy 'other' even when
        # conv0 is present on both sides and changed. Guards against over-attributing the
        # tool-less special case to a hash that is genuinely missing on one side.
        r = TelemetryCollector.detect_cache_waste(
            _prev(conv0='c0', tool=prev_tool), 5000, 0, 'm', 100.0,
            conv0_hash='c0_new', tool_schema_hash=cur_tool)
        assert r['root_cause'] == 'other'


# ── End-to-end wiring: start-site hashes → persisted waste_root_cause ─────────

@pytest.fixture
def collector(tmp_path):
    """A fresh TelemetryCollector writing into an isolated temp dir."""
    return TelemetryCollector(log_dir=str(tmp_path), instance_id='bug0694_test')


def _classify_with_hashes(collector, inst, prompt, cached, model='m', conv0='', tool=''):
    """One classified LLM call carrying the two prefix hashes through start → end."""
    collector.record_llm_call_start(inst, model=model, conv0_hash=conv0, tool_schema_hash=tool)
    collector.record_token_usage(inst, prompt_tokens=prompt, completion_tokens=1,
                                 details={'cached_tokens': cached})
    collector.record_llm_call_end(inst)


def _wasted_events(collector):
    return [e for e in collector.events
            if e.get('type') == 'llm_call' and 'waste_root_cause' in e]


class TestEndToEndSubAttribution:
    """Drive the real start→usage→end path and assert the persisted root cause.

    Call 1 (baseline) reports a cache hit so reported_cache becomes sticky-True;
    call 2 is a full miss, which is what triggers sub-attribution.
    """

    def _baseline(self, collector, conv0, tool):
        # prompt 5000 / cached 4000 → missed 1000 < floor → not itself a waste event,
        # but seeds reported_cache and the prev hash snapshot.
        _classify_with_hashes(collector, 'inst', prompt=5000, cached=4000,
                              conv0=conv0, tool=tool)

    def test_tool_drift_surfaces_in_event(self, collector):
        self._baseline(collector, conv0='AAA', tool='TTT')
        _classify_with_hashes(collector, 'inst', prompt=5000, cached=0,
                              conv0='AAA', tool='TTT2')
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'tool_schema_drift'

    def test_conv0_drift_surfaces_in_event(self, collector):
        self._baseline(collector, conv0='AAA', tool='TTT')
        _classify_with_hashes(collector, 'inst', prompt=5000, cached=0,
                              conv0='AAA2', tool='TTT')
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'conv0_drift'

    def test_history_growth_surfaces_in_event(self, collector):
        self._baseline(collector, conv0='AAA', tool='TTT')
        _classify_with_hashes(collector, 'inst', prompt=5000, cached=0,
                              conv0='AAA', tool='TTT')
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'history_growth'

    def test_tool_less_surfaces_history_growth(self, collector):
        # BUG_0700: a tool-less agent carries tool='' through start→end (the value
        # compute_prefix_hashes yields for active_functions == []). A conv0-stable bust
        # must persist 'history_growth' here, where BUG_0694 persisted plain 'other'.
        self._baseline(collector, conv0='AAA', tool='')
        _classify_with_hashes(collector, 'inst', prompt=5000, cached=0,
                              conv0='AAA', tool='')
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'history_growth'

    def test_no_hashes_is_default_off_other(self, collector):
        # Default-off guard: with no hashes anywhere, the differential miss stays
        # 'other' exactly as before this change (regression net).
        _classify_with_hashes(collector, 'inst', prompt=5000, cached=4000)
        _classify_with_hashes(collector, 'inst', prompt=5000, cached=0)
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'other'

    def test_compression_clears_stale_hashes(self, collector):
        # A compression must not let a pre-compression conv0 hash leak into the
        # post-compression baseline (would create a false conv0_drift). The next
        # call after compression carries hashes, and its prev snapshot was reset to
        # '' by record_compression, so it must NOT be attributed to conv0_drift.
        self._baseline(collector, conv0='AAA', tool='TTT')
        collector.record_compression('inst', fraction=0.5,
                                     tokens_before=5000, tokens_after=2000)
        assert collector._cache_scan_state['inst']['conv0_hash'] == ''
        assert collector._cache_scan_state['inst']['tool_schema_hash'] == ''
        # First post-compression call: prev is the fresh marker → not counted, but it
        # reports a hit (cached>0) so reported_cache turns sticky-True for the next call.
        _classify_with_hashes(collector, 'inst', prompt=2000, cached=1000,
                              conv0='BBB', tool='TTT')
        # Second post-compression call: prev now carries 'BBB', not the stale 'AAA'.
        # cached=0 bust with stable 'BBB' prefix and changed tool → tool_schema_drift,
        # never conv0_drift — proving the stale 'AAA' did not survive the reset.
        _classify_with_hashes(collector, 'inst', prompt=2000, cached=0,
                              conv0='BBB', tool='TTT2')
        evs = _wasted_events(collector)
        assert len(evs) == 1
        assert evs[0]['waste_root_cause'] == 'tool_schema_drift'
