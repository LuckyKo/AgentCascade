"""BUG_0631 — same-agent L1 self-compression tests.

Two layers, both driving the REAL implementation (no re-implemented logic):

  1. Helper-level (``agent_cascade.compression.self_compressor``): prefix-cache cut identity, the
     spine-ToC head-boundary skip, log integrity (the ephemeral turn never touches
     ``instance.conversation``), N-turn / non-retryable failure handling, cold-context gate, and
     instance-state restore. The only doubles are a tiny fake ``engine`` exposing
     ``_call_llm_with_injection`` and a minimal fake ``instance`` carrying exactly the attributes
     the helper reads (``_cached_llm_messages``, ``_last_actual_token_count``,
     ``_allocated_max_input_tokens``, ``conversation``).
  2. ``compress_context``-level gate integration (``compression/core.py``): the toggle-OFF
     byte-for-byte fallback, the toggle-ON same-agent path (helper entered with L1's
     ``target_discard_count``, Compressor NOT invoked, marker built, ``l1_session`` stays None), and
     the Compressor fallback when the helper raises ``SelfCompressionFailed``.

Each test is discriminating: removing the feature (or its wiring) flips the relevant assertion —
the spine-ToC head test fails without the structural skip (head would be 2, not 3) and the
cold-context test fails without the warm-view gate (the refusal reason changes).
"""
from __future__ import annotations

import dataclasses
import threading
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade import settings
from agent_cascade.compression.helpers import get_message_role
from agent_cascade.compression.self_compressor import (
    SelfCompressionFailed,
    _head_boundary_in_view,
    _is_spine_toc,
    _msg_content,
    build_self_summarize_instruction,
    summarize_via_same_agent,
)
from agent_cascade.compression.core import _self_compression_enabled, compress_context
from agent_cascade.exceptions import FallbackCompressionRequired
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER
from agent_cascade.prompts.dna import COMPRESSION_END_MARKER, COMPRESSION_MARKER
from tests.conftest import MockAgentPool

# Literal first line of the rendered spine ToC — mirrors pool/conversation.py SPINE_TOC_HEADER /
# _render_spine_toc so the ToC-shaped fixture is structurally indistinguishable from a real one.
_SPINE_TOC_HEADER = 'SESSION SPINE (archived L2 segments — open the file to drill in):'

# Literal history delimiter embedded in COMPRESSION_PROMPT (not a named constant there).
_HISTORY_START_MARKER = '--- START HISTORY ---'


# ── fixtures / doubles ──────────────────────────────────────────────────────
def _sys(content='you are a helpful agent'):
    return {'role': SYSTEM, 'content': content}


def _user(content):
    return {'role': USER, 'content': content}


def _assistant(content):
    return {'role': ASSISTANT, 'content': content}


def _marker_msg():
    return {'role': USER, 'content': COMPRESSION_MARKER + ' [snapshot]'}


def _toc_msg():
    """A structural spine-ToC user message (header line mirrors _render_spine_toc output)."""
    return {'role': USER, 'content': _SPINE_TOC_HEADER + '\n[L2#1] "prior session" -> l2_1.jsonl'}


def _make_view(marker=False, toc=False):
    """A realistic sliced working view: [SYS][U0][maybe ToC][maybe marker][tail turns].

    ``toc=True`` inserts the transient spine-ToC immediately after U0, exactly where
    pool/conversation.py _maybe_insert_spine_toc places it — the offset that drives the head
    boundary when no compression marker is present.
    """
    view = [_sys(), _user('U0: original task')]
    if toc:
        view.append(_toc_msg())
    if marker:
        view.append(_marker_msg())
    view += [
        _assistant('A1: done step one'),
        _user('U1: do step two'),
        _assistant('A2: step two done'),
        _user('U2: and step three'),
        _assistant('A3: step three done'),
    ]
    return view


