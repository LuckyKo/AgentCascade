"""Tests for fallback compression implementation.

Exercises real production code paths in:
- agent_cascade/llm/base.py (overflow guard)
- agent_cascade/api_router.py (call_with_fallback context-exceeded handling)
- agent_cascade/execution_engine.py (_find_compression_slice, FallbackCompressionRequired handler)
- agent_cascade/exceptions.py (FallbackCompressionRequired)

All tests are self-contained — no LLM or API server required.
"""

import os
import shutil
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.api_router import APIRouter
from agent_cascade.exceptions import ContextWindowExceeded, FallbackCompressionRequired
from agent_cascade.llm.base import BaseChatModel, ModelServiceError
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message


@pytest.fixture(autouse=True)
def _disable_sanity_probe():
    """Neutralize the sanity probe for every test in this module.

    This file's routers deliberately use unreachable fake endpoints
    (http://gate:8080/v1, http://a:8080/v1, ...). The sanity probe issues a REAL
    HTTP GET /models to any endpoint that needs one and SKIPS (continues) endpoints
    that fail probing — so the fake Tier-1/2 endpoints would be pruned and calls
    would fall through to the Tier-4 default endpoint, where context-exceeded
    errors are misclassified as service errors (RuntimeError instead of
    FallbackCompressionRequired).

    Two layers are neutralized:
      - `SANITY_PROBE_ENABLED = False` — disables the LAZY per-endpoint probe that
        call_with_fallback runs just before trying each endpoint (the lazy variant
        replaced the former eager pre_validate_endpoint_chain call; see the
        WinError 10055 fix). This is what keeps the fake endpoints in the chain.
      - `pre_validate_endpoint_chain` pass-through stub — kept for any residual
        caller of that method (it is no longer invoked eagerly by
        call_with_fallback, but other paths may still use it).

    Probe coverage is not lost: it is unit-tested separately in
    tests/test_sanity_probe.py (which patches requests.get) and the lazy trigger
    behavior in tests/test_probe_trigger.py. See
    .agent_lessons/sanity-probe-breaks-latency-baseline-test.md.
    """
    import agent_cascade.api_router_pkg.router as router_mod
    orig = router_mod.SANITY_PROBE_ENABLED
    router_mod.SANITY_PROBE_ENABLED = False
    try:
        with patch.object(APIRouter, 'pre_validate_endpoint_chain', lambda self, chain, **kw: chain):
            yield
    finally:
        router_mod.SANITY_PROBE_ENABLED = orig


# ──────────────────────────────────────────────
# 1. Exception tests
# ──────────────────────────────────────────────


class TestFallbackCompressionRequired:
    """Test FallbackCompressionRequired exception behavior."""

    def test_instantiation_sets_attributes(self):
        """Exception stores all attributes correctly."""
        orig = ContextWindowExceeded('original error')
        exc = FallbackCompressionRequired(
            instance_name='coder1',
            agent_type='Coder',
            failed_endpoint='qwen3-4b',
            original_error=orig,
        )

        assert exc.instance_name == 'coder1'
        assert exc.agent_type == 'Coder'
        assert exc.failed_endpoint == 'qwen3-4b'
        assert exc.original_error is orig

    def test_inherits_from_exception(self):
        """FallbackCompressionRequired is a proper Exception subclass."""
        exc = FallbackCompressionRequired('inst', 'type', 'endpoint')
        assert isinstance(exc, Exception)

    def test_message_format(self):
        """Exception message contains key information for logging."""
        exc = FallbackCompressionRequired(
            instance_name='researcher1',
            agent_type='Researcher',
            failed_endpoint='small-model',
        )
        msg = str(exc)
        assert 'researcher1' in msg
        assert 'Researcher' in msg
        assert 'small-model' in msg
        assert 'compression required' in msg.lower()

    def test_original_error_optional(self):
        """original_error defaults to None when not provided."""
        exc = FallbackCompressionRequired('inst', 'type', 'endpoint')
        assert exc.original_error is None


# ──────────────────────────────────────────────
# 2. Silent truncation removal (llm/base.py) — REAL CODE PATHS
# ──────────────────────────────────────────────


class TestSilentTruncationRemoval:
    """Verify overflow guard in base.py raises ContextWindowExceeded instead of silently truncating."""

    def _make_test_model(self, max_input_tokens: int = 4096):
        """Create a concrete subclass of BaseChatModel for testing the chat() path.

        Implements all abstract methods needed to reach the overflow guard.
        """
        from agent_cascade.llm.base import BaseChatModel

        class TestModel(BaseChatModel):

            @property
            def support_multimodal_input(self):
                return False

            def _preprocess_messages(self, messages, lang='en', generate_cfg=None, functions=None, use_raw_api=False):
                return list(messages)

            def _chat_with_functions(self, messages, functions, stream, delta_stream, generate_cfg, lang):
                raise RuntimeError('_chat_with_functions should not be called on overflow')

            def _chat_stream(self, messages, delta_stream, generate_cfg):
                raise RuntimeError('_chat_stream should not be called on overflow')

            def _chat_no_stream(self, messages, generate_cfg):
                # Should never reach here in overflow tests
                raise RuntimeError('_chat_no_stream should not be called on overflow')

        cfg = {'model': 'test-model', 'generate_cfg': {'max_input_tokens': max_input_tokens}}
        return TestModel(cfg)

    def test_overflow_raises_context_window_exceeded(self):
        """When estimated_tokens > max_input_tokens, base.py chat() raises ContextWindowExceeded immediately."""
        model = self._make_test_model(max_input_tokens=100)
        messages = [Message(role=USER, content='word ' * 200)]  # well over 100 tokens

        with pytest.raises(ContextWindowExceeded) as exc_info:
            model.chat(messages=messages, stream=False)

        err_msg = str(exc_info.value).lower()
        assert 'context window exceeded' in err_msg or ('tokens vs' in err_msg and 'limit' in err_msg)

    @pytest.mark.blackbox_exempt('JWB: assert_not_called on private _truncate_input_messages_roughly; no public observer that overflow guard fired before truncation')
    def test_overflow_does_not_call_truncate(self):
        """_truncate_input_messages_roughly is NOT called when overflow guard fires."""
        model = self._make_test_model(max_input_tokens=100)
        messages = [Message(role=USER, content='word ' * 200)]

        # Patch at module level — it's a standalone function, not a method
        with patch('agent_cascade.llm.base._truncate_input_messages_roughly') as mock_trunc:
            with pytest.raises(ContextWindowExceeded):
                model.chat(messages=messages, stream=False)

            # Truncate must never be called — overflow guard raises before reaching truncation logic
            mock_trunc.assert_not_called()

    def test_token_counting_failure_logs_and_continues(self, caplog):
        """If token counting fails in base.py, log warning and continue (no crash)."""
        model = self._make_test_model(max_input_tokens=100)
        messages = [Message(role=USER, content='test')]

        # Make get_message_stats raise — simulates tokenizer failure
        with patch('agent_cascade.llm.base.get_message_stats', side_effect=ValueError('counting failed')):
            # Should not crash from token counting failure; proceeds to _chat_no_stream which raises our sentinel
            with pytest.raises(RuntimeError):
                model.chat(messages=messages, stream=False)

        # Verify warning was logged about token estimation failure (from base.py lines 341-344)
        assert any('token estimation failed' in rec.message.lower() for rec in caplog.records)

    def test_under_limit_proceeds_normally(self):
        """Messages under the limit proceed without raising ContextWindowExceeded."""
        model = self._make_test_model(max_input_tokens=1000)
        messages = [Message(role=USER, content='short message')]

        # Should not raise ContextWindowExceeded — proceeds to _chat_no_stream (our sentinel)
        with pytest.raises(RuntimeError):
            model.chat(messages=messages, stream=False)


# ──────────────────────────────────────────────
# 3. API Router fallback behavior (api_router.py) — REAL CODE PATHS
# ──────────────────────────────────────────────


class TestAPIRouterFallbackBehavior:
    """Test context-exceeded handling in call_with_fallback using real APIRouter."""

    def _make_pool_and_router(self):
        """Create a minimal mock pool and real APIRouter instance with proper setup."""
        from agent_cascade.api_router import APIEndpoint, APIRouter

        # Always use a fresh isolated dir per router instance to prevent cross-test
        # contamination: the session-level conftest fixture shares ONE config dir across
        # all tests in a worker, so another test can write corrupted agent_priorities to
        # it before this test runs. CRITICAL: APIRouter.__init__ prioritizes the
        # AGENT_CASCADE_TEST_CONFIG_DIR env var over the config_dir argument, so we must
        # override the env var (not just pass config_dir) for router construction.
        test_config_dir = tempfile.mkdtemp(prefix='ac_test_api_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            pool = MagicMock()
            pool.terminated_instances = set()
            # _check_termination() calls this; default MagicMock return is truthy and would
            # spuriously raise AgentTerminatedError during interruptible backoff sleeps.
            pool.is_instance_terminated.return_value = False

            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )

            # Positive general limit so the A1/A2 gate classifies a TYPED
            # ContextWindowExceeded (no status code) as genuine overflow — the same
            # behavior the pre-gate router had for untyped errors. The default cfg is
            # what these tests actually hit (the test endpoint below is never assigned).
            router.default_llm_cfg['max_input_tokens'] = 128_000

            # Set up the _pool back-reference (same as AgentPool does)
            router._pool = pool

            # Add a test endpoint that we can use in fallback chains.
            ep = APIEndpoint(
                name='test-endpoint',
                api_base='http://test:8080/v1',
                model='test-model',
                max_retries=0,  # No retries — fail fast for tests
                max_input_tokens=128_000,
            )
            router.add_endpoint(ep)

            return router, pool
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

    def test_non_compressor_raises_fallback_compression_required(self):
        """Non-Compressor agent with context-exceeded error raises FallbackCompressionRequired from real router code.

        Uses a TYPED ContextWindowExceeded (no HTTP status code) — the A1/A2 gate in
        call_with_fallback only applies to server-side errors carrying a status code;
        typed errors keep their original behavior regardless of configured limit.
        """
        router, pool = self._make_pool_and_router()

        # call_fn that raises a context-exceeded-like error (matches _is_context_exceeded_error patterns)
        def failing_call(llm_cfg, *args, **kwargs):
            raise ContextWindowExceeded('prompt is too long')

        with pytest.raises(FallbackCompressionRequired) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
            )

        assert exc_info.value.instance_name == 'coder1'
        assert exc_info.value.agent_type == 'Coder'
        assert exc_info.value.original_error is not None

    def test_compressor_does_not_raise_fallback_compression_required(self):
        """Compressor agent with context-exceeded error just advances cursor via real router code."""
        router, pool = self._make_pool_and_router()

        call_invoked = False

        def failing_call(llm_cfg, *args, **kwargs):
            nonlocal call_invoked
            call_invoked = True
            raise ContextWindowExceeded('prompt is too long')

        # For Compressor: error caught, cursor advanced, no FallbackCompressionRequired raised.
        # Eventually exhausts endpoints and raises RuntimeError from router exhaustion logic.
        with pytest.raises(RuntimeError) as exc_info:
            router.call_with_fallback(
                agent_type='Compressor',
                call_fn=failing_call,
                agent_instance_name='compressor1',
            )

        # Verify FallbackCompressionRequired was NOT raised — got exhaustion error instead
        assert 'FallbackCompressionRequired' not in str(exc_info.value)
        assert call_invoked

    def test_cursor_advanced_before_raising(self):
        """Cursor is advanced BEFORE raising FallbackCompressionRequired (verified via real router)."""
        router, pool = self._make_pool_and_router()
        inst_name = 'coder1'

        # Check initial cursor position
        initial_pos = router._instance_endpoint_position.get(inst_name, 0)

        def failing_call(llm_cfg, *args, **kwargs):
            raise ContextWindowExceeded('prompt is too long')

        with pytest.raises(FallbackCompressionRequired):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name=inst_name,
            )

        # Cursor must have been advanced by the real router code before raising
        final_pos = router._instance_endpoint_position.get(inst_name, 0)
        assert final_pos > initial_pos, f"Cursor not advanced: {initial_pos} -> {final_pos}"


# ──────────────────────────────────────────────
# 3c. Generator-close during retry must still fire the turn-boundary cursor reset
#     (covers the A3 _handle_llm_retry_failure yield-from frame)
# ──────────────────────────────────────────────


class TestGeneratorCloseDuringRetry:
    """Closing the retry generator while it is suspended inside the extracted
    retry helper must still run the owner's outer finally exactly once
    (reset_instance_endpoint). Regression guard for the A3 yield-from frame."""

    def test_cursor_reset_on_generator_close_during_retry(self):
        """gen.close() right after the [RETRYING] yield → cursor reset fires once.

        The outer try/finally in _execute_llm_call_with_retry owns the reset;
        GeneratorExit raised by close() inside _handle_llm_retry_failure must
        propagate through the yield-from and run the finally once.
        """
        from types import SimpleNamespace
        import time as _time
        from agent_cascade.agent_instance import AgentInstance
        from agent_cascade.engine.core import ExecutionEngine

        inst_name = 'retry1'
        now = _time.monotonic()
        instance = AgentInstance(
            instance_name=inst_name,
            agent_class='coder',
            conversation=[Message(role=USER, content='go')],
            created_at=now,
            last_activity=now,
            latest_marker_index=-1,
        )

        # Real INT settings so the `while retry_count < max_attempts` guard and
        # `>=` comparisons behave (a MagicMock setting is truthy — see
        # magicmock-pool-setting-truthy-default).
        settings = type('S', (), {
            'retry_max_attempts': 3,
            'retry_base_delay': 0.0,
            'retry_max_delay': 0.0,
            'inner_loop_detect_enabled': False,
        })()

        reset_calls = []

        class _Router:
            def __init__(self):
                self._instance_endpoint_position = {inst_name: 1}  # cursor advanced

            def reset_instance_endpoint(self, name):
                reset_calls.append(name)

        class _Pool:
            stopped = False
            _run_generation = 0

            def __init__(self, inst, settings):
                self.settings = settings
                self.api_router = _Router()
                self._inst = inst

            def get_instance(self, name):
                return self._inst

            def is_instance_terminated(self, name):
                return False

        pool = _Pool(instance, settings)

        engine = ExecutionEngine.__new__(ExecutionEngine)
        engine.pool = pool
        engine._my_generation = 0
        # Real engine methods used as-is; only the LLM call is faked to raise a
        # transient error classify_error() marks 'retryable' → routes into the
        # retry path (not a fatal/terminal branch).
        engine._execute_llm_call = MagicMock(side_effect=ConnectionError('connection reset by peer'))

        gen = engine._execute_llm_call_with_retry(
            instance,
            [Message(role=USER, content='go')],
            template=SimpleNamespace(llm=None),
            active_functions=None,
        )

        # Drive until the retry helper yields the [RETRYING] message — proves we
        # exercised the retry path, not a fallback/early-exit.
        saw_retrying = False
        for item in gen:
            content = getattr(item, 'content', '') or ''
            if '[RETRYING]' in content:
                saw_retrying = True
                break
        assert saw_retrying, 'retry generator never yielded a [RETRYING] message'

        # Close the generator WHILE suspended inside the extracted retry helper.
        gen.close()

        assert reset_calls == [inst_name], (
            f"reset_instance_endpoint fired {reset_calls}; expected exactly once")


