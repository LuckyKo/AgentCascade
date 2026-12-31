"""Compression trigger must measure the LLM working set, not the raw log.

The in-memory ``instance.conversation`` (``messages``) keeps the full persisted
log — every compression marker at its original, scattered position — so the logger's
resume-reconcile stops re-emitting duplicate tail markers. The LLM, however, only ever
receives the culled/sliced working set (``llm_messages = slice_history_for_llm(conv)``).

The compression trigger used to count ``messages`` against the context window. On a long
session the raw log is many times larger than the working set, so the trigger reported
thousands-of-percent usage and forced a compression every turn — an avalanche, since each
compression only trims the small post-marker tail while the raw pre-marker history stays.

The trigger must instead count the working set. ``instance._last_actual_token_count`` is
already the LLM ground-truth prompt-token count over that same working set, so only the
delta/full-recount input list needs to switch from ``messages`` to ``llm_messages``.

Related: BUG_0443
"""

from __future__ import annotations

from unittest.mock import MagicMock

from agent_cascade.llm.schema import USER, Message

# Effective window used by the tests: the real counter charges ~10 tokens per
# tiny message, so 80 messages (~870 tokens, ~9%) sit far below the force
# threshold while 6000 messages (~77k tokens) sit far above it.
WINDOW = 10_000

FORCE_THRESHOLD = 95.0
WARNING_THRESHOLD = 90.0
PROACTIVE_THRESHOLD = 95.0


def _make_engine():
    """Real ExecutionEngine over a mocked pool/instance with production thresholds."""
    from agent_cascade.execution_engine import ExecutionEngine

    pool = MagicMock()
    instance = MagicMock()
    compression_lock = MagicMock()
    compression_lock.__enter__ = MagicMock()
    compression_lock.__exit__ = MagicMock()
    instance._compression_lock = compression_lock
    instance.instance_name = 'test-agent'
    instance.agent_class = 'Coder'
    # Plain-data state the trigger reads; no private methods are patched.
    instance._tool_warnings = []
    instance._current_turn = 1
    instance._last_compression_warning_turn = -1
    instance._last_compression_warning_bucket = None
    instance._context_warning_full_shown = False
    # Real token-count cache state (plain ints, so the real counter runs).
    instance._last_token_count_conversation_length = -1
    instance._cached_conversation_tokens = 0
    instance._cached_token_count = 0
    instance._last_actual_token_count = 0
    instance._allocated_max_input_tokens = 0
    instance._force_compress_count = 0
    instance._last_force_compress_time = 0.0

    class Settings:
        compression_force_threshold = FORCE_THRESHOLD
        compression_warning_threshold = WARNING_THRESHOLD
        compression_proactive_threshold = PROACTIVE_THRESHOLD
        compression_context_reserve_tokens = 0
        compression_max_attempts = 100
        compression_force_cooldown = 0.0
        compression_kv_precheckpoint = False

    pool.settings = Settings()
    engine = ExecutionEngine(pool)
    # Stub only the downstream compression executor (the real one drives a
    # compressor LLM call); the trigger, counter, cooldown and warning paths
    # under test all run for real. Call/return observations here are at the
    # handler boundary, not on the trigger itself.
    engine.compression_handler.execute_force_compression = MagicMock(return_value=True)
    return engine, pool, instance


def _first_turn_instance(instance):
    """No cached ground-truth count yet → trigger takes the full-recount/fallback path."""
    instance._last_actual_token_count = 0
    instance._allocated_max_input_tokens = 0
    instance._last_token_count_conversation_length = -1
    instance._cached_token_count = 0
    instance._force_compress_count = 0
    instance._last_force_compress_time = 0.0


def _msgs(n):
    return [Message(role=USER, content=f'm{i}') for i in range(n)]


