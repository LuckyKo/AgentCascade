"""BUG_0490 Option 2 — the client pre-check must reserve the output budget.

Server rule being mirrored: ``prompt + n_predict <= n_ctx``. A prompt that
only fits the raw ``max_input_tokens`` limit can still be 400'd because the
engine keeps room for the output cap. Incident values below are from the
BUG_0490 dig: a 250000-input endpoint with the 18192 default output cap
(``config/api_endpoints.json::default_llm_cfg.max_tokens``) accepts only
231808 input tokens; a ~232208-token prompt passed the raw client gate, was
400'd by the server, and triggered the fallback-compression cascade.

Non-vacuity: the 232208 pre-check tests fail when the reserve is removed, and the
production-path test additionally fails when the _build_merged_cfg output-cap lift is
removed (it never hand-injects max_tokens). Mutation-proven against the real gate +
merge code.
"""

from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.exceptions import ContextWindowExceeded, FallbackCompressionRequired
from agent_cascade.llm.base import BaseChatModel, effective_input_budget
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message

# Exact incident values (BUG_0490 dig §Q4 / plan test list).
ENDPOINT_LIMIT = 250000
DEFAULT_OUTPUT_CAP = 18192
RESERVED_BUDGET = 231808  # 250000 - 18192
INCIDENT_TOKENS = 232208  # prompt size that 400'd on the server


# ──────────────────────────────────────────────
# 1. Helper arithmetic — single source of truth
# ──────────────────────────────────────────────


class TestEffectiveInputBudget:

    def test_default_output_cap_reserved_when_endpoint_carries_none(self):
        assert effective_input_budget(250000, 0, 18192) == 231808

    def test_explicit_max_tokens_wins_over_default(self):
        assert effective_input_budget(250000, 4096, 18192) == 245904

    def test_no_input_limit_returns_zero(self):
        # Invariant: a falsy limit short-circuits to 0 so every existing
        # "no limit → assume it fits" path stays byte-identical.
        assert effective_input_budget(0, 0, 18192) == 0
        assert effective_input_budget(0, 4096, 18192) == 0
        assert effective_input_budget(None, 4096, 18192) == 0

    def test_clamps_at_zero_when_reserve_exceeds_limit(self):
        assert effective_input_budget(1000, 0, 18192) == 0
        assert effective_input_budget(1000, 4096, 0) == 0

    def test_no_default_and_no_explicit_means_no_reserve(self):
        assert effective_input_budget(250000, 0, 0) == 250000
        assert effective_input_budget(250000, None, None) == 250000


# ──────────────────────────────────────────────
# 2. llm/base.py chat() overflow gate — REAL CODE PATH
# ──────────────────────────────────────────────


class _GateModel(BaseChatModel):
    """Minimal concrete BaseChatModel; records whether the post-gate path ran."""

    def __init__(self, max_input_tokens, max_tokens=None):
        generate_cfg = {'max_input_tokens': max_input_tokens}
        if max_tokens is not None:
            generate_cfg['max_tokens'] = max_tokens
        super().__init__({'model': 'test-model', 'generate_cfg': generate_cfg})
        self.post_gate_calls = 0

    @property
    def support_multimodal_input(self):
        return False

    def _preprocess_messages(self, messages, lang='en', generate_cfg=None, functions=None, use_raw_api=False):
        return list(messages)

    def _chat_with_functions(self, messages, functions, stream, delta_stream, generate_cfg, lang):
        self.post_gate_calls += 1
        return [Message(role=ASSISTANT, content='ok')]

    def _chat_stream(self, messages, delta_stream, generate_cfg):
        self.post_gate_calls += 1
        return iter([[Message(role=ASSISTANT, content='ok')]])

    def _chat_no_stream(self, messages, generate_cfg):
        self.post_gate_calls += 1
        return [Message(role=ASSISTANT, content='ok')]


def _fixed_stats(token_count):
    """get_message_stats stand-in returning a fixed token count."""
    return lambda msg: {'tokens': token_count, 'chars': 0, 'words': 0, 'lines': 0}