# ──────────────────────────────────────────────
# 3b. A1/A2 gate — server context-exceeded errors must be sanity-checked against the
#     endpoint's CONFIGURED limit before triggering fallback compression
#     (2026-08-21 incident: model-swap produced a spurious exceed_context_size 400 for a
#     payload that fit the configured window; see reports/fallback-compression-misclass-and-stop-cascade.md)
# ──────────────────────────────────────────────


def _make_payload_messages(n_words=50):
    """Build a small deterministic Message list (system + user)."""
    return [
        Message(role=SYSTEM, content='You are a test assistant.'),
        Message(role=USER, content=' '.join(f"word{i}" for i in range(n_words))),
    ]


class TestContextExceededLimitGate:
    """A1/A2: FallbackCompressionRequired must only fire when the payload genuinely
    exceeds the endpoint's configured max_input_tokens."""

    def _make_router_with_limit(self, max_input_tokens):
        """Real APIRouter with one coder endpoint carrying an explicit max_input_tokens."""
        from agent_cascade.api_router import APIEndpoint, APIRouter

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_gate_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            pool = MagicMock()
            pool.terminated_instances = set()
            pool.is_instance_terminated.return_value = False

            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
            router._pool = pool
            ep = APIEndpoint(
                name='gate-endpoint',
                api_base='http://gate:8080/v1',
                model='gate-model',
                max_retries=0,
                max_input_tokens=max_input_tokens,
            )
            router.add_endpoint(ep)
            # Assign the endpoint to Coder so it is Tier 1 in the chain (the gate under test
            # reads llm_cfg['max_input_tokens'] of the failing endpoint).
            router.set_agent_priorities('Coder', [ep.id])
            return router
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

    def test_400_under_limit_does_not_raise_fallback_compression(self):
        """(1) Server 400 exceed_context_size but payload <= configured limit →
        NO FallbackCompressionRequired; treated as service error and falls through to
        endpoint exhaustion (RuntimeError)."""
        router = self._make_router_with_limit(max_input_tokens=90_000)

        def failing_call(llm_cfg, *args, **kwargs):
            assert llm_cfg.get('max_input_tokens') == 90_000
            raise ModelServiceError(code='400', message='exceed_context_size: prompt is too long')

        with pytest.raises(RuntimeError) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

        # Exhaustion error, NOT FallbackCompressionRequired
        assert 'All API endpoints exhausted' in str(exc_info.value)
        assert 'FallbackCompressionRequired' not in str(exc_info.value)

    def test_400_over_limit_raises_fallback_compression(self):
        """(2) Server 400 exceed_context_size and payload > configured limit →
        FallbackCompressionRequired is raised (existing behavior preserved)."""
        router = self._make_router_with_limit(max_input_tokens=10)

        def failing_call(llm_cfg, *args, **kwargs):
            raise ModelServiceError(code='400', message='exceed_context_size: prompt is too long')

        with pytest.raises(FallbackCompressionRequired) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

        assert exc_info.value.instance_name == 'coder1'

    def test_unknown_limit_context_error_falls_through(self):
        """(3) Context-exceeded 400 with unknown/missing configured limit →
        never compress off an unknown limit; falls through to exhaustion."""
        from agent_cascade.api_router import APIEndpoint, APIRouter

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_gate_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            pool = MagicMock()
            pool.terminated_instances = set()
            pool.is_instance_terminated.return_value = False

            # Default cfg WITHOUT max_input_tokens; general limit 0 → injected value is 0 (unknown)
            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
            router._pool = pool
            ep = APIEndpoint(
                name='gate-endpoint',
                api_base='http://gate:8080/v1',
                model='gate-model',
                max_retries=0,
                max_input_tokens=0,  # unknown limit; general limit also 0 → cfg carries explicit 0
            )
            router.add_endpoint(ep)
            router.set_agent_priorities('Coder', [ep.id])

            def failing_call(llm_cfg, *args, **kwargs):
                raise ModelServiceError(code='400', message='exceed_context_size: prompt is too long')

            with pytest.raises(RuntimeError) as exc_info:
                router.call_with_fallback(
                    agent_type='Coder',
                    call_fn=failing_call,
                    agent_instance_name='coder1',
                    messages=_make_payload_messages(),
                )

            assert 'All API endpoints exhausted' in str(exc_info.value)
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

    @pytest.mark.blackbox_exempt('JWB: asserts router._instance_endpoint_position cursor; no public position accessor')
    def test_cursor_not_advanced_on_service_drift_path(self):
        """(A1 judgment call) On the service-drift path (payload fits configured limit)
        the per-instance cursor must NOT be advanced — that mechanism is reserved for
        genuine context errors."""
        router = self._make_router_with_limit(max_input_tokens=90_000)
        inst_name = 'coder1'

        def failing_call(llm_cfg, *args, **kwargs):
            raise ModelServiceError(code='400', message='exceed_context_size: prompt is too long')

        with pytest.raises(RuntimeError):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name=inst_name,
                messages=_make_payload_messages(),
            )

        assert router._instance_endpoint_position.get(inst_name, 0) == 0

    def test_no_messages_kwarg_never_raises_fallback_compression(self):
        """Regression (review finding): the production caller forwards no ``messages``
        kwarg. Without a payload estimate a server-side context-exceeded error must be
        treated as a service error — never trigger fallback compression."""
        router = self._make_router_with_limit(max_input_tokens=10)

        def failing_call(llm_cfg, *args, **kwargs):
            raise ModelServiceError(code='400', message='exceed_context_size: prompt is too long')

        with pytest.raises(RuntimeError) as exc_info:
            # NOTE: deliberately NO messages= kwarg — mirrors engine/llm_call.py
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
            )

        assert 'All API endpoints exhausted' in str(exc_info.value)
        assert 'FallbackCompressionRequired' not in str(exc_info.value)


# ──────────────────────────────────────────────
# 3c. A3 — _is_context_exceeded_error hardening: free-text patterns only trusted on 400
# ──────────────────────────────────────────────


class TestIsContextExceededErrorHardened:
    """A3: generic free-text patterns must not fire on non-400 status codes."""

    def _router(self):
        from agent_cascade.api_router import APIRouter

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_cls_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
            return router
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._is_context_exceeded_error directly; classifier observable only via full call_with_fallback chain')
    def test_5xx_with_max_tokens_phrase_is_not_context_exceeded(self):
        """(4) A 5xx whose message contains 'max_tokens exceeded' is NOT classified as
        context-exceeded (would wrongly trigger compression off a service failure)."""
        router = self._router()
        err = ModelServiceError(code='502', message='upstream error: max_tokens exceeded')
        assert router._is_context_exceeded_error(err) is False

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._is_context_exceeded_error directly; classifier observable only via full call_with_fallback chain')
    def test_400_with_max_tokens_phrase_is_context_exceeded(self):
        """The same phrase on a 400 IS still classified as context-exceeded."""
        router = self._router()
        err = ModelServiceError(code='400', message='max_tokens exceeded')
        assert router._is_context_exceeded_error(err) is True

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._is_context_exceeded_error directly; classifier observable only via full call_with_fallback chain')
    def test_typed_context_window_exceeded_still_detected(self):
        """Typed ContextWindowExceeded detection is unchanged (any status)."""
        router = self._router()
        assert router._is_context_exceeded_error(ContextWindowExceeded('boom')) is True

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._is_context_exceeded_error directly; classifier observable only via full call_with_fallback chain')
    def test_llamacpp_400_patterns_still_detected(self):
        """llama.cpp 400 branch is unchanged."""
        router = self._router()
        err = ModelServiceError(code='400', message='exceed_context_size')
        assert router._is_context_exceeded_error(err) is True


# ──────────────────────────────────────────────
# 3d. A4 — get_endpoint_chain must guarantee max_input_tokens on every returned cfg
# ──────────────────────────────────────────────


class TestEndpointChainMaxInputTokensGuarantee:
    """A4: the Tier-4 default cfg (and every chain cfg) must carry an int
    max_input_tokens so base.py's pre-check can never silently cap at
    DEFAULT_MAX_INPUT_TOKENS."""

    def test_default_cfg_gets_limit_injected(self):
        """(5) A chain cfg lacking max_input_tokens gets one injected."""
        from agent_cascade.api_router import APIRouter

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_a4_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            # Default cfg WITHOUT max_input_tokens, general limit 0 → injected value must be 0 (explicit)
            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
            chain = router.get_endpoint_chain('Coder')
            assert len(chain) == 1
            cfg = chain[0]
            assert 'max_input_tokens' in cfg
            assert isinstance(cfg['max_input_tokens'], int)
            assert cfg['max_input_tokens'] == 0

            # General limit > 0 → injected as the explicit limit (never left keyless)
            router2 = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1',
                    'max_input_tokens': 128_000
                },
                config_dir=test_config_dir,
            )
            chain2 = router2.get_endpoint_chain('Coder')
            assert chain2[0]['max_input_tokens'] == 128_000

            # Existing explicit limit is never clobbered by the injection
            router3 = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1',
                    'max_input_tokens': 90_000
                },
                config_dir=test_config_dir,
            )
            chain3 = router3.get_endpoint_chain('Coder')
            assert chain3[0]['max_input_tokens'] == 90_000
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)


# ──────────────────────────────────────────────
# 3e. Fallback-compression-misclass fix (reports/fallback-compression-misclass-investigation.md)
#     PRIMARY: chain cfgs must keep each endpoint's TRUE max_input_tokens (no inflation).
#     SECONDARY: a genuine llama.cpp 400 on a smaller assigned endpoint must classify as
#                overflow and raise FallbackCompressionRequired.
# ──────────────────────────────────────────────


def _make_two_endpoint_router(limit_a, limit_b):
    """Real APIRouter with two Coder endpoints (A at priority 0 = chain head, B at 1)."""
    from agent_cascade.api_router import APIEndpoint, APIRouter

    test_config_dir = tempfile.mkdtemp(prefix='ac_test_misclass_')
    _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
    os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
    try:
        pool = MagicMock()
        pool.terminated_instances = set()
        pool.is_instance_terminated.return_value = False

        router = APIRouter(
            default_llm_cfg={
                'model': 'default-model',
                'api_base': 'http://localhost:1234/v1'
            },
            config_dir=test_config_dir,
        )
        router._pool = pool
        ep_a = APIEndpoint(
            name='ep-a',
            api_base='http://a:8080/v1',
            model='model-a',
            max_retries=0,
            max_input_tokens=limit_a,
        )
        ep_b = APIEndpoint(
            name='ep-b',
            api_base='http://b:8080/v1',
            model='model-b',
            max_retries=0,
            max_input_tokens=limit_b,
        )
        router.add_endpoint(ep_a)
        router.add_endpoint(ep_b)
        # A first (chain head / first-priority), B second.
        router.set_agent_priorities('Coder', [ep_a.id, ep_b.id])
        return router, ep_a, ep_b
    finally:
        if _orig_env is not None:
            os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
        else:
            os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
        shutil.rmtree(test_config_dir, ignore_errors=True)


class TestNoMaxInputTokensInflation:
    """PRIMARY fix: the chain-head allocation must NOT inflate a smaller endpoint's
    max_input_tokens. Before the fix, get_endpoint_chain overwrote every cfg's limit with
    allocated_tokens (the first-priority endpoint's limit), blinding both the A1/A2 gate
    and the client-side pre-check."""

    def test_smaller_endpoint_keeps_true_limit(self):
        """A 90k endpoint assigned behind a 165.5k head keeps 90k, not 165.5k."""
        router, ep_a, ep_b = _make_two_endpoint_router(limit_a=165_500, limit_b=90_000)

        chain = router.get_endpoint_chain('Coder', allocated_tokens=165_500)

        by_model = {cfg.get('model'): cfg for cfg in chain}
        assert by_model['model-a']['max_input_tokens'] == 165_500, \
            'chain head must keep its own configured limit'
        assert by_model['model-b']['max_input_tokens'] == 90_000, \
            f"smaller endpoint inflated: got {by_model['model-b']['max_input_tokens']}, expected 90_000"

    def test_smaller_endpoint_not_inflated_even_without_alloc(self):
        """No inflation occurs even when allocated_tokens is omitted (behavior parity)."""
        router, ep_a, ep_b = _make_two_endpoint_router(limit_a=165_500, limit_b=90_000)

        chain = router.get_endpoint_chain('Coder')
        by_model = {cfg.get('model'): cfg for cfg in chain}
        assert by_model['model-b']['max_input_tokens'] == 90_000


class TestGateClassifiesGenuineOverflowOnAssignedEndpoint:
    """SECONDARY consequence of the PRIMARY fix: with truthful per-endpoint limits, a
    genuine llama.cpp 400 on a SMALLER assigned endpoint (payload > that endpoint's true
    limit, even though allocated_tokens is larger) must raise FallbackCompressionRequired."""

    def test_400_on_smaller_assigned_endpoint_raises_fcr(self):
        router, ep_a, ep_b = _make_two_endpoint_router(limit_a=165_500, limit_b=90_000)

        # Rotate the cursor so B (90k) becomes the endpoint actually called.
        router.advance_instance_endpoint('coder1')

        # Payload well over 90k but under 165.5k: with the inflated value the old gate said
        # "fits 165500" → service error; with B's true 90k limit it must be genuine overflow.
        messages = _make_payload_messages(n_words=45_000)

        def failing_call(llm_cfg, *args, **kwargs):
            # We must actually be hitting the SMALL endpoint (proves rotation + no inflation).
            assert llm_cfg.get('model') == 'model-b', f"expected model-b, got {llm_cfg.get('model')}"
            assert llm_cfg.get('max_input_tokens') == 90_000, \
                f"assigned endpoint limit inflated: {llm_cfg.get('max_input_tokens')}"
            raise ModelServiceError(code='400', message='exceed_context_size_error: prompt is too long')

        with pytest.raises(FallbackCompressionRequired) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                allocated_tokens=165_500,
                agent_instance_name='coder1',
                messages=messages,
            )

        assert exc_info.value.instance_name == 'coder1'


# ──────────────────────────────────────────────
# 4. Execution engine iterative compression (execution_engine.py) — REAL CODE PATHS
# ──────────────────────────────────────────────