class _FakeInstance:
    def __init__(self, view, conversation=None):
        self._cached_llm_messages = list(view)
        self._last_actual_token_count = 0
        self._allocated_max_input_tokens = None
        self.conversation = conversation if conversation is not None else []
        self.instance_name = 'bug0631-test'
        # BUG_0634: the streaming path reads the growing partial under the engine's RLock and
        # clears it in the finally. Carry both so the None-tick branch / finally clear exercise
        # exactly the production attribute surface.
        self._streaming_responses = []
        self._compression_lock = threading.RLock()


class _Tick:
    """Sentinel for _FakeEngine: the real engine sets ``instance._streaming_responses`` to the
    growing partial and yields ``None`` as a throttled UI-tick signal (llm_call.py:923). A ``_Tick``
    in a scripted response list reproduces exactly that: populate the partial, then yield ``None``.
    ``partial`` is the message list the engine would have committed into ``_streaming_responses``."""

    def __init__(self, partial):
        self.partial = partial


def _streaming_tick(*chunks):
    """Build a _Tick whose ``_streaming_responses`` is a single partial ASSISTANT message joined
    from ``chunks`` — mirrors how the engine exposes the growing streamed text."""
    return _Tick([_assistant(''.join(chunks))])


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
        self._idx = 0
        self._on_call = on_call

    def _call_llm_with_injection(self, instance, messages):
        msgs = list(messages)
        self.calls.append(msgs)
        if self._on_call is not None:
            self._on_call(instance, msgs)
        if self._idx >= len(self._responses):
            resp = self._responses[-1]
        else:
            resp = self._responses[self._idx]
            self._idx += 1
        if isinstance(resp, BaseException):
            raise resp
        for item in resp:
            if isinstance(item, _Tick):
                # Mirror the engine: install the growing partial, then yield the throttled tick.
                instance._streaming_responses = list(item.partial)
                yield None
            else:
                yield item


def _valid_assistant(body, caption=None):
    """Assistant message text in the format _parse_compression_output accepts."""
    if caption is not None:
        return _assistant(f'{body}{COMPRESSION_END_MARKER} CAPTION: {caption}')
    return _assistant(f'{body}{COMPRESSION_END_MARKER}')


# ── 1. prefix-cache identity: the leading ephemeral prompt == the working-view prefix ─
def test_cache_hit_prefix_identity():
    view = _make_view()
    inst = _FakeInstance(view)
    # head == 2 (no marker). target_discard_count=3 → cut=5 → retained_view == view[:5].
    target_discard = 3
    engine = _FakeEngine([[_valid_assistant('The deployment history.')]])
    body, caption = summarize_via_same_agent(
        engine, inst, target_discard, want_caption=False, max_turns=1)

    assert engine.calls, 'the ephemeral turn must have been driven'
    captured = engine.calls[0]
    cut = _head_boundary_in_view(view) + target_discard
    # Byte-identity (value AND object identity): the leading prompt is the exact prefix the
    # engine last prefilled, so only the appended instruction is a cache MISS.
    assert captured[:cut] == inst._cached_llm_messages[:cut]
    assert all(a is b for a, b in zip(captured[:cut], inst._cached_llm_messages[:cut]))
    # The trailing message is the appended instruction (a USER turn), NOT part of the prefix.
    assert len(captured) == cut + 1
    assert get_message_role(captured[-1]) == USER
    # History is already in the KV prefix, so the instruction carries no re-embedded history.
    assert _HISTORY_START_MARKER not in _msg_content(captured[-1])
    assert body == 'The deployment history.'
    assert caption == ''


