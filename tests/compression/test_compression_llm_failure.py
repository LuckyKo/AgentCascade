"""BUG_0203 (F1/F3) regression tests.

F1: a ``[SYSTEM ERROR…`` assistant message is skipped when
     harvesting a summary, and the failure is classified non-retryable (so a broken
     LLM does not cause retry-forever re-sending the same payload).
F3: compression round-exhaustion → safe deterministic truncation fallback (bounded
     context, no ``ContextWindowExceeded``, no system error to the caller).
"""
import pytest
from unittest.mock import MagicMock

from agent_cascade.compression.agent_invoker import _execute_compressor_and_extract_summary
from agent_cascade.compression.core import truncate_context_for_fallback
from agent_cascade.llm.schema import Message
from agent_cascade.prompts.dna import COMPRESSION_END_MARKER
from tests.conftest import MockAgentPool


# ──────────────────────────────────────────────────────────────────────────────
# F1 — [SYSTEM ERROR / RETRYING] assistant messages are skipped during harvest
# ──────────────────────────────────────────────────────────────────────────────


class TestF1_SystemErrorAssistanceMessageSkipped:
    """BUG_0203 (F1): engine error strings committed as assistant messages are
    skipped during summary harvest and classified non-retryable."""

    def _make_comp_instance(self, assistant_content: str) -> MagicMock:
        """Build a mock compressor instance whose conversation ends with the given
        assistant message (simulating the engine committing an error string)."""
        comp_instance = MagicMock()
        # _compression_lock must be usable as a context manager.
        comp_instance._compression_lock = MagicMock()
        comp_instance._compression_lock.__enter__ = MagicMock(return_value=comp_instance._compression_lock)
        comp_instance._compression_lock.__exit__ = MagicMock(return_value=False)
        comp_instance.conversation = [
            Message(role='system', content='You are a compressor.'),
            Message(role='user', content='Summarize this conversation.'),
            Message(role='assistant', content=assistant_content),
        ]
        return comp_instance

    def _mock_engine(self) -> MagicMock:
        """Build a mock engine whose run() yields nothing (empty generator)."""
        engine = MagicMock()
        engine.run.return_value = iter([])
        engine._telemetry.return_value = None
        engine.reacquire_after_slot_yield = MagicMock()
        engine.save_before_slot_yield = MagicMock()
        return engine

    def _mock_pool(self) -> MockAgentPool:
        """Build a MockAgentPool with the minimal attributes the harvest path needs."""
        pool = MockAgentPool()
        pool.stopped = False
        pool.get_instance = MagicMock(return_value=None)  # no caller instance → no slot yield
        return pool

    def test_system_error_message_skipped_and_non_retryable(self):
        """A [SYSTEM ERROR… assistant message is skipped; the failure is non-retryable."""
        comp_instance = self._make_comp_instance('[SYSTEM ERROR: Empty LLM response]')
        engine = self._mock_engine()
        pool = self._mock_pool()

        with pytest.raises(RuntimeError) as exc_info:
            _execute_compressor_and_extract_summary(
                agent_pool=pool,
                engine=engine,
                comp_instance=comp_instance,
                comp_state_key='Compressor_test',
                caller_name='TestAgent',
                timeout_label='Compression',
            )

        err_msg = str(exc_info.value)
        # The error must NOT contain the retryable substrings (which would cause
        # retry-forever re-sending the same payload).
        assert 'missing end marker' not in err_msg.lower()
        assert 'empty summary' not in err_msg.lower()
        # The error MUST contain the F1-specific non-retryable message.
        assert 'LLM produced no output' in err_msg
        assert 'not retryable' in err_msg

    def test_valid_summary_still_harvested(self):
        """A valid assistant summary (with end marker) is still harvested correctly."""
        content = f"This is a valid summary of the conversation.\n{COMPRESSION_END_MARKER}"
        comp_instance = self._make_comp_instance(content)
        engine = self._mock_engine()
        pool = self._mock_pool()

        summary, caption = _execute_compressor_and_extract_summary(
            agent_pool=pool,
            engine=engine,
            comp_instance=comp_instance,
            comp_state_key='Compressor_test',
            caller_name='TestAgent',
            timeout_label='Compression',
        )
        assert 'valid summary' in summary.lower()
        assert caption == ''


# ──────────────────────────────────────────────────────────────────────────────
# F3 — round-exhaustion → safe deterministic truncation fallback
# ──────────────────────────────────────────────────────────────────────────────