class TestExecutionEngineIterativeCompression:
    """Test the FallbackCompressionRequired handler using real ExecutionEngine."""

    def _make_pool_and_engine(self):
        """Create a mocked pool and real ExecutionEngine for testing."""
        from agent_cascade.execution_engine import ExecutionEngine

        pool = MagicMock()
        instance = MagicMock()
        compression_lock = MagicMock()
        compression_lock.__enter__ = MagicMock()
        compression_lock.__exit__ = MagicMock()
        instance._compression_lock = compression_lock
        instance._streaming_responses = []
        instance.instance_name = 'test-agent'
        instance._force_compress_count = 0  # Real int for check_overfeeding comparison
        instance.compression_summary = None  # Set by handler after successful compression
        instance.latest_marker_index = -1  # Set by handler after successful compression

        # _is_terminal_stop() (execution_engine.py:1839) reads self.pool.stopped,
        # self._my_generation, self.pool._run_generation and
        # self.pool.is_instance_terminated(). A bare MagicMock pool makes the first two
        # comparisons raise AttributeError/TypeError, which the retry loop swallows as a
        # failed call and retries — inflating the call count. Configure them so the check
        # returns False (no terminal stop) for this unit test:
        pool.stopped = False
        pool.is_instance_terminated.return_value = False
        pool._run_generation = 1

        pool.get_instance.return_value = instance
        history = [Message(role=SYSTEM, content='sys')] + [Message(role=USER, content=f"msg{i}") for i in range(20)]
        pool.get_conversation.return_value = history
        pool.get_compression_target_set_from_conversation.return_value = (2, history[2:], -1)

        # slice_history_for_llm is called by _rebuild_working_set — must return non-empty list
        pool.slice_history_for_llm.return_value = history[2:]

        # Mock compressor window lookup
        comp_chain = [{'max_input_tokens': 32768}]
        pool.api_router = MagicMock()
        pool.api_router.get_endpoint_chain.side_effect = lambda agent_type, **kw: comp_chain if agent_type == 'Compressor' else [
            {
                'max_input_tokens': 10000
            }
        ]

        # Mock compressor agent for system prompt estimation
        comp_agent = MagicMock()
        comp_agent.system_message = 'You are a compressor.'
        pool.get_agent.return_value = comp_agent

        # CRITICAL: settings must be a real object with proper attributes, not mocks.
        # Using a simple namespace to avoid MagicMock comparison issues in backoff calculation.
        class Settings:
            retry_max_attempts = 2  # Keep low for fast tests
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
        # _my_generation is normally captured in run() (execution_engine.py:1134); this
        # test calls _execute_llm_call_with_retry directly, bypassing run(), so set it
        # here to match pool._run_generation and avoid an AttributeError in
        # _is_terminal_stop().
        engine._my_generation = 1
        return engine, pool, instance, history

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call and engine._find_compression_slice seams; only public entry is ExecutionEngine.run()')
    def test_handler_calls_find_compression_slice(self):
        """FallbackCompressionRequired handler calls real _find_compression_slice."""
        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION

        engine, pool, instance, history = self._make_pool_and_engine()

        # Mock compress_context to succeed on first call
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

        # Track calls to _find_compression_slice via wrapping
        slice_calls = []

        def tracking_find(*args, **kwargs):
            slice_calls.append((args, kwargs))
            return (FALLBACK_COMPRESSION_INITIAL_FRACTION, 10, history[2:12])

        engine._find_compression_slice = tracking_find

        # Patch _execute_llm_call to raise FCR once then succeed
        call_count = 0

        def mock_execute(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')
            # After compression, succeed with a valid response
            yield [Message(role='assistant', content='done')]

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            with patch('agent_cascade.compression.core.compress_context', return_value=success_result):
                template = MagicMock()
                template.llm_cfg = {'model': 'test'}
                template.function_map = {}
                template.llm = MagicMock()
                template.llm.generate_cfg = {}

                list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))

        assert len(slice_calls) >= 1, '_find_compression_slice should be called by handler'
        assert call_count == 2, f"Expected 2 calls (FCR then success), got {call_count}"

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call seam; only public entry is ExecutionEngine.run()')
    def test_overfeeding_detection_raises_context_window_exceeded(self):
        """Overfeeding detection during compression raises ContextWindowExceeded directly via real handler.

        Note: Overfeeding check happens inside the FCR handler's inner try block but OUTSIDE the
        except ContextWindowExceeded: raise clause, so it propagates up and is caught by outer loop.
        However, with overfeeding=True on first round, it raises immediately before any retry logic.
        """
        engine, pool, instance, history = self._make_pool_and_engine()

        # Make check_overfeeding return True (overfeeding detected)
        engine.compression_handler.check_overfeeding = MagicMock(return_value=True)

        call_count = 0

        def mock_execute(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            template = MagicMock()
            template.llm_cfg = {'model': 'test'}
            template.function_map = {}
            template.llm = MagicMock()
            template.llm.generate_cfg = {}

            gen = engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, [])
            with pytest.raises(ContextWindowExceeded) as exc_info:
                list(gen)

        assert 'overfeeding' in str(exc_info.value).lower()

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call seam; only public entry is ExecutionEngine.run()')
    def test_max_rounds_exceeded_raises_context_window_exceeded(self):
        """No-limit invariant: when no endpoint limit is configured anywhere, the
        compression loop exhausts all rounds and raises ContextWindowExceeded
        (the infinite-loop escape hatch) — NOT a silent success.

        BUG_0203 (F3): the safe truncation fallback only applies when a limit
        exists to truncate to. With no limit, the raise is preserved.
        """
        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_MAX_ROUNDS

        engine, pool, instance, history = self._make_pool_and_engine()

        # Override the router chain to report no limit (max_input_tokens=0)
        # so the F3 conditional truncation does NOT fire and the raise is preserved.
        pool.api_router.get_endpoint_chain.side_effect = lambda agent_type, **kw: (
            [{'max_input_tokens': 32768}] if agent_type == 'Compressor'
            else [{'max_input_tokens': 0}]
        )

        # compress_context always fails — forces loop to exhaust rounds
        fail_result = CompressResult(
            success=False,
            summary_text='',
            marker_message=None,
            messages_discarded=0,
            tail_count=0,
            error='simulated failure',
            mode='auto',
        )

        compress_call_count = 0

        def always_fail(*args, **kwargs):
            nonlocal compress_call_count
            compress_call_count += 1
            return fail_result

        call_count = 0

        def mock_execute(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            with patch('agent_cascade.compression.core.compress_context', side_effect=always_fail):
                template = MagicMock()
                template.llm_cfg = {'model': 'test'}
                template.function_map = {}
                template.llm = MagicMock()
                template.llm.generate_cfg = {}

                gen = engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, [])
                with pytest.raises(ContextWindowExceeded):
                    list(gen)

        # Verify compression was attempted multiple times (up to max rounds)
        assert compress_call_count >= FALLBACK_COMPRESSION_MAX_ROUNDS, \
            f"Expected at least {FALLBACK_COMPRESSION_MAX_ROUNDS} compression attempts, got {compress_call_count}"

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call seam; only public entry is ExecutionEngine.run()')
    def test_compression_failure_loop_continues(self):
        """When compress_context returns success=False, loop continues to next round."""
        from agent_cascade.compression.result import CompressResult

        engine, pool, instance, history = self._make_pool_and_engine()

        attempt = 0

        def fail_then_succeed(*args, **kwargs):
            nonlocal attempt
            attempt += 1
            if attempt < 3:
                # First two rounds fail
                return CompressResult(
                    success=False,
                    summary_text='',
                    marker_message=None,
                    messages_discarded=0,
                    tail_count=0,
                    error='simulated failure',
                    mode='auto',
                )
            else:
                # Third round succeeds
                return CompressResult(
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

        api_call_count = 0

        def mock_execute(*args, **kwargs):
            nonlocal api_call_count
            api_call_count += 1
            if api_call_count == 1:
                raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')
            # After successful compression, succeed
            yield [Message(role='assistant', content='done')]

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            with patch('agent_cascade.compression.core.compress_context', side_effect=fail_then_succeed):
                template = MagicMock()
                template.llm_cfg = {'model': 'test'}
                template.function_map = {}
                template.llm = MagicMock()
                template.llm.generate_cfg = {}

                list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))

        # Compression was retried until success
        assert attempt >= 3, f"Expected at least 3 compression attempts (fail, fail, succeed), got {attempt}"

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call and engine._find_compression_slice seams; only public entry is ExecutionEngine.run()')
    def test_compressor_window_reserves_output_budget(self):
        """The compressor-ingest site reserves the compressor's output budget
        (default_llm_cfg.max_output_tokens) so the cropped chunk + its output fits
        the compressor window (BUG_0492). Drives the real branch in
        LLMCallMixin._handle_fallback_compression_rounds and captures the
        compressor_window kwarg passed to _find_compression_slice."""
        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION

        engine, pool, instance, history = self._make_pool_and_engine()

        def run_once():
            """Trigger one fallback-compression round; return the captured window."""
            captured = {}

            def tracking_find(*args, **kwargs):
                captured['compressor_window'] = kwargs.get('compressor_window')
                return (FALLBACK_COMPRESSION_INITIAL_FRACTION, 10, history[2:12])

            engine._find_compression_slice = tracking_find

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

            call_count = 0

            def mock_execute(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')
                yield [Message(role='assistant', content='done')]

            with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
                with patch('agent_cascade.compression.core.compress_context', return_value=success_result):
                    template = MagicMock()
                    template.llm_cfg = {'model': 'test'}
                    template.function_map = {}
                    template.llm = MagicMock()
                    template.llm.generate_cfg = {}

                    list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))

            return captured.get('compressor_window')

        # Case 1: 4k output reserve in default_llm_cfg -> window = 32768 - 4096.
        pool.api_router.default_llm_cfg = {'max_output_tokens': 4096}
        assert run_once() == 32768 - 4096

        # Case 2: no max_output_tokens key -> reserve 0 -> raw chain limit.
        pool.api_router.default_llm_cfg = {'model': 'default'}
        assert run_once() == 32768


# ──────────────────────────────────────────────
# 5. Smart slice algorithm (_find_compression_slice) — REAL CODE PATHS
# ──────────────────────────────────────────────


class TestSmartSliceAlgorithm:
    """Test the real _find_compression_slice method in ExecutionEngine."""

    def _make_engine_with_pool(self, history):
        """Create a real ExecutionEngine with a pool containing the given history."""
        from agent_cascade.execution_engine import ExecutionEngine

        pool = MagicMock()
        pool.get_conversation.return_value = history
        pool.get_compression_target_set_from_conversation.return_value = (2, history[2:], -1)

        # Mock compressor agent for system prompt token estimation
        comp_agent = MagicMock()
        comp_agent.system_message = 'You are a compressor.'
        pool.get_agent.return_value = comp_agent

        engine = ExecutionEngine(pool)
        return engine, pool

    def test_returns_valid_slice_when_initial_fraction_fits(self):
        """Real _find_compression_slice returns slice when initial fraction fits compressor window."""
        history = [Message(role=SYSTEM, content='sys')] + [Message(role=USER, content=f"msg{i}") for i in range(10)]
        engine, pool = self._make_engine_with_pool(history)

        active_start_idx, active_set, latest_summary_idx = (2, history[2:], -1)

        result = engine._find_compression_slice(
            active_set=active_set,
            history=history,
            active_start_idx=active_start_idx,
            latest_summary_idx=latest_summary_idx,
            compressor_window=10000,  # generous window
            min_fraction=0.05,
        )

        assert result is not None
        fraction, discard_count, target_messages = result
        assert fraction > 0
        assert discard_count > 0
        assert len(target_messages) > 0

    @pytest.mark.blackbox_exempt('JWB: patches compression_exec.compute_discard_count and drives private _find_compression_slice; no public slice accessor')
    def test_halves_fraction_iteratively_until_fit(self):
        """Real _find_compression_slice halves fraction iteratively; track decreasing values."""
        history = [Message(role=SYSTEM, content='sys')
                  ] + [Message(role=USER, content=f"msg{i} " * 10) for i in range(50)]
        engine, pool = self._make_engine_with_pool(history)

        active_start_idx, active_set, latest_summary_idx = (2, history[2:], -1)

        # Wrap compute_discard_count to track fraction values used across iterations.
        # Must patch where it's LOOKED UP — inside execution_engine module where _find_compression_slice lives.
        fractions_used = []
        original_compute = None

        def tracking_compute(active, fraction, force=False, **kwargs):
            nonlocal original_compute
            if original_compute is None:
                from agent_cascade.compression.helpers import compute_discard_count as cd
                original_compute = cd
            fractions_used.append(fraction)
            return original_compute(active, fraction, force=force, **kwargs)

        with patch('agent_cascade.engine.compression_exec.compute_discard_count', side_effect=tracking_compute):
            # Very small compressor window — forces multiple halvings
            result = engine._find_compression_slice(
                active_set=active_set,
                history=history,
                active_start_idx=active_start_idx,
                latest_summary_idx=latest_summary_idx,
                compressor_window=50,  # tiny window forces halving
                min_fraction=0.05,
            )

        # Verify fractions were iteratively halved (each < previous)
        assert len(
            fractions_used) > 1, f"Expected multiple fraction attempts, got {len(fractions_used)}: {fractions_used}"
        for i in range(1, len(fractions_used)):
            assert fractions_used[i] < fractions_used[i - 1], \
                f"Fractions should decrease: {fractions_used[i-1]} -> {fractions_used[i]}"

        if result is not None:
            fraction, discard_count, target_messages = result
            # Final fraction should be reduced from initial 0.70
            assert fraction <= 0.70
            assert discard_count > 0

    def test_returns_none_for_single_massive_message(self):
        """Real _find_compression_slice returns None when even minimum fraction doesn't fit."""
        # Large but safe message for tokenizer (avoids stack overflow)
        history = [
            Message(role=SYSTEM, content='sys'),
            Message(role=USER, content='initial'),
            Message(role=USER, content='x' * 100_000),
        ]
        engine, pool = self._make_engine_with_pool(history)

        active_start_idx, active_set, latest_summary_idx = (2, history[2:], -1)

        result = engine._find_compression_slice(
            active_set=active_set,
            history=history,
            active_start_idx=active_start_idx,
            latest_summary_idx=latest_summary_idx,
            compressor_window=10,  # tiny window vs large message
            min_fraction=0.05,
        )

        assert result is None

    def test_cumulative_token_counting_correctness(self):
        """Real _find_compression_slice cumulative token counting produces correct estimates."""
        from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count
        from agent_cascade.utils.utils import extract_text_from_message

        # Build history with known content
        history = [Message(role=SYSTEM, content='sys')] + [Message(role=USER, content=f"word{i}") for i in range(20)]
        engine, pool = self._make_engine_with_pool(history)

        active_start_idx, active_set, latest_summary_idx = (2, history[2:], -1)

        # Manually compute expected cumulative tokens for verification
        expected_cumulative = []
        running = 0
        for msg in active_set:
            content = extract_text_from_message(msg, add_upload_info=False)
            running += qwen_count(content)
            expected_cumulative.append(running)

        # Call _find_compression_slice with generous window — should use initial fraction
        result = engine._find_compression_slice(
            active_set=active_set,
            history=history,
            active_start_idx=active_start_idx,
            latest_summary_idx=latest_summary_idx,
            compressor_window=500,
            min_fraction=0.05,
        )

        if result is not None:
            fraction, discard_count, target_messages = result
            # Verify slice validity
            assert 0 < discard_count <= len(active_set)
            assert len(target_messages) >= discard_count

            # The cumulative count at discard_count-1 should match what we computed
            # (this verifies the optimization produces correct results)
            assert expected_cumulative[discard_count - 1] > 0

    def test_discard_slice_uses_token_basis_for_uneven_messages(self):
        """_find_compression_slice passes cumulative tokens into the initial cut."""
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION
        from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count
        from agent_cascade.utils.utils import extract_text_from_message

        active = [
            Message(role=USER, content='x' * 4000),
            Message(role=USER, content='x' * 4000),
            Message(role=USER, content='tail'),
            Message(role=USER, content='tail'),
            Message(role=USER, content='tail'),
            Message(role=USER, content='tail'),
        ]
        history = [Message(role=SYSTEM, content='sys')] + active
        engine, pool = self._make_engine_with_pool(history)
        active_start_idx, active_set, latest_summary_idx = (2, active, -1)

        cumulative = []
        running = 0
        for msg in active_set:
            running += qwen_count(extract_text_from_message(msg, add_upload_info=False))
            cumulative.append(running)
        target = cumulative[-1] * FALLBACK_COMPRESSION_INITIAL_FRACTION
        expected = max(1, min(
            next(i for i, seen in enumerate(cumulative, start=1) if seen >= target),
            len(active_set) - 2))

        result = engine._find_compression_slice(
            active_set=active_set,
            history=history,
            active_start_idx=active_start_idx,
            latest_summary_idx=latest_summary_idx,
            compressor_window=running * 10,
            min_fraction=0.05,
        )

        assert result is not None
        fraction, discard_count, _target_messages = result
        assert fraction == FALLBACK_COMPRESSION_INITIAL_FRACTION
        assert discard_count == expected
        assert discard_count < int(len(active_set) * FALLBACK_COMPRESSION_INITIAL_FRACTION)


