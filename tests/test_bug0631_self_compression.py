"""BUG_0631 / BUG_0641 — same-agent L1 self-compression tests.

Two layers, both driving the REAL implementation (no re-implemented logic):

  1. Helper-level (``agent_cascade.compression.self_compressor``): prefix-cache identity (the
     leading ephemeral prompt is exactly the warm working view the engine last prefilled, only the
     appended instruction is a MISS), log integrity (the ephemeral turn never touches
     ``instance.conversation``), N-turn / non-retryable failure handling, cold-context gate, and
     instance-state restore. The only doubles are a tiny fake ``engine`` exposing
     ``_call_llm_with_injection`` and a minimal fake ``instance`` carrying exactly the attributes
     the helper reads (``_cached_llm_messages``, ``_last_actual_token_count``,
     ``_allocated_max_input_tokens``, ``conversation``).
  2. ``compress_context``-level gate integration (``compression/core.py``): the toggle-OFF
     byte-for-byte fallback, the toggle-ON same-agent path (helper entered with ``compress_pct``,
     Compressor NOT invoked, marker built, ``l1_session`` stays None), and the Compressor fallback
     when the helper raises ``SelfCompressionFailed``.

Each test is discriminating: removing the feature (or its wiring) flips the relevant assertion —
the cold-context test fails without the warm-view gate (the refusal reason changes), and the gate
tests fail without the toggle read or the patch target.
"""
from __future__ import annotations

import dataclasses
import json
from unittest.mock import patch

import pytest

from agent_cascade import settings
from agent_cascade.compression.helpers import get_message_role
from agent_cascade.compression.self_compressor import (
    SelfCompressionFailed,
    summarize_self_compression,
)
from agent_cascade.compression.core import compress_context
from agent_cascade.utils.utils import msg_field
from agent_cascade.exceptions import FallbackCompressionRequired
from agent_cascade.llm.schema import ASSISTANT, Message, SYSTEM, USER
from agent_cascade.prompts.dna import COMPRESSION_MARKER
from tests.conftest import MockAgentPool

# Literal history delimiter embedded in COMPRESSION_PROMPT (not a named constant there).
_HISTORY_START_MARKER = '--- START HISTORY ---'


# ── fixtures / doubles ──────────────────────────────────────────────────────
def _sys(content='you are a helpful agent'):
    return {'role': SYSTEM, 'content': content}


def _user(content):
    return {'role': USER, 'content': content}


def _assistant(content):
    return {'role': ASSISTANT, 'content': content}


def _make_view():
    """A realistic sliced working view: [SYS][U0][tail turns]."""
    return [
        _sys(), _user('U0: original task'),
        _assistant('A1: done step one'),
        _user('U1: do step two'),
        _assistant('A2: step two done'),
        _user('U2: and step three'),
        _assistant('A3: step three done'),
    ]


class _FakeInstance:
    def __init__(self, view, conversation=None):
        self._cached_llm_messages = list(view)
        self._last_actual_token_count = 0
        self._allocated_max_input_tokens = None
        self.conversation = conversation if conversation is not None else []
        self.instance_name = 'bug0631-test'
        self.parent_instance = None
        self._streaming_responses = []
        self._last_endpoint_config = None
        self.routed_tier = None


class _FakeEngine:
    """Minimal engine: records every ephemeral message list, yields/raises per scripted turn.

    ``responses`` is a per-attempt list. Each entry is:
      * a list of message dicts → yielded (the assistant turns the helper collects), or
      * an Exception instance → raised mid-turn.
    A no-op ``on_call(instance, messages)`` runs after recording so a test can simulate the
    token-cache overwrite that ``_call_llm_with_injection`` performs in production.
    """

    def __init__(self, responses, on_call=None):
        self._responses = list(responses)
        self.calls = []
        self.ephemeral_flags = []
        self._idx = 0
        self._on_call = on_call

    def _call_llm_with_injection(self, instance, messages, *, ephemeral=False):
        msgs = list(messages)
        self.calls.append(msgs)
        self.ephemeral_flags.append(ephemeral)
        if self._on_call is not None:
            self._on_call(instance, msgs)
        if self._idx >= len(self._responses):
            resp = self._responses[-1]
        else:
            resp = self._responses[self._idx]
            self._idx += 1
        if isinstance(resp, BaseException):
            raise resp
        yield from resp