# ── 2. cut == head + target_discard_count; head boundary maps markers correctly ────────
def test_cut_point_matches_target_discard_count():
    # No marker: active region starts after [SYS][U0] → head == 2.
    view = _make_view()
    head = _head_boundary_in_view(view)
    assert head == 2
    # Marker present: region begins after the LAST compression marker → head == 3.
    view_m = _make_view(marker=True)
    assert _head_boundary_in_view(view_m) == 3

    # Drive the real helper and assert the ephemeral length is cut + 1 (instruction).
    inst = _FakeInstance(view)
    target_discard = 3
    engine = _FakeEngine([[_valid_assistant('summary.')]])
    summarize_via_same_agent(engine, inst, target_discard, want_caption=False, max_turns=1)
    assert len(engine.calls[0]) == (head + target_discard) + 1

    # ── ToC-shaped view (transient spine-ToC inserted after U0) ──
    # With a spine-ToC present the active region begins after [SYS][U0][ToC] → head == 3. A
    # positional skip (or skipping only U0) would return 2 and silently drop the last discarded
    # message — RED against the pre-fix mapper, which returns 2 here.
    view_t = _make_view(toc=True)
    head_t = _head_boundary_in_view(view_t)
    assert head_t == 3, f'ToC present must skip U0 AND the ToC, got head={head_t}'
    assert _is_spine_toc(view_t[2]) is True and _is_spine_toc(view_t[1]) is False
    inst_t = _FakeInstance(view_t)
    engine_t = _FakeEngine([[_valid_assistant('summary.')]])
    summarize_via_same_agent(engine_t, inst_t, target_discard, want_caption=False, max_turns=1)
    cut_t = head_t + target_discard
    captured_t = engine_t.calls[0]
    # Ephemeral prefix is byte- AND object-identical to view[:cut] (the ToC sits inside the
    # retained prefix), followed by exactly one appended instruction.
    assert len(captured_t) == cut_t + 1
    assert captured_t[:cut_t] == view_t[:cut_t]
    assert all(a is b for a, b in zip(captured_t[:cut_t], view_t[:cut_t]))
    # The discard window is exactly target_discard long — no off-by-one silent content loss.
    assert len(view_t) - cut_t >= 1  # tail retained beyond the discarded window
    assert len(view_t[head_t:cut_t]) == target_discard


# ── 3. log integrity: the ephemeral turn never touches instance.conversation ──────────
def test_log_integrity_ephemeral_turn_absent():
    view = _make_view()
    inst = _FakeInstance(view, conversation=[_sys(), _user('U0'), _assistant('A1')])
    before = list(inst.conversation)
    engine = _FakeEngine([[_valid_assistant('a concise summary.')]])
    summarize_via_same_agent(engine, inst, 3, want_caption=False, max_turns=1)
    assert inst.conversation == before
    assert len(inst.conversation) == 3


# ── 4. default-OFF toggle: live double-getattr read of pool.settings ──────────────────
def test_default_off_flag_flip_control_arm():
    # SimpleNamespace (NOT MagicMock): a MagicMock would auto-create truthy children.
    off_pool = type('P', (), {'settings': type('S', (), {'self_compression_enabled': False})})()
    on_pool = type('P', (), {'settings': type('S', (), {'self_compression_enabled': True})})()
    assert _self_compression_enabled(off_pool) is False
    assert _self_compression_enabled(on_pool) is True

    # Pool WITHOUT a settings attr must fall back to settings.SELF_COMPRESSION_ENABLED, never
    # raise, and honor a flipped module flag (proves the fallback arm regardless of env default).
    class _NoSettings:
        pass
    pool = _NoSettings()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, 'SELF_COMPRESSION_ENABLED', False)
        assert _self_compression_enabled(pool) is False
        mp.setattr(settings, 'SELF_COMPRESSION_ENABLED', True)
        assert _self_compression_enabled(pool) is True


# ── 5. N-turn exhaustion → SelfCompressionFailed, exactly max_turns calls ─────────────
def test_n_turn_exhaustion_raises():
    view = _make_view()
    inst = _FakeInstance(view)
    # Each turn returns non-empty text WITHOUT the end marker → RuntimeError → retry.
    engine = _FakeEngine([
        [_assistant('incomplete output, never ends properly')],
        [_assistant('incomplete again, no marker here either')],
    ])
    with pytest.raises(SelfCompressionFailed):
        summarize_via_same_agent(engine, inst, 3, want_caption=False, max_turns=2)
    assert len(engine.calls) == 2