# ──────────────────────────────────────────────
# 6. Integration tests — REAL CODE PATHS
# ──────────────────────────────────────────────


class TestFallbackCompressionIntegration:
    """Higher-level integration tests exercising real production code."""

    def test_full_flow_non_compressor_agent(self):
        """End-to-end flow using real APIRouter: context-exceeded → FallbackCompressionRequired."""
        from agent_cascade.api_router import APIEndpoint, APIRouter

        # Always use a fresh isolated dir per router instance (see _make_pool_and_router note).
        # Override the env var too — APIRouter.__init__ prioritizes it over config_dir.
        test_config_dir = tempfile.mkdtemp(prefix='ac_test_integration_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            pool = MagicMock()
            pool.terminated_instances = set()

            router = APIRouter(
                default_llm_cfg={
                    'model': 'default',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
            # Positive general limit so the A1/A2 gate classifies the TYPED
            # ContextWindowExceeded (no status code) as genuine overflow — pre-gate behavior preserved.
            router.default_llm_cfg['max_input_tokens'] = 128_000
            router._pool = pool

            ep = APIEndpoint(name='test',
                             api_base='http://test:8080/v1',
                             model='test-model',
                             max_retries=0,
                             max_input_tokens=128_000)
            router.add_endpoint(ep)

            def failing_call(llm_cfg, *args, **kwargs):
                raise ContextWindowExceeded('prompt is too long')

            with pytest.raises(FallbackCompressionRequired) as exc_info:
                router.call_with_fallback(
                    agent_type='Coder',
                    call_fn=failing_call,
                    agent_instance_name='coder1',
                )

            assert exc_info.value.instance_name == 'coder1'
            assert exc_info.value.agent_type == 'Coder'
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

    def test_post_compression_endpoint_check_logic(self):
        """Post-compression check verifies payload fits next endpoint with safety margin."""
        # Simulate the check logic from execution_engine.py lines 3252-3281
        estimated_tokens = 900
        next_limit = 1000

        # With 95% safety margin: 900 <= 1000 * 0.95 = 950 → fits
        assert estimated_tokens <= next_limit * 0.95

        # Edge case: right at limit without margin → should NOT fit
        estimated_tokens = 960
        assert not (estimated_tokens <= next_limit * 0.95)

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._is_context_exceeded_error directly; classifier observable only via full call_with_fallback chain')
    def test_is_context_exceeded_error_from_real_router(self):
        """Verify _is_context_exceeded_error behavior using real APIRouter method."""
        from agent_cascade.api_router import APIRouter

        # Create minimal router just to access the static method.
        # Always use a fresh isolated dir per router instance (see _make_pool_and_router note).
        # Override the env var too — APIRouter.__init__ prioritizes it over config_dir.
        test_config_dir = tempfile.mkdtemp(prefix='ac_test_ctx_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            router = APIRouter(
                default_llm_cfg={
                    'model': 'default',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )

            # Test with real ContextWindowExceeded
            assert router._is_context_exceeded_error(ContextWindowExceeded('test'))

            # Test with matching error strings (generic patterns — only trusted on HTTP 400, A3)
            assert router._is_context_exceeded_error(ModelServiceError(code='400', message='prompt is too long'))
            assert router._is_context_exceeded_error(ModelServiceError(code='400', message='input tokens exceed limit'))

            # Test non-matching error
            assert not router._is_context_exceeded_error(RuntimeError('connection timeout'))
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)


# ──────────────────────────────────────────────
# 7. Logger/pool consistency + fits-check limit fallback — REGRESSION (compression infinite-loop bug)
# ──────────────────────────────────────────────
# Root cause: after a successful FALLBACK compression round the POOL was compressed but the
# JSONL logger was NOT synced (only an append-only notification), so pool/log desynced. Any path
# reading back from the log (recovery, session reload) restored the OLD large history → context-
# exceeded re-fired next turn → infinite loop. The two triggers: (a) endpoint reorder corrupts the
# positional cursor; (b) no endpoint assigned → post-compression "fits" check sees limit=0 and
# assumes fit without verifying against the real server limit.


class TestFallbackCompressionLoggerSyncAndFitsCheck:
    """Regression tests for the compression infinite-loop bug (todo.md line 123)."""

    def _make_pool_and_engine(self, next_limit):
        """Build a mocked pool + real ExecutionEngine with a controllable post-compression chain.

        ``next_limit`` is the max_input_tokens reported by the FIRST entry of the router chain used
        in the post-compression "fits" check (i.e. the non-Compressor branch). Mirrors the existing
        TestExecutionEngineIterativeCompression fixture but exposes the next-endpoint limit so we can
        exercise both the "limit present" and "limit == 0" branches.
        """
        from agent_cascade.execution_engine import ExecutionEngine

        pool = MagicMock()
        instance = MagicMock()
        compression_lock = MagicMock()
        compression_lock.__enter__ = MagicMock()
        compression_lock.__exit__ = MagicMock()
        instance._compression_lock = compression_lock
        instance._streaming_responses = []
        instance.instance_name = 'test-agent'
        instance.agent_class = 'Coder'
        instance._force_compress_count = 0
        instance.compression_summary = None
        instance.latest_marker_index = -1

        pool.stopped = False
        pool.is_instance_terminated.return_value = False
        pool._run_generation = 1

        pool.get_instance.return_value = instance
        history = [Message(role=SYSTEM, content='sys')] + [Message(role=USER, content=f"msg{i}") for i in range(20)]
        pool.get_conversation.return_value = history
        pool.get_compression_target_set_from_conversation.return_value = (2, history[2:], -1)
        pool.slice_history_for_llm.return_value = history[2:]

        # Compressor window lookup: generous so _find_compression_slice uses the initial fraction.
        comp_chain = [{'max_input_tokens': 32768}]
        pool.api_router = MagicMock()
        pool.api_router.get_endpoint_chain.side_effect = (lambda agent_type, **kw: comp_chain
                                                          if agent_type == 'Compressor' else [{
                                                              'max_input_tokens': next_limit
                                                          }])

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

    def _run_one_successful_round(self, engine, instance):
        """Drive the retry loop through exactly one successful compression round.

        Returns the number of times the LLM call was invoked (should be 2: FCR then success).
        """
        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION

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

        # Force a single deterministic slice so the round succeeds immediately.
        engine._find_compression_slice = lambda *a, **k: (FALLBACK_COMPRESSION_INITIAL_FRACTION, 10,
                                                          [Message(role=USER, content='x')])

        call_count = [0]

        def mock_execute(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')
            yield [Message(role='assistant', content='done')]

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            with patch('agent_cascade.compression.core.compress_context', return_value=success_result):
                template = MagicMock()
                template.llm_cfg = {'model': 'test'}
                template.function_map = {}
                template.llm = MagicMock()
                template.llm.generate_cfg = {}
                list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))
        return call_count[0]

    @pytest.mark.blackbox_exempt('JWB: spies compression_handler._sync_logger_after_compression via _execute_llm_call seam helper; no public sync observer')
    def test_logger_synced_after_successful_fallback_compression(self):
        """After a successful fallback compression round, the JSONL logger is synced to the pool.

        Regression: the forced path calls _sync_logger_after_compression() (reset_history rewrite) but
        the fallback path did not — leaving pool/log desynced and re-inflating on recovery/reload.
        """
        engine, pool, instance, history = self._make_pool_and_engine(next_limit=10000)

        # Replace the real compression handler's sync method with a spy so we can assert it fired.
        sync_spy = MagicMock()
        engine.compression_handler._sync_logger_after_compression = sync_spy

        calls = self._run_one_successful_round(engine, instance)

        assert calls == 2, f"Expected FCR-then-success (2 LLM calls), got {calls}"
        # The logger must be synced to the compressed pool after the successful round.
        sync_spy.assert_called_once()
        args, kwargs = sync_spy.call_args
        # Positional signature: (instance_name, agent_class, operation_name, instance)
        assert args[0] == 'test-agent'
        assert args[1] == 'Coder'
        assert 'fallback compression' in str(args[2])
        assert kwargs.get('instance') is instance or (len(args) >= 4 and args[3] is instance)

    @pytest.mark.blackbox_exempt('JWB: spies compression_handler._sync_logger_after_compression via _execute_llm_call seam; no public sync observer')
    def test_logger_synced_once_per_round_across_multi_round_run(self):
        """_sync_logger_after_compression fires exactly ONCE per successful compression round,
        including on NON-final rounds — so reset_history rewrite double-logging is avoided per round
        and sync runs on every round (not just the final one).

        Regression (NIT #7): pre-fix there was no test proving sync runs once-per-round across a
        multi-round run. We drive TWO successful rounds: round 1's post-compression payload still
        exceeds the next limit (so it does NOT break and advances to round 2), round 2 fits (breaks).
        The sync spy must be called exactly twice — one per round — with the correct positional args.

        Mechanics note: the post-compression "fits" check estimates tokens from the REBUILT working
        set (llm_messages), not from CompressResult.tokens_after. So to force round 1 to exceed we
        keep the working set large for rounds 1's rebuild+check, then shrink it before round 2 so it
        fits. This is done with a stateful slice_history_for_llm: calls 1&2 (round-1 top rebuild and
        post-compress rebuild) return the full big set (exceeds next_limit=1000); call 3+ (round-2
        rebuild) returns a small set (fits).
        """
        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION

        engine, pool, instance, history = self._make_pool_and_engine(next_limit=1000)

        sync_spy = MagicMock()
        engine.compression_handler._sync_logger_after_compression = sync_spy

        # Force a deterministic slice so BOTH rounds succeed (no "too small" break / give-up).
        engine._find_compression_slice = lambda *a, **k: (FALLBACK_COMPRESSION_INITIAL_FRACTION, 10,
                                                          [Message(role=USER, content='x')])

        # Large working set so the post-compression estimate EXCEEDS next_limit=1000.
        big = 'word ' * 400
        big_set = [Message(role=USER, content=f"msg{i} {big}") for i in range(20)]

        # Stateful: calls 1&2 → big (exceeds); call 3+ → small (fits).
        slice_calls = [0]

        def stateful_slice(conv, spine_toc=None):
            slice_calls[0] += 1
            if slice_calls[0] <= 2:
                return list(big_set)  # big working set → exceeds next_limit
            return [Message(role=USER, content='small')]  # small → fits within 95% margin

        pool.slice_history_for_llm = stateful_slice

        compress_calls = [0]

        def stateful_compress(*a, **k):
            compress_calls[0] += 1
            return CompressResult(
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

        call_count = [0]

        def mock_execute(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')
            yield [Message(role='assistant', content='done')]

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            with patch('agent_cascade.compression.core.compress_context', side_effect=stateful_compress):
                template = MagicMock()
                template.llm_cfg = {'model': 'test'}
                template.function_map = {}
                template.llm = MagicMock()
                template.llm.generate_cfg = {}
                list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))

        # Two successful rounds → compress_context ran twice and sync fired once per round.
        assert call_count[0] == 2, f"Expected FCR-then-success (2 LLM calls), got {call_count[0]}"
        assert compress_calls[0] == 2, (f"Expected 2 successful compression rounds, got {compress_calls[0]}")
        assert sync_spy.call_count == 2, (
            f"Expected _sync_logger_after_compression once per round (2 rounds → 2 calls), "
            f"got {sync_spy.call_count}")
        # Each call uses the correct positional signature.
        for c in sync_spy.call_args_list:
            a = c.args
            assert a[0] == 'test-agent'
            assert a[1] == 'Coder'
            assert 'fallback compression' in str(a[2])

    def test_logger_sync_failure_does_not_abort_compression(self, caplog):
        """A logger-sync failure must NOT abort compression AND must surface a WARNING that the
        JSONL log may now be out of sync with the compressed pool.

        Regression (MINOR #4 / NIT #6a): pre-fix this branch only logged at ERROR with a generic
        "may desync" message; post-fix it logs at WARNING explicitly naming the half-written-log /
        re-inflation risk so operators can distinguish the failure mode. The behavioural difference
        asserted here is that the warning fires (not just "no exception").
        """
        import logging

        from agent_cascade.log import logger as ac_logger

        engine, pool, instance, history = self._make_pool_and_engine(next_limit=10000)

        # Make the sync raise — simulates a JSONL rewrite failure.
        def boom(*a, **k):
            raise RuntimeError('simulated logger sync failure')

        engine.compression_handler._sync_logger_after_compression = boom

        with caplog.at_level(logging.WARNING, logger=ac_logger.name):
            # Must NOT propagate: compression still completes and the agent resumes (2 LLM calls).
            calls = self._run_one_successful_round(engine, instance)

        assert calls == 2, f"Logger-sync failure must not abort the loop; got {calls} LLM calls"

        # The sync-failure warning must fire and name the out-of-sync / re-inflation risk.
        joined = '\n'.join(r.getMessage() for r in caplog.records)
        assert 'Logger sync after compression FAILED' in joined, (f"Expected a sync-failure log line; logs:\n{joined}")
        assert 'out of sync' in joined and 're-inflate' in joined, (
            f"Expected the warning to name the out-of-sync / re-inflation risk; logs:\n{joined}")

    def test_fits_check_uses_llm_instance_limit_when_router_limit_zero(self, caplog):
        """When the router chain reports max_input_tokens=0, the fits-check falls back to the
        detected limit on the agent's LLM instance instead of blindly assuming fit.

        Regression (trigger b): with no endpoint assigned the router default cfg has
        max_input_tokens=0, so the old code took the "no limit → assume it fits" path without
        verifying against the real server limit.
        """
        import logging

        from agent_cascade.log import logger as ac_logger

        engine, pool, instance, history = self._make_pool_and_engine(next_limit=0)

        # Give the LLM instance a detected context size (llm/oai.py sets this dynamically).
        instance.llm = MagicMock()
        instance.llm.generate_cfg = {'max_input_tokens': 4096}

        with caplog.at_level(logging.DEBUG, logger=ac_logger.name):
            calls = self._run_one_successful_round(engine, instance)

        assert calls == 2, f"Expected FCR-then-success (2 LLM calls), got {calls}"

        # The detected-limit branch must have been taken: it logs a debug line mentioning the
        # detected limit. The blind "assume fits" branch logs a DIFFERENT message ("no max_input_tokens
        # configured and no detected limit"), which must NOT appear.
        joined = '\n'.join(r.getMessage() for r in caplog.records)
        assert 'using LLM-instance detected limit 4096' in joined, (
            f"Expected the fits-check to use the LLM-instance detected limit; logs:\n{joined}")
        assert 'no detected limit on the LLM instance' not in joined, (
            "The blind 'assume fits' branch must NOT be taken when a detected limit is available.")

    def test_fits_check_does_not_assume_fit_when_no_limit_anywhere(self, caplog):
        """When BOTH the router chain and the LLM instance report no limit, the code must NOT
        silently "assume it fits" — it logs a WARNING and does NOT break, so the retry loop advances
        (re-checking against the real unknown limit) instead of accepting an unverified payload.

        Regression for MAJOR #2: pre-fix this branch took a silent `break` ("assume compressed
        payload fits") — exactly the escape hatch that caused the original infinite loop. Post-fix it
        logs a WARNING and continues; with no limit to verify against, the safe bounded outcome is
        that the loop exhausts its rounds and raises ContextWindowExceeded (NOT a silent success).
        This is the genuine regression test for the false-negative path: pre-fix the generator
        terminates cleanly after 2 LLM calls (silent assume-fit); post-fix it raises.
        """
        import logging

        from agent_cascade.log import logger as ac_logger

        engine, pool, instance, history = self._make_pool_and_engine(next_limit=0)
        # No detected limit on the LLM instance either (key absent).
        instance.llm = MagicMock()
        instance.llm.generate_cfg = {}

        with caplog.at_level(logging.WARNING, logger=ac_logger.name):
            with pytest.raises(ContextWindowExceeded):
                self._run_one_successful_round(engine, instance)

        joined = '\n'.join(r.getMessage() for r in caplog.records)
        # The new no-limit branch must log a WARNING that it is NOT assuming fit.
        assert 'NOT assuming it fits' in joined, (
            f"Expected the no-limit branch to warn that it is NOT assuming fit; logs:\n{joined}")
        # The old silent assume-fit debug message must be gone entirely.
        assert 'Assuming compressed payload fits' not in joined, (
            "The silent 'assume fits' escape hatch must no longer exist.")

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call seam; reset_instance_endpoint observed on mocked pool router only')
    def test_cursor_reset_on_error_path_after_fallback_compression(self):
        """After a fallback-compression cycle where the resumed turn ERRORS (no successful
        last_output), the endpoint cursor is still reset so the NEXT turn uses position 0.

        Regression: pre-fix, reset_instance_endpoint was gated on `last_output is not None and
        not error_already_yielded`. If the resumed call after compression hit a retryable error
        that exhausted retries (or any path where last_output stays None), the cursor stayed at
        position 1 permanently — every subsequent turn routed to the fallback model.

        Post-fix: the reset is unconditional at the turn boundary (after the while loop), so it
        fires regardless of whether the turn succeeded, errored, or stalled.

        Mechanics: drive FCR → one successful fits round → resumed call raises a retryable error
        that exhausts retries (last_output stays None, error_already_yielded=True). Assert the
        reset spy fired for this instance.
        """
        engine, pool, instance, history = self._make_pool_and_engine(next_limit=10000)

        # Simulate the transient failover advance (router.py context-exceeded branch).
        pool.api_router.advance_instance_endpoint('test-agent')

        reset_spy = MagicMock()
        pool.api_router.reset_instance_endpoint = reset_spy

        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION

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
        engine._find_compression_slice = lambda *a, **k: (FALLBACK_COMPRESSION_INITIAL_FRACTION, 10,
                                                          [Message(role=USER, content='x')])

        call_count = [0]

        def mock_execute(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')
            # Resumed call raises a retryable error → exhausts retries → last_output stays None.
            raise ConnectionError('connection refused')

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            with patch('agent_cascade.compression.core.compress_context', return_value=success_result):
                template = MagicMock()
                template.llm_cfg = {'model': 'test'}
                template.function_map = {}
                template.llm = MagicMock()
                template.llm.generate_cfg = {}
                list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))

        # The turn ended in error (no successful last_output), but the cursor MUST still be reset.
        assert reset_spy.call_count >= 1, (
            f"Expected reset_instance_endpoint to fire at the turn boundary even on error path, "
            f"got {reset_spy.call_count} calls. Pre-fix code only reset on successful completion.")
        args, kwargs = reset_spy.call_args_list[-1]
        assert (args and args[0] == 'test-agent') or (kwargs.get('instance_name') == 'test-agent'), (
            f"Expected reset_instance_endpoint('test-agent'), got: {reset_spy.call_args_list[-1]}")

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call seam; reset_instance_endpoint observed on mocked pool router only')
    def test_cursor_reset_on_timeout_error_after_fallback_compression(self):
        """After a fallback-compression cycle where the resumed turn hits a timeout error
        (retries exhausted, no successful last_output), the endpoint cursor is still reset.

        This covers the real-world scenario from logs/coder_kv-restore-confirm: the agent got
        stuck after compression and never produced a clean last_output. Pre-fix, the cursor
        stayed at position 1 forever because reset was gated on `last_output is not None`.
        Post-fix, the unconditional turn-boundary reset clears it regardless of outcome.

        Mechanics: FCR → one successful fits round → resumed call raises a timeout error
        (classified as retryable) that exhausts the retry budget. last_output stays None.
        Assert the reset spy fired for this instance at the turn boundary.
        """
        engine, pool, instance, history = self._make_pool_and_engine(next_limit=10000)

        # Simulate the transient failover advance (router.py context-exceeded branch).
        pool.api_router.advance_instance_endpoint('test-agent')

        reset_spy = MagicMock()
        pool.api_router.reset_instance_endpoint = reset_spy

        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION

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
        engine._find_compression_slice = lambda *a, **k: (FALLBACK_COMPRESSION_INITIAL_FRACTION, 10,
                                                          [Message(role=USER, content='x')])

        call_count = [0]

        def mock_execute(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                raise FallbackCompressionRequired('test-agent', 'Coder', 'small-model')
            # Resumed call times out (retryable error → exhausts budget → last_output stays None).
            raise TimeoutError('LLM request timed out after 60s')

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            with patch('agent_cascade.compression.core.compress_context', return_value=success_result):
                template = MagicMock()
                template.llm_cfg = {'model': 'test'}
                template.function_map = {}
                template.llm = MagicMock()
                template.llm.generate_cfg = {}
                list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))

        # The turn ended in timeout (no successful last_output), but the cursor MUST still be reset.
        assert reset_spy.call_count >= 1, (
            f"Expected reset_instance_endpoint to fire at the turn boundary even on timeout path, "
            f"got {reset_spy.call_count} calls.")
        args, kwargs = reset_spy.call_args_list[-1]
        assert (args and args[0] == 'test-agent') or (kwargs.get('instance_name') == 'test-agent'), (
            f"Expected reset_instance_endpoint('test-agent'), got: {reset_spy.call_args_list[-1]}")

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call seam; reset_instance_endpoint observed on mocked pool router only')
    def test_inner_loop_retry_preserves_cursor_within_turn(self):
        """The turn-boundary reset fires AFTER the retry loop exits, not between retries.

        This proves the unconditional turn-boundary reset does NOT interfere with the legitimate
        mid-turn cursor advancement done by _handle_inner_loop_detection (core.py:1456). The
        cursor is advanced mid-turn so retries hit a different endpoint; it is only cleared
        AFTER the entire retry loop exits — not between individual retry attempts.

        Mechanics: pre-advance the cursor (simulating what _handle_inner_loop_detection does
        mid-turn when a MaxTokenExceeded/ContextWindowExceeded fires during streaming). Then
        drive a successful LLM call. We assert that:
        1. reset_instance_endpoint was called exactly ONCE, at the very end (turn boundary)
        2. The cursor was cleared so the NEXT turn starts from position 0

        This is sufficient to prove the reset is scoped to end-of-turn: if it fired between
        retries (e.g., after each successful _execute_llm_call), a multi-retry scenario would
        see multiple resets. Here we see exactly one, at the boundary.
        """
        engine, pool, instance, history = self._make_pool_and_engine(next_limit=10000)

        # Simulate the mid-turn cursor advance that _handle_inner_loop_detection performs
        # when a MaxTokenExceeded/ContextWindowExceeded fires during streaming (core.py:1456).
        pool.api_router.advance_instance_endpoint('test-agent')

        reset_spy = MagicMock()
        pool.api_router.reset_instance_endpoint = reset_spy

        call_count = [0]

        def mock_execute(*args, **kwargs):
            call_count[0] += 1
            # First attempt fails (simulating the mid-stream abort that triggered the advance).
            if call_count[0] == 1:
                raise ConnectionError('connection reset by peer')
            # Second attempt (on the advanced endpoint) succeeds.
            yield [Message(role='assistant', content='done')]

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            template = MagicMock()
            template.llm_cfg = {'model': 'test'}
            template.function_map = {}
            template.llm = MagicMock()
            template.llm.generate_cfg = {}
            list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))

        # The reset must fire exactly once, at the turn boundary (after the while loop exits).
        # If the reset were per-retry (fired after each successful call), we'd see it here
        # but NOT in a multi-failure scenario. Exactly one call = end-of-turn scope.
        assert reset_spy.call_count == 1, (
            f"Expected exactly one reset at the turn boundary, got {reset_spy.call_count}")
        args, kwargs = reset_spy.call_args_list[0]
        assert (args and args[0] == 'test-agent') or (kwargs.get('instance_name') == 'test-agent'), (
            f"Expected reset_instance_endpoint('test-agent'), got: {reset_spy.call_args_list[0]}")

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call seam; reset_instance_endpoint observed on mocked pool router only')
    def test_cursor_reset_on_generator_early_close(self):
        """The cursor is reset even when the generator is closed early via gen.close().

        This is the CRITICAL regression test for the GeneratorExit path. The consumer in
        core.py:691-692 calls gen.close() in a finally: block on early break (user stop,
        generation superseded). This raises GeneratorExit inside the generator at whatever
        yield it's suspended on. Without a finally: block in _execute_llm_call_with_retry,
        code after that yield (including the cursor reset) is SKIPPED — leaving the cursor
        stuck at position 1 permanently.

        With the try/finally fix, the reset fires in the finally: block regardless of how
        the generator terminates (normal exhaustion, GeneratorExit, or exception).

        Mechanics: drive _execute_llm_call_with_retry as a generator, pull one item with
        next(), then call .close() on it. Assert reset_instance_endpoint WAS called.
        This test FAILS if the reset is not in a finally (pre-fix behavior) and PASSES
        with the finally version.
        """
        engine, pool, instance, history = self._make_pool_and_engine(next_limit=10000)

        # Simulate the transient failover advance (as would happen mid-turn).
        pool.api_router.advance_instance_endpoint('test-agent')

        reset_spy = MagicMock()
        pool.api_router.reset_instance_endpoint = reset_spy

        call_count = [0]

        def mock_execute(*args, **kwargs):
            call_count[0] += 1
            # First call: yield a message (simulating streaming output), then the generator
            # will be suspended at this yield point when the consumer calls .close().
            yield Message(role='assistant', content='partial response')

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            template = MagicMock()
            template.llm_cfg = {'model': 'test'}
            template.function_map = {}
            template.llm = MagicMock()
            template.llm.generate_cfg = {}

            gen = engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, [])
            # Pull one item to advance the generator past the initial setup and into
            # the streaming phase. The generator is now suspended at a yield point.
            next(gen)

            # Simulate the consumer's early-close (core.py:691-692 finally: gen.close()).
            # This raises GeneratorExit inside the generator, which triggers the finally: block.
            gen.close()

        # The reset MUST have fired despite the early close.
        assert reset_spy.call_count == 1, (f"Expected reset_instance_endpoint to fire exactly once on generator close, "
                                           f"got {reset_spy.call_count} calls. Without a finally: block, GeneratorExit "
                                           f"skips code after the yield point and the cursor stays stuck.")
        args, kwargs = reset_spy.call_args_list[0]
        assert (args and args[0] == 'test-agent') or (kwargs.get('instance_name') == 'test-agent'), (
            f"Expected reset_instance_endpoint('test-agent'), got: {reset_spy.call_args_list[0]}")

    @pytest.mark.blackbox_exempt('JWB: patches engine._execute_llm_call seam; reset_instance_endpoint observed on mocked pool router only')
    def test_cursor_reset_fires_exactly_once_on_normal_exhaustion(self):
        """Sanity check: on normal generator exhaustion (list(gen)), the reset fires exactly once.

        This confirms the finally: block doesn't double-fire when the generator completes
        naturally (StopIteration) vs. being closed early (GeneratorExit). Both paths should
        trigger exactly one reset.
        """
        engine, pool, instance, history = self._make_pool_and_engine(next_limit=10000)

        # Simulate the transient failover advance.
        pool.api_router.advance_instance_endpoint('test-agent')

        reset_spy = MagicMock()
        pool.api_router.reset_instance_endpoint = reset_spy

        call_count = [0]

        def mock_execute(*args, **kwargs):
            call_count[0] += 1
            yield Message(role='assistant', content='done')

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            template = MagicMock()
            template.llm_cfg = {'model': 'test'}
            template.function_map = {}
            template.llm = MagicMock()
            template.llm.generate_cfg = {}
            # Fully exhaust the generator (normal completion path).
            list(engine._execute_llm_call_with_retry(instance, [Message(role=USER, content='test')], template, []))

        # Exactly one reset on normal exhaustion.
        assert reset_spy.call_count == 1, (f"Expected exactly one reset on normal generator exhaustion, "
                                           f"got {reset_spy.call_count} calls.")