class TestPreCheckGate:

    def _chat_with_fixed_tokens(self, model, token_count, extra_generate_cfg=None):
        # DEFAULT_SYSTEM_MESSAGE would otherwise be prepended, multiplying the
        # fixed per-message count — suppress it so estimated_tokens == token_count.
        # extra_generate_cfg mirrors what llm.chat() receives from
        # _build_merged_cfg in production (None → base generate_cfg only).
        with patch('agent_cascade.llm.base.get_message_stats', side_effect=_fixed_stats(token_count)), \
                patch('agent_cascade.llm.base.DEFAULT_SYSTEM_MESSAGE', None):
            return model.chat(messages=[Message(role=USER, content='x')],
                              stream=False, extra_generate_cfg=extra_generate_cfg)

    def test_rejects_explicit_endpoint_cap(self):
        """Endpoint sets an explicit max_tokens=18192 → reserved 231808 → 232208 rejected.

        Covers the custom-sampling endpoint case where an explicit output cap rides
        into generate_cfg directly. The no-explicit-cap production path (router
        default lifted by _build_merged_cfg) is covered by
        test_rejects_production_path_without_explicit_cap. Mutation-proof: removing
        the reserve makes the gate compare against the raw 250000 → 232208 passes.
        """
        model = _GateModel(ENDPOINT_LIMIT, max_tokens=DEFAULT_OUTPUT_CAP)
        with pytest.raises(ContextWindowExceeded) as exc_info:
            self._chat_with_fixed_tokens(model, INCIDENT_TOKENS)
        msg = str(exc_info.value)
        # Rejected against the reserved budget, not the raw endpoint limit.
        assert f'{RESERVED_BUDGET} limit' in msg
        assert model.post_gate_calls == 0

    def test_rejects_production_path_without_explicit_cap(self):
        """THE incident reproduction — no endpoint max_tokens, cap lifted by
        _build_merged_cfg from default_llm_cfg, then reserved by the chat() gate.

        This is the discriminating production-path test. It does NOT hand-inject
        max_tokens into generate_cfg; the value arrives via the real merge path, so
        it FAILS if the _build_merged_cfg lift is removed (merged carries no
        max_tokens → gate reserve 0 → the 232208 overfeed passes exactly as in the
        incident), and also fails if the gate reserve itself is removed.
        """
        from agent_cascade.engine.llm_call import LLMCallMixin

        class _MergeLLM:
            # A stale lower-layer max_tokens that custom-sampling-off strips away,
            # to prove the lift re-adds the configured default after the strip.
            generate_cfg = {'max_input_tokens': ENDPOINT_LIMIT, 'max_tokens': 512}
            support_log_api_post = False

        class _Router:
            default_llm_cfg = {'max_tokens': DEFAULT_OUTPUT_CAP}

        class _Pool:
            api_router = _Router()
            llm_cfg = {}

        class _Inst:
            _pool_ref = _Pool()
            agent_class = 'coder'
            _generate_cfg_override = None

        # Incident endpoint: max_input_tokens set, no explicit max_tokens; custom
        # sampling OFF (so the stale 512 from the template layer is stripped).
        merged = LLMCallMixin._build_merged_cfg(
            _MergeLLM(), _Inst(),
            endpoint_cfg={'max_input_tokens': ENDPOINT_LIMIT, '_use_custom_sampling': False})
        # Production now lifts the configured default output cap into the request cfg.
        assert merged.get('max_tokens') == DEFAULT_OUTPUT_CAP

        # Base generate_cfg has NO max_tokens; only the merged (extra) layer supplies it.
        model = _GateModel(ENDPOINT_LIMIT)
        assert model.generate_cfg.get('max_tokens') is None
        with pytest.raises(ContextWindowExceeded) as exc_info:
            self._chat_with_fixed_tokens(model, INCIDENT_TOKENS, extra_generate_cfg=merged)
        assert f'{RESERVED_BUDGET} limit' in str(exc_info.value)
        assert model.post_gate_calls == 0

    def test_passes_well_under_reserved_budget(self):
        """200000 tokens < 231808 → no raise; request path runs (behavior unchanged)."""
        model = _GateModel(ENDPOINT_LIMIT, max_tokens=DEFAULT_OUTPUT_CAP)
        self._chat_with_fixed_tokens(model, 200000)
        assert model.post_gate_calls == 1

    def test_raw_limit_overflow_still_rejected(self):
        """Never more permissive than the old gate: over the raw limit still raises."""
        model = _GateModel(ENDPOINT_LIMIT, max_tokens=DEFAULT_OUTPUT_CAP)
        with pytest.raises(ContextWindowExceeded):
            self._chat_with_fixed_tokens(model, 300000)
        assert model.post_gate_calls == 0

    def test_no_limit_path_assumes_fit(self):
        """max_input_tokens=0 → gate skipped (byte-identical no-limit path)."""
        model = _GateModel(0)
        self._chat_with_fixed_tokens(model, 999999)
        assert model.post_gate_calls == 1


