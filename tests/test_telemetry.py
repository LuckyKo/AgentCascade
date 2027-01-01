"""Focused unit tests for ``agent_cascade.telemetry.TelemetryCollector``.

Covers every telemetry entry point (each ``record_*`` method) and every field
surfaced by ``get_session_summary()`` — with particular attention to the
recently-added loop breakdown (``loops_outer`` / ``loops_inner`` / the
``loop_type`` parameter) and session-level auto-continue tracking
(``total_auto_continues``).

Design notes:
- The collector is directly instantiable, so no mocking is required.
- Each test builds its own collector on pytest's ``tmp_path`` fixture so tests
  are isolated and never pollute the real workspace telemetry directory.
- All tests are deterministic: no sleeps, network, or LLM calls.
"""

import collections
import json
import logging
import os
from pathlib import Path

import pytest

import agent_cascade.log as log_mod
import agent_cascade.session_state_store as session_state_store
import agent_cascade.snapshot as snapshot
import agent_cascade.telemetry as telemetry_mod
from agent_cascade import settings
from agent_cascade.prompts import dna
from agent_cascade.telemetry import TelemetryCollector


class _ListHandler(logging.Handler):
    """In-memory handler that keeps emitted records for assertion."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _persisted_state(collector):
    """Public persisted-artifact observer: checkpoint + parse last telemetry_stats."""
    collector.write_checkpoint()
    state = None
    for line in collector.log_path.read_text(encoding='utf-8').splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get('type') == 'telemetry_stats':
            state = rec.get('state')
    assert state is not None, 'no telemetry_stats checkpoint persisted'
    return state


def _assert_timestamp_id(collector):
    import re
    assert re.fullmatch(r'\d{8}_\d{12}', collector.session_id), collector.session_id


@pytest.fixture
def collector(tmp_path):
    """A fresh TelemetryCollector writing into an isolated temp dir."""
    return TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')


# ---------------------------------------------------------------------------
# A. Session summary defaults
# ---------------------------------------------------------------------------


class TestSessionSummaryDefaults:

    def test_fresh_collector_all_zero_defaults(self, collector):
        s = collector.get_session_summary()
        assert s['total_runs'] == 0
        assert s['total_llm_calls'] == 0
        assert s['total_tool_calls'] == 0
        assert s['total_loops_detected'] == 0
        assert s['loops_outer'] == 0
        assert s['loops_inner'] == 0
        assert s['total_auto_continues'] == 0
        assert s['total_compressions'] == 0
        assert s['agent_instance_calls'] == 0

    def test_fresh_collector_token_defaults(self, collector):
        s = collector.get_session_summary()
        assert s['total_input_tokens_est'] == 0
        assert s['total_output_tokens_est'] == 0
        assert s['total_tokens'] == 0
        assert s['avg_tps'] == 0
        assert s['avg_llm_latency_ms'] == 0
        assert s['avg_tool_latency_ms'] == 0
        assert s['call_agent_count'] == 0
        assert s['call_agent_latency_ms'] == 0

    def test_fresh_collector_collections_empty(self, collector):
        s = collector.get_session_summary()
        assert s['llm_calls_by_model'] == {}
        assert s['tool_effectiveness'] == {}

    def test_all_expected_keys_present(self, collector):
        """Guard against a summary field being dropped from the returned dict."""
        expected_keys = {
            'session_id',
            'total_runs',
            'total_llm_calls',
            'total_tool_calls',
            'total_input_tokens_est',
            'total_output_tokens_est',
            'total_streamed_output_tokens',
            'total_tokens',
            'avg_tps',
            'avg_llm_latency_ms',
            'avg_tool_latency_ms',
            'call_agent_count',
            'call_agent_latency_ms',
            'total_llm_latency_ms',
            'total_ttft_ms',
            'total_streaming_time_ms',
            'total_tool_latency_ms',
            'total_turn_time_ms',
            'total_loops_detected',
            'loops_outer',
            'loops_inner',
            'total_auto_continues',
            'total_retries',
            'total_compressions',
            'write_failures',
            'agent_instance_calls',
            'llm_calls_by_model',
            'tool_effectiveness',
        }
        s = collector.get_session_summary()
        missing = expected_keys - set(s.keys())
        assert not missing, f"Missing summary keys: {missing}"

    def test_new_keys_present(self, collector):
        """The recently-added fields must exist in the dict (not just be 0)."""
        s = collector.get_session_summary()
        for key in ('loops_outer', 'loops_inner', 'total_auto_continues'):
            assert key in s


# ---------------------------------------------------------------------------
# B. Loop detection — loop_type breakdown (the key new feature)
# ---------------------------------------------------------------------------


class TestLoopDetection:

    def test_outer_loop_counts(self, collector):
        for _ in range(3):
            collector.record_loop_detected('inst', 'repeat tool call', loop_type='outer')
        s = collector.get_session_summary()
        assert s['loops_outer'] == 3
        assert s['total_loops_detected'] == 3
        assert s['loops_inner'] == 0

    def test_inner_loop_counts(self, collector):
        for _ in range(2):
            collector.record_loop_detected('inst', 'inner repeat', loop_type='inner')
        s = collector.get_session_summary()
        assert s['loops_inner'] == 2
        assert s['total_loops_detected'] == 2
        assert s['loops_outer'] == 0

    def test_mixed_invariant(self, collector):
        """The combined invariant: loops_outer + loops_inner == total_loops_detected."""
        for _ in range(4):
            collector.record_loop_detected('inst', 'outer reason', loop_type='outer')
        for _ in range(5):
            collector.record_loop_detected('inst', 'inner reason', loop_type='inner')
        s = collector.get_session_summary()
        assert s['loops_outer'] == 4
        assert s['loops_inner'] == 5
        # THE most important assertion — must always hold.
        assert s['loops_outer'] + s['loops_inner'] == s['total_loops_detected']
        assert s['total_loops_detected'] == 9

    def test_default_loop_type_is_outer(self, collector):
        """Omitting loop_type defaults to outer behavior."""
        for _ in range(2):
            collector.record_loop_detected('inst', 'default reason')
        s = collector.get_session_summary()
        assert s['loops_outer'] == 2
        assert s['loops_inner'] == 0
        assert s['total_loops_detected'] == 2

    def test_unknown_loop_type_counts_as_outer(self, collector):
        """Any non-'inner' value is bucketed as outer (matches source else-branch)."""
        collector.record_loop_detected('inst', 'weird', loop_type='bogus')
        s = collector.get_session_summary()
        assert s['loops_outer'] == 1
        assert s['loops_inner'] == 0

    def test_auto_rolled_back_increments_retries(self, collector):
        """A rolled-back loop inside an active turn bumps per-turn retries, which
        roll up into the session total_retries on turn_end."""
        collector.record_turn_start('inst')
        collector.record_loop_detected('inst', 'stuck', auto_rolled_back=True, pop_count=2, loop_type='outer')
        collector.record_turn_end('inst')
        s = collector.get_session_summary()
        assert s['total_retries'] == 1

    def test_no_rollback_does_not_increment_retries(self, collector):
        collector.record_turn_start('inst')
        collector.record_loop_detected('inst', 'stuck', auto_rolled_back=False)
        collector.record_turn_end('inst')
        assert collector.get_session_summary()['total_retries'] == 0


# ---------------------------------------------------------------------------
# C. Auto-continue ("Malformed")
# ---------------------------------------------------------------------------


class TestAutoContinue:

    def test_counts_accumulate(self, collector):
        for _ in range(4):
            collector.record_auto_continue('inst', 'malformed output')
        assert collector.get_session_summary()['total_auto_continues'] == 4

    def test_does_not_affect_loops_or_turns(self, collector):
        collector.record_auto_continue('inst', 'malformed')
        s = collector.get_session_summary()
        assert s['total_loops_detected'] == 0
        assert s['loops_outer'] == 0
        assert s['loops_inner'] == 0
        assert s['total_runs'] == 0

    def test_event_written(self, collector):
        collector.record_auto_continue('inst', 'malformed output')
        events = collector.get_recent_events(count=10)
        auto_events = [e for e in events if e.get('type') == 'auto_continue']
        assert len(auto_events) == 1
        assert auto_events[0]['instance'] == 'inst'
        assert auto_events[0]['reason'] == 'malformed output'


class TestMessageDrop:
    """Pinned tests for the send_message drop-on-miss telemetry event."""

    def test_counts_accumulate(self, collector):
        for _ in range(3):
            collector.record_message_drop('ghost', 'agentA')
        assert collector.get_session_summary()['total_message_drops'] == 3

    def test_event_written(self, collector):
        collector.record_message_drop('ghost', 'agentA')
        events = collector.get_recent_events(count=10)
        drop_events = [e for e in events if e.get('type') == 'message_drop']
        assert len(drop_events) == 1
        assert drop_events[0]['target'] == 'ghost'
        assert drop_events[0]['sender'] == 'agentA'
        assert 'timestamp' in drop_events[0]

    def test_does_not_affect_other_counters(self, collector):
        collector.record_message_drop('ghost', 'agentA')
        s = collector.get_session_summary()
        assert s['total_auto_continues'] == 0
        assert s['total_loops_detected'] == 0
        assert s['total_message_drops'] == 1


# ---------------------------------------------------------------------------
# D. Compression
# ---------------------------------------------------------------------------


class TestCompression:

    def test_increments_total_compressions(self, collector):
        for _ in range(3):
            collector.record_compression('inst', 0.5)
        assert collector.get_session_summary()['total_compressions'] == 3

    def test_tokens_saved_in_event(self, collector):
        collector.record_compression('inst', 0.4, tokens_before=1000, tokens_after=600)
        events = [e for e in collector.get_recent_events(count=10) if e['type'] == 'compression']
        assert len(events) == 1
        assert events[0]['tokens_saved'] == 400
        assert events[0]['fraction'] == 0.4

    def test_compaction_validation_losses_default_zero_and_surfaced(self, collector):
        # Counter must be present (surfaced) in the session summary even before any loss event.
        assert collector.get_session_summary()['total_compaction_validation_losses'] == 0

    def test_increments_total_compaction_validation_losses(self, collector):
        for _ in range(2):
            collector.record_compaction_validation_loss('inst', 3, 1)
        assert collector.get_session_summary()['total_compaction_validation_losses'] == 2

    def test_compression_tracked_per_turn(self, collector):
        """A compression during an active turn is reflected in the config stats."""
        fp = 'fp_compress'
        collector.record_turn_start('inst', config_fingerprint=fp)
        collector.record_compression('inst', 0.5, tokens_before=100, tokens_after=50)
        collector.record_turn_end('inst')
        # The compression EVENT itself is asserted in the sibling test; here we confirm
        # the per-config stat row persists even though get_config_comparison now filters
        # zero-llm-call rows from its view (BUG_0273). The compression is reflected in
        # the turn/event, not as a per-config counter.
        assert fp in _persisted_state(collector)['_config_stats']


# ---------------------------------------------------------------------------
# E. Turn lifecycle
# ---------------------------------------------------------------------------


class TestTurnLifecycle:

    def test_start_then_end_increments_total_runs(self, collector):
        collector.record_turn_start('inst')
        collector.record_turn_end('inst')
        assert collector.get_session_summary()['total_runs'] == 1

    def test_multiple_turns_accumulate(self, collector):
        for _ in range(3):
            collector.record_turn_start('inst')
            collector.record_turn_end('inst')
        assert collector.get_session_summary()['total_runs'] == 3

    def test_end_without_start_is_safe_noop(self, collector):
        # Must not raise and must not increment.
        collector.record_turn_end('never_started')
        assert collector.get_session_summary()['total_runs'] == 0

    def test_turn_end_with_loop_and_auto_continue_during_turn(self, collector):
        """Regression guard: a turn that recorded a loop and an auto-continue
        must end cleanly (no KeyError from the removed per-turn auto_continues)."""
        collector.record_turn_start('inst')
        collector.record_loop_detected('inst', 'stuck', loop_type='inner')
        collector.record_auto_continue('inst', 'malformed')
        collector.record_turn_end('inst')  # must not raise
        s = collector.get_session_summary()
        assert s['total_runs'] == 1
        assert s['loops_inner'] == 1
        assert s['total_auto_continues'] == 1


# ---------------------------------------------------------------------------
# F. LLM call lifecycle
# ---------------------------------------------------------------------------


class TestLLMCallLifecycle:

    def test_full_lifecycle(self, collector):
        collector.record_llm_call_start('inst', input_tokens_est=100, model='qwen3-4b')
        collector.record_llm_first_token('inst')
        collector.record_llm_call_end('inst', output_tokens_est=50)
        s = collector.get_session_summary()
        assert s['total_llm_calls'] == 1
        assert s['llm_calls_by_model']['qwen3-4b'] == 1
        assert s['total_input_tokens_est'] == 100
        assert s['total_output_tokens_est'] == 50
        assert s['total_tokens'] == 150

    def test_end_without_start_is_safe_noop(self, collector):
        # Must not raise and must not count a call.
        collector.record_llm_call_end('never_started')
        assert collector.get_session_summary()['total_llm_calls'] == 0

    def test_token_usage_overrides_input_estimate(self, collector):
        """record_token_usage updates the active call's input estimate with ground truth."""
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_token_usage('inst', prompt_tokens=42, completion_tokens=7)
        collector.record_llm_call_end('inst')
        s = collector.get_session_summary()
        assert s['total_input_tokens_est'] == 42
        # Ground-truth completion tokens take priority over the char-count fallback.
        assert s['total_output_tokens_est'] == 7

    def test_token_usage_without_active_call_is_noop(self, collector):
        # Must not raise.
        collector.record_token_usage('never_started', prompt_tokens=5, completion_tokens=5)

    def test_second_start_finalizes_the_previous_attempt(self, collector):
        """A start while a call is active must not silently drop the old attempt (BUG_0128).

        The previous attempt is finalized so its latency/tokens are still counted;
        the new start then proceeds normally.
        """
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        # Second start without an intervening end (aborted attempt scenario).
        collector.record_llm_call_start('inst', input_tokens_est=20, model='m')
        collector.record_llm_call_end('inst', output_tokens_est=5)

        s = collector.get_session_summary()
        assert s['total_llm_calls'] == 2
        events = [e for e in list(collector.events) if e.get('type') == 'llm_call']
        assert len(events) == 2
        # Both attempts are real and carry a non-negative latency.
        assert all(e['latency_ms'] >= 0 for e in events)