# ── 6. valid same-agent path returns (body, caption), single drive ────────────────────
def test_valid_same_agent_path():
    view = _make_view()
    inst = _FakeInstance(view)
    engine = _FakeEngine([[_valid_assistant('full recap of work.', caption='rollout recap')]])
    body, caption = summarize_via_same_agent(
        engine, inst, 3, want_caption=True, max_turns=3)
    assert body == 'full recap of work.'
    assert caption == 'rollout recap'
    assert len(engine.calls) == 1


# ── 7. settings wiring: pool key, config handler, PoolSettings field default OFF ──────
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


# ── 8. mandatory SDK-kwarg leak guard ─────────────────────────────────────────────────
def test_non_llm_keys_leak_guard():
    from agent_cascade.constants import NON_LLM_KEYS
    assert 'self_compression_enabled' in NON_LLM_KEYS


# ── 9. instance-state restore + FallbackCompressionRequired conversion ────────────────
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
    body, caption = summarize_via_same_agent(
        engine, inst, 3, want_caption=False, max_turns=1)
    assert body == 'good summary.'
    assert inst._last_actual_token_count == 1000
    assert inst._allocated_max_input_tokens == 20000

    # (b) FallbackCompressionRequired from the primitive must be converted to SelfCompressionFailed,
    #     not escape (re-compressing the very pool we are summarizing would be self-referential).
    inst2 = _FakeInstance(view)
    inst2._last_actual_token_count = 1000
    inst2._allocated_max_input_tokens = 20000
    engine2 = _FakeEngine([FallbackCompressionRequired(
        'bug0631-test', 'coder', 'lmstudio')])
    with pytest.raises(SelfCompressionFailed):
        summarize_via_same_agent(engine2, inst2, 3, want_caption=False, max_turns=1)
    # Restored on the failure path too (finally always runs).
    assert inst2._last_actual_token_count == 1000
    assert inst2._allocated_max_input_tokens == 20000


# ── 10. inert guards: engine/instance None and cold context ──────────────────────────
def test_engine_none_inert():
    inst = _FakeInstance(_make_view())
    with pytest.raises(SelfCompressionFailed):
        summarize_via_same_agent(None, inst, 3, want_caption=False, max_turns=1)
    with pytest.raises(SelfCompressionFailed):
        summarize_via_same_agent(_FakeEngine([[]]), None, 3, want_caption=False, max_turns=1)

    # Cold context (warm gate): falsy _cached_llm_messages → no prefix HIT possible → refuse.
    # Discriminating: we pin the *refusal reason* — with the warm-view gate deleted, a cold []
    # view falls through to the invalid-cut guard (message 'invalid cut …'), so the 'cold context'
    # assertion flips RED. engine.calls == [] confirms the primitive was never driven.
    cold_engine = _FakeEngine([[]])
    cold = _FakeInstance([])
    with pytest.raises(SelfCompressionFailed) as excinfo:
        summarize_via_same_agent(cold_engine, cold, 0, want_caption=False, max_turns=1)
    assert 'cold context' in str(excinfo.value), (
        f'expected warm-gate refusal reason, got {excinfo.value!r} '
        '(the gate guard would be dead — cold input would raise an invalid-cut error instead)')
    assert cold_engine.calls == []