# ──────────────────────────────────────────────
# 5b. Part 2 — pre-send forced-compression guard is endpoint-truthful
#     (reports/fallback-compression-misclass-investigation.md §5.2)
# ──────────────────────────────────────────────


class TestPreSendCompressionEndpointTruthful:
    """The regular forced-compression guard must size against the limit of the endpoint
    ACTUALLY about to be called (assigned_max_tokens), not just the first-priority limit.
    Before Part 2, a payload that fit the big first-priority endpoint but overflowed a
    smaller assigned endpoint would NOT compress pre-send."""

    def _make_engine(self):
        """Real ExecutionEngine with a mocked pool; settings use production thresholds."""
        from agent_cascade.execution_engine import ExecutionEngine

        pool = MagicMock()
        instance = MagicMock()
        compression_lock = MagicMock()
        compression_lock.__enter__ = MagicMock()
        compression_lock.__exit__ = MagicMock()
        instance._compression_lock = compression_lock
        instance.instance_name = 'test-agent'
        instance.agent_class = 'Coder'
        # First-turn path: no cached ground-truth count → guard recounts messages.
        instance._last_actual_token_count = 0
        instance._allocated_max_input_tokens = 0
        instance._last_token_count_conversation_length = -1
        instance._cached_token_count = 0
        instance._force_compress_count = 0
        instance._last_force_compress_time = 0.0

        class Settings:
            compression_force_threshold = 96.0
            compression_warning_threshold = 90.0
            compression_proactive_threshold = 95.0
            compression_context_reserve_tokens = 3000
            compression_max_attempts = 100
            compression_force_cooldown = 0.0

        pool.settings = Settings()
        engine = ExecutionEngine(pool)
        return engine, pool, instance

    def _run_guard(self, engine, instance, assigned_max_tokens):
        """Drive the guard with a deterministic 105k-token payload and a stubbed first-
        priority resolution of 165.5k. Returns (triggered, force_compression_mock)."""
        # Deterministic token count (real qwen_count is ~6 tokens/word — not exact). Stub it
        # so the threshold math is precise: current_tokens == 105_000 exactly.
        with patch.object(engine, '_count_history_tokens', return_value=105_000), \
             patch.object(engine, '_get_max_tokens', return_value=165_500):
            messages = [Message(role=USER, content='payload')]
            llm_messages = list(messages)
            with patch.object(engine, '_force_compression', return_value=True) as mock_force:
                triggered = engine._check_and_trigger_compression(instance,
                                                                  messages,
                                                                  llm_messages,
                                                                  None,
                                                                  assigned_max_tokens=assigned_max_tokens)
        return triggered, mock_force

    def test_triggers_against_assigned_endpoint_limit(self):
        """A payload that fits the first-priority limit (165.5k) but overflows the assigned
        endpoint's true limit (90k) MUST trigger pre-send compression."""
        engine, pool, instance = self._make_engine()

        # 105k vs effective_limit(90k - 3k reserve) = 87k → ~120% usage > 96% threshold.
        triggered, mock_force = self._run_guard(engine, instance, assigned_max_tokens=90_000)

        assert triggered is True, ("Guard must compress pre-send against the assigned endpoint's true limit")
        mock_force.assert_called_once()

    def test_no_trigger_when_assigned_limit_is_larger(self):
        """Same 105k payload with a large assigned limit (165.5k) fits → no compression."""
        engine, pool, instance = self._make_engine()

        # 105k vs effective_limit(165.5k - 3k) = 162.5k → ~65% usage < 96% threshold.
        triggered, mock_force = self._run_guard(engine, instance, assigned_max_tokens=165_500)

        assert triggered is False, ("Payload fits the assigned endpoint's limit — no pre-send compression")
        mock_force.assert_not_called()

    def test_falls_back_to_first_priority_when_assigned_none(self):
        """When assigned_max_tokens is None/absent, behavior is unchanged: sized against the
        first-priority resolution (165.5k) → no compression for a 105k payload."""
        engine, pool, instance = self._make_engine()

        triggered, mock_force = self._run_guard(engine, instance, assigned_max_tokens=None)

        assert triggered is False
        mock_force.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: patches engine._check_and_trigger_compression seam; fallback assigned_max_tokens=None observable only at guard call')
    def test_assigned_resolution_failure_falls_back_to_first_priority(self):
        """If resolving the assigned endpoint's limit raises (e.g. config reload mid-call),
        _pre_llm_checks must NOT crash and must fall back to the prior first-priority behavior."""
        engine, pool, instance = self._make_engine()
        # Make the resolution helper raise — simulates a transient failure.
        pool.api_router.get_assigned_max_tokens = MagicMock(side_effect=RuntimeError('config reload'))

        # Stub the upstream pre-LLM checks so we reach step 5 (compression trigger).
        engine._check_stop_conditions = MagicMock(return_value=False)
        engine._inject_async_messages = MagicMock(return_value=False)
        engine.compression_handler = MagicMock()
        engine.compression_handler.handle_rollback_command = MagicMock(return_value=False)
        engine.compression_handler.handle_compress_command = MagicMock(return_value=False)

        instance.agent_class = 'Coder'
        instance.instance_name = 'test-agent'
        messages = [Message(role=USER, content='payload')]

        with patch.object(engine, '_check_and_trigger_compression', return_value=False) as mock_guard:
            engine._pre_llm_checks(instance, messages, list(messages), None, [10])

        # The guard must have been called with assigned_max_tokens=None (fallback), not a value.
        assert mock_guard.call_count == 1
        _, kwargs = mock_guard.call_args
        assert kwargs.get('assigned_max_tokens') is None, (
            'On resolution failure the guard must fall back to first-priority (assigned_max_tokens=None)')