class TestTpsDenominator:
    """TPS numerator and denominator must describe the same call population (BUG_0133)."""

    def test_non_streaming_calls_do_not_inflate_tps(self, collector):
        from unittest.mock import patch

        import agent_cascade.telemetry as tel_mod

        # perf_counter call order: turn_start, llm1_start, llm1_first_token,
        # llm1_end, llm2_start, llm2_end, turn_end.
        # llm1 streams for 10 s (t=2 → 12) and produces 100 tokens.
        # llm2 does not stream and produces 1,000 tokens over 5 s.
        ticks = iter([0.0, 0.0, 2.0, 12.0, 100.0, 105.0, 110.0, 110.0])

        def fake_perf_counter():
            return next(ticks, 110.0)

        with patch.object(tel_mod.time, 'perf_counter', side_effect=fake_perf_counter):
            collector.record_turn_start('inst', config_fingerprint='fp')
            collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
            collector.record_llm_first_token('inst')
            collector.record_llm_call_end('inst', output_tokens_est=100)
            collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
            collector.record_llm_call_end('inst', output_tokens_est=1000)
            collector.record_turn_end('inst')

        s = collector.get_session_summary()
        # Token totals still include every call...
        assert s['total_output_tokens_est'] == 1100
        # ...but only the streamed 100 tokens are divided by the 10 s streaming time.
        assert s['total_streamed_output_tokens'] == 100
        assert s['avg_tps'] == 10.0

        cfg = collector.get_config_comparison()[0]
        assert cfg['total_streaming_time_sec'] == 10.0
        assert cfg['avg_tps'] == 10.0

    def test_all_streaming_session_keeps_previous_tps(self, collector):
        from unittest.mock import patch

        import agent_cascade.telemetry as tel_mod

        ticks = iter([0.0, 0.0, 2.0, 12.0, 12.0])

        with patch.object(tel_mod.time, 'perf_counter',
                          side_effect=lambda: next(ticks, 12.0)):
            collector.record_turn_start('inst', config_fingerprint='fp')
            collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
            collector.record_llm_first_token('inst')
            collector.record_llm_call_end('inst', output_tokens_est=100)
            collector.record_turn_end('inst')

        assert collector.get_session_summary()['avg_tps'] == 10.0
        assert collector.get_config_comparison()[0]['avg_tps'] == 10.0

    def test_legacy_row_missing_streaming_fields_does_not_keyerror(self, collector):
        """A per-config row persisted before the streaming-TPS fields existed lacks
        ``total_streaming_time_ms`` / ``streamed_output_tokens``. The /telemetry
        endpoint 500'd on a bare subscript; the read sites now use ``.get(..., 0)``
        so an old row yields 0 streaming time / 0 TPS instead of a KeyError.
        """
        collector._config_stats['legacy_fp'] = {
            'llm_calls': 1,
            'input_tokens_est': 100,
            'output_tokens_est': 50,
            'total_duration_ms': 1000,
            'runs': 1,
            'tool_calls': 0,
            'tool_calls_by_name': {},
            'tool_failures_by_name': {},
            'config_description': {'model': 'legacy'},
            'total_llm_latency_ms': 500,
            'total_ttft_ms': 100,
            'loops_detected': 0,
            'retries': 0,
            # deliberately omitted: total_streaming_time_ms, streamed_output_tokens
        }
        rows = collector.get_config_comparison()
        assert len(rows) == 1
        assert rows[0]['total_streaming_time_sec'] == 0
        assert rows[0]['avg_tps'] == 0

    def test_legacy_rows_missing_numeric_fields_do_not_keyerror(self, collector):
        """A row persisted before the numeric counter fields existed must not 500
        the /telemetry endpoint. The read sites use ``.get(..., 0)``, so a bare row
        (only identity + ``llm_calls`` present) yields 0 for every missing counter
        in all three views instead of a ``KeyError`` (e.g. ``'input_tokens_est'``).
        """
        # get_config_comparison: only the filter + identity present.
        collector._config_stats['bare_fp'] = {
            'llm_calls': 1,
            'config_description': {'model': 'bare'},
        }
        # get_dna_comparison: only the filter + identity present.
        collector._dna_stats['bare_ver'] = {
            'llm_calls': 1,
            'dna_version': 'bare_ver',
            'prompt_hash': 'ph',
        }
        # get_agent_class_summary: a bare class row.
        collector._agent_class_stats['bare'] = {'llm_calls': 1}

        cfg = collector.get_config_comparison()
        assert len(cfg) == 1
        assert cfg[0]['input_tokens_est'] == 0
        assert cfg[0]['output_tokens_est'] == 0
        assert cfg[0]['total_tokens'] == 0
        assert cfg[0]['total_llm_latency_sec'] == 0

        dna = collector.get_dna_comparison()
        assert len(dna) == 1
        assert dna[0]['input_tokens_est'] == 0
        assert dna[0]['compressions'] == 0

        acs = collector.get_agent_class_summary()
        assert len(acs) == 1
        assert acs[0]['tool_usage_accuracy'] is None
        assert acs[0]['tokens_generated'] == 0


class TestCacheClassificationFromUsage:
    """Authoritative prompt-cache hit/miss from server-reported ``cached_tokens``.

    The classification lives in the pure static helper ``classify_cache_hit`` and is
    wired into ``record_token_usage`` (the usage-callback path). It fully replaced the
    retired TTFB-based ``Cache-Status`` header heuristic, so a call's cache outcome is
    now measured solely from the usage object.
    """

    # ── Pure helper: boundary + unknown mapping ──────────────────────────────
    def test_hit_when_cached_exceeds_floor(self):
        # floor = max(1, int(0.05 * 1000)) = 50; 80 >= 50 → hit
        assert TelemetryCollector.classify_cache_hit(80, 1000) == 'hit'

    def test_miss_when_cached_below_floor(self):
        # floor = 50; 49 < 50 → miss (trivial overlap is not a hit)
        assert TelemetryCollector.classify_cache_hit(49, 1000) == 'miss'

    def test_hit_at_exact_floor_boundary(self):
        # cached == floor counts as a hit (>= comparison)
        assert TelemetryCollector.classify_cache_hit(50, 1000) == 'hit'

    def test_min_floor_is_one_token(self):
        # Small prompt: int(0.05 * 2) = 0 → floor clamps to 1; cached=1 → hit
        assert TelemetryCollector.classify_cache_hit(1, 2) == 'hit'
        # cached=0 on a real prompt is always a miss
        assert TelemetryCollector.classify_cache_hit(0, 2) == 'miss'

    def test_absent_cached_field_with_usage_is_miss(self):
        # Usage present with a real prompt but no cached_tokens field → treated as 0
        # (nothing served from cache) → miss. Only the absence of a usable prompt count
        # is "unknown".
        assert TelemetryCollector.classify_cache_hit(None, 1000) == 'miss'

    def test_unknown_when_no_prompt_reported(self):
        # No prompt tokens → cannot classify meaningfully
        assert TelemetryCollector.classify_cache_hit(50, 0) is None
        assert TelemetryCollector.classify_cache_hit(50, None) is None

    def test_bad_input_degrades_to_unknown_not_error(self):
        # Must never raise on malformed values.
        assert TelemetryCollector.classify_cache_hit('garbage', 'also-bad') is None
        assert TelemetryCollector.classify_cache_hit(None, 'bad') is None

    # ── Wired through record_token_usage into session counters ────────────────
    def test_usage_hit_increments_hits_counter(self, collector):
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_token_usage(
            'inst',
            prompt_tokens=1000,
            completion_tokens=5,
            details={'cached_tokens': 80},
        )
        collector.record_llm_call_end('inst')
        s = collector.get_session_summary()
        assert s['llm_cache_hits'] == 1
        assert s['llm_cache_misses'] == 0
        assert s['llm_cache_unknown'] == 0

    def test_call_without_usage_increments_unknown(self, collector):
        """No usage callback → the call is unknown, not silently uncounted (BUG_0132)."""
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        s = collector.get_session_summary()
        assert s['llm_cache_unknown'] == 1
        assert s['llm_cache_hits'] == 0
        assert s['llm_cache_misses'] == 0

    def test_hits_misses_unknown_cover_every_llm_call(self, collector):
        # hit
        collector.record_llm_call_start('a', model='m')
        collector.record_token_usage('a', prompt_tokens=1000, completion_tokens=1,
                                     details={'cached_tokens': 80})
        collector.record_llm_call_end('a')
        # miss
        collector.record_llm_call_start('b', model='m')
        collector.record_token_usage('b', prompt_tokens=1000, completion_tokens=1,
                                     details={'cached_tokens': 0})
        collector.record_llm_call_end('b')
        # unknown (no usage)
        collector.record_llm_call_start('c', model='m')
        collector.record_llm_call_end('c')

        s = collector.get_session_summary()
        assert (s['llm_cache_hits'], s['llm_cache_misses'], s['llm_cache_unknown']) == (1, 1, 1)
        assert s['llm_cache_hits'] + s['llm_cache_misses'] + s['llm_cache_unknown'] == s['total_llm_calls']

    def test_usage_miss_increments_misses_counter(self, collector):
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_token_usage(
            'inst',
            prompt_tokens=1000,
            completion_tokens=5,
            details={'cached_tokens': 0},
        )
        collector.record_llm_call_end('inst')
        s = collector.get_session_summary()
        assert s['llm_cache_misses'] == 1
        assert s['llm_cache_hits'] == 0

    def test_usage_present_but_no_cached_field_is_miss(self, collector):
        # Usage present (prompt_tokens > 0) but no cached_tokens → treated as 0 → miss.
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_token_usage(
            'inst',
            prompt_tokens=1000,
            completion_tokens=5,
            details=None,
        )
        collector.record_llm_call_end('inst')
        s = collector.get_session_summary()
        assert s['llm_cache_hits'] == 0
        assert s['llm_cache_misses'] == 1
        assert s['llm_cache_unknown'] == 0

    def test_no_usage_at_all_counts_as_unknown(self, collector):
        # Non-supporting backend: no usage callback fires at all → the call is
        # unknown (never silently neither-hit-nor-miss) — BUG_0132.
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst')
        s = collector.get_session_summary()
        assert s['llm_cache_hits'] == 0
        assert s['llm_cache_misses'] == 0
        assert s['llm_cache_unknown'] == 1

    def test_usage_with_zero_prompt_tokens_is_unknown_not_miss(self, collector):
        """classify_cache_hit returns None when prompt_tokens <= 0 → unknown, not miss.

        The call must not fall into a spurious "miss" branch (which would inflate
        ``llm_cache_misses``); it ends unclassified and is counted as unknown.
        """
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        # prompt_tokens=0 → classify returns None → not classified as hit/miss.
        collector.record_token_usage(
            'inst',
            prompt_tokens=0,
            completion_tokens=5,
            details={'cached_tokens': 80},
        )
        collector.record_llm_call_end('inst')
        s = collector.get_session_summary()
        assert s['llm_cache_hits'] == 0
        assert s['llm_cache_misses'] == 0
        assert s['llm_cache_unknown'] == 1

    # ── Idempotency: a call is classified at most once ────────────────────────
    def test_repeated_usage_does_not_double_count(self, collector):
        """Once a call is classified from cached_tokens, further usage callbacks are no-ops.

        The ``cache_classified`` guard on the active call guarantees at most one counter
        bump per call even if the usage callback fires more than once (e.g. a backend
        that emits multiple usage chunks). This replaced the old header-vs-usage
        double-counting guard.
        """
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        # First usage classifies a hit and marks the call classified.
        collector.record_token_usage(
            'inst',
            prompt_tokens=1000,
            completion_tokens=5,
            details={'cached_tokens': 80},
        )
        # A second usage for the same call must not increment a counter again.
        collector.record_token_usage(
            'inst',
            prompt_tokens=1000,
            completion_tokens=5,
            details={'cached_tokens': 80},
        )
        collector.record_llm_call_end('inst')
        s = collector.get_session_summary()
        assert s['llm_cache_hits'] == 1  # exactly one, not two
        assert s['llm_cache_misses'] == 0

    def test_coverage_ratio_reflects_classified_share(self, collector):
        """llm_cache_classified_ratio = (hits+misses)/total_llm_calls."""
        # 4 calls: 1 hit (usage), 2 misses (usage / no cached field), 1 unmeasured
        # (no usage callback at all — a non-supporting backend).
        collector.record_llm_call_start('inst0', input_tokens_est=10, model='m')
        collector.record_token_usage('inst0', 1000, 5, {'cached_tokens': 80})  # hit
        collector.record_llm_call_end('inst0')

        collector.record_llm_call_start('inst1', input_tokens_est=10, model='m')
        collector.record_token_usage('inst1', 1000, 5, {'cached_tokens': 0})  # miss
        collector.record_llm_call_end('inst1')

        collector.record_llm_call_start('inst2', input_tokens_est=10, model='m')
        collector.record_token_usage('inst2', 1000, 5, None)  # miss (no cached field)
        collector.record_llm_call_end('inst2')

        collector.record_llm_call_start('inst3', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst3')  # unmeasured (no usage)

        s = collector.get_session_summary()
        assert s['total_llm_calls'] == 4
        assert s['llm_cache_hits'] == 1
        assert s['llm_cache_misses'] == 2
        assert s['llm_cache_classified_ratio'] == round(3 / 4, 3)

    def test_coverage_ratio_none_when_no_llm_calls(self, collector):
        assert collector.get_session_summary()['llm_cache_classified_ratio'] is None


# ---------------------------------------------------------------------------
# F2. KV-cache miss debug logging (todo.md:105 / BUG_0101 tracking)
# ---------------------------------------------------------------------------


class TestKVCacheMissDebugLog:
    """Each KV-cache miss must emit ONE greppable ``[KV_CACHE_MISS]`` debug line.

    The line is emitted from ``record_llm_call_end`` (so it carries the real
    latency/ttft of the reprocess) and goes through the late-bound app logger
    proxy — otherwise it would be filtered by the unwired
    ``agent_cascade.telemetry`` logger name (BUG_0103 class).
    """

    @staticmethod
    def _capture(collector, *, prompt_tokens, cached_tokens, model='qwen3-test'):
        """Run one LLM call against ``collector``; return captured log messages."""
        sink = log_mod.logger
        handler = _ListHandler()
        handler.setLevel(logging.DEBUG)
        prev_level = sink.level
        sink.addHandler(handler)
        sink.setLevel(logging.DEBUG)
        try:
            collector.record_llm_call_start('kv_miss_unit', input_tokens_est=1, model=model)
            collector.record_token_usage(
                'kv_miss_unit',
                prompt_tokens=prompt_tokens,
                completion_tokens=5,
                details={'cached_tokens': cached_tokens},
            )
            collector.record_llm_call_end('kv_miss_unit')
        finally:
            sink.setLevel(prev_level)
            sink.removeHandler(handler)
        return [r.getMessage() for r in handler.records]

    def test_telemetry_logger_is_the_canonical_proxy(self, collector):
        """Miss lines reach the wired app logger sink, not an unwired module logger."""
        msgs = self._capture(collector, prompt_tokens=1000, cached_tokens=0)
        assert len([m for m in msgs if '[KV_CACHE_MISS]' in m]) == 1

    def test_miss_log_line_fields(self, collector):
        msgs = self._capture(collector, prompt_tokens=14503, cached_tokens=0)
        hits = [m for m in msgs if '[KV_CACHE_MISS]' in m]
        assert len(hits) == 1, f'expected exactly one miss line, got {msgs!r}'
        line = hits[0]
        assert 'kv_miss_unit' in line
        assert 'model=qwen3-test' in line
        assert 'prompt_tokens=14503' in line
        assert 'cached_tokens=0' in line
        assert 'cached_pct=0.0' in line
        # Real measured latency/ttft, not placeholders.
        assert 'latency_ms=' in line and 'ttft_ms=' in line
        # The miss counter still behaves exactly as before.
        assert collector.get_session_summary()['llm_cache_misses'] == 1

    def test_hit_does_not_emit_a_miss_line(self, collector):
        msgs = self._capture(collector, prompt_tokens=1000, cached_tokens=500)
        assert not [m for m in msgs if '[KV_CACHE_MISS]' in m], \
            f'hit must not log a miss line, got {msgs!r}'
        assert collector.get_session_summary()['llm_cache_hits'] == 1

    def test_unknown_cache_outcome_does_not_emit_a_miss_line(self, collector):
        # prompt_tokens=0 → classify returns None → not a miss, no log line.
        msgs = self._capture(collector, prompt_tokens=0, cached_tokens=0)
        assert not [m for m in msgs if '[KV_CACHE_MISS]' in m], \
            f'unknown outcome must not log a miss line, got {msgs!r}'

    def test_multi_callback_reports_classified_prompt_tokens(self, collector):
        """Regression: if record_token_usage fires twice, the miss line must report
        the prompt count from the FIRST (classifying) callback, not the overwritten
        input_tokens_est from the second."""
        import logging
        sink = log_mod.logger
        handler = _ListHandler()
        handler.setLevel(logging.DEBUG)
        prev_level = sink.level
        sink.addHandler(handler)
        sink.setLevel(logging.DEBUG)
        try:
            collector.record_llm_call_start('multi_cb', input_tokens_est=1, model='qwen3-test')
            # First callback: classifies as miss (1000 prompt tokens, 0 cached)
            collector.record_token_usage(
                'multi_cb', prompt_tokens=1000, completion_tokens=5,
                details={'cached_tokens': 0},
            )
            # Second callback: overwrites input_tokens_est to 5000
            collector.record_token_usage(
                'multi_cb', prompt_tokens=5000, completion_tokens=5,
                details={'cached_tokens': 0},
            )
            collector.record_llm_call_end('multi_cb')
        finally:
            sink.setLevel(prev_level)
            sink.removeHandler(handler)
        msgs = [r.getMessage() for r in handler.records]
        hits = [m for m in msgs if '[KV_CACHE_MISS]' in m]
        assert len(hits) == 1, f'expected exactly one miss line, got {msgs!r}'
        assert 'prompt_tokens=1000' in hits[0], \
            f'miss line must report the classified prompt count (1000), got: {hits[0]}'


# ---------------------------------------------------------------------------
# G. Tool call lifecycle
# ---------------------------------------------------------------------------


class TestToolCallLifecycle:

    def test_successful_tool_call(self, collector):
        collector.record_tool_call_start('a', 'read_file')
        collector.record_tool_call_end('a', 'read_file', success=True)
        s = collector.get_session_summary()
        assert s['total_tool_calls'] == 1
        # tool_effectiveness is keyed by tool name.
        eff = s['tool_effectiveness']['read_file']
        assert eff['total'] == 1
        assert eff['failures'] == 0
        assert eff['success_rate'] == 100.0

    def test_failed_tool_call_reflected_in_success_rate(self, collector):
        # One success + one failure for the same tool -> 50% success rate.
        collector.record_tool_call_start('a', 'write_file')
        collector.record_tool_call_end('a', 'write_file', success=True)
        collector.record_tool_call_start('a', 'write_file')
        collector.record_tool_call_end('a', 'write_file', success=False, error='boom')
        eff = collector.get_session_summary()['tool_effectiveness']['write_file']
        assert eff['total'] == 2
        assert eff['failures'] == 1
        assert eff['success_rate'] < 100.0

    def test_call_agent_routing(self, collector):
        """is_call_agent=True routes latency separately and is counted via call_agent_count."""
        collector.record_tool_call_start('a', 'call_agent')
        collector.record_tool_call_end('a', 'call_agent', success=True, is_call_agent=True)
        s = collector.get_session_summary()
        # Count is driven by the is_call_agent flag (single source of truth),
        # so it always agrees with call_agent_latency_ms.
        assert s['call_agent_count'] == 1
        # Regular (non-agent) tool latency denominator stays clean.
        assert s['total_tool_calls'] == 1

    def test_call_agent_count_ignores_name_when_flag_off(self, collector):
        """Regression: a tool merely NAMED 'call_agent' with the flag off must NOT
        be counted as an agent delegation — count and latency share one source."""
        collector.record_tool_call_start('a', 'call_agent')
        collector.record_tool_call_end('a', 'call_agent', success=True, is_call_agent=False)
        s = collector.get_session_summary()
        assert s['call_agent_count'] == 0
        # It still counts as a regular tool call and its latency goes to the
        # regular pool (not the call_agent pool).
        assert s['total_tool_calls'] == 1
        assert s['call_agent_latency_ms'] == 0

    def test_end_without_start_is_safe_noop(self, collector):
        # Must not raise and must not count a call.
        collector.record_tool_call_end('a', 'ghost_tool')
        assert collector.get_session_summary()['total_tool_calls'] == 0

    def test_explicit_latency_override(self, collector):
        """Grouped callers pass the real per-member duration (BUG_0331) instead of the
        start→end span measured around the result emission."""
        collector.record_tool_call_start('a', 'edit_file')
        collector.record_tool_call_end('a', 'edit_file', success=True, latency_ms=12.5)
        eff = collector.get_session_summary()['tool_effectiveness']['edit_file']
        assert eff['total'] == 1
        assert eff['avg_latency_ms'] == 12.5

    def test_explicit_latency_does_not_require_start(self, collector):
        """An explicit latency is self-contained: the event is recorded even when no
        start context is active (the stale-start guard only applies to measured latency)."""
        collector.record_tool_call_end('a', 'edit_file', success=False, error='boom',
                                       latency_ms=3.0)
        eff = collector.get_session_summary()['tool_effectiveness']['edit_file']
        assert eff['total'] == 1 and eff['failures'] == 1


# ---------------------------------------------------------------------------
# H. Agent instance call
# ---------------------------------------------------------------------------


class TestAgentInstanceCall:

    def test_increments_agent_instance_calls(self, collector):
        collector.record_agent_instance_call('inst', 'coder', 'orchestrator', latency_ms=123.0)
        assert collector.get_session_summary()['agent_instance_calls'] == 1

    def test_multiple_calls_accumulate(self, collector):
        for _ in range(3):
            collector.record_agent_instance_call('inst', 'researcher', 'Maine')
        assert collector.get_session_summary()['agent_instance_calls'] == 3


# ---------------------------------------------------------------------------
# I. Config comparison
# ---------------------------------------------------------------------------


class TestConfigComparison:

    def test_fingerprint_appears_with_turns(self, collector):
        fp = 'fp_abc123'
        collector.record_turn_start('inst', config_fingerprint=fp)
        # A turn with no LLM call is now filtered from the A/B view (BUG_0273), so to
        # assert the fingerprint "appears" in the comparison it must have served a call.
        collector.record_llm_call_start('inst', model='m')
        collector.record_llm_call_end('inst')
        collector.record_turn_end('inst')
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert fp in cfgs
        assert cfgs[fp]['runs'] >= 1

    def test_empty_when_no_configured_turn(self, collector):
        # A turn with no fingerprint does not create a per-config entry.
        collector.record_turn_start('inst')
        collector.record_turn_end('inst')
        assert collector.get_config_comparison() == []

    def test_row_exposes_total_streaming_time_sec(self, collector):
        """Each A/B row must expose ``total_streaming_time_sec`` (generation-only
        time), separately from ``total_duration_sec`` / ``total_llm_latency_sec``."""
        fp = 'fp_stream'
        collector.record_turn_start('inst', config_fingerprint=fp)
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        # Record first token so streaming_time_ms is measured (non-zero), then end.
        collector.record_llm_first_token('inst')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        collector.record_turn_end('inst')

        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert fp in cfgs
        row = cfgs[fp]
        assert 'total_streaming_time_sec' in row
        assert isinstance(row['total_streaming_time_sec'], (int, float))
        assert row['total_streaming_time_sec'] >= 0

    def test_per_endpoint_cache_counters_and_reconciliation(self, collector):
        """BUG_0260: per-fingerprint cache hit/miss counters are fed by the same
        guarded classification as the session counters, so they reconcile to the
        session totals; and the per-model hit ratio uses the identical hits/classified
        formula as the session hit ratio — distinct from coverage=classified/total."""
        fpA, fpB = 'fpAAAA111111', 'fpBBBB222222'
        collector.record_turn_start('instA', config_fingerprint=fpA,
                                    config_description={'model': 'modelA'})
        collector.record_turn_start('instB', config_fingerprint=fpB,
                                    config_description={'model': 'modelB'})

        def classified(inst, fp, cached):
            collector.record_llm_call_start(
                inst, model=('modelA' if fp == fpA else 'modelB'))
            collector.record_token_usage(
                inst, prompt_tokens=1000, completion_tokens=1,
                details={'cached_tokens': cached})
            collector.record_llm_call_end(inst)

        # prompt=1000 -> hit floor is max(1, int(0.05*1000))=50, so >=50 hits.
        # fpA: 2 hits (80) + 1 miss (49)
        classified('instA', fpA, 80)
        classified('instA', fpA, 80)
        classified('instA', fpA, 49)
        # fpB: 1 hit (80) + 2 misses (0, 10)
        classified('instB', fpB, 80)
        classified('instB', fpB, 0)
        classified('instB', fpB, 10)
        # 2 unclassified calls (no usage) so coverage (6/8=0.75) != hit-rate (3/6=0.5).
        for inst in ('instA', 'instB'):
            collector.record_llm_call_start(inst, model='modelX')
            collector.record_llm_call_end(inst)

        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}

        # (a) per-model cache_hits / cache_misses and their derived hit ratio.
        assert cfgs[fpA]['cache_hits'] == 2
        assert cfgs[fpA]['cache_misses'] == 1
        assert cfgs[fpA]['cache_hit_ratio'] == round(2 / 3, 3)
        assert cfgs[fpB]['cache_hits'] == 1
        assert cfgs[fpB]['cache_misses'] == 2
        assert cfgs[fpB]['cache_hit_ratio'] == round(1 / 3, 3)

        # (b) session hit-rate = hits/(hits+misses); per-model totals reconcile.
        s = collector.get_session_summary()
        assert s['llm_cache_hits'] == 3
        assert s['llm_cache_misses'] == 3
        assert s['llm_cache_hit_ratio'] == round(3 / 6, 3)
        assert cfgs[fpA]['cache_hits'] + cfgs[fpB]['cache_hits'] == s['llm_cache_hits']
        assert cfgs[fpA]['cache_misses'] + cfgs[fpB]['cache_misses'] == s['llm_cache_misses']

        # (c) coverage = classified/total, provably distinct from hit-rate.
        classified_calls = s['llm_cache_hits'] + s['llm_cache_misses']
        assert classified_calls == 6
        assert s['llm_cache_classified_ratio'] == round(
            classified_calls / s['total_llm_calls'], 3)
        assert s['llm_cache_classified_ratio'] != s['llm_cache_hit_ratio']


