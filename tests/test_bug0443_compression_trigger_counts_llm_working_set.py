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
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from agent_cascade.llm.schema import USER, Message

# Deterministic stub: every message counts as this many tokens, so the threshold math is
# exact and independent of the real tokenizer.
TOKENS_PER_MSG = 100

MAX_TOKENS = 100_000
RESERVE = 3000
EFFECTIVE = MAX_TOKENS - RESERVE  # 97_000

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

    class Settings:
        compression_force_threshold = FORCE_THRESHOLD
        compression_warning_threshold = WARNING_THRESHOLD
        compression_proactive_threshold = PROACTIVE_THRESHOLD
        compression_context_reserve_tokens = RESERVE
        compression_max_attempts = 100
        compression_force_cooldown = 0.0

    pool.settings = Settings()
    engine = ExecutionEngine(pool)
    return engine, pool, instance


def _first_turn_instance(instance):
    """No cached ground-truth count yet → trigger takes the full-recount/fallback path."""
    instance._last_actual_token_count = 0
    instance._allocated_max_input_tokens = 0
    instance._last_token_count_conversation_length = -1
    instance._cached_token_count = 0
    instance._force_compress_count = 0
    instance._last_force_compress_time = 0.0


def _count_recorder(seen):
    """Stub for _count_history_tokens: records the message list it is asked to count and
    returns len(list) * TOKENS_PER_MSG so usage_pct is a direct function of list length."""
    def _fake(messages, instance=None, functions=None):
        seen.append(list(messages))
        return len(messages) * TOKENS_PER_MSG
    return _fake


def _msgs(n):
    return [Message(role=USER, content=f'm{i}') for i in range(n)]


def _run_trigger(engine, instance, messages, llm_messages):
    """Drive the pre-LLM guard, returning (triggered, _force_compression mock, seen_lists)."""
    seen = []
    with patch.object(engine, '_count_history_tokens', side_effect=_count_recorder(seen)), \
         patch.object(engine, '_get_max_tokens', return_value=MAX_TOKENS), \
         patch.object(engine, '_get_active_functions_for_counting', return_value=[]), \
         patch.object(engine, '_inject_compression_warning') as warn, \
         patch.object(engine, '_force_compression', return_value=True) as force:
        triggered = engine._check_and_trigger_compression(instance, messages, llm_messages, None)
    return triggered, force, seen


class TestTriggerCountsWorkingSet:
    def test_fresh_session_no_marker_path_unchanged(self):
        """No culling (messages == llm_messages): a genuinely-oversized working set must
        still force compression — the fix must not suppress legitimate compression."""
        engine, pool, instance = _make_engine()
        _first_turn_instance(instance)

        # 6000 msgs == 600_000 tokens vs 97_000 effective → ~618% >> force threshold.
        messages = llm_messages = _msgs(6000)
        triggered, force, seen = _run_trigger(engine, instance, messages, llm_messages)

        assert triggered is True, ('An oversized working set must still force compression')
        force.assert_called_once()
        # Counted the working set itself (6000 msgs), not something smaller.
        assert len(seen) == 1
        assert len(seen[0]) == 6000

    def test_large_raw_log_small_working_set_no_avalanche(self):
        """A huge raw log with a small culled working set must NOT force compression —
        the trigger must size against the working set, not the raw log."""
        engine, pool, instance = _make_engine()
        _first_turn_instance(instance)

        # Raw log is 6000 msgs (would read ~618% and avalanche); working set is only 80
        # msgs (8_000 tokens vs 97_000 → ~8%, far below the force threshold).
        messages = _msgs(6000)
        llm_messages = _msgs(80)
        triggered, force, seen = _run_trigger(engine, instance, messages, llm_messages)

        assert triggered is False, ('Working set fits the window — counting the raw log '
                                    'would overcount and trigger a compression avalanche')
        force.assert_not_called()
        # The decisive assertion: it counted the 80-msg working set, never the 6000-msg log.
        assert len(seen) == 1
        assert len(seen[0]) == 80

    def test_delta_path_slices_working_set_not_raw_log(self):
        """With a cached ground-truth base, the delta slice must come from llm_messages,
        not the raw log tail."""
        engine, pool, instance = _make_engine()
        # Prior turn: LLM saw 80 msgs (~8000 ground-truth prompt tokens). Cache key was the
        # working-set length, matching what _count_history_tokens now keys on.
        instance._last_actual_token_count = 8000
        instance._allocated_max_input_tokens = MAX_TOKENS
        instance._last_token_count_conversation_length = 80
        instance._cached_token_count = 8000
        instance._force_compress_count = 0
        instance._last_force_compress_time = 0.0

        # Two new tool results appended to the working set; the raw log grew by thousands.
        llm_messages = _msgs(80) + _msgs(2)
        messages = _msgs(6002)
        triggered, force, seen = _run_trigger(engine, instance, messages, llm_messages)

        # current = base(8000) + delta(2*100) = 8200 vs 97_000 → ~8%, below force threshold.
        assert triggered is False
        force.assert_not_called()
        # The delta slice passed to the counter is the 2 new working-set messages — NOT the
        # raw-log tail (which would be 5922 messages and read ~600%).
        assert len(seen) == 1
        assert len(seen[0]) == 2

    def test_proactive_check_counts_working_set(self):
        """The post-tool / async-drain proactive check must also measure the working set."""
        engine, pool, instance = _make_engine()
        instance._compression_lock = MagicMock(
            __enter__=MagicMock(), __exit__=MagicMock())
        instance.instance_name = 'test-agent'

        seen = []
        with patch.object(engine, '_count_history_tokens', side_effect=_count_recorder(seen)), \
             patch.object(engine, '_get_max_tokens', return_value=MAX_TOKENS), \
             patch.object(engine, '_get_active_functions_for_counting', return_value=[]), \
             patch.object(engine, '_force_compression') as force:
            engine._proactive_compression_check(instance, _msgs(6000), _msgs(80), None)

        # 80 msgs → ~8% < proactive threshold → no compression.
        force.assert_not_called()
        assert len(seen) == 1
        assert len(seen[0]) == 80