class TestF3_TruncationFallback:
    """BUG_0203 (F3): truncate_context_for_fallback drops the oldest active messages
    to fit the target fraction, without an LLM call, keeping context bounded."""

    def _make_pool_with_history(self, n_messages: int = 10) -> MockAgentPool:
        """Build a MockAgentPool with a conversation of n_messages (plus system + U0)."""
        history = [
            Message(role='system', content='System prompt.'),
            Message(role='user', content='Initial user message (U0).'),
        ]
        for i in range(n_messages):
            role = 'user' if i % 2 == 0 else 'assistant'
            history.append(Message(role=role, content=f'Message {i}'))
        return MockAgentPool(history=history)

    def test_truncation_drops_oldest_and_inserts_marker(self):
        """truncate_context_for_fallback drops the oldest active messages and inserts
        a mechanical marker, keeping the context bounded."""
        pool = self._make_pool_with_history(n_messages=10)
        result = truncate_context_for_fallback(agent_pool=pool, target_agent_name='TestAgent')

        assert result.success, f"truncation failed: {result.error}"
        assert result.messages_discarded > 0
        assert result.marker_message is not None

        # The pool conversation must contain the truncation marker.
        conv = pool.get_conversation('TestAgent')
        marker_contents = [
            m.get('content', '') if isinstance(m, dict) else getattr(m, 'content', '')
            for m in conv
        ]
        assert any('truncated' in c.lower() and 'no summary' in c.lower() for c in marker_contents), (
            f"expected a truncation marker in the conversation, got: {marker_contents}")

    def test_truncation_no_active_messages_fails_gracefully(self):
        """If there are no active messages, truncation fails gracefully (no raise)."""
        pool = MockAgentPool(history=[Message(role='system', content='System prompt.')])
        result = truncate_context_for_fallback(agent_pool=pool, target_agent_name='TestAgent')
        assert not result.success
        assert result.error is not None

    def test_truncation_no_conversation_fails_gracefully(self):
        """If there is no conversation, truncation fails gracefully (no raise)."""
        pool = MockAgentPool()
        result = truncate_context_for_fallback(agent_pool=pool, target_agent_name='TestAgent')
        assert not result.success
        assert result.error is not None

    def test_truncate_context_for_fallback_deterministic(self):
        """truncate_context_for_fallback is a pure deterministic reduction:
        it drops the oldest active messages, inserts a marker, and returns a
        successful CompressResult — no LLM call, no raise, bounded context."""
        pool = self._make_pool_with_history(n_messages=10)
        original_len = len(pool.get_conversation('TestAgent'))

        result = truncate_context_for_fallback(agent_pool=pool, target_agent_name='TestAgent')
        assert result.success, f"truncation failed: {result.error}"
        assert result.messages_discarded > 0

        new_len = len(pool.get_conversation('TestAgent'))
        assert new_len < original_len, (
            f"context not bounded: {new_len} >= {original_len}")


# ──────────────────────────────────────────────────────────────────────────────
# F2b / BUG_0608 — same-endpoint retry before advancing (pool rotation)
# ──────────────────────────────────────────────────────────────────────────────