# ---------------------------------------------------------------------------
# I-bis-bis. Cache attribution is keyed by the RESOLVED endpoint (BUG_0273)
# ---------------------------------------------------------------------------


class TestCacheAttribution:
    """BUG_0273 Option A: cache hits/misses are attributed to the RESOLVED
    endpoint (``cache_attribution_key``), not the model-only A/B fingerprint.
    The model-only fingerprint itself is unchanged (see TestFingerprintModelOnly)."""

    def test_cache_attribution_key_normalization(self):
        # api_base lowercased + trailing slash stripped; model verbatim (case-sensitive).
        k = TelemetryCollector.cache_attribution_key(
            api_base='http://127.0.0.1:1234/V1/', model='Swift-27B')
        assert k == 'http://127.0.0.1:1234/v1|Swift-27B'
        assert k == TelemetryCollector.cache_attribution_key(
            'HTTP://127.0.0.1:1234/v1', 'Swift-27B')
        assert TelemetryCollector.cache_attribution_key('', '') == ''
        # BUG_0273 follow-up: an endpoint key REQUIRES a host — a model-only value
        # must NOT form a truthy '|model' key (would bypass the model-fp fallback).
        assert TelemetryCollector.cache_attribution_key('', 'Foo') == ''
        assert TelemetryCollector.cache_attribution_key('   ', 'Foo') == ''

    def test_resolved_endpoint_diverges_from_model_row(self, collector):
        """The headline regression: a use_last_endpoint agent's call whose
        resolved endpoint differs from its configured (global model) fingerprint
        books its cache MISS to the resolved-endpoint key, NOT the model row."""
        fp = TelemetryCollector.fingerprint_config(model='Global-Model')
        # Turn carries the GLOBAL model fingerprint — this is the NVFP4 row that
        # was being deflated by Security's cold reusable-instance misses.
        collector.record_turn_start('sec', config_fingerprint=fp,
                                    config_description={'model': 'Global-Model'})
        # ...but the call was actually routed to a different (last-active) endpoint.
        cache_key = TelemetryCollector.cache_attribution_key(
            api_base='http://127.0.0.1:8080/v1', model='Reuse-Model')
        collector.record_llm_call_start('sec', model='Global-Model', cache_key=cache_key)
        collector.record_token_usage('sec', prompt_tokens=1000, completion_tokens=1,
                                     details={'cached_tokens': 0})  # -> miss
        collector.record_llm_call_end('sec')
        collector.record_turn_end('sec')

        # (1) The model row shows NO miss — no longer deflated by the cold endpoint.
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert cfgs[fp]['cache_misses'] == 0
        assert cfgs[fp]['cache_hits'] == 0
        assert cfgs[fp]['cache_hit_ratio'] is None
        # (2) The miss is booked to the resolved endpoint instead.
        attrib = {r['cache_key']: r for r in collector.get_cache_attribution()}
        assert cache_key in attrib
        assert attrib[cache_key]['cache_misses'] == 1
        assert attrib[cache_key]['cache_hit_ratio'] == 0.0
        # (3) Session-global un-keyed totals still move.
        assert collector.get_session_summary()['llm_cache_misses'] == 1

    def test_endpoint_rebinder_supersedes_stale_start_key(self, collector):
        """BUG_0273 review: the start-site key is best-effort and stale for
        non-sticky / cursor-rotated routing. Once the engine resolves the endpoint
        it rebinds via record_llm_call_endpoint; the cache outcome must book to the
        CORRECTED key, not the stale start snapshot nor the model row."""
        fp = TelemetryCollector.fingerprint_config(model='Global-Model')
        collector.record_turn_start('rot', config_fingerprint=fp,
                                    config_description={'model': 'Global-Model'})
        stale = TelemetryCollector.cache_attribution_key(
            api_base='http://127.0.0.1:1234/v1', model='Prev-Model')  # previous call
        collector.record_llm_call_start('rot', model='Global-Model', cache_key=stale)
        # Engine resolves THIS call's endpoint (cursor rotated) and rebinds:
        correct = TelemetryCollector.cache_attribution_key(
            api_base='http://127.0.0.1:8080/v1', model='This-Model')
        collector.record_llm_call_endpoint('rot', correct)
        collector.record_token_usage('rot', prompt_tokens=1000, completion_tokens=1,
                                     details={'cached_tokens': 0})  # -> miss
        collector.record_llm_call_end('rot')
        collector.record_turn_end('rot')

        attrib = {r['cache_key']: r for r in collector.get_cache_attribution()}
        # The miss lands on the corrected endpoint, NOT the stale start snapshot.
        assert correct in attrib
        assert attrib[correct]['cache_misses'] == 1
        assert stale not in attrib
        # And not on the model row either.
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert cfgs[fp]['cache_misses'] == 0

    def test_endpoint_rebinder_noop_on_empty_key(self, collector):
        """An empty rebind leaves the key untouched, preserving the model-fp fallback
        (so a resolved-but-hostless endpoint still classifies against the model row)."""
        fp = TelemetryCollector.fingerprint_config(model='m')
        collector.record_turn_start('i', config_fingerprint=fp)
        collector.record_llm_call_start('i', model='m')  # no key -> empty
        collector.record_llm_call_endpoint('i', '')      # empty -> no-op
        collector.record_token_usage('i', prompt_tokens=1000, completion_tokens=1,
                                     details={'cached_tokens': 80})  # -> hit
        collector.record_llm_call_end('i')
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert cfgs[fp]['cache_hits'] == 1
        assert collector.get_cache_attribution() == []

    def test_fallback_to_model_fp_when_no_cache_key(self, collector):
        """Without a resolved-endpoint key, attribution still lands on the
        model-only fingerprint (legacy fallback) — so the existing per-config
        cache-counter behavior is preserved for callers that don't thread a key."""
        fp = TelemetryCollector.fingerprint_config(model='m')
        collector.record_turn_start('inst', config_fingerprint=fp)
        collector.record_llm_call_start('inst', model='m')  # no cache_key
        collector.record_token_usage('inst', prompt_tokens=1000, completion_tokens=1,
                                     details={'cached_tokens': 80})  # -> hit
        collector.record_llm_call_end('inst')
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert cfgs[fp]['cache_hits'] == 1
        assert collector.get_cache_attribution() == []


# ---------------------------------------------------------------------------
# I-bis-bis. Resolved-endpoint DISPLAY identity (router -> _do_call -> rebind)
# ---------------------------------------------------------------------------