def _valid_assistant(body, caption=None):
    """Assistant message text in the format _parse_compression_output accepts (JSON)."""
    payload = {'summary': body}
    if caption is not None:
        payload['caption'] = caption
    return _assistant(json.dumps(payload))


# ── 1. prefix-cache identity: the leading ephemeral prompt == the warm working view ────
def test_cache_hit_prefix_identity():
    view = _make_view()
    inst = _FakeInstance(view)
    structured = '## Objective\n- The deployment history.'
    engine = _FakeEngine([[_valid_assistant(structured)]])
    body, caption = summarize_self_compression(
        engine, inst, want_caption=False, max_turns=1)

    assert engine.calls, 'the ephemeral turn must have been driven'
    captured = engine.calls[0]
    # Byte-identity (value AND object identity): the leading ephemeral prompt is exactly the
    # working view the engine last prefilled, so only the appended instruction is a cache MISS.
    assert captured[:-1] == inst._cached_llm_messages
    assert all(a is b for a, b in zip(captured[:-1], inst._cached_llm_messages))
    # Ephemeral length == cached view + exactly one appended instruction (no cut).
    assert len(captured) == len(inst._cached_llm_messages) + 1
    # The trailing message is the appended instruction (a USER turn), NOT part of the prefix.
    assert get_message_role(captured[-1]) == USER
    # History is already in the KV prefix, so the instruction carries no re-embedded history.
    assert _HISTORY_START_MARKER not in msg_field(captured[-1], 'content')
    assert body == structured
    assert caption == ''
    assert engine.ephemeral_flags == [True], 'helper must drive the engine in ephemeral mode'


# ── 2. log integrity: the ephemeral turn never touches instance.conversation ──────────
def test_log_integrity_ephemeral_turn_absent():
    view = _make_view()
    inst = _FakeInstance(view, conversation=[_sys(), _user('U0'), _assistant('A1')])
    before = list(inst.conversation)
    engine = _FakeEngine([[_valid_assistant('a concise summary.')]])
    summarize_self_compression(engine, inst, want_caption=False, max_turns=1)
    assert inst.conversation == before
    assert len(inst.conversation) == 3


# ── 3. default-OFF toggle: driven through compress_context's gate ──────────────────
def test_default_off_flag_flip_control_arm():
    # Toggle read is observable via the gate: OFF → Compressor invoked, helper never
    # entered; ON → helper entered, Compressor not invoked.
    for enabled, helper_entered in ((False, False), (True, True)):
        pool = _GatePool(_history(), enabled=enabled)
        invocations, helpers = [], []
        with patch('agent_cascade.compression.core.invoke_compression_agent',
                   side_effect=_make_capture_invoke(invocations)), \
             patch('agent_cascade.compression.self_compressor.summarize_self_compression',
                   side_effect=_make_helper_spy(helpers)):
            result = compress_context(pool, 'TestAgent', fraction=0.5, mode='auto',
                                      trigger='user', engine=object())
        assert result.success is True
        assert bool(helpers) is helper_entered
        assert bool(invocations) is not helper_entered

    # A pool WITHOUT a settings attr must fall back to the module flag, never raise.
    pool = _GatePool(_history(), enabled=False)
    del pool.settings
    with pytest.MonkeyPatch.context() as mp:
        for flag, helper_entered in ((False, False), (True, True)):
            mp.setattr(settings, 'SELF_COMPRESSION_ENABLED', flag)
            invocations, helpers = [], []
            with patch('agent_cascade.compression.core.invoke_compression_agent',
                       side_effect=_make_capture_invoke(invocations)), \
                 patch('agent_cascade.compression.self_compressor.summarize_self_compression',
                       side_effect=_make_helper_spy(helpers)):
                result = compress_context(pool, 'TestAgent', fraction=0.5, mode='auto',
                                          trigger='user', engine=object())
            assert result.success is True
            assert bool(helpers) is helper_entered


# ── 4. N-turn exhaustion → SelfCompressionFailed, exactly max_turns calls ─────────────
def test_n_turn_exhaustion_raises():
    view = _make_view()
    inst = _FakeInstance(view)
    # Each turn returns non-empty text WITHOUT the end marker → RuntimeError → retry.
    engine = _FakeEngine([
        [_assistant('incomplete output, never ends properly')],
        [_assistant('incomplete again, no marker here either')],
    ])
    with pytest.raises(SelfCompressionFailed):
        summarize_self_compression(engine, inst, want_caption=False, max_turns=2)
    assert len(engine.calls) == 2