# ── 11. BUG_0203 class: engine-error and empty-completion turns are NON-retryable ─────
def test_engine_error_turn_is_non_retryable():
    # A primitive that raises mid-turn must NOT re-send the byte-identical ephemeral prompt:
    # exactly ONE engine drive, then SelfCompressionFailed. The old code re-sent up to max_turns
    # rounds of the same oversized/failed payload (the BUG_0203 failure class).
    inst = _FakeInstance(_make_view())
    engine = _FakeEngine([RuntimeError('transport blew up')])
    with pytest.raises(SelfCompressionFailed):
        summarize_via_same_agent(engine, inst, 3, want_caption=False, max_turns=5)
    assert len(engine.calls) == 1, 'engine-error turn must not be retried'


def test_empty_completion_turn_is_non_retryable():
    # A turn yielding only an engine-error assistant message produces no usable summary → non-
    # retryable for the same reason (payload unchanged → retry returns the same thing).
    inst = _FakeInstance(_make_view())
    engine = _FakeEngine([[_assistant('[SYSTEM ERROR: upstream 503]')]])
    with pytest.raises(SelfCompressionFailed):
        summarize_via_same_agent(engine, inst, 3, want_caption=False, max_turns=5)
    assert len(engine.calls) == 1, 'no-usable-content turn must not be retried'


# ── 12. compress_context gate wiring (core.py) ────────────────────────────────────────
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
    return [(get_message_role(m), _msg_content(m)) for m in (msgs or [])]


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
         patch('agent_cascade.compression.self_compressor.summarize_via_same_agent',
               side_effect=_make_helper_spy(helpers)):
        result = compress_context(pool, 'TestAgent', fraction=0.5, mode='auto',
                                  trigger='user', engine=object())
    assert result.success is True
    assert len(helpers) == 0, 'same-agent helper must NOT be entered when the toggle is OFF'
    assert len(invocations) == 1, 'the unchanged Compressor path must run exactly once'
    assert invocations[0]['keep_warm_session'] is True