class TestResolvedEndpointDisplayIdentity:
    """Integration guard for the BUG_0273 display-field gap.

    The ``TestCacheAttribution`` unit tests above feed a pre-computed ``cache_key``
    straight into ``record_llm_call_start`` / ``record_llm_call_endpoint``. That
    proves the attribution BUCKET is correct but never runs the engine code that
    DERIVES the resolved ``model``, so they could not catch that the resolved model
    was dropped: a ``use_last_endpoint`` call whose endpoint resolves to something
    other than the agent's configured template still showed the GLOBAL template
    model in both the ``[KV_CACHE_MISS]`` debug line and the persisted ``llm_call``
    event's ``model`` (the model identity the user actually reads).

    This test drives the real ``_execute_llm_call`` / ``_do_call`` closure against a
    real collector with a router that resolves a DIFFERENT endpoint, then asserts
    the resolved endpoint's model lands on BOTH user-visible surfaces and the bucket.
    """

    def test_resolved_endpoint_rebinds_display_model(self, collector):
        from unittest.mock import MagicMock

        from agent_cascade.llm.schema import Message
        from tests.phase8_stream_helpers import end_events, make_stream_engine

        global_model = 'Global-Template-Model'      # template.llm.model (start snapshot)
        resolved_model = 'Served-Endpoint-Model'    # model the router actually picked
        resolved_base = 'http://127.0.0.1:1234/v1'  # api_base of the served endpoint

        engine, instance = make_stream_engine(collector)
        inst_name = instance.instance_name

        # Template whose configured model is the GLOBAL one; the endpoint resolution
        # (below) will disagree with it. llm.chat is the streaming backend.
        template = MagicMock()
        template.llm_cfg = {'model': global_model}
        template.function_map = {}
        template.llm.generate_cfg = {}
        template.llm.model = global_model
        template.llm.chat = lambda **kw: iter([
            [Message(role='assistant', content='ok')]])

        # Router resolves THIS call to an endpoint whose model != template model,
        # then hands the resolved cfg to _do_call exactly as call_with_fallback does.
        resolved_cfg = {'api_base': resolved_base, 'model': resolved_model}
        engine.pool.api_router.call_with_fallback = (
            lambda agent_type, do_call, **kw: do_call(resolved_cfg))

        # Mirror the engine start-site (llm_call.py: model = template.llm.model,
        # i.e. the GLOBAL template model) so we are proving the rebind corrects it.
        fp = TelemetryCollector.fingerprint_config(model=global_model)
        collector.record_turn_start(inst_name, config_fingerprint=fp)
        collector.record_llm_call_start(inst_name, model=global_model)

        # Run the real _do_call closure: this is where record_llm_call_endpoint
        # re-binds both the cache bucket AND (with the fix) call['model'].
        list(engine._execute_llm_call(
            instance, template, [Message(role='user', content='hi')], []))

        # Finish the call; capture the debug sink so we can read the model= tag.
        sink = log_mod.logger
        handler = _ListHandler()
        handler.setLevel(logging.DEBUG)
        prev_level = sink.level
        sink.addHandler(handler)
        sink.setLevel(logging.DEBUG)
        try:
            collector.record_token_usage(
                inst_name, prompt_tokens=1000, completion_tokens=5,
                details={'cached_tokens': 0})  # -> miss
            collector.record_llm_call_end(inst_name)
        finally:
            sink.setLevel(prev_level)
            sink.removeHandler(handler)
        msgs = [r.getMessage() for r in handler.records]

        # (1) The persisted llm_call event's model is the RESOLVED endpoint, not the
        #     global template — the BUG_0273 display gap that left this stale.
        events = end_events(collector)
        assert len(events) == 1
        assert events[0]['model'] == resolved_model
        assert events[0]['model'] != global_model

        # (2) The [KV_CACHE_MISS] debug line (telemetry.py read of call['model'])
        #     agrees with the bucket rather than tagging the never-served global.
        hits = [m for m in msgs if '[KV_CACHE_MISS]' in m]
        assert len(hits) == 1, f'expected exactly one miss line, got {msgs!r}'
        assert f'model={resolved_model}' in hits[0]
        assert f'model={global_model}' not in hits[0]

        # (3) The cache bucket already pointed at the resolved endpoint (the Option-A
        #     fix that was correct); confirm it still does, unchanged by this fix.
        resolved_key = TelemetryCollector.cache_attribution_key(resolved_base, resolved_model)
        attrib = {r['cache_key']: r for r in collector.get_cache_attribution()}
        assert resolved_key in attrib
        assert attrib[resolved_key]['cache_misses'] == 1
        # ...and the never-served global template row appears nowhere: its call was
        # re-keyed to the resolved endpoint, so it carries 0 llm_calls and get_config_comparison
        # now filters it out entirely (even stronger than "not deflated").
        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        assert fp not in cfgs


# ---------------------------------------------------------------------------
# I-bis. A/B config-fingerprint row re-keyed to the RESOLVED model (BUG_0273)
# ---------------------------------------------------------------------------


class TestConfigStatsResolvedModelRekey:
    """BUG_0273 follow-up: the A/B (config-fingerprint) row is keyed to the model
    that ACTUALLY served the call. A ``use_last_endpoint`` agent's configured
    template model (Swift-1.5) ends up with zero ``llm_calls`` and is dropped from
    the A/B table, while the resolved endpoint (dflash2) carries the traffic.
    Non-``use_last_endpoint`` agents (resolved == configured) are unchanged."""

    def test_use_last_endpoint_rekeys_ab_row_to_resolved_model(self, collector):
        """Configured Swift-1.5, resolved dflash2: the call is credited to dflash2's
        fingerprint; the Swift-1.5 row carries no llm_calls and is filtered out of
        get_config_comparison itself, so API, web UI and dump all agree it is gone."""
        swift_fp = TelemetryCollector.fingerprint_config(model='Swift-1.5')
        collector.record_turn_start('use_last', config_fingerprint=swift_fp,
                                    config_description={'model': 'Swift-1.5'})
        cache_key = TelemetryCollector.cache_attribution_key(
            'http://127.0.0.1:8080/v1', 'dflash2')
        collector.record_llm_call_start('use_last', model='Swift-1.5', cache_key=cache_key)
        # The authoritative serving endpoint is dflash2, NOT the configured template.
        collector.record_llm_call_endpoint('use_last', cache_key, model='dflash2')
        collector.record_token_usage('use_last', prompt_tokens=100, completion_tokens=5,
                                     details={'cached_tokens': 0})
        collector.record_llm_call_end('use_last')
        collector.record_turn_end('use_last')

        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        dflash_fp = TelemetryCollector.fingerprint_config(model='dflash2')

        # (1) The resolved endpoint carries the call, labelled with its own model.
        assert dflash_fp in cfgs
        assert cfgs[dflash_fp]['llm_calls'] == 1
        assert cfgs[dflash_fp]['config_description']['model'] == 'dflash2'

        # (1b) The run was counted at turn start on the CONFIGURED fp, so the resolved
        # row has runs==0 and its per-turn averages are explicitly None (not 0) — the
        # "not computable" signal. Falsifies reverting Requirement 2.
        assert cfgs[dflash_fp]['runs'] == 0
        assert cfgs[dflash_fp]['avg_turn_duration_ms'] is None
        assert cfgs[dflash_fp]['avg_tokens_per_turn'] is None

        # (2) The configured template model served nothing: it is now filtered at the
        # source (get_config_comparison, Requirement 1), so it has NO row on any
        # surface (API, web UI, dump) — not just dropped by the dump renderer.
        assert swift_fp not in cfgs

        # (3) The raw stats still track the configured row (turn_end EVENT keeps its
        # fp for reconciliation, and its run was counted there), but the wall-clock
        # was re-keyed to the resolved row. Assert RAW ms: a sub-ms test turn rounds
        # total_duration_sec to 0.0, which would not falsify reverting edit #3.
        raw = _persisted_state(collector)['_config_stats']
        assert raw[swift_fp]['runs'] >= 1
        assert raw[swift_fp]['total_duration_ms'] == 0
        assert raw[dflash_fp]['total_duration_ms'] > 0

    def test_non_sentinel_agent_ab_row_is_unchanged(self, collector):
        """When the resolved model == the configured model (no use_last_endpoint),
        the re-key is a no-op: exactly one row, on the configured fingerprint,
        carrying the call — never split across a resolved and configured row."""
        normal_fp = TelemetryCollector.fingerprint_config(model='Normal-1.5')
        collector.record_turn_start('normal', config_fingerprint=normal_fp,
                                    config_description={'model': 'Normal-1.5'})
        # Same model, different endpoint (api_base) — fingerprint is model-only,
        # so resolved_fp == normal_fp and no new row is created.
        cache_key = TelemetryCollector.cache_attribution_key(
            'http://127.0.0.1:1234/v1', 'Normal-1.5')
        collector.record_llm_call_start('normal', model='Normal-1.5', cache_key=cache_key)
        collector.record_llm_call_endpoint('normal', cache_key, model='Normal-1.5')
        collector.record_token_usage('normal', prompt_tokens=100, completion_tokens=5,
                                     details={'cached_tokens': 50})
        collector.record_llm_call_end('normal')
        collector.record_turn_end('normal')

        cfgs = {c['config_fingerprint']: c for c in collector.get_config_comparison()}
        # No split: a single unchanged row on the configured fingerprint.
        assert len(cfgs) == 1
        assert normal_fp in cfgs
        assert cfgs[normal_fp]['llm_calls'] == 1
        assert cfgs[normal_fp]['config_description']['model'] == 'Normal-1.5'


# ---------------------------------------------------------------------------
# I-ter. Config fingerprint is model-only (no prompt print)
# ---------------------------------------------------------------------------


class TestFingerprintModelOnly:

    def test_same_model_different_configs_same_fingerprint(self):
        """Same model but different prompts/params/tools/api_base -> SAME fingerprint."""
        base = TelemetryCollector.fingerprint_config(model='qwen3-4b')
        varied = TelemetryCollector.fingerprint_config(
            model='qwen3-4b',
            generate_cfg={
                'temperature': 0.9,
                'max_tokens': 8192
            },
            system_prompt='You are a totally different agent.',
            tools=['read_file', 'write_file'],
            api_base='http://localhost:1234/v1',
        )
        assert base == varied

    def test_different_models_different_fingerprint(self):
        fp_a = TelemetryCollector.fingerprint_config(model='qwen3-4b')
        fp_b = TelemetryCollector.fingerprint_config(model='llama-3-8b')
        assert fp_a != fp_b

    def test_fingerprint_is_stable_string(self):
        """Fingerprint must stay a stable short string for _config_stats/JSONL compat."""
        fp = TelemetryCollector.fingerprint_config(model='qwen3-4b')
        assert isinstance(fp, str)
        assert len(fp) == 12
        # Deterministic across calls.
        assert fp == TelemetryCollector.fingerprint_config(model='qwen3-4b')

    def test_fingerprint_ignores_system_prompt_arg(self):
        """system_prompt no longer influences the fingerprint (prompt print removed)."""
        with_prompt = TelemetryCollector.fingerprint_config(model='m', system_prompt='You are Security_op_091f048b.')
        without_prompt = TelemetryCollector.fingerprint_config(model='m')
        assert with_prompt == without_prompt

    def test_same_model_different_temperature_one_row_first_seen_description(self, collector):
        """Sampling is not part of the grouping key; the description is a first-seen
        snapshot, not a row-wide property (BUG_0131)."""
        fp = TelemetryCollector.fingerprint_config(model='m')
        collector.record_turn_start(
            'inst', config_fingerprint=fp,
            config_description={'model': 'm', 'temperature': 0.1})
        collector.record_turn_end('inst')
        collector.record_turn_start(
            'inst', config_fingerprint=fp,
            config_description={'model': 'm', 'temperature': 0.9})
        collector.record_turn_end('inst')

        # Model-only GROUPING + first-seen description are properties of the underlying
        # per-config stats; a turn with no LLM call is now filtered from
        # get_config_comparison's view (BUG_0273), so assert on the stats directly.
        stats = _persisted_state(collector)['_config_stats']
        assert list(stats) == [fp]      # one row: temperature is not a grouping key
        assert stats[fp]['runs'] == 2
        # Documented first-seen behaviour; the UI must not advertise it as T=.
        assert stats[fp]['config_description']['temperature'] == 0.1

    def test_dna_label_does_not_change_model_only_fingerprint(self, collector):
        """DNA labeling must NOT re-key the model-only bin: same model -> one row,
        fingerprint still sha256(model)[:12]."""
        fp = TelemetryCollector.fingerprint_config(model='m')
        assert len(fp) == 12
        collector.record_turn_start('inst', config_fingerprint=fp)
        collector.record_turn_end('inst')
        assert list(_persisted_state(collector)['_config_stats']) == [fp]  # still model-only keyed


# ---------------------------------------------------------------------------
# I-iter-a. DNA version identity + parallel bin (BUG_0337 Phase 1)
# ---------------------------------------------------------------------------


class TestDnaVersionIdentity:

    def test_dna_version_is_semver_string(self):
        assert isinstance(dna.DNA_VERSION, str)
        parts = dna.DNA_VERSION.split('.')
        assert len(parts) == 3 and all(p.isdigit() for p in parts)

    def test_prompt_hash_is_stable_16hex(self):
        """The module-level PROMPT_HASH constant is a 16-char lowercase hex string."""
        h = dna.PROMPT_HASH
        assert isinstance(h, str) and len(h) == 16
        assert all(c in '0123456789abcdef' for c in h)


class TestDnaComparisonBin:

    def test_dna_bin_aggregates_turn(self, collector):
        """Two turns -> one DNA row with runs=2 and flushed per-turn counters.
        Requires at least one LLM call so the row survives the get_dna_comparison
        ghost-row filter (same convention as get_config_comparison)."""
        fp = TelemetryCollector.fingerprint_config(model='m')
        for _ in range(2):
            collector.record_turn_start('inst', config_fingerprint=fp)
            collector.record_llm_call_start('inst')   # drives llm_calls > 0
            collector.record_llm_call_end('inst')
            collector.record_turn_end('inst')
        rows = collector.get_dna_comparison()
        assert [r['dna_version'] for r in rows] == [dna.DNA_VERSION]
        assert rows[0]['runs'] == 2
        assert rows[0]['llm_calls'] == 2
        assert rows[0]['prompt_hash'] == dna.PROMPT_HASH
        # Persisted bucket exists even when the view would filter (documented ghost rule):
        assert dna.DNA_VERSION in _persisted_state(collector)['_dna_stats']

    def test_zero_llm_call_run_is_filtered_from_dna_view(self, collector):
        """Mirror of BUG_0273 ghost-row convention: a 0-LLM-call run stays in
        raw _dna_stats but is hidden from get_dna_comparison()."""
        collector.record_turn_start('inst')
        collector.record_turn_end('inst')
        assert collector.get_dna_comparison() == []
        row = _persisted_state(collector)['_dna_stats'][dna.DNA_VERSION]
        assert row['runs'] == 1
        assert row['llm_calls'] == 0


# ---------------------------------------------------------------------------
# I-ter. Agent class usage summary
# ---------------------------------------------------------------------------


