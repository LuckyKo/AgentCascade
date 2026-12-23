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
from unittest.mock import MagicMock, patch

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
    # BUG_0666 M2: the finally clears _streaming_responses to [] after restore (post-compaction
    # prefix hygiene), so no partial survives the compression call. The no-pool-mutation / no-
    # conversation-mutation assertions above are the test's real guard and are unaffected.
    assert inst._streaming_responses == []


def test_ephemeral_engine_call_suppresses_streaming_ui_and_restores_state():
    inst = _Instance(_view())
    engine = _make_real_engine(inst)
    structured = f'## Objective\n- compact summary{COMPRESSION_END_MARKER}'
    summary_msg = Message(role=ASSISTANT, content=structured)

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
    assert body == '## Objective\n- compact summary'
    assert caption == ''
    # BUG_0666 M2: after the call the finally clears _streaming_responses to [] (prefix hygiene);
    # the mock never drives a real streaming write, and neither the sub-turn partial nor the
    # 'real partial' entry snapshot survives. Endpoint/tier/token restore assertions below hold.
    assert inst._streaming_responses == []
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


def test_summary_sub_turn_is_declared_slot_field():
    """BUG_0666 F1: AgentInstance is @dataclass(slots=True); _summary_sub_turn must be a
    DECLARED field, not a bare attribute. Without the declaration the first
    `instance._summary_sub_turn = True` from summarize_self_compression raises AttributeError,
    which the consume-loop `except Exception` launders into a silent SelfCompressionFailed →
    legacy Compressor fallback on every compression (feature dead and invisible)."""
    from agent_cascade.agent_instance import AgentInstance
    inst = AgentInstance(
        instance_name='slots-check', agent_class='Coder', conversation=[],
        created_at=0.0, last_activity=0.0, latest_marker_index=-1)
    assert inst._summary_sub_turn is False           # default present via the field
    inst._summary_sub_turn = True                     # slotted write must not raise
    assert inst._summary_sub_turn is True


def _stream_gate_twin(flag_set):
    """Drive the real _execute_llm_call_with_retry with ephemeral=True and the sub-turn flag
    set/unset. Returns (instance, _update_streaming_responses spy). The two twins below are
    identical except for the flag, isolating it as the sole differentiator."""
    inst = _Instance(_view())
    engine = _make_real_engine(inst)
    engine._execute_llm_call = lambda *a, **k: iter([
        [Message(role=ASSISTANT, content=f'body{COMPRESSION_END_MARKER}')]])
    spy = MagicMock()
    engine._update_streaming_responses = spy
    engine._is_terminal_stop = lambda _: False
    inst._summary_sub_turn = flag_set
    out = list(engine._execute_llm_call_with_retry(
        inst, list(inst._cached_llm_messages), engine.pool.get_template('Coder'), [],
        ephemeral=True))
    assert out
    return inst, spy


def test_streaming_write_gate_writes_when_sub_turn_flag_set():
    """BUG_0666 F8 (streams twin): ephemeral=True + _summary_sub_turn=True lets the relaxed
    streaming-WRITE gate fire — this is the whole point of the sub-turn flag."""
    _, spy = _stream_gate_twin(flag_set=True)
    assert spy.called, 'flag set must let the ephemeral summary sub-turn write streaming responses'


def test_streaming_write_gate_silent_when_sub_turn_flag_unset():
    """BUG_0666 F8 (silence twin): ephemeral=True + flag UNSET still writes nothing. Pins the
    BUG_0661 suppression against the exact regression — the flag (not ephemeral) is the sole
    difference vs the streams twin above (identical driver)."""
    inst, spy = _stream_gate_twin(flag_set=False)
    spy.assert_not_called()
    assert inst._streaming_responses == [Message(role=ASSISTANT, content='real partial')]


def test_subturn_flag_suppresses_loop_recovery_compression():
    """BUG_0666 M1 (sub-turn twin): ephemeral=False + _summary_sub_turn=True +
    inner_loop_exhausted → the :1197 gate short-circuits on the flag term BEFORE the
    side-effecting _fire_loop_recovery_compression (no pool mutation).

    This pins the flag's INDEPENDENT guard. test_ephemeral_loop_recovery_does_not_fire_compression
    covers the bare-ephemeral path; citing that alone (which never consults the flag) would be
    false assurance (F7/F8). Mutation proof: delete the `not getattr(instance, '_summary_sub_turn',
    False)` term at llm_call.py:1197 → this twin goes red (fire would be called)."""
    engine, instance = make_stream_engine(MagicMock())
    instance._summary_sub_turn = True
    state = _LLMCallState(retry_count=5)
    error = CharacterRunDetected(
        'inner_loop_exhausted: retry budget spent', detection_reason='char run')
    fire = MagicMock(return_value=True)
    engine._fire_loop_recovery_compression = fire
    engine._is_terminal_stop = lambda _: False
    engine._record_telemetry_event = lambda *a, **k: None
    list(engine._handle_llm_retry_failure(
        instance, instance.instance_name, error, state,
        max_attempts=5, retry_policy=MagicMock(), deadline=float('inf'),
        llm_messages=[], ephemeral=False))
    fire.assert_not_called()