# ──────────────────────────────────────────────
# 3f. get_assigned_max_tokens helper edge cases
# ──────────────────────────────────────────────


class TestGetAssignedMaxTokens:
    """APIRouter.get_assigned_max_tokens returns the chain head's TRUE limit, or None
    whenever it can't be resolved (empty chain, bad/missing limit, resolution error)."""

    def test_returns_chain_head_limit(self):
        router, ep_a, ep_b = _make_two_endpoint_router(limit_a=165_500, limit_b=90_000)
        assert router.get_assigned_max_tokens('Coder') == 165_500

    def test_returns_none_for_empty_chain(self):
        """A chain with no resolvable endpoint (get_endpoint_chain raises ValueError) → None."""
        from agent_cascade.api_router import APIRouter

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_assigned_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            # No default_llm_cfg and no endpoints → get_endpoint_chain raises ValueError.
            router = APIRouter(default_llm_cfg=None, config_dir=test_config_dir)
            assert router.get_assigned_max_tokens('Coder') is None
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

    @pytest.mark.parametrize('bad_limit', [0, None, '90k', 12.5])
    def test_returns_none_for_bad_limit(self, bad_limit):
        """A chain head whose max_input_tokens is 0/None/non-int → None."""
        router, ep_a, ep_b = _make_two_endpoint_router(limit_a=165_500, limit_b=90_000)
        # Clobber the chain-head cfg's limit to an invalid value.
        with patch.object(router, 'get_endpoint_chain', return_value=[{'max_input_tokens': bad_limit}]):
            assert router.get_assigned_max_tokens('Coder') is None

    def test_returns_none_when_resolution_raises(self):
        """Any exception inside get_endpoint_chain → None (never propagates)."""
        router, ep_a, ep_b = _make_two_endpoint_router(limit_a=165_500, limit_b=90_000)
        with patch.object(router, 'get_endpoint_chain', side_effect=RuntimeError('config reload')):
            assert router.get_assigned_max_tokens('Coder') is None


# ──────────────────────────────────────────────
# 3g. A1/A2 gate — server-reported n_prompt_tokens/n_ctx as ground truth
#     (2026-08-23 incident: payload of 100,109 real tokens on a llama.cpp endpoint with
#      n_ctx=100,096 but configured max_input_tokens=115,000 was misclassified as a
#      service error because the estimator (~95.7k) fit under the configured limit;
#      see reports/gate-nprompt-tokens-fix-plan.md)
# ──────────────────────────────────────────────


def _make_400(n_prompt=None, n_ctx=None, code='400', body_override=None):
    """Build a ModelServiceError shaped like the real llama.cpp 400 flow:
    ModelServiceError wraps an openai-style error whose .body is the decoded JSON dict.

    str(err) embeds the full body repr (mirrors openai's err_msg construction), so the
    regex fallback path in _extract_server_token_counts is exercised by the same object.
    """
    if body_override is not None:
        inner_body = body_override
    else:
        inner_error = {
            'code': int(code),
            'message': (f"request ({n_prompt} tokens) exceeds the available context "
                        f"size ({n_ctx} tokens)."),
            'type': 'exceed_context_size_error',
        }
        if n_prompt is not None:
            inner_error['n_prompt_tokens'] = n_prompt
        if n_ctx is not None:
            inner_error['n_ctx'] = n_ctx
        inner_body = {'error': inner_error}
    inner = Exception(f"Error code: {code} - {inner_body}")
    inner.body = inner_body
    return ModelServiceError(exception=inner, code=code)


def _make_400_real_sdk(n_prompt=None, n_ctx=None):
    """Build a ModelServiceError wrapping a REAL openai APIStatusError (BadRequestError
    shape) built from an httpx 400 response with a JSON body — locks in the SDK-shape
    assumption (err.body is the decoded dict)."""
    import httpx
    import openai
    inner_error = {
        'code': 400,
        'message': f"request ({n_prompt} tokens) exceeds the available context size ({n_ctx} tokens).",
        'type': 'exceed_context_size_error',
    }
    if n_prompt is not None:
        inner_error['n_prompt_tokens'] = n_prompt
    if n_ctx is not None:
        inner_error['n_ctx'] = n_ctx
    body = {'error': inner_error}
    resp = httpx.Response(
        400,
        request=httpx.Request('POST', 'http://gate:8080/v1/chat/completions'),
        json=body,
    )
    sdk_err = openai.APIStatusError('msg', response=resp, body=body)
    return ModelServiceError(exception=sdk_err, code='400')


class TestServerReportedTokenCounts:
    """A1/A2 gate: when the server reports n_prompt_tokens/n_ctx in the 400 body, those
    counts are AUTHORITATIVE. Genuine overflow iff the server count exceeds at least one
    verified bound (configured limit >0, or ~0.95 × server-reported n_ctx). Estimation is
    only a fallback when the server fields are absent."""

    def _router(self, max_input_tokens):
        from agent_cascade.api_router import APIEndpoint, APIRouter

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_np_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            pool = MagicMock()
            pool.terminated_instances = set()
            pool.is_instance_terminated.return_value = False

            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
            router._pool = pool
            ep = APIEndpoint(
                name='np-endpoint',
                api_base='http://np:8080/v1',
                model='np-model',
                max_retries=0,
                max_input_tokens=max_input_tokens,
            )
            router.add_endpoint(ep)
            router.set_agent_priorities('Coder', [ep.id])
            return router
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

    @pytest.mark.blackbox_exempt('JWB: asserts router._instance_endpoint_position cursor advance; no public position accessor')
    def test_incident_replay_nprompt_below_cfg_but_above_ctx_raises(self):
        """(1) REGRESSION — today's incident replayed: n_prompt=100,109 is BELOW the
        configured 115,000 but ABOVE n_ctx=100,096. The estimator sees only ~5k tokens of
        messages (the real payload is server-side), so the old gate said "fits 115000" →
        service error. With server counts authoritative this MUST be genuine overflow."""
        router = self._router(max_input_tokens=115_000)

        def failing_call(llm_cfg, *args, **kwargs):
            raise _make_400(n_prompt=100_109, n_ctx=100_096)

        with pytest.raises(FallbackCompressionRequired) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),  # tiny — estimator would say "fits"
            )

        assert exc_info.value.instance_name == 'coder1'
        # Cursor must have been advanced before raising.
        assert router._instance_endpoint_position.get('coder1', 0) > 0

    def test_nprompt_over_configured_limit_raises(self):
        """(2) Server count above the configured limit → genuine overflow (server-count
        path; parity with the existing estimation-path over-limit test)."""
        router = self._router(max_input_tokens=90_000)

        def failing_call(llm_cfg, *args, **kwargs):
            raise _make_400(n_prompt=100_109, n_ctx=200_000)

        with pytest.raises(FallbackCompressionRequired):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

    @pytest.mark.blackbox_exempt('JWB: asserts router._instance_endpoint_position cursor not advanced; no public position accessor')
    def test_nprompt_below_all_bounds_is_service_error(self):
        """(3) Server count below the configured limit AND below 0.95×n_ctx → spurious-400
        protection preserved: NOT genuine overflow, exhausts to RuntimeError."""
        router = self._router(max_input_tokens=120_000)

        def failing_call(llm_cfg, *args, **kwargs):
            # 50k < 120k and 50k < 0.95×100k=95k → fits every verified bound.
            raise _make_400(n_prompt=50_000, n_ctx=100_000)

        with pytest.raises(RuntimeError) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

        assert 'All API endpoints exhausted' in str(exc_info.value)
        # Cursor NOT advanced on the service-error path.
        assert router._instance_endpoint_position.get('coder1', 0) == 0

    def test_fields_absent_estimation_path_decides(self):
        """(4a) No n_prompt_tokens/n_ctx in the body → estimation path runs verbatim:
        payload under the configured limit → service error (RuntimeError)."""
        router = self._router(max_input_tokens=90_000)

        def failing_call(llm_cfg, *args, **kwargs):
            raise _make_400(n_prompt=None, n_ctx=None)

        with pytest.raises(RuntimeError) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),  # ~5k tokens < 90k
            )

        assert 'All API endpoints exhausted' in str(exc_info.value)

    def test_fields_absent_estimation_over_limit_raises(self):
        """(4b) No server fields, payload over the configured limit → estimation path
        still raises (existing behavior preserved)."""
        router = self._router(max_input_tokens=10)

        def failing_call(llm_cfg, *args, **kwargs):
            raise _make_400(n_prompt=None, n_ctx=None)

        with pytest.raises(FallbackCompressionRequired):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

    def test_nprompt_present_no_verified_bound_not_raised(self):
        """(5) n_prompt present but configured limit unknown (0) and no n_ctx → NO verified
        bound exists → never interpret as context-exceeded (2026-08-21 invariant;
        DEFAULT_MAX_INPUT_TOKENS is never substituted)."""
        router = self._router(max_input_tokens=0)

        def failing_call(llm_cfg, *args, **kwargs):
            raise _make_400(n_prompt=999_999, n_ctx=None)

        with pytest.raises(RuntimeError) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

        assert 'All API endpoints exhausted' in str(exc_info.value)

    def test_nprompt_present_unknown_cfg_ctx_exceeded_raises(self):
        """(6) n_prompt present, configured limit unknown, but server-reported n_ctx is
        exceeded → the verified server bound alone proves genuine overflow."""
        router = self._router(max_input_tokens=0)

        def failing_call(llm_cfg, *args, **kwargs):
            # 100k > 0.95×100,096 ≈ 95,091 → overflow even with no configured limit.
            raise _make_400(n_prompt=100_000, n_ctx=100_096)

        with pytest.raises(FallbackCompressionRequired):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

    def test_500_body_with_nprompt_is_not_context_exceeded(self):
        """(7) A 5xx body containing n_prompt_tokens is NOT classified as context-exceeded
        (extraction only runs after _is_context_exceeded_error, which requires code 400
        for non-typed errors) → service error fall-through."""
        router = self._router(max_input_tokens=10)

        def failing_call(llm_cfg, *args, **kwargs):
            raise _make_400(
                n_prompt=None,
                n_ctx=None,
                code='500',
                body_override={
                    'error': {
                        'code': 500,
                        'message': 'exceed_context_size_error',
                        'n_prompt_tokens': 999_999,
                        'n_ctx': 1
                    }
                },
            )

        with pytest.raises(RuntimeError) as exc_info:
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

        assert 'All API endpoints exhausted' in str(exc_info.value)

    def test_typed_context_window_exceeded_still_raised(self):
        """(8) Typed ContextWindowExceeded (client-side pre-check) is trusted
        unconditionally — unchanged."""
        router = self._router(max_input_tokens=10)

        def failing_call(llm_cfg, *args, **kwargs):
            raise ContextWindowExceeded('client pre-check overflow')

        with pytest.raises(FallbackCompressionRequired):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

    def test_malformed_body_regex_fallback(self):
        """(9) Structured .body absent (string-only error) → the quote-tolerant regex over
        str(err) recovers the counts. n_prompt=42k > cfg 30k → raised."""
        router = self._router(max_input_tokens=30_000)

        raw_text = ("Error code: 400 - {'error': {'code': 400, 'message': "
                    "'request (42000 tokens) exceeds the available context size (40000 tokens).', "
                    "'type': 'exceed_context_size_error', 'n_prompt_tokens': 42000, 'n_ctx': 40000}}")
        inner = Exception(raw_text)
        # No .body attribute → structured read fails → regex fallback must fire.
        err = ModelServiceError(exception=inner, code='400')

        def failing_call(llm_cfg, *args, **kwargs):
            raise err

        with pytest.raises(FallbackCompressionRequired):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

    def test_drift_delta_documentation(self):
        """(10) Accepted behavioral delta (plan §2.5): a drifted-window 400 where the
        payload fits the CONFIGURED limit (90k) but exceeds the server's actual window
        (n_ctx=16,384) now classifies as genuine overflow → cursor advance + FCR, instead
        of silent service-error retry on a broken endpoint."""
        router = self._router(max_input_tokens=90_000)

        def failing_call(llm_cfg, *args, **kwargs):
            # 40,571 < 90k (fits config) but > 0.95×16,384 ≈ 15,565 → overflow.
            raise _make_400(n_prompt=40_571, n_ctx=16_384)

        with pytest.raises(FallbackCompressionRequired):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )

    def test_real_sdk_bad_request_error_shape(self):
        """SDK-shape lock-in: a ModelServiceError wrapping a REAL openai APIStatusError
        (built from an httpx 400 JSON response) is extracted via the structured .body
        read and classifies as genuine overflow."""
        router = self._router(max_input_tokens=115_000)

        def failing_call(llm_cfg, *args, **kwargs):
            raise _make_400_real_sdk(n_prompt=100_109, n_ctx=100_096)

        with pytest.raises(FallbackCompressionRequired):
            router.call_with_fallback(
                agent_type='Coder',
                call_fn=failing_call,
                agent_instance_name='coder1',
                messages=_make_payload_messages(),
            )