class TestAgentClassSummary:

    def test_empty_when_no_agent_class_turns(self, collector):
        # A turn without agent_class does not create an entry.
        collector.record_turn_start('inst')
        collector.record_turn_end('inst')
        assert collector.get_agent_class_summary() == []

    def test_accuracy_time_tokens_for_scripted_sequence(self, collector):
        """Two turns for one class: 3 tool calls (2 success, 1 failure) -> ~66.7% accuracy."""
        # Turn 1: two successful tool calls.
        collector.record_turn_start('inst', agent_class='coder')
        collector.record_tool_call_start('inst', 'read_file')
        collector.record_tool_call_end('inst', 'read_file', success=True)
        collector.record_tool_call_start('inst', 'write_file')
        collector.record_tool_call_end('inst', 'write_file', success=True)
        collector.record_llm_call_start('inst', input_tokens_est=100, model='qwen3-4b')
        collector.record_llm_call_end('inst', output_tokens_est=50)
        collector.record_turn_end('inst')

        # Turn 2: one failing tool call.
        collector.record_turn_start('inst', agent_class='coder')
        collector.record_tool_call_start('inst', 'write_file')
        collector.record_tool_call_end('inst', 'write_file', success=False, error='boom')
        collector.record_llm_call_start('inst', input_tokens_est=200, model='qwen3-4b')
        collector.record_llm_call_end('inst', output_tokens_est=80)
        collector.record_turn_end('inst')

        rows = {r['agent_class']: r for r in collector.get_agent_class_summary()}
        assert 'coder' in rows
        row = rows['coder']
        assert row['runs'] == 2
        # tokens_generated = completion tokens only = 50 + 80 = 130
        # (input/prompt tokens 100+200 are NOT generated by the model)
        assert row['tokens_generated'] == 130
        # accuracy = (3 - 1) / 3 * 100 = 66.7
        assert row['tool_usage_accuracy'] == 66.7
        # total_time_sec is a non-negative float (turns actually took some wall time).
        assert isinstance(row['total_time_sec'], float)
        assert row['total_time_sec'] >= 0

    def test_no_tool_calls_gives_null_accuracy(self, collector):
        collector.record_turn_start('inst', agent_class='researcher')
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        collector.record_turn_end('inst')

        rows = {r['agent_class']: r for r in collector.get_agent_class_summary()}
        assert rows['researcher']['tool_usage_accuracy'] is None
        # tokens_generated = completion tokens only (output=5), not input+output (10+5)
        assert rows['researcher']['tokens_generated'] == 5

    def test_multiple_classes_are_separate_rows(self, collector):
        """One model can serve multiple classes -> separate accumulator rows."""
        for cls in ('coder', 'reviewer'):
            collector.record_turn_start('inst', agent_class=cls)
            collector.record_llm_call_start('inst', input_tokens_est=10, model='same-model')
            collector.record_llm_call_end('inst', output_tokens_est=5)
            collector.record_turn_end('inst')

        rows = {r['agent_class']: r for r in collector.get_agent_class_summary()}
        assert set(rows) == {'coder', 'reviewer'}
        assert rows['coder']['runs'] == 1
        assert rows['reviewer']['runs'] == 1

    def test_all_tool_calls_fail_gives_zero_accuracy(self, collector):
        """When every tool call fails, accuracy is exactly 0 (not None)."""
        collector.record_turn_start('inst', agent_class='coder')
        collector.record_tool_call_start('inst', 'read_file')
        collector.record_tool_call_end('inst', 'read_file', success=False, error='e1')
        collector.record_tool_call_start('inst', 'write_file')
        collector.record_tool_call_end('inst', 'write_file', success=False, error='e2')
        collector.record_turn_end('inst')

        rows = {r['agent_class']: r for r in collector.get_agent_class_summary()}
        assert rows['coder']['tool_usage_accuracy'] == 0.0

    def test_summary_rows_sorted_by_agent_class(self, collector):
        """get_agent_class_summary returns rows sorted by agent_class name."""
        for cls in ('reviewer', 'coder', 'orchestrator'):
            collector.record_turn_start('inst', agent_class=cls)
            collector.record_llm_call_start('inst', input_tokens_est=1, model='m')
            collector.record_llm_call_end('inst', output_tokens_est=1)
            collector.record_turn_end('inst')

        names = [r['agent_class'] for r in collector.get_agent_class_summary()]
        assert names == sorted(names) == ['coder', 'orchestrator', 'reviewer']

    def test_llm_calls_attributed_to_agent_class(self, collector):
        """Each LLM call inside a turn is attributed to that instance's agent class."""
        collector.record_turn_start('inst', agent_class='coder')
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst', output_tokens_est=5)

        rows = {r['agent_class']: r for r in collector.get_agent_class_summary()}
        assert rows['coder']['llm_calls'] == 1

        # A second call within the same (still-active) turn -> 2.
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        rows = {r['agent_class']: r for r in collector.get_agent_class_summary()}
        assert rows['coder']['llm_calls'] == 2

    def test_no_active_turn_not_attributed(self, collector):
        """An LLM call with NO active turn is not attributed anywhere (no crash, no row)."""
        collector.record_llm_call_start('ghost', input_tokens_est=10, model='m')
        collector.record_llm_call_end('ghost', output_tokens_est=5)
        assert collector.get_agent_class_summary() == []

    def test_empty_agent_class_not_attributed(self, collector):
        """An LLM call inside a turn with an empty agent_class is not attributed."""
        collector.record_turn_start('inst')  # agent_class defaults to ""
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        collector.record_turn_end('inst')
        assert collector.get_agent_class_summary() == []

    def test_sub_agent_calls_isolated_per_class(self, collector):
        """Two instances with different agent classes each count only their own calls."""
        # "coder" makes 2 calls; "researcher" makes 1 call.
        for _ in range(2):
            collector.record_turn_start('worker_a', agent_class='coder')
            collector.record_llm_call_start('worker_a', input_tokens_est=10, model='m')
            collector.record_llm_call_end('worker_a', output_tokens_est=5)
            collector.record_turn_end('worker_a')

        collector.record_turn_start('worker_b', agent_class='researcher')
        collector.record_llm_call_start('worker_b', input_tokens_est=10, model='m')
        collector.record_llm_call_end('worker_b', output_tokens_est=5)
        collector.record_turn_end('worker_b')

        rows = {r['agent_class']: r for r in collector.get_agent_class_summary()}
        assert rows['coder']['llm_calls'] == 2
        assert rows['researcher']['llm_calls'] == 1

    def test_llm_calls_key_present_with_default_zero(self, collector):
        """A class that had turns but zero LLM calls still reports llm_calls == 0."""
        collector.record_turn_start('inst', agent_class='coder')
        # No LLM call — only a tool call.
        collector.record_tool_call_start('inst', 'read_file')
        collector.record_tool_call_end('inst', 'read_file', success=True)
        collector.record_turn_end('inst')

        rows = {r['agent_class']: r for r in collector.get_agent_class_summary()}
        assert 'coder' in rows
        assert rows['coder']['llm_calls'] == 0


# ---------------------------------------------------------------------------
# I-quad. Live per-config / per-class aggregation (Fix B)
# ---------------------------------------------------------------------------
# Per-config and per-class counters are now accumulated LIVE inside the recorders
# (turn_start / llm_call_end / tool_call_end / loop_detected / compression) instead of
# being flushed once in record_turn_end. These tests prove the values are visible BEFORE
# turn_end AND that turn_end does NOT re-add them (a MOVE, not a copy — no double count).


class TestLivePerConfigClassAggregation:
    FP = 'fp_live'

    def cfg_row(self, collector):
        return {c['config_fingerprint']: c for c in collector.get_config_comparison()}[self.FP]

    def cls_row(self, collector):
        return {r['agent_class']: r for r in collector.get_agent_class_summary()}['coder']

    def test_runs_live_before_turn_end(self, collector):
        """runs is incremented at turn_start — visible before any turn_end."""
        collector.record_turn_start('inst', config_fingerprint=self.FP, agent_class='coder')
        # get_config_comparison now filters zero-llm-call rows (BUG_0273); serve one
        # call so the row is visible, still asserted BEFORE turn_end.
        collector.record_llm_call_start('inst', model='m')
        collector.record_llm_call_end('inst')
        # BEFORE turn_end:
        assert self.cfg_row(collector)['runs'] == 1
        assert self.cls_row(collector)['runs'] == 1

    def test_llm_calls_and_tokens_live_before_turn_end(self, collector):
        """llm_calls + input/output tokens (config) and tokens_generated (class) update live."""
        collector.record_turn_start('inst', config_fingerprint=self.FP, agent_class='coder')
        collector.record_llm_call_start('inst', input_tokens_est=120, model='m')
        collector.record_llm_first_token('inst')
        collector.record_llm_call_end('inst', output_tokens_est=45)

        # BEFORE turn_end:
        cfg = self.cfg_row(collector)
        assert cfg['llm_calls'] == 1
        assert cfg['input_tokens_est'] == 120
        assert cfg['output_tokens_est'] == 45
        assert self.cls_row(collector)['tokens_generated'] == 45

    def test_tool_calls_and_failures_live_before_turn_end(self, collector):
        """A failing tool updates per-config per-name counts and class accuracy live."""
        collector.record_turn_start('inst', config_fingerprint=self.FP, agent_class='coder')
        # get_config_comparison now filters zero-llm-call rows (BUG_0273); serve one
        # call so the row is visible, still asserted BEFORE turn_end.
        collector.record_llm_call_start('inst', model='m')
        collector.record_llm_call_end('inst')
        # one success + one failure for "write_file"
        collector.record_tool_call_start('inst', 'write_file')
        collector.record_tool_call_end('inst', 'write_file', success=True)
        collector.record_tool_call_start('inst', 'write_file')
        collector.record_tool_call_end('inst', 'write_file', success=False, error='boom')

        # BEFORE turn_end:
        cfg = self.cfg_row(collector)
        assert cfg['tool_calls'] == 2
        eff = cfg['tool_effectiveness']['write_file']
        assert eff['total'] == 2
        assert eff['success_rate'] == 50.0
        # class accuracy reflects the failure live: (2 - 1)/2 = 50.0
        assert self.cls_row(collector)['tool_usage_accuracy'] == 50.0

    def test_loops_and_retries_live_before_turn_end(self, collector):
        """record_loop_detected(auto_rolled_back=True) updates config loops + retries live."""
        collector.record_turn_start('inst', config_fingerprint=self.FP, agent_class='coder')
        # get_config_comparison now filters zero-llm-call rows (BUG_0273); serve one
        # call so the row is visible, still asserted BEFORE turn_end.
        collector.record_llm_call_start('inst', model='m')
        collector.record_llm_call_end('inst')
        collector.record_loop_detected('inst', 'stuck', auto_rolled_back=True)

        # BEFORE turn_end:
        cfg = self.cfg_row(collector)
        assert cfg['loops_detected'] == 1
        assert cfg['retries'] == 1

    def test_no_double_count_full_turn(self, collector):
        """CRITICAL regression: a full turn then turn_end must NOT re-add live counters.

        Captures the per-config/per-class values BEFORE turn_end, ends the turn, and asserts
        the SAME values after — proving record_turn_end is a no-op for the moved counters.
        """
        N_LLM = 3
        M_TOOLS = 2  # one success + one failure

        collector.record_turn_start('inst', config_fingerprint=self.FP, agent_class='coder')
        for _ in range(N_LLM):
            collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
            collector.record_llm_first_token('inst')
            collector.record_llm_call_end('inst', output_tokens_est=20)
        collector.record_tool_call_start('inst', 'read_file')
        collector.record_tool_call_end('inst', 'read_file', success=True)
        collector.record_tool_call_start('inst', 'write_file')
        collector.record_tool_call_end('inst', 'write_file', success=False, error='e')
        collector.record_loop_detected('inst', 'stuck', auto_rolled_back=True)
        collector.record_compression('inst', 0.5, tokens_before=100, tokens_after=50)

        # ---- capture live values BEFORE turn_end ----
        cfg_before = self.cfg_row(collector)
        cls_before = self.cls_row(collector)
        before = {
            'runs': cfg_before['runs'],
            'llm_calls': cfg_before['llm_calls'],
            'tool_calls': cfg_before['tool_calls'],
            'input_tokens_est': cfg_before['input_tokens_est'],
            'output_tokens_est': cfg_before['output_tokens_est'],
            'loops_detected': cfg_before['loops_detected'],
            'retries': cfg_before['retries'],
            'total_compressions': _persisted_state(collector)['_config_stats'][self.FP]['total_compressions'],
            'cls_runs': cls_before['runs'],
            'cls_tokens_generated': cls_before['tokens_generated'],
            # get_agent_class_summary() exposes tool_usage_accuracy (derived), not the raw
            # tool_calls count, so read it straight from the internal accumulator.
            'cls_tool_calls': _persisted_state(collector)['_agent_class_stats']['coder']['tool_calls'],
            # Per-name tool breakdowns + class failures (explicit guards against
            # double-counting that a total alone wouldn't catch if offsets cancelled).
            'cfg_tool_by_name': dict(_persisted_state(collector)['_config_stats'][self.FP]['tool_calls_by_name']),
            'cfg_tool_fail_by_name': dict(_persisted_state(collector)['_config_stats'][self.FP]['tool_failures_by_name']),
            'cls_tool_failures': _persisted_state(collector)['_agent_class_stats']['coder']['tool_failures'],
        }

        # sanity: live values are already correct mid-turn
        assert before['runs'] == 1
        assert before['llm_calls'] == N_LLM
        assert before['tool_calls'] == M_TOOLS
        assert before['input_tokens_est'] == N_LLM * 10
        assert before['output_tokens_est'] == N_LLM * 20
        assert before['loops_detected'] == 1
        assert before['retries'] == 1
        assert before['total_compressions'] == 1
        assert before['cls_runs'] == 1
        assert before['cls_tokens_generated'] == N_LLM * 20
        assert before['cls_tool_calls'] == M_TOOLS

        # ---- end the turn ----
        collector.record_turn_end('inst')

        # ---- after turn_end, moved counters must be UNCHANGED (move, not copy) ----
        cfg_after = self.cfg_row(collector)
        cls_after = self.cls_row(collector)
        assert cfg_after['runs'] == before['runs']
        assert cfg_after['llm_calls'] == before['llm_calls']
        assert cfg_after['tool_calls'] == before['tool_calls']
        assert cfg_after['input_tokens_est'] == before['input_tokens_est']
        assert cfg_after['output_tokens_est'] == before['output_tokens_est']
        assert cfg_after['loops_detected'] == before['loops_detected']
        assert cfg_after['retries'] == before['retries']
        assert _persisted_state(collector)['_config_stats'][self.FP]['total_compressions'] == before['total_compressions']
        assert cls_after['runs'] == before['cls_runs']
        assert cls_after['tokens_generated'] == before['cls_tokens_generated']
        assert _persisted_state(collector)['_agent_class_stats']['coder']['tool_calls'] == before['cls_tool_calls']
        # Per-name breakdowns + class failures must also be unchanged (no re-flush).
        assert dict(_persisted_state(collector)['_config_stats'][self.FP]['tool_calls_by_name']) == before['cfg_tool_by_name']
        assert dict(_persisted_state(collector)['_config_stats'][self.FP]['tool_failures_by_name']) == before['cfg_tool_fail_by_name']
        assert _persisted_state(collector)['_agent_class_stats']['coder']['tool_failures'] == before['cls_tool_failures']

    def test_duration_zero_before_positive_after_turn_end(self, collector):
        """total_duration_sec is 0 while the turn is in progress and > 0 after it ends."""
        collector.record_turn_start('inst', config_fingerprint=self.FP)
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_first_token('inst')
        collector.record_llm_call_end('inst', output_tokens_est=5)

        # BEFORE turn_end: no completed time yet.
        assert self.cfg_row(collector)['total_duration_sec'] == 0

        collector.record_turn_end('inst')
        # AFTER turn_end: duration reflects the (tiny but real) elapsed wall time.
        assert self.cfg_row(collector)['total_duration_sec'] >= 0
        # A completed turn must register *some* duration > 0 in practice; guard only that
        # it's a non-negative number and the field is populated (perf_counter guarantees >0).
        assert _persisted_state(collector)['_config_stats'][self.FP]['total_duration_ms'] > 0

    def test_compression_not_double_counted(self, collector):
        """record_compression bumps per-config total_compressions live; turn_end must NOT add again.

        Regression for the latent double-count (record_turn_end used to add turn["compressions"]).
        """
        collector.record_turn_start('inst', config_fingerprint=self.FP)
        collector.record_compression('inst', 0.5, tokens_before=100, tokens_after=50)

        # BEFORE turn_end: exactly 1.
        assert _persisted_state(collector)['_config_stats'][self.FP]['total_compressions'] == 1

        collector.record_turn_end('inst')
        # AFTER turn_end: still exactly 1 (NOT 2).
        assert _persisted_state(collector)['_config_stats'][self.FP]['total_compressions'] == 1


# ---------------------------------------------------------------------------
# I2. Skill usage summary (per-skill accumulator)
# ---------------------------------------------------------------------------


class TestSkillUsageSummary:

    def test_empty_when_nothing_recorded(self, collector):
        assert collector.get_skill_usage_summary() == []

    def test_single_record(self, collector):
        collector.record_skills_loaded('coder', ['docker-best-practices'], 'explicit')
        rows = collector.get_skill_usage_summary()
        assert len(rows) == 1
        r = rows[0]
        assert r['skill'] == 'docker-best-practices'
        assert r['loads'] == 1
        assert r['agent_classes'] == ['coder']
        assert r['top_mode'] == 'explicit'

    def test_same_skill_two_agent_classes(self, collector):
        """Same skill loaded by two classes -> loads=2, both classes listed."""
        collector.record_skills_loaded('coder', ['httpx-connection-pooling'], 'auto')
        collector.record_skills_loaded('researcher', ['httpx-connection-pooling'], 'auto')
        rows = {r['skill']: r for r in collector.get_skill_usage_summary()}
        r = rows['httpx-connection-pooling']
        assert r['loads'] == 2
        assert r['agent_classes'] == ['coder', 'researcher']

    def test_multiple_modes_top_mode_majority(self, collector):
        """top_mode picks the majority; ties broken alphabetically."""
        collector.record_skills_loaded('coder', ['skill-x'], 'auto')
        collector.record_skills_loaded('coder', ['skill-x'], 'auto')
        collector.record_skills_loaded('coder', ['skill-x'], 'explicit')
        rows = {r['skill']: r for r in collector.get_skill_usage_summary()}
        assert rows['skill-x']['top_mode'] == 'auto'

    def test_top_mode_tie_broken_alphabetically(self, collector):
        collector.record_skills_loaded('coder', ['skill-y'], 'runtime')
        collector.record_skills_loaded('coder', ['skill-y'], 'advisor')
        rows = {r['skill']: r for r in collector.get_skill_usage_summary()}
        # advisor (1) vs runtime (1) -> alphabetical winner is "advisor".
        assert rows['skill-y']['top_mode'] == 'advisor'

    def test_dedupe_within_single_call(self, collector):
        """Duplicate names within one call count once."""
        collector.record_skills_loaded('coder', ['dup', 'dup'], 'explicit')
        rows = {r['skill']: r for r in collector.get_skill_usage_summary()}
        assert rows['dup']['loads'] == 1

    def test_sorted_by_loads_desc_then_name(self, collector):
        collector.record_skills_loaded('a', ['bbb'], 'auto')
        collector.record_skills_loaded('a', ['aaa'], 'auto')
        collector.record_skills_loaded('a', ['aaa'], 'auto')
        rows = collector.get_skill_usage_summary()
        assert [r['skill'] for r in rows] == ['aaa', 'bbb']

    def test_noop_on_empty_and_none(self, collector):
        collector.record_skills_loaded('coder', [], 'explicit')
        collector.record_skills_loaded('coder', None, 'explicit')
        assert collector.get_skill_usage_summary() == []