# ── 5. valid same-agent path returns (body, caption), single drive ────────────────────
def test_valid_same_agent_path():
    view = _make_view()
    inst = _FakeInstance(view)
    structured = '## Objective\n- full recap of work.'
    engine = _FakeEngine([[_valid_assistant(structured, caption='rollout recap')]])
    body, caption = summarize_self_compression(
        engine, inst, want_caption=True, max_turns=3)
    assert body == structured
    assert caption == 'rollout recap'
    assert len(engine.calls) == 1


# ── 6. settings wiring: pool key, config handler, PoolSettings field default OFF ──────
@pytest.mark.blackbox_exempt('registration invariant: pool-key registry has no public accessor; '
                             'observable only via registry membership')
def test_settings_wiring():
    from agent_cascade import config_handlers, settings_registry
    from agent_cascade.agent_instance import PoolSettings

    assert 'self_compression_enabled' in settings_registry._POOL_KEYS
    assert 'self_compression_enabled' in config_handlers.CONFIG_HANDLERS

    fields = {f.name: f for f in dataclasses.fields(PoolSettings)}
    assert 'self_compression_enabled' in fields
    assert fields['self_compression_enabled'].type in ('bool', bool)
    # Default must be OFF (env-seeded); assert against the env-seeded module constant so the
    # test stays honest if the feature is ever env-enabled in CI.
    assert fields['self_compression_enabled'].default is settings.SELF_COMPRESSION_ENABLED
    assert settings.SELF_COMPRESSION_ENABLED is False  # documented default-off contract


# ── 7. mandatory SDK-kwarg leak guard ─────────────────────────────────────────────────
def test_non_llm_keys_leak_guard():
    from agent_cascade.constants import NON_LLM_KEYS
    assert 'self_compression_enabled' in NON_LLM_KEYS


# ── 8. instance-state restore + FallbackCompressionRequired conversion ────────────────
def test_instance_state_restore_and_fallback_conversion():
    # (a) primitive overwrites token caches → helper must restore them in finally.
    view = _make_view()
    inst = _FakeInstance(view)
    inst._last_actual_token_count = 1000
    inst._allocated_max_input_tokens = 20000

    def _mutate(instance, _msgs):
        instance._last_actual_token_count = 999999
        instance._allocated_max_input_tokens = 1

    engine = _FakeEngine(
        [[_valid_assistant('good summary.')]], on_call=_mutate)
    body, caption = summarize_self_compression(
        engine, inst, want_caption=False, max_turns=1, compress_pct=55)
    assert body == 'good summary.'
    assert inst._last_actual_token_count == 1000
    assert inst._allocated_max_input_tokens == 20000

    # (a2) Ephemeral state restore covers endpoint/tier/streaming and exact prior None tokens.
    inst3 = _FakeInstance(view)
    inst3._last_actual_token_count = 1000
    inst3._allocated_max_input_tokens = None
    inst3._last_endpoint_config = {'api_base': 'http://old', 'model': 'old'}
    inst3.routed_tier = 'weak'
    inst3._streaming_responses = [Message(role=ASSISTANT, content='real partial')]

    def _mutate_more(instance, _msgs):
        instance._last_actual_token_count = 999999
        instance._allocated_max_input_tokens = 1
        instance._last_endpoint_config = {'api_base': 'http://other', 'model': 'other'}
        instance.routed_tier = 'strong'
        instance._streaming_responses = [Message(role=ASSISTANT, content='stale summary')]

    engine3 = _FakeEngine(
        [[_valid_assistant('good summary.')]], on_call=_mutate_more)
    summarize_self_compression(engine3, inst3, want_caption=False, max_turns=1)
    assert inst3._last_actual_token_count == 1000
    assert inst3._allocated_max_input_tokens is None
    assert inst3._last_endpoint_config == {'api_base': 'http://old', 'model': 'old'}
    assert inst3.routed_tier == 'weak'
    # BUG_0666 M2: the sub-turn's `_streaming_responses` write ('stale summary') is discarded,
    # and the finally also clears the list to [] after the snapshot restore (post-compaction
    # prefix hygiene), so no sub-turn partial — nor the pre-existing 'real partial' entry
    # snapshot — survives the compression call.
    assert inst3._streaming_responses == []

    # (b) FallbackCompressionRequired from the primitive must be converted to SelfCompressionFailed,
    #     not escape (re-compressing the very pool we are summarizing would be self-referential).
    inst2 = _FakeInstance(view)
    inst2._last_actual_token_count = 1000
    inst2._allocated_max_input_tokens = 20000
    engine2 = _FakeEngine([FallbackCompressionRequired(
        'bug0631-test', 'coder', 'lmstudio')])
    with pytest.raises(SelfCompressionFailed):
        summarize_self_compression(engine2, inst2, want_caption=False, max_turns=1)
    # Restored on the failure path too (finally always runs).
    assert inst2._last_actual_token_count == 1000
    assert inst2._allocated_max_input_tokens == 20000