class TestTriggerCountsWorkingSet:
    def test_fresh_session_no_marker_path_unchanged(self):
        """No culling (messages == llm_messages): a genuinely-oversized working set must
        still force compression — the fix must not suppress legitimate compression."""
        engine, pool, instance = _make_engine()
        _first_turn_instance(instance)

        messages = llm_messages = _msgs(6000)
        triggered = engine._check_and_trigger_compression(
            instance, messages, llm_messages, None, assigned_max_tokens=WINDOW)

        assert triggered is True, ('An oversized working set must still force compression')
        engine.compression_handler.execute_force_compression.assert_called_once()

    def test_large_raw_log_small_working_set_no_avalanche(self):
        """A huge raw log with a small culled working set must NOT force compression —
        the trigger must size against the working set, not the raw log."""
        engine, pool, instance = _make_engine()
        _first_turn_instance(instance)

        # Raw log is 6000 msgs (~77k tokens, would read ~770% and avalanche);
        # working set is only 80 msgs (~870 tokens, ~9% of the window).
        messages = _msgs(6000)
        llm_messages = _msgs(80)
        triggered = engine._check_and_trigger_compression(
            instance, messages, llm_messages, None, assigned_max_tokens=WINDOW)

        assert triggered is False, ('Working set fits the window — counting the raw log '
                                    'would overcount and trigger a compression avalanche')
        engine.compression_handler.execute_force_compression.assert_not_called()
        assert instance._tool_warnings == []

    def test_delta_path_slices_working_set_not_raw_log(self):
        """With a cached ground-truth base, the delta slice must come from llm_messages,
        not the raw log tail."""
        engine, pool, instance = _make_engine()
        # Prior turn: LLM saw 80 msgs (~8000 ground-truth prompt tokens). Cache key
        # was the working-set length.
        instance._last_actual_token_count = 8000
        instance._allocated_max_input_tokens = WINDOW
        instance._last_token_count_conversation_length = 80
        instance._cached_token_count = 8000
        instance._force_compress_count = 0
        instance._last_force_compress_time = 0.0

        # Two new tool results appended to the working set; the raw log grew by thousands.
        llm_messages = _msgs(80) + _msgs(2)
        messages = _msgs(6002)
        triggered = engine._check_and_trigger_compression(
            instance, messages, llm_messages, None, assigned_max_tokens=WINDOW)

        # current = base(8000) + delta(~20) = ~8020 vs 10_000 → ~80%, below force
        # threshold. Counting the raw-log tail would read ~600% and force it.
        assert triggered is False
        engine.compression_handler.execute_force_compression.assert_not_called()

    def test_delta_path_oversized_delta_still_forces(self):
        """Delta from the working set alone can push usage past the force threshold."""
        engine, pool, instance = _make_engine()
        instance._last_actual_token_count = 8000
        instance._allocated_max_input_tokens = WINDOW
        instance._last_token_count_conversation_length = 80
        instance._cached_token_count = 8000
        instance._force_compress_count = 0
        instance._last_force_compress_time = 0.0

        # 2000 new working-set messages (~20k tokens) on top of the 8000 base.
        llm_messages = _msgs(80) + _msgs(2000)
        triggered = engine._check_and_trigger_compression(
            instance, llm_messages, llm_messages, None, assigned_max_tokens=WINDOW)

        assert triggered is True
        engine.compression_handler.execute_force_compression.assert_called_once()

    def test_proactive_check_counts_working_set(self):
        """The post-tool / async-drain proactive check must also measure the working set."""
        engine, pool, instance = _make_engine()
        # Real max-tokens resolution reads the per-instance override first.
        instance._generate_cfg_override = {'max_input_tokens': WINDOW}
        instance._force_compress_count = 0
        instance._last_force_compress_time = 0.0

        # 80 msgs → ~9% < proactive threshold → no compression, despite raw log.
        result = engine._proactive_compression_check(instance, _msgs(6000), _msgs(80), None)

        assert result is False
        engine.compression_handler.execute_force_compression.assert_not_called()

    def test_proactive_check_oversized_working_set_rebuilds(self):
        """A genuinely-oversized working set triggers the proactive rebuild."""
        engine, pool, instance = _make_engine()
        instance._generate_cfg_override = {'max_input_tokens': WINDOW}
        instance._force_compress_count = 0
        instance._last_force_compress_time = 0.0

        result = engine._proactive_compression_check(instance, _msgs(6000), _msgs(6000), None)

        assert result is True
        engine.compression_handler.execute_force_compression.assert_called_once()