class TestSkillAdvisorCountersInSummary:
    """The advisor session counters must be surfaced by get_session_summary()."""

    def test_advisor_counters_present_and_zero_by_default(self, collector):
        s = collector.get_session_summary()
        assert s['skill_advisor_calls'] == 0
        assert s['skill_advisor_denials'] == 0
        assert s['skill_advisor_fallbacks'] == 0

    def test_advisor_counters_increment_and_surface(self, collector):
        collector.record_skill_advisor_decision('inst', 'approve')
        collector.record_skill_advisor_decision('inst', 'deny')
        collector.record_skill_advisor_decision('inst', 'ambiguous', was_fallback=True)
        s = collector.get_session_summary()
        assert s['skill_advisor_calls'] == 3
        assert s['skill_advisor_denials'] == 1
        assert s['skill_advisor_fallbacks'] == 1


# ---------------------------------------------------------------------------
# J. Event log
# ---------------------------------------------------------------------------


class TestEventLog:

    def test_recent_events_have_type_and_timestamp(self, collector):
        collector.record_turn_start('inst')
        collector.record_loop_detected('inst', 'stuck', loop_type='inner')
        collector.record_auto_continue('inst', 'malformed')
        collector.record_compression('inst', 0.5)
        events = collector.get_recent_events(count=20)
        assert len(events) > 0
        for e in events:
            assert isinstance(e, dict)
            assert 'type' in e
            assert 'timestamp' in e

    def test_every_record_carries_dna_label(self, collector):
        """BUG_0337 Phase 1: dna_version + prompt_hash stamped on every record
        (session_start, turn_start, turn_end, …) via the _write_to_file choke point."""
        collector.record_turn_start('inst')
        collector.record_tool_call_start('inst', 'read_file')
        collector.record_tool_call_end('inst', 'read_file', success=True)
        collector.record_turn_end('inst')
        events = collector.get_recent_events(count=50)
        assert len(events) >= 4
        for e in events:
            assert e.get('dna_version') == dna.DNA_VERSION
            assert e.get('prompt_hash') == dna.PROMPT_HASH

    def test_get_recent_events_respects_count(self, collector):
        for _ in range(5):
            collector.record_auto_continue('inst', 'malformed')
        # Plus the initial session_start event written at construction.
        events = collector.get_recent_events(count=3)
        assert len(events) == 3

    def test_session_start_event_written_on_init(self, collector):
        events = collector.get_recent_events(count=50)
        types = [e['type'] for e in events]
        assert 'session_start' in types


# ---------------------------------------------------------------------------
# K. User-turn counting (total_user_runs)
# ---------------------------------------------------------------------------


class TestUserTurnCounting:
    """``total_user_runs`` counts fresh agent runs/budgets, independently of the
    run-cycle counter ``total_runs``."""

    def test_fresh_collector_defaults_to_zero_and_key_present(self, collector):
        s = collector.get_session_summary()
        assert 'total_user_runs' in s
        assert s['total_user_runs'] == 0

    def test_record_user_turn_accumulates(self, collector):
        for _ in range(4):
            collector.record_user_turn('inst')
        assert collector.get_session_summary()['total_user_runs'] == 4

    def test_independent_of_total_runs(self, collector):
        # Run cycles and user turns are separate counters.
        collector.record_turn_start('inst')
        collector.record_turn_end('inst')
        collector.record_user_turn('inst')
        s = collector.get_session_summary()
        assert s['total_runs'] == 1
        assert s['total_user_runs'] == 1


# ---------------------------------------------------------------------------
# L. Engine-level first-turn semantics (_consume_turn)
# ---------------------------------------------------------------------------


class _FakeInstance:
    """Minimal stand-in exposing only what ``_consume_turn`` touches."""

    def __init__(self, name='inst'):
        self.instance_name = name
        self._turn_consumed = False


def _make_engine_with_telemetry(collector):
    from agent_cascade.execution_engine import ExecutionEngine

    class _Pool:
        telemetry = collector

    return ExecutionEngine(_Pool())


class TestConsumeTurnFirstTurnSemantics:
    """Drive ``ExecutionEngine._consume_turn`` directly to verify the first-consumption
    of a run records exactly one user turn."""

    def test_k_consumptions_record_one_user_turn(self, collector):
        engine = _make_engine_with_telemetry(collector)
        inst = _FakeInstance()
        turns = 10
        for _ in range(5):  # simulate K LLM iterations within one run
            turns = engine._consume_turn(inst, turns)
        assert turns == 5
        assert collector.get_session_summary()['total_user_runs'] == 1

    def test_consecutive_runs_same_instance(self, collector):
        """Two full runs on the same instance (flag reset between) → exactly 2 user turns."""
        engine = _make_engine_with_telemetry(collector)
        inst = _FakeInstance()
        # Run 1: several iterations.
        setattr(inst, '_turn_consumed', False)
        for _ in range(4):
            engine._consume_turn(inst, 10)
        # Run 2: fresh budget on the same instance.
        setattr(inst, '_turn_consumed', False)
        for _ in range(2):
            engine._consume_turn(inst, 10)
        assert collector.get_session_summary()['total_user_runs'] == 2

    def test_no_consumption_records_nothing(self, collector):
        """A run that exits before consuming any budget records no user turn.

        Models an early-exit path (e.g. terminal stop) where _consume_turn is never
        called: the flag stays False and total_user_runs stays 0.
        """
        _make_engine_with_telemetry(collector)
        inst = _FakeInstance()
        # No budget consumption occurs (early exit before the turn loop).
        assert collector.get_session_summary()['total_user_runs'] == 0

    def test_pre_llm_first_iteration_counts_one(self, collector):
        """A pre-LLM consumption as the very first consumption records exactly one user turn."""
        engine = _make_engine_with_telemetry(collector)
        inst = _FakeInstance()
        turns_wrapper = [10]
        # Simulate _pre_llm_checks consuming on iteration 1 (e.g. async injection pending).
        turns_wrapper[0] = engine._consume_turn(inst, turns_wrapper[0])
        assert collector.get_session_summary()['total_user_runs'] == 1
        # A subsequent normal-iteration consumption in the same run must NOT add another.
        turns_wrapper[0] = engine._consume_turn(inst, turns_wrapper[0])
        assert collector.get_session_summary()['total_user_runs'] == 1

    def test_flag_reset_per_run(self, collector):
        """After a run consumes, resetting _turn_consumed=False (run start) makes the next
        consumption count a fresh user turn — so a recalled/reused instance counts again."""
        engine = _make_engine_with_telemetry(collector)
        inst = _FakeInstance()
        engine._consume_turn(inst, 10)
        assert collector.get_session_summary()['total_user_runs'] == 1
        # run() start resets the flag:
        setattr(inst, '_turn_consumed', False)
        engine._consume_turn(inst, 10)
        assert collector.get_session_summary()['total_user_runs'] == 2

    def test_no_telemetry_is_safe(self):
        """_consume_turn must not raise when no telemetry collector is attached."""
        from agent_cascade.execution_engine import ExecutionEngine

        class _NoTelPool:
            pass  # no `telemetry` attribute → _telemetry() returns None

        engine = ExecutionEngine(_NoTelPool())
        inst = _FakeInstance()
        result = engine._consume_turn(inst, 5)
        assert result == 4


class TestSessionTimeTotals:
    """Raw session time totals + honest labels (BUG_0130)."""

    def _run_one_of_each(self, collector):
        collector.record_turn_start('inst', config_fingerprint='fp', agent_class='coder')
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_first_token('inst')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        collector.record_tool_call_start('inst', 'read_file')
        collector.record_tool_call_end('inst', 'read_file', success=True)
        collector.record_tool_call_start('inst', 'call_agent')
        collector.record_tool_call_end('inst', 'call_agent', success=True, is_call_agent=True)
        collector.record_turn_end('inst')

    def test_raw_totals_present_and_match_events(self, collector):
        self._run_one_of_each(collector)
        s = collector.get_session_summary()
        for key in ('total_llm_latency_ms', 'total_ttft_ms', 'total_streaming_time_ms',
                    'total_tool_latency_ms', 'total_turn_time_ms'):
            assert key in s, f'missing raw total {key}'

        llm = [e for e in collector.events if e['type'] == 'llm_call'][0]
        # Scripted calls are sub-millisecond, so compare (no >0 lower bound); the
        # point is that the raw total is exposed and not smaller than the event.
        assert s['total_llm_latency_ms'] >= llm['latency_ms'] >= 0

        turns = [e for e in collector.events if e['type'] == 'turn_end']
        assert s['total_turn_time_ms'] == pytest.approx(
            sum(e['duration_ms'] for e in turns), abs=1.0)

        assert s['wallclock_ms'] == pytest.approx(
            s['total_llm_latency_ms'] + s['total_tool_latency_ms'])

    def test_wallclock_excludes_call_agent_wait(self, collector):
        collector.record_turn_start('inst', agent_class='orchestrator')
        collector.record_tool_call_start('inst', 'call_agent')
        collector.record_tool_call_end('inst', 'call_agent', success=True, is_call_agent=True)
        collector.record_turn_end('inst')

        s = collector.get_session_summary()
        # The delegation wait is reported separately and never folded into wallclock.
        assert s['call_agent_latency_ms'] >= 0
        assert s['wallclock_ms'] == 0.0


# ---------------------------------------------------------------------------
# J-quad. Config vs Agent-Class time reconciliation (BUG_0126)
# ---------------------------------------------------------------------------


class TestConfigClassTimeReconciliation:
    """The Config Fingerprint and Agent Class Usage tables must expose the same
    time measures so that their row sums reconcile.

    Config ``total_duration_sec`` and class ``total_time_sec`` are the same
    turn wall-clock; config ``total_llm_latency_sec`` and class ``llm_time_sec``
    are the same per-call LLM latency. They used to be incomparable because the
    config table surfaced streaming-only time under a "Total Time" header while
    the class table surfaced turn wall-clock.
    """

    @staticmethod
    def _fp(model):
        return TelemetryCollector.fingerprint_config(model=model)

    def _run_turn(self, collector, inst, model, cls, tool='read_file',
                  is_call_agent=False, output=5):
        collector.record_turn_start(
            inst, config_fingerprint=self._fp(model), agent_class=cls)
        collector.record_llm_call_start(inst, input_tokens_est=10, model=model)
        collector.record_llm_first_token(inst)
        collector.record_llm_call_end(inst, output_tokens_est=output)
        collector.record_tool_call_start(inst, tool)
        collector.record_tool_call_end(inst, tool, success=True,
                                       is_call_agent=is_call_agent)
        collector.record_turn_end(inst)

    def test_time_sums_reconcile_across_tables(self, collector):
        # Two models, two classes, interleaved.
        self._run_turn(collector, 'a', 'model-a', 'coder')
        self._run_turn(collector, 'b', 'model-b', 'researcher')
        self._run_turn(collector, 'a', 'model-a', 'coder')

        configs = collector.get_config_comparison()
        classes = collector.get_agent_class_summary()

        assert round(sum(c['total_duration_sec'] for c in configs), 1) == \
            round(sum(c['total_time_sec'] for c in classes), 1)

        cfg_llm = round(sum(c['total_llm_latency_sec'] for c in configs), 1)
        cls_llm = round(sum(c['llm_time_sec'] for c in classes), 1)
        assert cfg_llm == cls_llm

        # Rounded seconds can legitimately be 0.0 for sub-millisecond scripted
        # calls, so prove the reconciliation on the raw accumulators too.
        cfg_llm_ms = sum(cs['total_llm_latency_ms']
                         for cs in collector._config_stats.values())
        cls_llm_ms = sum(cs['total_llm_latency_ms']
                         for cs in collector._agent_class_stats.values())
        assert cfg_llm_ms > 0
        assert cfg_llm_ms == pytest.approx(cls_llm_ms)

        cfg_turn_ms = sum(cs['total_duration_ms']
                          for cs in collector._config_stats.values())
        cls_turn_ms = sum(cs['total_time_ms']
                          for cs in collector._agent_class_stats.values())
        assert cfg_turn_ms == pytest.approx(cls_turn_ms)

        for c in configs:
            assert {'total_duration_sec', 'total_llm_latency_sec',
                    'total_ttft_sec', 'total_streaming_time_sec'} <= set(c)
        for r in classes:
            assert {'total_time_sec', 'llm_time_sec', 'streaming_time_sec',
                    'tool_time_sec', 'call_agent_time_sec'} <= set(r)

    def test_call_agent_wait_is_separate_from_tool_time(self, collector):
        self._run_turn(collector, 'a', 'model-a', 'orchestrator',
                       tool='call_agent', is_call_agent=True)
        row = collector.get_agent_class_summary()[0]
        assert row['call_agent_time_sec'] >= 0
        # call_agent wait must not be folded into the class tool time (it would
        # double-count the child agent's own LLM/tool time).
        assert row['tool_time_sec'] == 0.0

    def test_turn_events_carry_agent_class_and_time_breakdown(self, collector):
        """turn_start/turn_end expose agent_class + the per-turn time breakdown (BUG_0129)."""
        collector.record_turn_start('inst', config_fingerprint='fp', agent_class='coder')
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_first_token('inst')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        collector.record_tool_call_start('inst', 'read_file')
        collector.record_tool_call_end('inst', 'read_file', success=True)
        collector.record_tool_call_start('inst', 'call_agent')
        collector.record_tool_call_end('inst', 'call_agent', success=True, is_call_agent=True)
        collector.record_turn_end('inst')

        starts = [e for e in collector.events if e['type'] == 'turn_start']
        ends = [e for e in collector.events if e['type'] == 'turn_end']
        assert starts[0]['agent_class'] == 'coder'
        end = ends[0]
        assert end['agent_class'] == 'coder'
        for key in ('llm_latency_ms', 'ttft_ms', 'streaming_time_ms',
                    'tool_latency_ms', 'call_agent_latency_ms'):
            assert key in end
            assert end[key] >= 0

        # The turn's LLM latency equals the sum of its llm_call events (rounded
        # to 0.1 ms each, so allow the accumulated rounding slop).
        llm_events = [x for x in collector.events if x['type'] == 'llm_call']
        assert end['llm_latency_ms'] == pytest.approx(
            sum(x['latency_ms'] for x in llm_events), abs=0.5)

    def test_turn_events_reproduce_class_llm_time(self, collector):
        """Replaying turn_end events reproduces the live class LLM time (BUG_0129)."""
        self._run_turn(collector, 'a', 'model-a', 'coder')
        self._run_turn(collector, 'b', 'model-b', 'researcher')

        replay_ms = {}
        for e in collector.events:
            if e['type'] == 'turn_end':
                replay_ms[e['agent_class']] = (
                    replay_ms.get(e['agent_class'], 0.0) + e['llm_latency_ms'])

        for row in collector.get_agent_class_summary():
            assert replay_ms[row['agent_class']] == pytest.approx(
                row['llm_time_sec'] * 1000, abs=2.0)

    def test_session_end_persists_class_and_skill_tables(self, collector):
        """session_end carries the agent-class and skill tables, not just configs (BUG_0129)."""
        collector.record_turn_start('inst', config_fingerprint='fp', agent_class='coder')
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        collector.record_turn_end('inst')
        collector.record_skills_loaded('coder', ['alpha'], 'auto')

        expected_classes = collector.get_agent_class_summary()
        expected_skills = collector.get_skill_usage_summary()
        collector.record_session_end()

        end = [e for e in collector.events if e['type'] == 'session_end'][-1]
        assert end['agent_class_comparison'] == expected_classes
        assert end['skill_usage'] == expected_skills
        assert end['agent_class_comparison'][0]['agent_class'] == 'coder'

    def test_turn_without_class_counts_only_in_config(self, collector):
        collector.record_turn_start('inst', config_fingerprint=self._fp('m'),
                                    agent_class='')
        collector.record_llm_call_start('inst', input_tokens_est=10, model='m')
        collector.record_llm_call_end('inst', output_tokens_est=5)
        collector.record_turn_end('inst')

        assert collector.get_agent_class_summary() == []
        configs = collector.get_config_comparison()
        assert len(configs) == 1
        assert configs[0]['total_duration_sec'] >= 0
        assert configs[0]['total_llm_latency_sec'] >= 0


# ---------------------------------------------------------------------------
# Hint-usage telemetry (BUG_0311)
# ---------------------------------------------------------------------------