class _LockProbe:
    """Real-RLock-backed context manager that records its nesting depth, so a test can assert
    a call happened while the lock was RELEASED (broadcast outside the lock — BUG_0666 L1)."""

    def __init__(self):
        self._real = threading.RLock()
        self.depth = 0

    def __enter__(self):
        self._real.acquire()
        self.depth += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        self._real.release()
        return False


def test_subturn_none_tick_forwards_streaming_broadcast():
    """BUG_0666: a None tick from the summary sub-turn drives the shared broadcaster. The
    partial is snapshotted UNDER _compression_lock and broadcast OUTSIDE it (L1), with
    is_streaming_tick=True and yield_time= passed through (L6 probe reads compression frames),
    pool=engine.pool (no pool param, F9), and turn_output equal to the under-lock snapshot (L3)."""
    inst = _Instance(_view())
    engine = _make_real_engine(inst)
    inst._compression_lock = _LockProbe()  # real RLock underneath: same-thread re-acquire is safe
    snapshot = [Message(role=ASSISTANT, content='streaming partial')]
    inst._streaming_responses = list(snapshot)

    calls = []

    def _fake_broadcast(*args, **kwargs):
        calls.append({'lock_depth': inst._compression_lock.depth, 'kwargs': kwargs})
        return (0.0, len(kwargs['turn_output']))

    def _injection_gen(_engine_inst, _msgs, **kw):
        # Simulate the engine yielding a UI tick (partial already written under the lock by the
        # relaxed gate), then a valid end-marked summary.
        yield None
        yield Message(role=ASSISTANT, content=f'## Objective\n- compact summary{COMPRESSION_END_MARKER}')

    engine._call_llm_with_injection = _injection_gen
    with patch('agent_cascade.compression.self_compressor.broadcast_stream_update', _fake_broadcast):
        body, caption = summarize_self_compression(engine, inst, want_caption=False, max_turns=1)

    assert body == '## Objective\n- compact summary'
    assert len(calls) == 1, 'exactly one None tick → exactly one broadcast'
    rec = calls[0]
    assert rec['lock_depth'] == 0, 'broadcast must occur with _compression_lock released (L1)'
    kw = rec['kwargs']
    assert kw['is_streaming_tick'] is True, 'caller passes is_streaming_tick, NOT is_partial (F3)'
    assert kw.get('yield_time') is not None, 'L6 no-lag probe needs yield_time passed'
    assert kw['pool'] is engine.pool, 'forwarder uses engine.pool (summarize has no pool param, F9)'
    assert kw['instance_name'] == inst.instance_name
    assert kw['turn_output'] == snapshot, 'turn_output equals the snapshot read under the lock (L3)'


def test_subturn_none_tick_throttle_is_per_call_fresh_locals():
    """BUG_0666 F2: the forwarder's throttle locals are fresh per call (no persistent
    per-instance throttle state is consulted). Driven with two sequential None ticks in ONE
    call: tick 1 starts at last_send=0.0, tick 2 carries the helper's return value through
    (proving locals thread within a call but originate fresh — last_send=0.0 only on the
    first tick)."""
    inst = _Instance(_view())
    engine = _make_real_engine(inst)
    inst._compression_lock = _LockProbe()
    inst._streaming_responses = [Message(role=ASSISTANT, content='partial')]

    seen_last_send = []

    def _fake_broadcast(*args, **kwargs):
        seen_last_send.append(kwargs['last_send'])
        # return an inflated last_send so the NEXT tick sees it carried through (per-call chain),
        # proving locals thread through the call but start at 0.0 for a fresh call.
        return (42.0, len(kwargs['turn_output']))

    def _injection_gen(_engine_inst, _msgs, **kw):
        yield None
        yield None
        yield Message(role=ASSISTANT, content=f'## Objective\n- compact summary{COMPRESSION_END_MARKER}')

    engine._call_llm_with_injection = _injection_gen
    with patch('agent_cascade.compression.self_compressor.broadcast_stream_update', _fake_broadcast):
        summarize_self_compression(engine, inst, want_caption=False, max_turns=1)

    # first tick: fresh last_send=0.0; second tick: carries the helper's 42.0 from tick 1.
    assert seen_last_send[0] == 0.0, 'fresh per-call locals: first tick last_send must be 0.0'
    assert seen_last_send[1] == 42.0, 'second tick carries the previous broadcast return (per-call chain)'