# ── 9. inert guards: engine/instance None and cold context ──────────────────────────
def test_engine_none_inert():
    inst = _FakeInstance(_make_view())
    with pytest.raises(SelfCompressionFailed):
        summarize_self_compression(None, inst, want_caption=False, max_turns=1)
    with pytest.raises(SelfCompressionFailed):
        summarize_self_compression(_FakeEngine([[]]), None, want_caption=False, max_turns=1)

    # Cold context (warm gate): falsy _cached_llm_messages → no prefix HIT possible → refuse.
    # Discriminating: we pin the *refusal reason* — with the warm-view gate deleted, a cold []
    # view would fall through and DRIVE the primitive, so both the 'cold context' reason and the
    # empty engine.calls flip RED if the gate guard is dead.
    cold_engine = _FakeEngine([[]])
    cold = _FakeInstance([])
    with pytest.raises(SelfCompressionFailed) as excinfo:
        summarize_self_compression(cold_engine, cold, want_caption=False, max_turns=1)
    assert 'cold context' in str(excinfo.value), (
        f'expected warm-gate refusal reason, got {excinfo.value!r} '
        '(the gate guard would be dead — cold input would drive the primitive instead)')
    assert cold_engine.calls == []


# ── 10. BUG_0203 class: engine-error and empty-completion turns are NON-retryable ─────
def test_engine_error_turn_is_non_retryable():
    # A primitive that raises mid-turn must NOT re-send the byte-identical ephemeral prompt:
    # exactly ONE engine drive, then SelfCompressionFailed. The old code re-sent up to max_turns
    # rounds of the same oversized/failed payload (the BUG_0203 failure class).
    inst = _FakeInstance(_make_view())
    engine = _FakeEngine([RuntimeError('transport blew up')])
    with pytest.raises(SelfCompressionFailed):
        summarize_self_compression(engine, inst, want_caption=False, max_turns=5)
    assert len(engine.calls) == 1, 'engine-error turn must not be retried'


def test_empty_completion_turn_is_non_retryable():
    # A turn yielding only an engine-error assistant message produces no usable summary → non-
    # retryable for the same reason (payload unchanged → retry returns the same thing).
    inst = _FakeInstance(_make_view())
    engine = _FakeEngine([[_assistant('[SYSTEM ERROR: upstream 503]')]])
    with pytest.raises(SelfCompressionFailed):
        summarize_self_compression(engine, inst, want_caption=False, max_turns=5)
    assert len(engine.calls) == 1, 'no-usable-content turn must not be retried'


# ── 11. compress_context gate wiring (core.py) ────────────────────────────────────────
class _LiveInst:
    """Minimal live instance returned by the gate pool (helper is double-spied in these tests)."""
    agent_class = 'coder'
    instance_name = 'TestAgent'


class _GatePool(MockAgentPool):
    """MockAgentPool + the pool surface compress_context's self-compression gate reads.

    - ``settings.self_compression_enabled`` — live toggle (read by ``_self_compression_enabled``).
    - ``get_instance`` — non-None live instance so the ON gate proceeds.
    - ``get_logger`` — stub with a metadata dict for the want-caption / caption-persist arms.
    """

    def __init__(self, history, enabled: bool):
        super().__init__(history)
        self.settings = type('S', (), {'self_compression_enabled': enabled})()
        self._live = _LiveInst()

    def get_instance(self, name):
        return self._live

    def get_logger(self, name, agent_class):
        class _L:
            data = {'metadata': {}}

            def set_caption(self, cap):
                self.data['metadata']['caption'] = cap
        return _L()


def _norm_messages(msgs):
    """Canonicalize a message list for byte-identity comparison across runs."""
    return [(get_message_role(m), msg_field(m, 'content')) for m in (msgs or [])]