# ──────────────────────────────────────────────
# 3. Fallback next_limit reserve (engine/llm_call.py) — REAL CODE PATH
# ──────────────────────────────────────────────


class TestFallbackNextLimitReserve:
    """A 250000 endpoint's post-compression next_limit must be 231808.

    Drives the real _handle_fallback_compression_rounds with a mocked pool
    (mirrors tests/test_fallback_compression.py::TestExecutionEngineIterativeCompression).
    The gate's debug line prints the resolved limit — 231808 can only appear
    if effective_input_budget ran with the router's default_llm_cfg output cap.
    Mutation-proof: with the reserve removed the line prints 250000 → assert FAILS.
    """

    def _make_pool_and_engine(self, agent_limit, default_max_tokens):
        from agent_cascade.execution_engine import ExecutionEngine

        pool = MagicMock()
        instance = MagicMock()
        compression_lock = MagicMock()
        compression_lock.__enter__ = MagicMock()
        compression_lock.__exit__ = MagicMock()
        instance._compression_lock = compression_lock
        instance._streaming_responses = []
        instance.instance_name = 'test-agent'
        instance._force_compress_count = 0  # real int for check_overfeeding comparison
        instance.compression_summary = None
        instance.latest_marker_index = -1

        # _is_terminal_stop() reads pool.stopped / _run_generation / is_instance_terminated —
        # configure real values so the check returns False (see existing harness comment).
        pool.stopped = False
        pool.is_instance_terminated.return_value = False
        pool._run_generation = 1

        pool.get_instance.return_value = instance
        history = [Message(role=SYSTEM, content='sys')] + [
            Message(role=USER, content=f'msg{i}') for i in range(20)]
        pool.get_conversation.return_value = history
        pool.get_compression_target_set_from_conversation.return_value = (2, history[2:], -1)
        pool.slice_history_for_llm.return_value = history[2:]

        pool.api_router = MagicMock()
        # Real dict so the isinstance guard resolves the 18192 default output cap.
        pool.api_router.default_llm_cfg = {'max_tokens': default_max_tokens}
        pool.api_router.get_endpoint_chain.side_effect = lambda agent_type, **kw: (
            [{'max_input_tokens': 327680}] if agent_type == 'Compressor'
            else [{'max_input_tokens': agent_limit}]
        )
        comp_agent = MagicMock()
        comp_agent.system_message = 'You are a compressor.'
        pool.get_agent.return_value = comp_agent

        class Settings:
            retry_max_attempts = 2
            retry_base_delay = 0.1
            retry_max_delay = 1.0
            loop_min_chars = 4000
            loop_max_chars = 40960
            loop_char_run_enabled = True
            loop_char_run_limit = 129
            loop_max_chars_enabled = True
            loop_two_phase_enabled = False
            loop_suspicion_threshold = 7
            loop_confirm_required = 3
            loop_cooldown_feeds = 50

        pool.settings = Settings()

        engine = ExecutionEngine(pool)
        engine._my_generation = 1
        return engine, pool, instance, history

    def test_post_compression_next_limit_carries_output_reserve(self):
        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION

        engine, pool, instance, history = self._make_pool_and_engine(ENDPOINT_LIMIT, DEFAULT_OUTPUT_CAP)

        success_result = CompressResult(
            success=True,
            summary_text='compressed',
            marker_message=None,
            messages_discarded=10,
            tail_count=5,
            error=None,
            mode='auto',
            tokens_before=5000,
            tokens_after=2000,
        )

        def always_success(*args, **kwargs):
            return success_result

        engine._find_compression_slice = lambda *a, **kw: (
            FALLBACK_COMPRESSION_INITIAL_FRACTION, 10, history[2:12])

        llm_messages = [Message(role=USER, content=f'msg{i}') for i in range(20)]
        fcr = FallbackCompressionRequired('test-agent', 'Coder', 'small-model')

        with patch('agent_cascade.compression.core.compress_context', side_effect=always_success), \
                patch('agent_cascade.compression.core.truncate_context_for_fallback',
                      return_value=success_result), \
                patch('agent_cascade.engine.llm_call.get_message_stats',
                      side_effect=lambda msg: {'tokens': 12000, 'chars': 0, 'words': 0, 'lines': 0}), \
                patch('agent_cascade.engine.llm_call.logger.debug') as dbg:
            engine._handle_fallback_compression_rounds(instance, 'test-agent', llm_messages, fcr)

        debug_lines = [str(call.args[0]) for call in dbg.call_args_list if call.args]
        matching = [line for line in debug_lines if 'vs next endpoint limit' in line]
        assert matching, 'post-compression 95% gate debug line should have been printed'
        # The 95% gate must be evaluated against 231808 (= 250000 - 18192), never 250000.
        assert any(f'vs next endpoint limit {RESERVED_BUDGET}' in line for line in matching), \
            f"expected reserved limit {RESERVED_BUDGET} in: {matching}"
        assert not any('vs next endpoint limit 250000' in line for line in matching), \
            f"raw (unreserved) limit leaked into the gate log: {matching}"

    def test_no_default_output_cap_keeps_raw_limit(self):
        """No default_llm_cfg.max_tokens (router absent/unset) → raw limit, byte-identical fallback."""
        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION

        engine, pool, instance, history = self._make_pool_and_engine(ENDPOINT_LIMIT, None)
        pool.api_router.default_llm_cfg = {}  # no output cap anywhere

        success_result = CompressResult(
            success=True, summary_text='compressed', marker_message=None,
            messages_discarded=10, tail_count=5, error=None, mode='auto',
            tokens_before=5000, tokens_after=2000,
        )

        engine._find_compression_slice = lambda *a, **kw: (
            FALLBACK_COMPRESSION_INITIAL_FRACTION, 10, history[2:12])

        llm_messages = [Message(role=USER, content=f'msg{i}') for i in range(20)]
        fcr = FallbackCompressionRequired('test-agent', 'Coder', 'small-model')

        with patch('agent_cascade.compression.core.compress_context', return_value=success_result), \
                patch('agent_cascade.compression.core.truncate_context_for_fallback',
                      return_value=success_result), \
                patch('agent_cascade.engine.llm_call.get_message_stats',
                      side_effect=lambda msg: {'tokens': 12000, 'chars': 0, 'words': 0, 'lines': 0}), \
                patch('agent_cascade.engine.llm_call.logger.debug') as dbg:
            engine._handle_fallback_compression_rounds(instance, 'test-agent', llm_messages, fcr)

        debug_lines = [str(call.args[0]) for call in dbg.call_args_list if call.args]
        matching = [line for line in debug_lines if 'vs next endpoint limit' in line]
        assert any(f'vs next endpoint limit {ENDPOINT_LIMIT}' in line for line in matching), \
            f"expected raw limit {ENDPOINT_LIMIT} when no output cap is configured: {matching}"
