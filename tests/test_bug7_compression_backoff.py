"""
Unit tests for BUG-7 fix — failed-compression backoff gate + honest return values.

Spec: reports/fix_plans/BUG-7_compression_failure_backoff.md

Covers (gate timing and method invocation, NOT scoping):
- Exception path: failure recorded, returns False (was: return True).
- Backoff gate: immediate retry short-circuits BEFORE compress_context runs.
- Gate expiry: proceeds to compress once the backoff window passes.
- Soft-failure path (result.success=False): failure recorded, returns False.
- Success resets the failure streak (next call compresses immediately).

Failure is driven through the real CompressionHandler.execute_force_compression
with only the compressor boundary (compress_context) stubbed; the recorded
failure is asserted via its observable effect — the next immediate request is
skipped and a usage warning is injected — never via the internal streak counter.

Note: t151b removed the pool-scoped halt — forced compression no longer halts
any sibling; the Compressor is a pure FIFO citizen bounded by QUEUE_WAIT_TIMEOUT.
Scoping / no-halt behavior is covered by tests/test_t151_forced_compression_fifo.py.

Related: BUG_7
"""

import threading
import time
from unittest.mock import MagicMock, patch

from agent_cascade.compression.handler import CompressionHandler
from agent_cascade.llm.schema import Message


def make_instance(name='A'):
    inst = MagicMock()
    inst.instance_name = name
    inst.agent_class = 'coder'
    inst.parent_instance = None
    inst._force_compress_count = 1
    inst._force_compress_fail_streak = 0
    inst._last_force_compress_fail_at = 0.0
    inst._allocated_max_input_tokens = 0  # real int: avoids MagicMock > int in feedback formatting
    lock = threading.RLock()
    inst._compression_lock = lock
    return inst


def make_handler():
    pool = MagicMock()
    pool.instances = []  # no Compressor_ instances to exempt
    pool.get_conversation.return_value = []  # real list: safe to iterate/bool-test
    handler = CompressionHandler(pool)
    engine = MagicMock()
    handler.set_engine(engine)
    return handler, pool, engine


def _ok_result():
    return MagicMock(success=True, tokens_before=100, tokens_after=10,
                     summary_text='s', messages_discarded=5)


class TestBug7BackoffGate:

    def test_exception_records_streak_and_returns_false(self):
        """compress_context raising → False, and the next immediate request backs off."""
        handler, pool, engine = make_handler()
        inst = make_instance()
        messages, llm_messages = [Message(role='user', content='x')], []

        with patch('agent_cascade.compression.core.compress_context', side_effect=RuntimeError('boom')):
            result = handler.execute_force_compression(inst, messages, llm_messages, 96.0)

        assert result is False
        # The failure was recorded: an immediate retry skips compress_context.
        with patch('agent_cascade.compression.core.compress_context') as compress_mock:
            assert handler.execute_force_compression(inst, messages, llm_messages, 96.0) is False
            compress_mock.assert_not_called()
        # t151b: the finally block still calls resume_all_instances() defensively.
        assert pool.resume_all_instances.call_count >= 1

    def test_gate_short_circuits_before_halt_on_immediate_retry(self):
        """Second call right after a failure must skip compress_context entirely."""
        handler, pool, engine = make_handler()
        inst = make_instance()
        messages, llm_messages = [Message(role='user', content='x')], []

        with patch('agent_cascade.compression.core.compress_context', side_effect=RuntimeError('boom')):
            first = handler.execute_force_compression(inst, messages, llm_messages, 96.0)

        assert first is False

        with patch('agent_cascade.compression.core.compress_context') as compress_mock:
            second = handler.execute_force_compression(inst, messages, llm_messages, 96.0)

        assert second is False
        compress_mock.assert_not_called()
        # The skip still injects a usage warning (pressure signal) via the engine.
        engine._inject_compression_warning.assert_called()

    def test_gate_expires_and_retries(self):
        """Backoff window elapsed → gate passes, compress proceeds."""
        handler, pool, engine = make_handler()
        inst = make_instance()
        inst._force_compress_fail_streak = 1
        inst._last_force_compress_fail_at = time.monotonic() - 61.0  # 60s window passed
        messages, llm_messages = [Message(role='user', content='x')], []
        engine._telemetry.return_value = None

        with patch('agent_cascade.compression.core.compress_context', return_value=_ok_result()) as compress_mock:
            result = handler.execute_force_compression(inst, messages, llm_messages, 96.0)

        assert result is True
        compress_mock.assert_called_once()

    def test_soft_failure_records_streak_and_returns_false(self):
        """result.success=False → False, and the next immediate request backs off."""
        handler, pool, engine = make_handler()
        inst = make_instance()
        messages, llm_messages = [Message(role='user', content='x')], []
        bad = MagicMock(success=False, error='compressor LLM unavailable')

        with patch('agent_cascade.compression.core.compress_context', return_value=bad):
            result = handler.execute_force_compression(inst, messages, llm_messages, 96.0)

        assert result is False
        # The soft failure was recorded: an immediate retry skips compress_context.
        with patch('agent_cascade.compression.core.compress_context') as compress_mock:
            assert handler.execute_force_compression(inst, messages, llm_messages, 96.0) is False
            compress_mock.assert_not_called()

    def test_success_resets_streak(self):
        """A successful forced compression clears the backoff (next call compresses)."""
        handler, pool, engine = make_handler()
        inst = make_instance()
        inst._force_compress_fail_streak = 3
        inst._last_force_compress_fail_at = time.monotonic() - 700.0  # past 600s cap
        messages, llm_messages = [Message(role='user', content='x')], []
        engine._telemetry.return_value = None

        with patch('agent_cascade.compression.core.compress_context', return_value=_ok_result()):
            assert handler.execute_force_compression(inst, messages, llm_messages, 96.0) is True

        # Streak cleared: the very next request reaches the compressor again.
        with patch('agent_cascade.compression.core.compress_context', return_value=_ok_result()) as compress_mock:
            assert handler.execute_force_compression(inst, messages, llm_messages, 96.0) is True
            compress_mock.assert_called_once()

    def test_backoff_warning_injected_on_skip(self):
        """While gated, the model still sees a compression warning (pressure signal)."""
        handler, pool, engine = make_handler()
        inst = make_instance()
        inst._force_compress_fail_streak = 1
        inst._last_force_compress_fail_at = time.monotonic() - 5.0
        messages, llm_messages = [Message(role='user', content='x')], []

        with patch('agent_cascade.compression.core.compress_context') as compress_mock:
            result = handler.execute_force_compression(inst, messages, llm_messages, 96.0)

        assert result is False
        compress_mock.assert_not_called()
        engine._inject_compression_warning.assert_called_once()