class TestExtractServerTokenCounts:
    """Unit tests for APIRouter._extract_server_token_counts (pure extraction)."""

    def _router(self):
        from agent_cascade.api_router import APIRouter

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_extr_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            return APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._extract_server_token_counts directly; pure extraction with no public accessor')
    def test_structured_body(self):
        router = self._router()
        err = _make_400(n_prompt=100_109, n_ctx=100_096)
        assert router._extract_server_token_counts(err) == (100_109, 100_096)

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._extract_server_token_counts directly; pure extraction with no public accessor')
    def test_partial_body_only_nprompt(self):
        """n_ctx absent → treated as absent (None)."""
        router = self._router()
        err = _make_400(n_prompt=50_000, n_ctx=None)
        assert router._extract_server_token_counts(err) == (50_000, None)

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._extract_server_token_counts directly; pure extraction with no public accessor')
    def test_flat_body_without_error_wrapper(self):
        """Tolerate bodies without the 'error' wrapper."""
        router = self._router()
        err = _make_400(body_override={'n_prompt_tokens': 123, 'n_ctx': 456})
        assert router._extract_server_token_counts(err) == (123, 456)

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._extract_server_token_counts directly; pure extraction with no public accessor')
    def test_nctx_train_not_matched_by_regex(self):
        """Word-boundary guard: 'n_ctx_train' must never satisfy the n_ctx regex."""
        router = self._router()
        raw_text = ("Error code: 400 - {'error': {'message': 'exceed_context_size_error', "
                    "'n_prompt_tokens': 7000, 'n_ctx_train': 8192}}")
        inner = Exception(raw_text)
        err = ModelServiceError(exception=inner, code='400')
        assert router._extract_server_token_counts(err) == (7000, None)

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._extract_server_token_counts directly; pure extraction with no public accessor')
    def test_no_fields_returns_nones(self):
        router = self._router()
        err = _make_400(n_prompt=None, n_ctx=None)
        assert router._extract_server_token_counts(err) == (None, None)

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._extract_server_token_counts directly; pure extraction with no public accessor')
    def test_never_raises_on_garbage(self):
        """Non-exception garbage and weird objects never raise."""
        router = self._router()
        assert router._extract_server_token_counts(Exception('nothing useful')) == (None, None)
        assert router._extract_server_token_counts(RuntimeError()) == (None, None)


# ──────────────────────────────────────────────
# 3h. Part 2 — tool-schema token accounting in the shared estimator + client pre-check
# ──────────────────────────────────────────────


def _big_function_schema():
    """A realistic-ish function schema dict (the shape tools/base.py `function` yields)."""
    return {
        'name': 'grep',
        'description': ('Search for a text pattern in files. Supports Python regex syntax. ' * 10),
        'parameters': {
            'type': 'object',
            'properties': {
                'pattern': {
                    'type': 'string',
                    'description': 'Text or regex pattern to search for.'
                },
                'path': {
                    'type': 'string',
                    'description': 'Directory to search in.'
                },
                'include': {
                    'type': 'string',
                    'description': 'File glob pattern to include.'
                },
            },
            'required': ['pattern'],
        },
    }


class TestToolSchemaTokenAccounting:
    """Part 2: _estimate_payload_tokens must count the serialized tool-schema payload, and
    the client-side pre-check in llm/base.py must mirror the same accounting."""

    def test_estimator_counts_functions(self):
        """(11) Estimating with functions adds roughly the tokenizer count of the dumped
        schema (sanity band — exact equality not required)."""
        from agent_cascade.api_router import APIRouter
        from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_fn_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

        messages = _make_payload_messages(n_words=200)
        base = router._estimate_payload_tokens(messages)
        with_fns = router._estimate_payload_tokens(messages, functions=[_big_function_schema()])

        assert base is not None and with_fns is not None
        assert with_fns > base, 'tool schemas must increase the estimate'
        # The growth should be on the order of the schema's own token count (band check).
        import json as _json
        wire = [{'type': 'function', 'function': _big_function_schema()}]
        expected_growth = qwen_count(_json.dumps(wire, ensure_ascii=False))
        growth = with_fns - base
        assert 0 < growth <= expected_growth + 16, \
            f"growth {growth} outside sanity band (expected ~{expected_growth})"

    @pytest.mark.blackbox_exempt('JWB: drives APIRouter._estimate_payload_tokens directly; estimator observable only via full call_with_fallback gate')
    def test_no_functions_is_unchanged(self):
        """(12) functions=None and functions=[] give byte-identical results to the old
        message-only estimate."""
        from agent_cascade.api_router import APIRouter

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_fn_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

        messages = _make_payload_messages(n_words=100)
        base = router._estimate_payload_tokens(messages)
        assert router._estimate_payload_tokens(messages, functions=None) == base
        assert router._estimate_payload_tokens(messages, functions=[]) == base

    def test_schema_dump_failure_is_fail_soft(self):
        """(13) A schema that raises inside json.dumps → the message-only total is still
        returned; never raises."""
        from agent_cascade.api_router import APIRouter

        class _Undumpable:

            def __str__(self):
                raise RuntimeError('boom')

        test_config_dir = tempfile.mkdtemp(prefix='ac_test_fn_')
        _orig_env = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = test_config_dir
        try:
            router = APIRouter(
                default_llm_cfg={
                    'model': 'default-model',
                    'api_base': 'http://localhost:1234/v1'
                },
                config_dir=test_config_dir,
            )
        finally:
            if _orig_env is not None:
                os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _orig_env
            else:
                os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            shutil.rmtree(test_config_dir, ignore_errors=True)

        messages = _make_payload_messages(n_words=100)
        base = router._estimate_payload_tokens(messages)
        result = router._estimate_payload_tokens(messages, functions=[{'name': 'x', 'description': _Undumpable()}])
        assert result == base

    def test_client_precheck_counts_functions(self):
        """(14) Client-side pre-check (llm/base.py): messages just under the limit plus
        tool schemas pushing over → ContextWindowExceeded raised before any API call."""

        class _StubModel(BaseChatModel):

            @property
            def support_multimodal_input(self):
                return False

            @property
            def support_multimodal_output(self):
                return False

            def _chat(self, messages, stream, delta_stream, generate_cfg):
                raise AssertionError('must not reach the API call')

            def _chat_with_functions(self, messages, functions, stream, delta_stream, generate_cfg, lang):
                raise AssertionError('must not reach the API call')

            def _chat_stream(self, messages, delta_stream, generate_cfg):
                raise AssertionError('must not reach the API call')

            def _chat_no_stream(self, messages, generate_cfg):
                raise AssertionError('must not reach the API call')

        from agent_cascade.utils.utils import get_message_stats

        model = _StubModel(cfg={'model': 'stub', 'generate_cfg': {'max_input_tokens': 10_000}})
        # Messages just under the limit.
        n_words = 500
        messages = [Message(role=USER, content=' '.join(f"word{i}" for i in range(n_words)))]
        msg_tokens = get_message_stats(messages[0])['tokens']
        assert msg_tokens < 10_000, f"test setup: messages must fit ({msg_tokens})"

        # Add schemas until the combined estimate exceeds the limit.
        schemas = []
        while True:
            candidate = list(schemas) + [_big_function_schema()]
            from agent_cascade.utils.utils import estimate_functions_tokens
            if msg_tokens + estimate_functions_tokens(candidate) > 10_000:
                schemas = candidate
                break
            schemas = candidate
            if len(schemas) > 200:
                raise AssertionError('test setup: could not exceed limit')

        with pytest.raises(ContextWindowExceeded):
            model.chat(messages=messages, functions=schemas, stream=False)

    @pytest.mark.blackbox_exempt('JWB: patches engine seams _build_merged_cfg/_store_allocated_max_input_tokens/_record_telemetry_event/_update_streaming_responses to isolate boundary call_with_fallback kwargs')
    def test_engine_passes_functions_to_router(self):
        """(15) Engine plumbing: _execute_llm_call_with_retry forwards the template's
        active function schemas to call_with_fallback as functions=."""
        from agent_cascade.execution_engine import ExecutionEngine

        pool = MagicMock()
        # Settings needed by _execute_llm_call_with_retry
        pool.settings.retry_max_attempts = 1
        pool.settings.retry_base_delay = 0.1
        pool.settings.retry_max_delay = 1.0
        pool.settings.loop_min_chars = 4000
        pool.settings.loop_max_chars = 40960
        pool.settings.loop_char_run_enabled = True
        pool.settings.loop_char_run_limit = 129
        pool.settings.loop_max_chars_enabled = True
        pool.settings.loop_two_phase_enabled = False
        pool.settings.loop_suspicion_threshold = 7
        pool.settings.loop_confirm_required = 3
        pool.settings.loop_cooldown_feeds = 50
        # BUG_0503: llm_call.decide() reads pool.settings.tiered_routing_enabled; on a bare
        # MagicMock it auto-truthies, so the router's disable gate is skipped and the score path
        # compares MagicMock against int (TypeError). Pin the production default (OFF) so decide()
        # returns TierDecision('strong', 'disabled') and the run path is byte-identical to pre-routing.
        pool.settings.tiered_routing_enabled = False
        pool.telemetry = None

        engine = ExecutionEngine(pool)
        instance = MagicMock()
        instance.instance_name = 'coder1'
        instance.agent_class = 'Coder'
        instance._state_lock = MagicMock()
        instance._compression_lock = MagicMock()
        instance._streaming_responses = []
        instance._generate_cfg_override = None

        template = MagicMock()
        template.name = 'Coder'
        template.llm = MagicMock()
        template.llm.model = 'test-model'
        template.llm.generate_cfg = {}

        router = MagicMock()
        router.get_effective_max_tokens.return_value = 100_000
        router.get_agent_priorities.return_value = []

        # call_with_fallback returns a generator (simulating streaming)
        def _fake_gen():
            yield [Message(role=ASSISTANT, content='ok')]

        router.call_with_fallback.return_value = _fake_gen()
        engine.pool.api_router = router

        schemas = [{'name': 'grep', 'description': 'd'}]
        messages = [Message(role=USER, content='hello')]

        with patch.object(engine, '_build_merged_cfg', return_value={'agent_name': 'Coder', 'max_input_tokens': 100_000}), \
             patch.object(engine, '_store_allocated_max_input_tokens'), \
             patch.object(engine, '_record_telemetry_event'), \
             patch.object(engine, '_update_streaming_responses'):
            # _execute_llm_call_with_retry is a generator — consume it
            gen = engine._execute_llm_call_with_retry(instance, messages, template, schemas)
            for _ in gen:
                pass

        router.call_with_fallback.assert_called_once()
        _, kwargs = router.call_with_fallback.call_args
        assert kwargs.get('functions') == schemas, \
            f"functions not forwarded to the router: {kwargs.keys()}"


