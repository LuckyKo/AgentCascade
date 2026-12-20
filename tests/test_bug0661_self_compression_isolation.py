"""BUG_0661 — ephemeral self-compression call isolation.

Regression coverage for the self-compression audit:
  * ``FallbackCompressionRequired`` raised inside the real retry path must propagate to the
    helper (converted to ``SelfCompressionFailed``) instead of being caught by
    ``_execute_llm_call_with_retry`` and running ``_handle_fallback_compression_rounds`` on the
    live pool.
  * An ephemeral call must not write ``instance._streaming_responses`` (stale UI bubble).
  * Exhausted inner-loop recovery must not fire forced compression from an ephemeral call.
  * The helper restores endpoint config / routed tier / streaming / token caches afterwards.
"""
from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from agent_cascade.compression.self_compressor import (
    SelfCompressionFailed,
    summarize_self_compression,
)
from agent_cascade.engine.llm_call import _LLMCallState
from agent_cascade.exceptions import CharacterRunDetected, FallbackCompressionRequired
from agent_cascade.execution_engine import ExecutionEngine
from agent_cascade.llm.schema import ASSISTANT, Message, SYSTEM, USER
from agent_cascade.prompts.dna import COMPRESSION_END_MARKER
from tests.phase8_stream_helpers import make_stream_engine


class _Settings:
    retry_max_attempts = 3
    retry_base_delay = 0.01
    retry_max_delay = 0.02
    tiered_routing_enabled = False
    loop_min_chars = 4000
    loop_max_chars = 40960
    loop_char_run_enabled = True
    loop_char_run_limit = 129
    loop_max_chars_enabled = True
    loop_two_phase_enabled = False
    loop_suspicion_threshold = 7
    loop_confirm_required = 3
    loop_cooldown_feeds = 50
    compression_max_attempts = 100
    stream_max_silence_seconds = 1e9
    stream_max_total_seconds = 1e9


class _Instance:
    def __init__(self, view):
        self.instance_name = 'bug0661-test'
        self.agent_class = 'Coder'
        self.parent_instance = None
        self._compression_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._cached_llm_messages = list(view)
        self.conversation = list(view)
        self._last_actual_token_count = 1234
        self._allocated_max_input_tokens = 20000
        self._last_endpoint_config = {'api_base': 'http://old', 'model': 'old'}
        self.routed_tier = 'weak'
        self._streaming_responses = [Message(role=ASSISTANT, content='real partial')]


def _view():
    return [
        Message(role=SYSTEM, content='sys'),
        Message(role=USER, content='task'),
        Message(role=ASSISTANT, content='done'),
    ]


def _make_real_engine(instance):
    pool = MagicMock()
    pool.stopped = False
    pool.is_instance_terminated.return_value = False
    pool._run_generation = 1
    pool.settings = _Settings()
    pool.telemetry = None
    pool.api_router = MagicMock()
    pool.api_router.reset_instance_endpoint = MagicMock()
    pool.api_router.get_endpoint_pricing.return_value = None
    pool._async_registry = None
    pool.get_instance.return_value = instance
    template = MagicMock()
    template.llm.model = 'test-model'
    template.llm.generate_cfg = {}
    template.llm_cfg = {'model': 'test'}
    template.function_map = {}
    pool.get_template.return_value = template
    engine = ExecutionEngine(pool)
    engine._telemetry = lambda: None
    engine._my_generation = 1
    return engine


def _fcr_generator(*args, **kwargs):
    raise FallbackCompressionRequired('bug0661-test', 'Coder', 'small-endpoint')
    yield  # pragma: no cover — keeps this a generator


def test_fcr_through_real_retry_path_propagates_without_pool_mutation():
    """FCR must reach the helper's handler, NOT _handle_fallback_compression_rounds."""
    inst = _Instance(_view())
    engine = _make_real_engine(inst)
    cached_before = list(inst._cached_llm_messages)
    conv_before = list(inst.conversation)
    engine._execute_llm_call = _fcr_generator
    engine._handle_fallback_compression_rounds = MagicMock(
        side_effect=AssertionError('ephemeral call must not run fallback compression'))

    with pytest.raises(SelfCompressionFailed):
        summarize_self_compression(engine, inst, want_caption=False, max_turns=1)
    engine._handle_fallback_compression_rounds.assert_not_called()
    assert inst._cached_llm_messages == cached_before
    assert inst.conversation == conv_before
    assert inst._streaming_responses == [Message(role=ASSISTANT, content='real partial')]


def test_ephemeral_engine_call_suppresses_streaming_ui_and_restores_state():
    inst = _Instance(_view())
    engine = _make_real_engine(inst)
    summary_msg = Message(role=ASSISTANT, content=f'compact summary{COMPRESSION_END_MARKER}')

    def _execute(*args, **kwargs):
        # Simulate the side effects the real call path applies: endpoint cache, token caches,
        # routing escalation, and a non-ephemeral streaming write would previously leak through.
        inst._last_actual_token_count = 999999
        inst._last_endpoint_config = {'api_base': 'http://other', 'model': 'other'}
        inst._allocated_max_input_tokens = 1
        inst.routed_tier = 'strong'
        yield [summary_msg]

    engine._execute_llm_call = _execute
    body, caption = summarize_self_compression(engine, inst, want_caption=False, max_turns=1)
    assert body == 'compact summary'
    assert caption == ''
    assert inst._streaming_responses == [Message(role=ASSISTANT, content='real partial')]
    assert inst._last_endpoint_config == {'api_base': 'http://old', 'model': 'old'}
    assert inst.routed_tier == 'weak'
    assert inst._last_actual_token_count == 1234
    assert inst._allocated_max_input_tokens == 20000


def test_ephemeral_direct_call_never_writes_streaming_responses():
    """The engine guard itself (not only helper restore) suppresses streaming writes."""
    inst = _Instance(_view())
    engine = _make_real_engine(inst)
    engine._execute_llm_call = lambda *a, **k: iter([[
        Message(role=ASSISTANT, content=f'body{COMPRESSION_END_MARKER}')]])
    spy = MagicMock()
    engine._update_streaming_responses = spy
    out = list(engine._execute_llm_call_with_retry(
        inst, list(inst._cached_llm_messages), engine.pool.get_template('Coder'), [], ephemeral=True))
    assert out
    spy.assert_not_called()
    assert inst._streaming_responses == [Message(role=ASSISTANT, content='real partial')]


def test_ephemeral_loop_recovery_does_not_fire_compression():
    engine, instance = make_stream_engine(MagicMock())
    instance._streaming_responses = [Message(role=ASSISTANT, content='real partial')]
    state = _LLMCallState(retry_count=5)
    error = CharacterRunDetected(
        'inner_loop_exhausted: retry budget spent', detection_reason='char run')
    fire = MagicMock(return_value=True)
    engine._fire_loop_recovery_compression = fire
    engine._is_terminal_stop = lambda _: False
    engine._record_telemetry_event = lambda *a, **k: None
    msgs = list(engine._handle_llm_retry_failure(
        instance, instance.instance_name, error, state,
        max_attempts=5, retry_policy=MagicMock(), deadline=float('inf'),
        llm_messages=[], ephemeral=True))
    fire.assert_not_called()
    assert any(isinstance(m, Message) and str(m.content).startswith('[SYSTEM ERROR')
               for m in msgs)
    assert instance._streaming_responses == [Message(role=ASSISTANT, content='real partial')]