def test_compress_context_toggle_on_same_agent_path():
    """Toggle ON + valid summary: helper entered with L1's discard count, Compressor NOT invoked,
    marker built, and ``l1_session`` stays None (the sole session producer never ran)."""
    pool = _GatePool(_history(), enabled=True)
    helpers, invocations = [], []
    with patch('agent_cascade.compression.core.invoke_compression_agent',
               side_effect=_make_capture_invoke(invocations)), \
         patch('agent_cascade.compression.self_compressor.summarize_via_same_agent',
               side_effect=_make_helper_spy(helpers, return_value=('Self summary body', ''))):
        result = compress_context(pool, 'TestAgent', fraction=0.5, mode='auto',
                                  trigger='user', engine=object())
    assert result.success is True
    assert len(invocations) == 0, 'Compressor must NOT be invoked when the same-agent path succeeds'
    assert len(helpers) == 1, 'the same-agent helper must be entered exactly once'
    # The helper receives L1's discard count verbatim — self-compression changes only the FEEDING
    # mechanism, never the cut. messages_discarded is the same value the marker/trim use.
    assert helpers[0]['target_discard_count'] == result.messages_discarded
    # Marker built from the same-agent summary (COMPRESSION_MARKER present), summary threaded.
    assert result.marker_message is not None
    assert COMPRESSION_MARKER in _msg_content(result.marker_message)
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
         patch('agent_cascade.compression.self_compressor.summarize_via_same_agent',
               side_effect=_make_helper_spy(off_helpers)):
        compress_context(off_pool, 'TestAgent', fraction=0.5, mode='auto',
                         trigger='user', engine=object())

    # Candidate: toggle-ON but the helper fails → identical fallback call into invoke.
    on_pool = _GatePool(list(hist), enabled=True)
    on_inv, on_helpers = [], []
    with patch('agent_cascade.compression.core.invoke_compression_agent',
               side_effect=_make_capture_invoke(on_inv)), \
         patch('agent_cascade.compression.self_compressor.summarize_via_same_agent',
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
    # The Compressor prompt, by contrast, re-embeds the history.
    assert '{history_text}' in COMPRESSION_PROMPT
    # build_self_summarize_instruction yields a single USER message with no history block.
    msg = build_self_summarize_instruction(want_caption=False)
    assert msg.role == USER
    assert 'START HISTORY' not in msg.content


# ── BUG_0634 — self-compression (same-agent) ephemeral turn streams to the UI ──────────
# Root cause: summarize_via_same_agent consumed engine._call_llm_with_injection and DISCARDED the
# engine's throttled ``None`` UI-tick signals, calling zero broadcast_stream_update → silent in the
# UI even though the partial summary text was produced into instance._streaming_responses. These
# tests drive the real helper with a fake engine that yields None ticks (populating
# _streaming_responses as the engine does) and assert the broadcast is forwarded.
#
# PATCH TARGET NOTE: broadcast_stream_update is imported at module TOP of self_compressor.py
# (mirroring agent_invoker.py:17), so it binds a local name there. Patching the source
# (api_integration.broadcast_stream_update) would NOT intercept it — unlike the function-level late
# imports in security_handler/advisor_runner whose tests do patch api_integration. We therefore
# patch where the name is looked up: agent_cascade.compression.self_compressor.broadcast_stream_update.

_BS = 'agent_cascade.compression.self_compressor.broadcast_stream_update'


def _last_turn_output_text(bsu):
    """Return the text of the last non-empty broadcast turn_output, or None."""
    for call in reversed(bsu.call_args_list):
        turn_output = call.kwargs.get('turn_output') or []
        if turn_output:
            return _msg_content(turn_output[-1])
    return None


# T1 — status/tick broadcast fires with the PARENT's own instance name and non-empty partial.
def test_bug0634_t1_tick_broadcast_fires_with_parent_name():
    view = _make_view()
    inst = _FakeInstance(view)
    engine = _FakeEngine([[
        _streaming_tick('The deployment '),
        _streaming_tick('The deployment history'),
        _valid_assistant('The deployment history.'),
    ]])
    with patch(_BS, return_value=(0.0, 0)) as bsu:
        body, _ = summarize_via_same_agent(
            engine, inst, 3, want_caption=False, max_turns=1)

    assert bsu.call_count >= 1, 'a None UI-tick must forward at least one broadcast'
    # Must stream under the PARENT instance's own name, not a Compressor key.
    names = {c.kwargs.get('instance_name') for c in bsu.call_args_list}
    assert inst.instance_name in names, f'expected {inst.instance_name!r}, got {names}'
    assert any((c.kwargs.get('turn_output') or []) for c in bsu.call_args_list), \
        'at least one broadcast must carry non-empty turn_output (the growing partial)'
    assert body == 'The deployment history.'


# T2 — the streamed partial text actually reaches the UI, not just a frame count.
def test_bug0634_t2_partial_text_streamed():
    view = _make_view()
    inst = _FakeInstance(view)
    engine = _FakeEngine([[
        _streaming_tick('STEP1 '),
        _streaming_tick('STEP1 done'),
        _valid_assistant('STEP1 done.'),
    ]])
    with patch(_BS, return_value=(0.0, 0)) as bsu:
        summarize_via_same_agent(engine, inst, 3, want_caption=False, max_turns=1)

    streamed = _last_turn_output_text(bsu)
    assert streamed is not None and 'STEP1' in streamed, \
        f'last streamed turn_output must carry the partial text, got {streamed!r}'


# T3 — inert when the engine yields no ticks: no spurious broadcast, summary unchanged.
def test_bug0634_t3_inert_without_ticks():
    view = _make_view()
    inst = _FakeInstance(view)
    engine = _FakeEngine([[_valid_assistant('no ticks here.')]])
    with patch(_BS, return_value=(0.0, 0)) as bsu:
        body, _ = summarize_via_same_agent(
            engine, inst, 3, want_caption=False, max_turns=1)
    assert bsu.call_count == 0, 'a tick-less stream must never broadcast from the None branch'
    assert body == 'no ticks here.'


# T5 — BUG_0631 no-persist invariant still holds when the turn streams: conversation unchanged.
def test_bug0634_t5_no_persist_with_streamed_turn():
    view = _make_view()
    inst = _FakeInstance(view, conversation=[_sys(), _user('U0'), _assistant('A1')])
    before = list(inst.conversation)
    engine = _FakeEngine([[
        _streaming_tick('streamed partial'),
        _valid_assistant('a concise streamed summary.'),
    ]])
    with patch(_BS, return_value=(0.0, 0)) as bsu:
        body, _ = summarize_via_same_agent(
            engine, inst, 3, want_caption=False, max_turns=1)
    assert inst.conversation == before, 'the streamed ephemeral turn must never touch conversation'
    assert bsu.call_count >= 1, 'streaming must have fired (otherwise this test proves nothing)'
    assert body == 'a concise streamed summary.'


# T6 — Hazard H2 stale-bubble guard: the ephemeral partial is cleared on BOTH success and failure.
def test_bug0634_t6_streaming_partial_cleared_success():
    view = _make_view()
    inst = _FakeInstance(view)
    engine = _FakeEngine([[_streaming_tick('leftover partial'),
                           _valid_assistant('final summary.')]])
    with patch(_BS, return_value=(0.0, 0)):
        summarize_via_same_agent(engine, inst, 3, want_caption=False, max_turns=1)
    assert inst._streaming_responses == [], \
        'the streamed partial must be cleared before the final push_periodic_update frame'


def test_bug0634_t6b_streaming_partial_cleared_on_failure():
    view = _make_view()
    inst = _FakeInstance(view)
    # A tick populates _streaming_responses; the subsequent error-bearing message yields no valid
    # summary, so the empty-summary non-retryable path raises SelfCompressionFailed. The finally must
    # still clear the partial (no stale parent bubble on the Compressor-fallback frame).
    engine = _FakeEngine([[_streaming_tick('leftover partial'), RuntimeError('boom')]])
    with patch(_BS, return_value=(0.0, 0)):
        with pytest.raises(SelfCompressionFailed):
            summarize_via_same_agent(engine, inst, 3, want_caption=False, max_turns=1)
    assert inst._streaming_responses == []


# T4 — the success-path final refresh frame exists on the route self-compression runs on.
# The post-compression push_periodic_update (handler.py:1241, mirrored at llm_call.py:1480 for the
# automatic route) is fired unconditionally on result.success — INDEPENDENT of whether the summary
# came from self-compression or the legacy Compressor. This locks the invariant: if that push is
# ever dropped, the self-compression UI would never repaint to the trimmed history. No extra push
# is needed (and adding one would double-push — H4).
def test_bug0634_t4_final_refresh_frame_fires_on_success_route():
    from agent_cascade.compression.handler import CompressionHandler
    from agent_cascade.compression.result import CompressResult

    pool = _GatePool(_history(), enabled=True)
    instance = MagicMock()
    instance.parent_instance = None
    instance.instance_name = 'TestAgent'

    handler = CompressionHandler.__new__(CompressionHandler)  # bypass __init__
    handler.pool = pool
    engine = MagicMock()
    engine._telemetry.return_value = None
    handler.set_engine(engine)

    ok = CompressResult(success=True, summary_text='s', marker_message=None,
                        messages_discarded=3, tail_count=2, error=None, mode='auto',
                        tokens_before=100, tokens_after=50)
    with patch('agent_cascade.compression.core.compress_context', return_value=ok), \
         patch.object(handler, '_sync_logger_after_compression'), \
         patch.object(handler, '_finalize_compression', return_value='ok'), \
         patch('agent_cascade.compression.handler.validate_message_pool', return_value=True):
        handler.handle_compress_tool({'fraction': 0.5, 'mode': 'auto'}, instance, 'TestAgent')

    engine.stream_publisher.push_periodic_update.assert_called_once_with('TestAgent')