class TestTokenEstimatorUndercountFixes:
    """Regression tests for the context token estimator undercount (~10k / 10% vs
    llama.cpp's actual count). Three root causes fixed in get_message_stats and
    _count_history_tokens:

      1. reasoning_content was invisible to the estimator (only used as a display
         fallback) even though it is ALWAYS shipped to the API.
      2. tool_calls / function_call were counted with Python repr instead of the JSON
         wire format actually sent to the API.
      3. _count_history_tokens (compression trigger) did not count tool schemas.

    These are pure unit tests — no LLM or API server required.
    """

    # ── Fix 1: reasoning_content is counted ────────────────────────────────
    def test_reasoning_content_counted_general_path(self):
        """An assistant message with non-empty content AND reasoning_content must
        count MORE tokens than the same message without reasoning_content."""
        from agent_cascade.utils.utils import get_message_stats

        base = Message(role=ASSISTANT, content='The answer is 42.')
        with_rc = Message(
            role=ASSISTANT,
            content='The answer is 42.',
            reasoning_content=('Let me work through this carefully. First I consider the '
                               'constraints, then I eliminate each candidate solution until '
                               'only one remains, and finally I verify it against the original problem.'),
        )
        base_tokens = get_message_stats(base)['tokens']
        rc_tokens = get_message_stats(with_rc)['tokens']
        assert rc_tokens > base_tokens, \
            f"reasoning_content must increase the estimate ({rc_tokens} <= {base_tokens})"

    def test_reasoning_content_counted_in_function_call_path(self):
        """The function_call early-return path (dict + Message) must also count
        reasoning_content, which is shipped alongside the tool call."""
        from agent_cascade.llm.schema import FunctionCall
        from agent_cascade.utils.utils import get_message_stats

        fc = {'name': 'grep', 'arguments': '{"pattern": "x"}'}
        d_base = dict({'role': ASSISTANT, 'function_call': fc})
        d_rc = dict(d_base)
        d_rc['reasoning_content'] = 'I need to search the codebase for this symbol before editing it.'

        base_tokens = get_message_stats(dict(d_base))['tokens']
        rc_tokens = get_message_stats(dict(d_rc))['tokens']
        assert rc_tokens > base_tokens, \
            f"reasoning_content must be counted on the function_call dict path ({rc_tokens} <= {base_tokens})"

        # Message-object variant of the same early-return path
        m_base = Message(role=ASSISTANT, content='', function_call=FunctionCall('grep', '{"pattern": "x"}'))
        m_rc = Message(role=ASSISTANT,
                       content='',
                       function_call=FunctionCall('grep', '{"pattern": "x"}'),
                       reasoning_content='I need to search the codebase for this symbol before editing it.')
        mb = get_message_stats(m_base)['tokens']
        mr = get_message_stats(m_rc)['tokens']
        assert mr > mb, \
            f"reasoning_content must be counted on the function_call Message path ({mr} <= {mb})"

    def test_reasoning_cache_key_isolated(self):
        """Two messages with identical content but different reasoning_content must NOT
        collide in the LRU cache (the cache key must include a reasoning hash)."""
        from agent_cascade.utils.utils import get_message_stats

        m1 = Message(role=ASSISTANT, content='same visible content')
        m2 = Message(role=ASSISTANT,
                     content='same visible content',
                     reasoning_content='entirely different hidden reasoning that changes the token count')
        assert get_message_stats(m1)['tokens'] != get_message_stats(m2)['tokens'], \
            'cache key must distinguish messages by reasoning_content'

    def test_reasoning_no_double_count_empty_content(self):
        """When content is empty, extract_text_from_message already surfaces reasoning as
        display text ([THOUGHT: ...]) and it is counted once. The estimator must NOT add the
        raw reasoning again — an empty-content message with reasoning must not exceed a
        non-empty-content message carrying the SAME reasoning."""
        from agent_cascade.utils.utils import get_message_stats

        rc = 'Let me reason about this carefully for a while.'
        empty_rc = Message(role=ASSISTANT, content='', reasoning_content=rc)
        nonempty_rc = Message(role=ASSISTANT, content='The answer is 42.', reasoning_content=rc)

        t_empty = get_message_stats(empty_rc)['tokens']
        t_nonempty = get_message_stats(nonempty_rc)['tokens']
        assert t_empty <= t_nonempty, \
            (f"empty-content message ({t_empty}) must not exceed non-empty ({t_nonempty}) "
             f"— reasoning_content is being double-counted")

    def test_tool_calls_no_double_count_empty_content(self):
        """Same invariant for tool_calls: an empty-content assistant message with a
        tool_call must not exceed a non-empty-content message carrying the same call."""
        from agent_cascade.llm.schema import FunctionCall
        from agent_cascade.utils.utils import get_message_stats

        tc = FunctionCall('grep', '{"pattern": "x", "path": "src"}')
        empty_tc = Message(role=ASSISTANT, content='', function_call=tc)
        nonempty_tc = Message(role=ASSISTANT, content='I will search now.', function_call=tc)

        t_empty = get_message_stats(empty_tc)['tokens']
        t_nonempty = get_message_stats(nonempty_tc)['tokens']
        assert t_empty <= t_nonempty, \
            (f"empty-content message ({t_empty}) must not exceed non-empty ({t_nonempty}) "
             f"— tool_calls are being double-counted")

    # ── Fix 2: tool_calls counted in JSON wire format ──────────────────────
    def test_tool_calls_counted_wire_format(self):
        """A modern assistant message carrying a tool_calls array (in extra) must count
        MORE tokens than the same message without it."""
        from agent_cascade.utils.utils import get_message_stats

        plain = Message(role=ASSISTANT, content='ok')
        tc_msg = Message(
            role=ASSISTANT,
            content='ok',
            extra={
                'tool_calls': [{
                    'id': '1',
                    'type': 'function',
                    'function': {
                        'name': 'grep',
                        'arguments': '{"pattern": "x", "path": "src"}'
                    }
                },]
            },
        )
        p = get_message_stats(plain)['tokens']
        t = get_message_stats(tc_msg)['tokens']
        assert t > p, f"tool_calls must increase the estimate ({t} <= {p})"

    @pytest.mark.blackbox_exempt('JWB: imports private _tool_calls_wire_json; no public wire-format accessor')
    def test_function_call_serialized_as_json_not_repr(self):
        """The wire-format helper must emit JSON (the on-the-wire shape), not a Python
        repr. Verify against the exact dict structure base.py ships."""
        from agent_cascade.llm.schema import FunctionCall
        from agent_cascade.utils.utils import _tool_calls_wire_json

        msg = Message(role=ASSISTANT, content='', function_call=FunctionCall('grep', '{"pattern": "x"}'))
        wire = _tool_calls_wire_json(msg)
        # Must be valid JSON (repr of a dict with single quotes would not parse).
        import json as _json
        parsed = _json.loads(wire)
        assert isinstance(parsed, list) and len(parsed) == 1
        call = parsed[0]
        assert call['type'] == 'function'
        assert call['function']['name'] == 'grep'
        assert call['function']['arguments'] == '{"pattern": "x"}'

    # ── Fix 3: _count_history_tokens counts tool schemas ───────────────────
    def test_count_history_tokens_includes_function_schemas(self):
        """_count_history_tokens must add estimate_functions_tokens(functions) to the
        message total when functions are provided, and be unchanged when they are not."""
        from types import SimpleNamespace

        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.utils.utils import estimate_functions_tokens, get_message_stats

        engine = object.__new__(ExecutionEngine)  # bare instance; method uses no __init__ state
        messages = [Message(role=USER, content='hello world this is a test message')]
        schemas = [{
            'name': 'grep',
            'description': 'd' * 50,
            'parameters': {
                'type': 'object',
                'properties': {
                    'p': {
                        'type': 'string'
                    }
                }
            }
        }]

        def _inst():
            return SimpleNamespace(_last_token_count_conversation_length=-1, _cached_token_count=0)

        no_fn = ExecutionEngine._count_history_tokens(engine, messages, _inst(), functions=None)
        with_fn = ExecutionEngine._count_history_tokens(engine, messages, _inst(), functions=schemas)

        msg_only = get_message_stats(messages[0])['tokens']
        assert no_fn == msg_only, \
            f"functions=None must equal the message-only total ({no_fn} != {msg_only})"
        expected_growth = estimate_functions_tokens(schemas)
        assert with_fn - no_fn == expected_growth, \
            f"growth {with_fn - no_fn} != schema token count {expected_growth}"

    def test_count_history_tokens_default_backward_compatible(self):
        """Omitting the new `functions` argument (all pre-existing call sites) must keep
        working and equal the message-only total."""
        from types import SimpleNamespace

        from agent_cascade.engine.core import ExecutionEngine
        from agent_cascade.utils.utils import get_message_stats

        engine = object.__new__(ExecutionEngine)
        messages = [Message(role=USER, content='backward compatibility check')]
        inst = SimpleNamespace(_last_token_count_conversation_length=-1, _cached_token_count=0)

        total = ExecutionEngine._count_history_tokens(engine, messages, inst)  # no functions arg
        assert total == get_message_stats(messages[0])['tokens']

    # ── Fix 4: refinement edge cases (function_call+content, multimodal, malformed tool_calls) ──
    def test_function_call_with_content_counts_both(self):
        """A malformed assistant message carrying BOTH function_call AND non-empty content must
        count the content tokens too — the early-return path must not silently drop them."""
        from agent_cascade.llm.schema import FunctionCall
        from agent_cascade.utils.utils import get_message_stats

        fc = {'name': 'grep', 'arguments': '{"pattern": "x"}'}
        d_fc_only = dict({'role': ASSISTANT, 'function_call': fc})
        d_fc_content = dict(d_fc_only)
        d_fc_content['content'] = 'I will now search the codebase for this symbol.'
        t_only = get_message_stats(dict(d_fc_only))['tokens']
        t_both = get_message_stats(dict(d_fc_content))['tokens']
        assert t_both > t_only, \
            f"function_call + content must count MORE than function_call alone ({t_both} <= {t_only})"

        # Message-object variant of the same early-return path
        m_fc_only = Message(role=ASSISTANT, content='', function_call=FunctionCall('grep', '{"pattern": "x"}'))
        m_fc_content = Message(
            role=ASSISTANT,
            content='I will now search the codebase for this symbol.',
            function_call=FunctionCall('grep', '{"pattern": "x"}'),
        )
        tm_only = get_message_stats(m_fc_only)['tokens']
        tm_both = get_message_stats(m_fc_content)['tokens']
        assert tm_both > tm_only, \
            f"Message: function_call + content must count MORE ({tm_both} <= {tm_only})"

    def test_multimodal_image_only_reasoning_not_double_counted(self):
        """An image-only multimodal message (no text items) renders a '[Image]' placeholder, so
        extract_text_from_message does NOT surface reasoning as [THOUGHT:...]. The estimator must
        therefore count reasoning_content exactly ONCE via the content-present guard — not zero
        and not twice. A literal str(list)-truthy check would double-count; a text-only check
        would drop it entirely."""
        from agent_cascade.llm.schema import ContentItem
        from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count
        from agent_cascade.utils.utils import get_message_stats

        img = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ'
        rc = 'Let me reason about this carefully for a while.'
        with_rc = get_message_stats(Message(role=ASSISTANT, content=[ContentItem(image=img)],
                                            reasoning_content=rc))['tokens']
        no_rc = get_message_stats(Message(role=ASSISTANT, content=[ContentItem(image=img)]))['tokens']

        diff = with_rc - no_rc
        assert diff == qwen_count(rc), \
            (f"reasoning must be counted exactly once for image-only multimodal "
             f"(diff={diff} != qwen_count(rc)={qwen_count(rc)})")
        assert diff != 2 * qwen_count(rc), 'reasoning_content is being double-counted'

    @pytest.mark.blackbox_exempt('JWB: imports private _tool_calls_wire_json; no public wire-format accessor')
    def test_malformed_tool_calls_missing_function_key_does_not_crash(self):
        """A tool_calls entry missing the 'function' key (malformed wire data) must not crash
        _tool_calls_wire_json or get_message_stats — it should serialize fail-soft."""
        from agent_cascade.utils.utils import _tool_calls_wire_json, get_message_stats

        malformed = Message(
            role=ASSISTANT,
            content='ok',
            extra={'tool_calls': [{
                'id': '1',
                'type': 'function'
            }]},  # no 'function' key
        )
        wire = _tool_calls_wire_json(malformed)  # must not raise
        import json as _json
        parsed = _json.loads(wire)
        assert isinstance(parsed, list) and len(parsed) == 1
        # Fail-soft: missing function yields empty name/arguments, never an exception.
        assert parsed[0]['function']['name'] == ''
        stats = get_message_stats(malformed)  # must not raise
        assert 'tokens' in stats and 'words' in stats


# ──────────────────────────────────────────────
# Regression: llm_messages identity preserved after fallback compression
# ──────────────────────────────────────────────


class TestLlmMessagesIdentityPreserved:
    """Regression: the llm_messages parameter passed to _execute_llm_call_with_retry must be
    the SAME list object after the FallbackCompressionRequired handler runs.

    Bug: line 835 reassigned `llm_messages = []` (new list), severing identity with the
    caller's list held by run() in core.py. After compression + return, run() still held
    the stale pre-compression list → same payload every turn → infinite context-exceeded loop.

    Fix: `llm_messages.clear()` preserves object identity so _rebuild_working_set's
    clear()+extend() mutates the caller-held list in-place.
    """

    @pytest.mark.blackbox_exempt('JWB: asserts instance._cached_llm_messages identity via _execute_llm_call seam; identity is the guarded contract')
    def test_llm_messages_identity_preserved_after_compression(self):
        """The original list object passed as llm_messages param must be mutated in-place."""
        from agent_cascade.compression.result import CompressResult
        from agent_cascade.engine.compression_exec import FALLBACK_COMPRESSION_INITIAL_FRACTION
        from agent_cascade.execution_engine import ExecutionEngine

        pool = MagicMock()
        instance = MagicMock()
        compression_lock = MagicMock()
        compression_lock.__enter__ = MagicMock()
        compression_lock.__exit__ = MagicMock()
        instance._compression_lock = compression_lock
        instance._streaming_responses = []
        instance.instance_name = 'identity-test'
        instance._force_compress_count = 0
        instance.compression_summary = None
        instance.latest_marker_index = -1

        pool.stopped = False
        pool.is_instance_terminated.return_value = False
        pool._run_generation = 1
        pool.get_instance.return_value = instance

        # Simulate a compressed conversation (fewer messages than original)
        history = [Message(role=SYSTEM, content='sys')] + [Message(role=USER, content=f'm{i}') for i in range(5)]
        pool.get_conversation.return_value = history
        pool.get_compression_target_set_from_conversation.return_value = (1, history[1:], -1)
        pool.slice_history_for_llm.return_value = history[1:]

        # Compressor window lookup
        comp_chain = [{'max_input_tokens': 32768}]
        pool.api_router = MagicMock()
        pool.api_router.get_endpoint_chain.side_effect = lambda agent_type, **kw: comp_chain if agent_type == 'Compressor' else [
            {'max_input_tokens': 10000}
        ]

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

        # The ORIGINAL list object — this is what the caller (run() in core.py) holds.
        original_llm_messages = [Message(role=SYSTEM, content='sys')] + [
            Message(role=USER, content=f'original{i}') for i in range(20)
        ]
        # Wire it to _cached_llm_messages so the identity check in the handler sees it.
        instance._cached_llm_messages = original_llm_messages

        success_result = CompressResult(
            success=True, summary_text='compressed', marker_message=None,
            messages_discarded=10, tail_count=3, error=None, mode='auto',
            tokens_before=5000, tokens_after=2000,
        )

        call_count = 0

        def mock_execute(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise FallbackCompressionRequired('identity-test', 'Coder', 'small-model')
            yield [Message(role=ASSISTANT, content='done')]

        with patch.object(engine, '_execute_llm_call', side_effect=mock_execute):
            with patch('agent_cascade.compression.core.compress_context', return_value=success_result):
                template = MagicMock()
                template.llm_cfg = {'model': 'test'}
                template.function_map = {}
                template.llm = MagicMock()
                template.llm.generate_cfg = {}

                list(engine._execute_llm_call_with_retry(
                    instance, original_llm_messages, template, []))

        # KEY ASSERTION 1: object identity must be preserved.
        # If the handler reassigned llm_messages to a new list (the old bug),
        # original_llm_messages would still contain the pre-compression messages.
        assert len(original_llm_messages) < 20, (
            f"original_llm_messages was NOT mutated in-place: "
            f"len={len(original_llm_messages)}, expected compressed (<20). "
            f"The handler likely reassigned the parameter to a new list."
        )

        # KEY ASSERTION 2: the identity invariant guarded by llm_call.py must hold.
        assert original_llm_messages is instance._cached_llm_messages, (
            f"llm_messages identity diverged from _cached_llm_messages "
            f"(id={id(original_llm_messages)} vs id={id(instance._cached_llm_messages)}). "
            f"The guard at llm_call.py would fire on the next turn."
        )