class TestHintTelemetry:

    _HINT_KEYS = (
        'total_hints_posted', 'hint_memory_entries', 'hint_skill_entries',
        'total_hint_chars', 'total_memories_actioned', 'memory_action_rate',
    )

    def test_fresh_collector_hint_defaults_and_rate_none(self, collector):
        """Fresh session: all hint counters 0 and memory_action_rate is None (div guard)."""
        s = collector.get_session_summary()
        for k in ('total_hints_posted', 'hint_memory_entries',
                  'hint_skill_entries', 'total_hint_chars', 'total_memories_actioned'):
            assert s[k] == 0, f'{k} should default to 0'
        assert s['memory_action_rate'] is None  # no entries posted → n/a, not 0%

    def test_record_hint_accumulates_counters(self, collector):
        collector.record_hint('inst', 'coder', n_memories=2, n_skills=1, char_count=400)
        collector.record_hint('inst', 'coder', n_memories=3, n_skills=0, char_count=100)
        s = collector.get_session_summary()
        assert s['total_hints_posted'] == 2
        assert s['hint_memory_entries'] == 5
        assert s['hint_skill_entries'] == 1
        assert s['total_hint_chars'] == 500

    # ── BUG_0617: session-scoped, hint-attributed per-skill hint_loaded ──
    def test_fresh_collector_hint_attributed_dicts_empty(self, collector):
        """Reset semantics: a fresh collector starts with empty per-skill dicts."""
        s = collector.get_session_summary()
        assert s['hinted_this_session'] == {}
        assert s['hint_loaded'] == {}

    def test_record_hint_populates_hinted_this_session_per_skill(self, collector):
        collector.record_hint('inst', 'coder', n_memories=2, n_skills=2, char_count=400,
                              skill_names=['Foo', 'Bar'])
        s = collector.get_session_summary()
        assert s['hinted_this_session'] == {'foo': 1, 'bar': 1}   # lower-cased
        # Aggregate counters still increment (regression guard: unchanged by BUG_0617).
        assert s['total_hints_posted'] == 1
        assert s['hint_skill_entries'] == 2
        # Second delivery of the SAME names bumps each again (per-delivery counting).
        collector.record_hint('inst', 'coder', n_memories=0, n_skills=2, char_count=100,
                              skill_names=['Foo', 'Bar'])
        assert collector.get_session_summary()['hinted_this_session'] == {'foo': 2, 'bar': 2}

    def test_record_hint_without_skill_names_leaves_dicts_empty(self, collector):
        """None-safe: aggregate counters work and hinted_this_session stays empty when omitted."""
        collector.record_hint('inst', 'coder', 2, 1, 400)   # positional, no skill_names
        s = collector.get_session_summary()
        assert s['total_hints_posted'] == 1
        assert s['hint_skill_entries'] == 1
        assert s['hinted_this_session'] == {}

    def test_hint_loaded_counts_only_hinted_skill_case_insensitive(self, collector):
        """A load whose lower-cased name was hinted counts (load name casing differs)."""
        collector.record_hint('inst', 'coder', 1, 1, 200, skill_names=['foo'])
        collector.record_skills_loaded('coder', ['Foo'], 'runtime')   # different casing
        assert collector.get_session_summary()['hint_loaded'] == {'foo': 1}

    def test_hint_loaded_absent_for_unhinted_skill(self, collector):
        """A load of a skill never hinted this session is NOT attributed."""
        collector.record_skills_loaded('coder', ['unhinted'], 'runtime')
        assert 'unhinted' not in collector.get_session_summary()['hint_loaded']

    def test_hint_loaded_per_skill_not_aggregate(self, collector):
        """Two hinted+loaded skills produce two separate keys with correct counts."""
        collector.record_hint('inst', 'coder', 1, 2, 300, skill_names=['Alpha', 'beta'])
        collector.record_skills_loaded('coder', ['alpha', 'beta'], 'runtime')
        assert collector.get_session_summary()['hint_loaded'] == {'alpha': 1, 'beta': 1}

    def test_hint_loaded_ticket_scenario_hinted5_loaded2(self, collector):
        """Ticket §32: hint foo 5×, load foo 2× (two distinct calls) → hinted 5, loaded 2."""
        for _ in range(5):
            collector.record_hint('inst', 'coder', 1, 1, 100, skill_names=['foo'])
        # Two distinct load calls (each its own dedupe scope) → two attributed loads.
        collector.record_skills_loaded('coder', ['foo'], 'runtime')
        collector.record_skills_loaded('coder', ['foo'], 'runtime')
        s = collector.get_session_summary()
        assert s['hinted_this_session'] == {'foo': 5}
        assert s['hint_loaded'] == {'foo': 2}

    def test_record_memory_actioned_and_action_rate(self, collector):
        """memory_action_rate = total_memories_actioned / hint_memory_entries."""
        collector.record_hint('inst', 'coder', n_memories=4, n_skills=0, char_count=800)
        collector.record_memory_actioned('inst', 'a.md')
        collector.record_memory_actioned('inst', 'b.md')
        s = collector.get_session_summary()
        assert s['total_memories_actioned'] == 2
        # 2 / 4 = 0.5 (rounded to 3 dp)
        assert s['memory_action_rate'] == 0.5

    def test_events_are_typed(self, collector):
        """get_recent_events() surfaces the hint_posted + memory_actioned events."""
        collector.record_hint('inst', 'coder', n_memories=1, n_skills=2, char_count=10)
        collector.record_memory_actioned('inst', 'x.md')
        types = [e['type'] for e in collector.get_recent_events()]
        assert 'hint_posted' in types
        assert 'memory_actioned' in types
        posted = [e for e in collector.get_recent_events() if e['type'] == 'hint_posted'][-1]
        assert posted['n_memories'] == 1
        assert posted['n_skills'] == 2
        assert posted['char_count'] == 10
        act = [e for e in collector.get_recent_events() if e['type'] == 'memory_actioned'][-1]
        assert act['rel_path'] == 'x.md'

    def test_hint_keys_present_alongside_all_others(self, collector):
        """The new keys are additive — no existing summary key is dropped."""
        s = collector.get_session_summary()
        for k in self._HINT_KEYS:
            assert k in s, f'missing key {k}'
        # sanity: a pre-existing key still present
        assert 'total_compressions' in s


# ---------------------------------------------------------------------------
# L. Per-session continuity (resume / swap / checkpoint / concurrency)
# ---------------------------------------------------------------------------