def _make_capture_invoke(records):
    def _invoke(agent_pool=None, target_messages=None, existing_summary=None,
                caller_name=None, want_caption=False, keep_warm_session=False):
        records.append({'target_messages': _norm_messages(target_messages),
                        'existing_summary': existing_summary,
                        'caller_name': caller_name,
                        'want_caption': want_caption,
                        'keep_warm_session': keep_warm_session})
        return ('Compressor summary', '')  # plain 2-tuple → l1_session stays None
    return _invoke


def _make_helper_spy(records, return_value=('Self summary', ''), raises=None):
    def _spy(**kwargs):
        records.append(dict(kwargs))
        if raises is not None:
            raise raises
        return return_value
    return _spy


def _history(num_user_msgs=10):
    h = [_sys('You are a test agent')]
    for i in range(num_user_msgs):
        h.append(_user(f'User message {i}'))
        h.append(_assistant(f'Assistant reply {i}'))
    return h


def test_compress_context_toggle_off_byte_identical():
    """Toggle OFF: the same-agent helper path is NEVER entered; invoke runs exactly once."""
    pool = _GatePool(_history(), enabled=False)
    invocations, helpers = [], []
    with patch('agent_cascade.compression.core.invoke_compression_agent',
               side_effect=_make_capture_invoke(invocations)), \
         patch('agent_cascade.compression.self_compressor.summarize_self_compression',
               side_effect=_make_helper_spy(helpers)):
        result = compress_context(pool, 'TestAgent', fraction=0.5, mode='auto',
                                  trigger='user', engine=object())
    assert result.success is True
    assert len(helpers) == 0, 'same-agent helper must NOT be entered when the toggle is OFF'
    assert len(invocations) == 1, 'the unchanged Compressor path must run exactly once'
    assert invocations[0]['keep_warm_session'] is True


def test_compress_context_toggle_on_same_agent_path():
    """Toggle ON + valid summary: helper entered with the resolved compress_pct, Compressor NOT
    invoked, marker built, and ``l1_session`` stays None (the sole session producer never ran)."""
    pool = _GatePool(_history(), enabled=True)
    helpers, invocations = [], []
    with patch('agent_cascade.compression.core.invoke_compression_agent',
               side_effect=_make_capture_invoke(invocations)), \
         patch('agent_cascade.compression.self_compressor.summarize_self_compression',
               side_effect=_make_helper_spy(helpers, return_value=('Self summary body', ''))):
        result = compress_context(pool, 'TestAgent', fraction=0.5, mode='auto',
                                  trigger='user', engine=object())
    assert result.success is True
    assert len(invocations) == 0, 'Compressor must NOT be invoked when the same-agent path succeeds'
    assert len(helpers) == 1, 'the same-agent helper must be entered exactly once'
    # The helper receives the runtime compress_pct (fraction 0.5 → 50) — self-compression changed
    # the FEEDING mechanism, not the resolved fraction the prompt focuses on.
    assert helpers[0]['compress_pct'] == 50
    # Marker built from the same-agent summary (COMPRESSION_MARKER present), summary threaded.
    assert result.marker_message is not None
    assert COMPRESSION_MARKER in msg_field(result.marker_message, 'content')
    assert result.summary_text == 'Self summary body'


def test_compress_context_helper_failure_identical_fallback():
    """Helper raising SelfCompressionFailed falls through to invoke_compression_agent with
    byte-identical kwargs to the toggle-OFF path (no payload drift on fallback)."""
    hist = _history()
    # Reference: toggle-OFF kwargs on the identical history.
    off_pool = _GatePool(list(hist), enabled=False)
    off_inv, off_helpers = [], []
    with patch('agent_cascade.compression.core.invoke_compression_agent',
               side_effect=_make_capture_invoke(off_inv)), \
         patch('agent_cascade.compression.self_compressor.summarize_self_compression',
               side_effect=_make_helper_spy(off_helpers)):
        compress_context(off_pool, 'TestAgent', fraction=0.5, mode='auto',
                         trigger='user', engine=object())

    # Candidate: toggle-ON but the helper fails → identical fallback call into invoke.
    on_pool = _GatePool(list(hist), enabled=True)
    on_inv, on_helpers = [], []
    with patch('agent_cascade.compression.core.invoke_compression_agent',
               side_effect=_make_capture_invoke(on_inv)), \
         patch('agent_cascade.compression.self_compressor.summarize_self_compression',
               side_effect=_make_helper_spy(on_helpers, raises=SelfCompressionFailed('cold'))):
        result = compress_context(on_pool, 'TestAgent', fraction=0.5, mode='auto',
                                  trigger='user', engine=object())
    assert len(on_helpers) == 1, 'helper attempted once'
    assert len(on_inv) == 1, 'fallback invoke_compression_agent must run exactly once'
    assert result.success is True
    # Byte-identical fallback: every captured kwarg matches the toggle-OFF invocation.
    assert on_inv[0] == off_inv[0], 'fallback kwargs drifted from the toggle-OFF path'