class TestF2b_SameEndpointRetryBeforeAdvance:
    """BUG_0608: the compressor retries the SAME endpoint ``COMPRESSION_MAX_RETRIES``
    times before advancing the endpoint cursor; it advances only after a round is spent
    (and only when a next endpoint exists), and fails only once the whole endpoint pool
    is exhausted. (Previously every retryable miss advanced the cursor — pool thrashing.)"""

    def _make_router(self, pool_size: int) -> MagicMock:
        """Mock router: fixed pool size, records advance_instance_endpoint calls."""
        router = MagicMock()
        router.get_endpoint_pool_size = MagicMock(return_value=pool_size)
        router.advance_instance_endpoint = MagicMock(return_value=1)
        return router

    def _run(self, *, router: MagicMock, comp_instance: MagicMock,
             max_retries: int, side_effect):
        """Run invoke_compression_agent with the heavy collaborators stubbed.

        The caller owns ``router`` (created via _make_router) and ``comp_instance`` so it
        can assert on their interactions even when the loop raises. ``side_effect`` is the
        side_effect for _execute_compressor_and_extract_summary — either a callable/exception
        that fails every attempt, or a list of return-values / exceptions per attempt.
        Any RuntimeError raised by the loop propagates to the caller.
        """
        from unittest.mock import patch
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = MagicMock()
        pool.stopped = False
        pool.instance_state = {}
        pool.api_router = router

        with patch('agent_cascade.compression.agent_invoker._ensure_compressor_loaded'), \
                patch('agent_cascade.compression.agent_invoker.compressor_reuse.acquire_compressor_agent',
                      return_value=(comp_instance, False, 'Compressor_test')), \
                patch('agent_cascade.compression.agent_invoker._configure_compressor_instance'), \
                patch('agent_cascade.compression.agent_invoker._reset_terminated_compressor_for_retry'), \
                patch('agent_cascade.execution_engine.ExecutionEngine'), \
                patch('agent_cascade.compression.agent_invoker.COMPRESSION_MAX_RETRIES', max_retries), \
                patch('agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                      side_effect=side_effect):
            return invoke_compression_agent(
                agent_pool=pool,
                target_messages=[Message(role='user', content='test')],
                caller_name='TestAgent',
            )

    def test_transient_miss_retried_on_same_endpoint_no_advance(self):
        """(a) A single transient miss is retried on the SAME endpoint: the cursor is
        NOT advanced and the retry succeeds."""
        router = self._make_router(pool_size=3)
        comp_instance = MagicMock()
        comp_instance.rebuild_conversation = MagicMock()
        side_effect = [
            RuntimeError('missing end marker'),
            ('## Objective\n- This is the recovered summary.', ''),
        ]

        result = self._run(router=router, comp_instance=comp_instance,
                           max_retries=3, side_effect=side_effect)

        assert result == ('## Objective\n- This is the recovered summary.', '')
        # Same-instance retry: conversation rebuilt exactly once (before the resend).
        assert comp_instance.rebuild_conversation.call_count == 1
        # No endpoint advance yet — only the first attempt failed, not the whole round.
        router.advance_instance_endpoint.assert_not_called()

    def test_exhausted_round_advances_until_pool_spent_then_fails(self):
        """(b)+(c) With max_retries=2 and 3 endpoints, every endpoint spends its 2
        attempts: the cursor advances once per spent endpoint EXCEPT the last (so 2 times),
        and the loop fails after all 6 attempts with the exhaustion message."""
        router = self._make_router(pool_size=3)
        comp_instance = MagicMock()
        comp_instance.rebuild_conversation = MagicMock()

        def _always_fail(*a, **k):
            raise RuntimeError('missing end marker')

        with pytest.raises(RuntimeError) as exc_info:
            self._run(router=router, comp_instance=comp_instance,
                      max_retries=2, side_effect=_always_fail)

        msg = str(exc_info.value)
        assert 'Compression failed after 6 attempts' in msg
        # Advances after endpoint 1 and endpoint 2, never after the last (3rd) endpoint.
        assert router.advance_instance_endpoint.call_count == 2
        router.advance_instance_endpoint.assert_called_with('Compressor_test')

    def test_single_endpoint_pool_retries_without_advancing(self):
        """(c-edge) With pool_size=1 there is nowhere to advance: all ``max_retries``
        attempts run on the sole endpoint, zero advances happen, then exhaustion error."""
        router = self._make_router(pool_size=1)
        comp_instance = MagicMock()
        comp_instance.rebuild_conversation = MagicMock()

        def _always_fail(*a, **k):
            raise RuntimeError('empty summary')

        with pytest.raises(RuntimeError) as exc_info:
            self._run(router=router, comp_instance=comp_instance,
                      max_retries=3, side_effect=_always_fail)

        assert 'Compression failed after 3 attempts' in str(exc_info.value)

    # ── BUG_0697 (BUG_0664-F1): a cursor-advance endpoint switch reaches the supervisor ──

    def _spy_queue_tool_warning(self, monkeypatch) -> MagicMock:
        """Spy the lazily-imported ``_queue_tool_warning``.

        The fix imports it at call time (house pattern, router.py:2844), so patching the
        module attribute intercepts every emit. Left unpatched, the notice would be queued
        onto the MagicMock pool's auto-created instance and be unobservable.
        """
        import agent_cascade.operation_manager.path_security as path_security_mod

        spy = MagicMock(return_value=True)
        monkeypatch.setattr(path_security_mod, '_queue_tool_warning', spy)
        return spy

    def _wire_rotating_chain(self, router, heads):
        """Model production cursor rotation on a mock router.

        In production ``get_endpoint_chain(instance_name=...)`` places the instance
        cursor's endpoint at chain head, and ``advance_instance_endpoint`` increments that
        cursor. Mirroring that here lets a test distinguish a real ``from -> to``
        transition from the ``to -> to`` artifact of resolving BOTH endpoints after the
        cursor has already moved.
        """
        cursor = {'pos': 0}

        def _chain(*a, **k):
            return [heads[cursor['pos'] % len(heads)]]

        def _advance(*a, **k):
            cursor['pos'] += 1
            return 1

        router.get_endpoint_chain = MagicMock(side_effect=_chain)
        router.advance_instance_endpoint = MagicMock(side_effect=_advance)

    def test_endpoint_switch_notices_supervised_agent_on_advance(self, monkeypatch):
        """(BUG_0697 core) Each cursor advance emits exactly one _tool_warnings notice
        addressed to the SUPERVISED agent (caller_name), reusing the router's failover
        vocabulary and omitting the health hint (this switch never shows in Endpoint
        Health). The exhaustion behavior must stay unchanged."""
        from agent_cascade.api_router_pkg.router import (
            ENDPOINT_FAILOVER_ACTIVE_LABEL, ENDPOINT_FAILOVER_FAILED_LABEL,
            ENDPOINT_FAILOVER_WARNING_PREFIX, ENDPOINT_FAILOVER_HEALTH_HINT)

        spy = self._spy_queue_tool_warning(monkeypatch)
        router = self._make_router(pool_size=3)
        self._wire_rotating_chain(router, [
            {'model': 'm1', 'api_base': 'http://a'},
            {'model': 'm2', 'api_base': 'http://b'},
        ])
        comp_instance = MagicMock()
        comp_instance.rebuild_conversation = MagicMock()

        def _always_fail(*a, **k):
            raise RuntimeError('missing end marker')

        with pytest.raises(RuntimeError) as exc_info:
            self._run(router=router, comp_instance=comp_instance,
                      max_retries=2, side_effect=_always_fail)

        # The notice is additive: retry-loop failure semantics are untouched.
        assert 'Compression failed after 6 attempts' in str(exc_info.value)
        assert router.advance_instance_endpoint.call_count == 2
        # One notice per advance (2) — none after the last, never-advanced endpoint.
        assert spy.call_count == 2
        for call in spy.call_args_list:
            # Recipient is the SUPERVISED agent, NOT the compressor instance.
            assert call.args[1] == 'TestAgent'
        notices = [c.args[2] for c in spy.call_args_list]
        # from is resolved BEFORE the cursor rotates and to AFTER it: the transition moves
        # exactly one head per notice. Resolving both labels after the advance (the
        # 'to -> to' artifact) fails these two exact substrings.
        assert (f'{ENDPOINT_FAILOVER_FAILED_LABEL} m1@http://a -> '
                f'{ENDPOINT_FAILOVER_ACTIVE_LABEL} m2@http://b') in notices[0]
        assert (f'{ENDPOINT_FAILOVER_FAILED_LABEL} m2@http://b -> '
                f'{ENDPOINT_FAILOVER_ACTIVE_LABEL} m1@http://a') in notices[1]
        for text in notices:
            assert ENDPOINT_FAILOVER_WARNING_PREFIX in text
            assert 'missing end marker' in text    # the soft-miss reason is carried
            # Health hint points at a block that never shows this switch — must be omitted.
            assert ENDPOINT_FAILOVER_HEALTH_HINT not in text

    def test_same_endpoint_retry_emits_no_switch_notice(self, monkeypatch):
        """No over-emission: a transient miss retried on the SAME endpoint advances no
        cursor, so the supervisor must receive no failover notice."""
        spy = self._spy_queue_tool_warning(monkeypatch)
        router = self._make_router(pool_size=3)
        comp_instance = MagicMock()
        comp_instance.rebuild_conversation = MagicMock()

        side_effect = [
            RuntimeError('missing end marker'),
            ('## Objective\n- This is the recovered summary.', ''),
        ]

        result = self._run(router=router, comp_instance=comp_instance,
                           max_retries=3, side_effect=side_effect)

        assert result == ('## Objective\n- This is the recovered summary.', '')
        router.advance_instance_endpoint.assert_not_called()
        spy.assert_not_called()

    def test_chain_resolution_failure_still_advances_and_degrades_notice(self, monkeypatch):
        """Never-break-the-call: if chain resolution raises, the cursor still advances,
        the loop still exhausts and raises the same error, and the notice degrades to
        generic text (prefix kept, no endpoint names) rather than being lost."""
        from agent_cascade.api_router_pkg.router import ENDPOINT_FAILOVER_WARNING_PREFIX

        spy = self._spy_queue_tool_warning(monkeypatch)
        router = self._make_router(pool_size=3)
        router.get_endpoint_chain = MagicMock(
            side_effect=RuntimeError('endpoint config unavailable'))
        comp_instance = MagicMock()
        comp_instance.rebuild_conversation = MagicMock()

        def _always_fail(*a, **k):
            raise RuntimeError('missing end marker')

        with pytest.raises(RuntimeError) as exc_info:
            self._run(router=router, comp_instance=comp_instance,
                      max_retries=2, side_effect=_always_fail)

        assert 'Compression failed after 6 attempts' in str(exc_info.value)
        assert router.advance_instance_endpoint.call_count == 2
        # Notice still emitted (generic text), still addressed to the supervised agent.
        assert spy.call_count == 2
        for call in spy.call_args_list:
            assert call.args[1] == 'TestAgent'
            text = call.args[2]
            assert ENDPOINT_FAILOVER_WARNING_PREFIX in text
            # Degraded form: the generic marker is present (positive proof the fallback
            # branch ran) and no endpoint label was fabricated from the failed chain.
            assert 'compressor advanced to the next endpoint' in text
            assert '@' not in text