class TestSessionContinuity:
    """Keyed telemetry: same-file reuse, stats restore, swap re-key, lock degrade."""

    def _enable_keyed(self, monkeypatch, stack_id):
        """Point the collector at stack_id via the persisted-id SSOT (no I/O)."""
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: stack_id)

    @staticmethod
    def session_start_count(path):
        return sum(1 for l in path.read_text(encoding='utf-8').splitlines()
                   if '"session_start"' in l)

    @staticmethod
    def _pool_with(telemetry):
        """Pool double exposing only the ``.telemetry`` attribute the re-key helper reads."""
        return type('_Pool', (), {'telemetry': telemetry})()

    def test_same_file_reuse_on_resume(self, tmp_path, monkeypatch):
        self._enable_keyed(monkeypatch, 'stackA')
        d = str(tmp_path)
        c1 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        assert c1.log_path.name == 'telemetry_stackA.jsonl'
        assert c1.session_id == 'stackA'
        path = c1.log_path
        c1.record_auto_continue('w', 'x')
        c1.close()
        c2 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        assert c2.log_path == path  # no new file minted
        types = [e['type'] for e in c1.events]
        assert 'auto_continue' in types
        c2.close()

    def test_stats_restore_on_resume(self, tmp_path, monkeypatch):
        self._enable_keyed(monkeypatch, 'stackA')
        d = str(tmp_path)
        c1 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        c1.record_tool_call_start('w', 'shell')
        c1.record_tool_call_end('w', 'shell', success=True)
        c1.record_auto_continue('w', 'x')
        c1.record_llm_call_start('worker', input_tokens_est=93, model='m')
        c1.record_llm_call_end('worker', output_tokens_est=7)
        c1.record_skills_loaded('coder', ['a-skill'], 'auto')
        _sum = c1.get_session_summary()
        before = {
            'total_tool_calls': _sum['total_tool_calls'],
            'total_auto_continues': _sum['total_auto_continues'],
            'tool_effectiveness': _sum['tool_effectiveness'],
            'instance_total': c1.get_instance_total_tokens('worker'),
            'instance_generated': c1.get_instance_generated_tokens('worker'),
            'skill': c1.get_skill_usage_summary(),
        }
        path = c1.log_path
        c1.record_session_end()  # checkpoint + session_end + close + release lock

        c2 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        _sum2 = c2.get_session_summary()
        assert _sum2['total_tool_calls'] == before['total_tool_calls']
        assert _sum2['total_auto_continues'] == before['total_auto_continues']
        assert _sum2['tool_effectiveness'] == before['tool_effectiveness']
        assert c2.get_instance_total_tokens('worker') == before['instance_total'] == 100
        assert c2.get_instance_generated_tokens('worker') == before['instance_generated'] == 7
        assert c2.get_skill_usage_summary() == before['skill']
        # Restored defaultdicts: a brand-new key accumulates via the public path.
        c2.record_tool_call_start('w', 'brand_new_tool')
        c2.record_tool_call_end('w', 'brand_new_tool', success=True)
        assert c2.get_session_summary()['total_tool_calls'] == before['total_tool_calls'] + 1
        assert self.session_start_count(path) == 1  # exactly one header across resume
        c2.close()

    def test_hint_attributed_dicts_restore_as_defaultdicts(self, tmp_path, monkeypatch):
        """BUG_0617 warm-restore: hinted_this_session/hint_loaded reconstitute as
        defaultdicts (D2) so a post-resume += on a NEW key never KeyErrors."""
        self._enable_keyed(monkeypatch, 'stackA')
        d = str(tmp_path)
        c1 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        c1.record_hint('w', 'coder', 1, 1, 100, skill_names=['Docker-Best-Practices'])
        c1.record_skills_loaded('coder', ['Docker-Best-Practices'], 'runtime')
        before = {
            'hinted': dict(c1.get_session_summary()['hinted_this_session']),
            'loaded': dict(c1.get_session_summary()['hint_loaded']),
        }
        assert before == {'hinted': {'docker-best-practices': 1},
                          'loaded': {'docker-best-practices': 1}}
        c1.record_session_end()  # checkpoint + session_end + close

        c2 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        assert dict(c2.get_session_summary()['hinted_this_session']) == before['hinted']
        assert dict(c2.get_session_summary()['hint_loaded']) == before['loaded']
        # Restored as defaultdicts: hinting a brand-new skill post-resume accumulates.
        c2.record_hint('w', 'coder', 1, 1, 100, skill_names=['Brand-New'])
        _sum = c2.get_session_summary()
        assert _sum['hinted_this_session'].get('brand-new') == 1
        c2.close()

    def test_fresh_path_when_swap_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', False)
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        import re
        assert re.fullmatch(r'telemetry_\d{8}_\d{8,}\.jsonl', c.log_path.name)
        _assert_timestamp_id(c)
        assert c.get_session_summary()['total_tool_calls'] == 0
        c.close()

    def test_legacy_file_untouched(self, tmp_path):
        c0 = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        log_dir = c0.log_dir
        c0.close()
        legacy = log_dir / 'telemetry_20240101_000000000000.jsonl'
        legacy.write_text('{"type":"session_start"}\n', encoding='utf-8')
        before = legacy.read_bytes()
        c1 = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        assert c1.log_path != legacy
        assert legacy.read_bytes() == before
        c1.close()

    @pytest.mark.blackbox_exempt('prior _log_file fd-close (old_handle.closed) is a resource invariant with no public observer; path/content re-key asserted publicly')
    def test_swap_rekey_two_files_no_bleed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        # Pin the ambient id to '' so __init__ deterministically takes the timestamp
        # path. The re-key below is then a genuine timestamp->A transition on every
        # machine; a real persisted id would make attach_session('A') a silent no-op
        # and the old_handle.closed assertion would not hold.
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: '')
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        _assert_timestamp_id(c)  # deterministic fresh/timestamp construction
        c.record_turn_start('w')
        old_handle = c._log_file
        c.attach_session('A')
        assert old_handle.closed is True  # prior handle closed — no fd leak (JWB)
        file_a = c.log_path
        assert file_a.name == 'telemetry_A.jsonl' and c.session_id == 'A'
        # In-flight tracking cleared: ending the stale turn is a no-op on the new stack.
        c.record_turn_end('w')
        assert c.get_session_summary()['total_runs'] == 0
        assert c.get_config_comparison() == []
        # recent-events ring drops the outgoing stack's events after re-key
        assert 'turn_start' not in {e['type'] for e in c.events}
        c.record_auto_continue('A', 'x')
        c.record_session_end()  # checkpoint A, close, release lock

        handle_a = c._log_file
        c.attach_session('B')
        file_b = c.log_path
        assert file_b.name == 'telemetry_B.jsonl' and file_b != file_a
        assert c.session_id == 'B'
        # fresh B starts zeroed (no inherit of A's totals) — no cross-contamination
        assert c.get_session_summary()['total_auto_continues'] == 0
        assert file_a.exists() and file_b.exists()
        assert self.session_start_count(file_a) == 1
        assert self.session_start_count(file_b) == 1
        # idempotent same-id no-op: handle + path unchanged
        c.attach_session('B')
        assert c.log_path == file_b and c.session_id == 'B'
        assert self.session_start_count(file_b) == 1
        c.close()

    def test_swap_swapback_restores_per_stack(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        # Deterministic construction (timestamp path) on every machine — see
        # test_swap_rekey_two_files_no_bleed.
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: '')
        d = str(tmp_path)
        c = TelemetryCollector(log_dir=d, instance_id='unit_test')
        c.attach_session('A')
        c.record_auto_continue('A', 'x')  # A now has 1
        c.record_session_end()
        c.attach_session('B')
        assert c.get_session_summary()['total_auto_continues'] == 0  # fresh B
        c.attach_session('A')  # swap back: reload A's checkpoint
        assert c.get_session_summary()['total_auto_continues'] == 1
        c.close()

    @pytest.mark.blackbox_exempt('prior _log_file fd-close (old_handle.closed) is a resource invariant with no public observer; path/content re-key asserted publicly')
    def test_new_session_repoints_long_lived_collector(self, tmp_path, monkeypatch):
        """BUG_0388 runtime gap (the assertion that failed before the fix): New Session
        persists a FRESH root via the telemetry-blind ``register_active_stack``. Its
        companion ``attach_active_stack_telemetry`` — the one call ws_handlers now makes
        right after register — must re-key the boot-bound, process-singleton collector
        onto the new stack with a clean slate; without it the collector keeps writing
        this session's turns into the outgoing stack's file with accumulating totals."""
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        # Boot-key the collector to the outgoing stack so the re-key is a real A->B move.
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: 'oldstack')
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        assert c.log_path.name == 'telemetry_oldstack.jsonl'
        # Non-zero aggregates bound to the outgoing stack, as a live session would have.
        c.record_auto_continue('oldstack', 'x')
        c.record_tool_call_start('oldstack', 'shell')
        c.record_tool_call_end('oldstack', 'shell', success=True)
        assert c.get_session_summary()['total_auto_continues'] == 1
        assert c.get_session_summary()['total_tool_calls'] == 1
        old_file, old_handle = c.log_path, c._log_file
        # The exact call handle_stacks_new makes immediately after register_active_stack.
        snapshot.attach_active_stack_telemetry(self._pool_with(c), 'newstack')
        assert old_handle.closed is True                       # prior handle closed, no fd leak (JWB)
        assert c.session_id == 'newstack'
        assert c.log_path.name == 'telemetry_newstack.jsonl'
        # Re-keyed onto a fresh stack with ZEROED aggregates — no bleed from oldstack.
        assert c.get_session_summary()['total_auto_continues'] == 0
        assert c.get_session_summary()['total_tool_calls'] == 0
        assert self.session_start_count(c.log_path) == 1
        # The outgoing stack's keyed file is untouched by the re-key.
        assert old_file.exists() and old_file != c.log_path
        assert self.session_start_count(old_file) == 1
        c.close()

    def test_repoint_to_existing_stack_continues_file(self, tmp_path, monkeypatch):
        """Control for the New-Session re-key: repoint onto a stack that ALREADY has a
        keyed file loads/reloads that stack's aggregates, so a runtime swap back to an
        existing stack (or an import of a previously-live one) never wipes its history.
        Mirrors test_swap_swapback but routed through the production helper."""
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: '')
        d = str(tmp_path)
        c = TelemetryCollector(log_dir=d, instance_id='unit_test')
        c.attach_session('A')
        c.record_auto_continue('A', 'x')          # A ends with 1 auto-continue
        c.record_session_end()                    # checkpoint A, close, release lock
        snapshot.attach_active_stack_telemetry(self._pool_with(c), 'B')
        assert c.get_session_summary()['total_auto_continues'] == 0  # fresh B
        snapshot.attach_active_stack_telemetry(self._pool_with(c), 'A')  # swap back
        assert c.log_path.name == 'telemetry_A.jsonl'
        assert c.get_session_summary()['total_auto_continues'] == 1  # reloads A's checkpoint
        c.close()

    def test_repoint_is_noop_when_swap_disabled(self, tmp_path, monkeypatch):
        """Opt-in control: the helper must NOT always-on re-key. With the swap gate off
        it leaves the collector's key/handle untouched (the gate is honored, not bypassed)."""
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', False)
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: 'oldstack')
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        before_path, before_id = c.log_path, c.session_id
        snapshot.attach_active_stack_telemetry(self._pool_with(c), 'newstack')
        assert c.log_path == before_path
        assert c.session_id == before_id
        c.record_auto_continue('w', 'x')
        assert c.get_session_summary()['total_auto_continues'] == 1  # still writing to same file
        c.close()

    def test_repoint_swallows_attach_failure(self, tmp_path, monkeypatch):
        """Contract for the try/except mirror: a telemetry fault must never propagate
        into the caller and strand an already-successful session switch. Removing the
        try/except makes the RuntimeError propagate and fails this test (mutation control)."""
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: 'oldstack')
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')

        def _boom(_sid):
            raise RuntimeError('attach_session boom')
        monkeypatch.setattr(c, 'attach_session', _boom)
        snapshot.attach_active_stack_telemetry(self._pool_with(c), 'newstack')  # must not raise
        assert c.session_id == 'oldstack'  # failed attach changed nothing
        c.close()

    def test_concurrency_degrade_to_timestamp(self, tmp_path, monkeypatch):
        self._enable_keyed(monkeypatch, 'stackA')
        d = str(tmp_path)
        c = TelemetryCollector(log_dir=d, instance_id='unit_test')
        c.close()  # leave a held-by-another-process lock behind
        lock = Path(str(c.log_path) + '.lock')
        # Force the holder to look alive/un-probeable so reclaim declines.
        monkeypatch.setattr(telemetry_mod, '_telemetry_holder_is_dead', lambda pid: False)
        lock.write_text(json.dumps({'pid': os.getpid() + 1_234_567}), encoding='utf-8')
        c2 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        _assert_timestamp_id(c2)
        assert c2.log_path != c.log_path
        assert c2.log_path.name != 'telemetry_stackA.jsonl'  # never opened the shared file
        c2.close()

    def test_concurrency_reclaim_dead_holder(self, tmp_path, monkeypatch):
        self._enable_keyed(monkeypatch, 'stackA')
        d = str(tmp_path)
        c = TelemetryCollector(log_dir=d, instance_id='unit_test')
        c.close()
        lock = Path(str(c.log_path) + '.lock')
        monkeypatch.setattr(telemetry_mod, '_telemetry_holder_is_dead', lambda pid: True)
        lock.write_text(json.dumps({'pid': 999_999_999}), encoding='utf-8')
        c2 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        assert c2.log_path == c.log_path  # reclaimed the stale lock, same keyed file
        c2.close()

    # ── BUG_0400: periodic + final checkpoint on the restart / hard-kill paths ──

    @staticmethod
    def telemetry_stats_records(path):
        """Return every ``telemetry_stats`` record in *path*, parsed, in file order."""
        out = []
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get('type') == 'telemetry_stats':
                out.append(rec)
        return out

    @pytest.mark.blackbox_exempt('patches os._exit, a private stdlib process-boundary name (Q2); checkpoint artifact asserted from the persisted file')
    def test_restart_path_writes_final_checkpoint(self, tmp_path, monkeypatch):
        """(c) The UI restart handler flushes a final checkpoint before re-exec.

        Drives the real ``WsMessageHandler.handle_restart_server`` against a duck-typed
        self whose ``agent_pool.telemetry`` is a real collector, with ``os.execl``
        patched so the shared ``restart_server_process`` runs for real (invoking the
        ``before_reexec`` hook) but the test process is never replaced. The last record
        must be a ``telemetry_stats`` carrying the live aggregate total.
        """
        import asyncio
        from unittest.mock import patch

        from agent_cascade import server_restart
        from agent_cascade.ws_handlers import WsMessageHandler

        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        c._session_stats['total_llm_latency_ms'] = 12345.0  # stand-in for accumulated LLM time

        class _Pool:
            telemetry = c

        class _Stub:  # duck-typed WsMessageHandler: only what handle_restart_server uses
            agent_pool = _Pool()

            async def broadcast_fn(self, payload):
                pass

        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', False)  # skip the autosave-park branch
        os.environ.pop('_AC_RESTART_IN_PROGRESS', None)
        try:
            with patch.object(server_restart.os, 'execl'), \
                    patch.object(server_restart.os, '_exit'):
                asyncio.run(WsMessageHandler.handle_restart_server(_Stub(), {}))
            ckpts = self.telemetry_stats_records(c.log_path)
            assert ckpts, 'restart path must write a telemetry_stats checkpoint'
            assert ckpts[-1]['state']['_session_stats']['total_llm_latency_ms'] == 12345.0
            last = json.loads(c.log_path.read_text(encoding='utf-8').splitlines()[-1])
            assert last.get('type') == 'telemetry_stats'  # nothing written after the re-exec
        finally:
            os.environ.pop('_AC_RESTART_IN_PROGRESS', None)
            c.close()

    def test_periodic_checkpoint_cadence(self, tmp_path, monkeypatch):
        """(a) A checkpoint is emitted every N events, and never on a partial tail."""
        monkeypatch.setattr(settings, 'TELEMETRY_CHECKPOINT_EVENT_INTERVAL', 3)
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        c.events_since_checkpoint = 0  # ignore the init session_start header for cadence math
        for _ in range(10):
            c.record_auto_continue('w', 'x')
        ckpts = self.telemetry_stats_records(c.log_path)
        # Crossings at events 3, 6, 9 -> floor(10/3) == 3 checkpoints. Event 10 lands on a
        # partial counter and must NOT emit a 4th ("no extra when the interval is not crossed").
        assert len(ckpts) == 3
        # The last checkpoint captured the state at event 9; event 10 is the bounded
        # residual not yet checkpointed. In-memory shows 10, the last checkpoint shows 9.
        assert c.get_session_summary()['total_auto_continues'] == 10
        assert ckpts[-1]['state']['_session_stats']['total_auto_continues'] == 9
        assert c.events_since_checkpoint == 10 % 3
        c.close()

    def test_periodic_checkpoint_disabled_when_zero(self, tmp_path, monkeypatch):
        """(a) Interval 0 disables the periodic checkpoint entirely (house 0-disables)."""
        monkeypatch.setattr(settings, 'TELEMETRY_CHECKPOINT_EVENT_INTERVAL', 0)
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        for _ in range(20):
            c.record_auto_continue('w', 'x')
        assert self.telemetry_stats_records(c.log_path) == []  # 0 disables -> no periodic records
        assert c.events_since_checkpoint == 0           # counter never engages
        c.close()

    def test_boot_after_hard_kill_recovers_totals(self, tmp_path, monkeypatch):
        """(a)+(c) acceptance proof: a hard-kill recovers up to, but not past, the
        last periodic checkpoint (bounded loss < one interval)."""
        self._enable_keyed(monkeypatch, 'stackA')
        monkeypatch.setattr(settings, 'TELEMETRY_CHECKPOINT_EVENT_INTERVAL', 3)
        d = str(tmp_path)
        c1 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        c1.events_since_checkpoint = 0  # ignore init session_start for cadence math
        for _ in range(3):              # crosses the interval -> exactly one checkpoint
            c1.record_auto_continue('w', 'x')
        assert c1.get_session_summary()['total_auto_continues'] == 3
        assert len(self.telemetry_stats_records(c1.log_path)) == 1
        # Hard-kill simulation: 2 more events (the residual lost on a kill, < interval)
        # then drop the collector WITHOUT record_session_end() — close writes no checkpoint.
        for _ in range(2):
            c1.record_auto_continue('w', 'y')
        assert c1.get_session_summary()['total_auto_continues'] == 5
        c1.close()

        c2 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        # Restored ONLY from the last checkpoint -> total_auto_continues == 3 (not 5).
        assert c2.get_session_summary()['total_auto_continues'] == 3
        assert c2.get_session_summary()['tool_effectiveness'] == {}
        c2.close()

    # ── BUG_0388: boot probe gated on positive resume evidence ──────────

    def _seed_keyed_file(self, tmp_path, monkeypatch):
        """Seed ``telemetry_stackA.jsonl`` in the collector's actual log_dir.

        The real dir depends on ``make_instance_dir`` (instance_id is set), so a
        swap-disabled throwaway collector discovers it, then the keyed file is
        seeded. Returns the seeded path. The throwaway writes only a timestamp
        file (probe-skipped), never touching ``telemetry_stackA.jsonl``.
        """
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', False)
        c0 = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        log_dir = c0.log_dir
        c0.close()
        seed = log_dir / 'telemetry_stackA.jsonl'
        seed.write_text('{"type":"session_start"}\n', encoding='utf-8')
        return seed

    def test_fresh_session_does_not_adopt_existing_keyed_file(self, tmp_path, monkeypatch):
        """A fresh boot (empty persisted id) mints its own timestamp file rather
        than continuing a previous session's keyed file."""
        import re
        seed = self._seed_keyed_file(tmp_path, monkeypatch)
        before = seed.read_bytes()
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: '')
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        assert re.fullmatch(r'telemetry_\d{8}_\d{8,}\.jsonl', c.log_path.name)
        _assert_timestamp_id(c)
        c.record_auto_continue('w', 'x')
        c.close()
        assert seed.read_bytes() == before  # prior session's keyed file untouched

    def test_probe_fires_only_on_unusable_persisted_id(self, tmp_path, monkeypatch):
        """The only trigger for adopting a keyed file is a present-but-unkeyable
        persisted id — positive evidence of a prior keyed session."""
        seed = self._seed_keyed_file(tmp_path, monkeypatch)
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        # 'stack/A' fails _SESSION_KEY_RE (path-unsafe slash) → triggers the probe.
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: 'stack/A')
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        assert c.log_path == seed
        assert c.session_id == 'stackA'
        c.close()

    def test_no_probe_when_swap_disabled_with_keyed_file_present(self, tmp_path, monkeypatch):
        """With the feature off the probe must not fire even when a keyed file
        exists — a fresh boot mints a timestamp file."""
        import re
        seed = self._seed_keyed_file(tmp_path, monkeypatch)
        before = seed.read_bytes()
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', False)
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        assert re.fullmatch(r'telemetry_\d{8}_\d{8,}\.jsonl', c.log_path.name)
        c.close()
        assert seed.read_bytes() == before

    def test_hyphenated_persisted_id_keys_directly_no_adoption(self, tmp_path, monkeypatch):
        """Hyphens are legitimate in persisted ids (job-v1-build-N): such an id
        keys directly to telemetry_<id>.jsonl and must NOT trigger the probe or
        adopt an unrelated other-keyed file."""
        seed = self._seed_keyed_file(tmp_path, monkeypatch)  # seeds telemetry_stackA.jsonl
        before = seed.read_bytes()
        self._enable_keyed(monkeypatch, 'job-v1-build-3')
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        assert c.log_path.name == 'telemetry_job-v1-build-3.jsonl'
        assert c.session_id == 'job-v1-build-3'
        c.close()
        # Unrelated prior-keyed file untouched — no adoption happened.
        assert seed.read_bytes() == before

    def test_load_active_stack_id_exception_falls_back_to_timestamp(self, tmp_path, monkeypatch):
        """A read failure is a fresh boot, not resume evidence: mint a timestamp
        file, leave _stack_id None, and never adopt a keyed file."""
        import re
        seed = self._seed_keyed_file(tmp_path, monkeypatch)
        before = seed.read_bytes()
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)

        def _boom():
            raise RuntimeError('simulated store failure')

        monkeypatch.setattr(session_state_store, 'load_active_stack_id', _boom)
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
        assert re.fullmatch(r'telemetry_\d{8}_\d{8,}\.jsonl', c.log_path.name)
        _assert_timestamp_id(c)
        c.close()
        assert seed.read_bytes() == before


# ---------------------------------------------------------------------------
# Skill-cache counters (task-aware cache telemetry slice)
# ---------------------------------------------------------------------------

class TestSkillCacheStats:
    """The additive _skill_cache_stats aggregate: increments, defensive reads,
    accumulation tolerance, and serialize→load round-trip survival (§1b+§1c)."""

    def test_defaults_are_zero(self, collector):
        s = collector.get_skill_cache_summary()
        assert s == {
            'prefetch_admissions': 0, 'evict_victims': 0, 'evict_by_category': {},
            'probation_promotions': 0, 'active_set_size': 0,
            'shadow_decisions': 0, 'commit_decisions': 0,
        }

    def test_counters_increment(self, collector):
        collector.record_skill_cache_prefetch(commit=False, admitted=3)
        collector.record_skill_cache_prefetch(commit=True, admitted=2)
        collector.record_skill_cache_evict(commit=True, victims_by_category={'demand': 2, 'probation': 1})
        collector.record_skill_cache_promotion()
        collector.set_skill_cache_active_size(57)
        s = collector.get_skill_cache_summary()
        assert s['prefetch_admissions'] == 5        # 3 + 2 names
        assert s['shadow_decisions'] == 1           # one non-commit decision event
        assert s['commit_decisions'] == 2           # prefetch(commit) + evict(commit)
        assert s['evict_victims'] == 3              # 2 demand + 1 probation
        assert s['evict_by_category'] == {'demand': 2, 'probation': 1}
        assert s['probation_promotions'] == 1
        assert s['active_set_size'] == 57

    def test_negative_counts_clamped_and_gauge_set_not_add(self, collector):
        collector.record_skill_cache_prefetch(commit=False, admitted=-7)  # clamped to 0 names
        collector.set_skill_cache_active_size(20)
        collector.set_skill_cache_active_size(5)   # gauge SETS, does not add
        s = collector.get_skill_cache_summary()
        assert s['prefetch_admissions'] == 0
        assert s['shadow_decisions'] == 1          # decision event still counted (admitted 0)
        assert s['active_set_size'] == 5

    def test_summary_is_defensive_copy(self, collector):
        collector.record_skill_cache_evict(commit=False, victims_by_category={'probation_expired': 1})
        s = collector.get_skill_cache_summary()
        s['evict_by_category']['probation_expired'] = 999  # mutate nested + top-level
        s['evict_victims'] = 999
        assert collector.get_skill_cache_summary() == {
            'prefetch_admissions': 0, 'evict_victims': 1, 'evict_by_category': {'probation_expired': 1},
            'probation_promotions': 0, 'active_set_size': 0,
            'shadow_decisions': 1, 'commit_decisions': 0,
        }

    def test_evict_by_category_accumulates_without_keyerror(self, collector):
        collector.record_skill_cache_evict(commit=True, victims_by_category={'demand': 2})
        collector.record_skill_cache_evict(commit=True, victims_by_category={'demand': 1, 'probation': 3})
        s = collector.get_skill_cache_summary()
        assert s['evict_by_category'] == {'demand': 3, 'probation': 3}
        assert s['evict_victims'] == 6

    def test_skill_cache_stats_roundtrip_survives_reload(self, tmp_path, monkeypatch):
        """Serialize AND restore must both carry skill-cache counters: a resumed
        keyed collector reports the same public summary; miss either and it resets."""
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        monkeypatch.setattr(session_state_store, 'load_active_stack_id', lambda: 'scache')
        d = str(tmp_path)
        c1 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        c1.record_skill_cache_prefetch(commit=False, admitted=3)
        c1.record_skill_cache_evict(commit=True, victims_by_category={'demand': 2})
        c1.record_skill_cache_promotion()
        c1.set_skill_cache_active_size(57)
        c1.record_session_end()  # checkpoint + close

        c2 = TelemetryCollector(log_dir=d, instance_id='unit_test')
        assert c2.get_skill_cache_summary() == {
            'prefetch_admissions': 3, 'evict_victims': 2, 'evict_by_category': {'demand': 2},
            'probation_promotions': 1, 'active_set_size': 57,
            'shadow_decisions': 1, 'commit_decisions': 1,
        }
        c2.close()