def test_compress_tool_threads_engine_into_compress_context():
    """The compress_context TOOL forwards the caller's ``engine`` kwarg into compress_context so
    the BUG_0631 self-compression gate is consistent across ALL launch paths (tool/manual, not
    just the forced in-loop path). A caller with no engine gets engine=None (inert default)."""
    from agent_cascade.compression.result import CompressResult
    from agent_cascade.tools.custom.compression_tools import CompressContext

    tool = CompressContext(agent_pool=MockAgentPool())
    _fail = CompressResult(success=False, summary_text=None, marker_message=None,
                           messages_discarded=0, tail_count=0, error='x', mode='auto')
    with patch('agent_cascade.tools.custom.compression_tools.compress_context',
               return_value=_fail) as mock_cc:
        engine = object()
        tool.call('{"fraction": 0.5, "mode": "auto"}', agent_instance_name='X', engine=engine)
        assert mock_cc.call_args.kwargs['engine'] is engine, 'tool must forward the live engine'
        tool.call('{"fraction": 0.5, "mode": "auto"}', agent_instance_name='X')
        assert mock_cc.call_args.kwargs['engine'] is None, 'no engine → inert default (None)'


def test_handle_compress_tool_threads_engine():
    """handle_compress_tool (the agent-tool launch path) threads self.engine into compress_context
    so the BUG_0631 self-compression gate is consistent on this path too, not just the forced path.
    A regression dropping `engine=self.engine` here would make self-compression inert for the
    agent compress_context tool even with the toggle on."""
    from agent_cascade.compression.handler import CompressionHandler
    from agent_cascade.compression.result import CompressResult

    engine = object()
    handler = CompressionHandler.__new__(CompressionHandler)  # bypass __init__
    handler.pool = MockAgentPool()
    handler.set_engine(engine)  # engine is a read-only property; set via set_engine
    _fail = CompressResult(success=False, summary_text=None, marker_message=None,
                           messages_discarded=0, tail_count=0, error='x', mode='auto')
    with patch('agent_cascade.compression.core.compress_context', return_value=_fail) as mock_cc:
        handler.handle_compress_tool({'fraction': 0.5, 'mode': 'auto'}, instance=None,
                                     target_agent_name='X')
        assert mock_cc.call_args.kwargs['engine'] is engine, 'handle_compress_tool must thread self.engine'


def test_self_compress_prompt_is_distinct_from_compressor_prompt():
    """SELF_COMPRESS_PROMPT is an INDEPENDENT prompt (a single instruction appended to the
    KV-cached working view), NOT a variant of COMPRESSION_PROMPT: it must not re-embed the
    history (no {history_text} / --- START HISTORY --- block) and must point at the context
    already present. COMPRESSION_PROMPT, by contrast, re-embeds the history."""
    from agent_cascade.compression.self_compressor import build_self_summarize_instruction
    from agent_cascade.prompts.dna import COMPRESSION_PROMPT, SELF_COMPRESS_PROMPT

    # Self-compression: the history is already in the caller's KV — no re-embedding.
    assert '{history_text}' not in SELF_COMPRESS_PROMPT
    assert 'START HISTORY' not in SELF_COMPRESS_PROMPT
    # It points at the conversation already in context.
    assert 'already in your context' in SELF_COMPRESS_PROMPT
    # The compress_pct focus hint is a dynamic placeholder filled at build time, not baked in.
    assert '{compress_pct}' in SELF_COMPRESS_PROMPT
    # The Compressor prompt, by contrast, re-embeds the history.
    assert '{history_text}' in COMPRESSION_PROMPT
    # build_self_summarize_instruction yields a single USER message with no history block, and the
    # percentage placeholder is rendered (default 70) rather than left literal.
    msg = build_self_summarize_instruction(want_caption=False)
    assert msg.role == USER
    assert 'START HISTORY' not in msg.content
    assert '70%' in msg.content
    assert '{compress_pct}' not in msg.content
