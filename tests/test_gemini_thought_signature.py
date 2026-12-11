"""BUG_0543 — Gemini thought_signature capture / echo / serialization.

Asserts PRESENCE and EXACT bytes, not just a 200-shaped dict, mirroring the
encrypted-reasoning-blob mock discipline. Covers the load-bearing seams:
  - capture: _extract_thought_signature (attr form + model_extra fallback = R2)
  - echo: _conv_agent_cascade_messages_to_oai attaches extra_content on the tool_call
  - no-op: flag OFF emits NO 'extra_content' key at all
  - serialization: Message.model_dump round-trip + state_builder plain-object fallback
"""
import copy

import pytest

from agent_cascade.llm.schema import Message, FunctionCall
from agent_cascade.llm.base import BaseChatModel
from agent_cascade.llm.oai import _extract_thought_signature, TextChatAtOAI
from agent_cascade.llm.qwenvl_oai import QwenVLChatAtOAI
from agent_cascade.api_integration_pkg.state_builder import serialize_message
SIG = 'CtABabc123==base64=='


def _oai_cfg(api_base, **extra):
    """Endpoint config that skips context-window detection (no /models GET needed)."""
    cfg = {'api_base': api_base, 'model': 'test-model', 'generate_cfg': {'max_input_tokens': 8192}}
    cfg.update(extra)
    return cfg


# ── capture (S2/S4 + R2) ────────────────────────────────────────────────
class _Google:
    def __init__(self, sig):
        self.thought_signature = sig


class _ExtraContent:
    def __init__(self, sig):
        self.google = _Google(sig)


class _TC:
    """Fake tool_call exposing extra_content as a TYPED ATTR (SDK-typed case)."""
    def __init__(self, sig=None):
        self.id = 'call_1'
        self.function = type('F', (), {'name': 'read_logs', 'arguments': '{}'})()
        if sig is not None:
            self.extra_content = _ExtraContent(sig)


class _TCModelExtra:
    """Fake tool_call exposing extra_content ONLY in model_extra (SDK-drops-unknown case)."""
    def __init__(self, sig):
        self.id = 'call_1'
        self.function = type('F', (), {'name': 'read_logs', 'arguments': '{}'})()
        self.model_extra = {'extra_content': {'google': {'thought_signature': sig}}}


def test_capture_typed_attr():
    assert _extract_thought_signature(_TC(SIG)) == SIG


def test_capture_model_extra_fallback_R2():
    # R2: SDK may only expose the field in model_extra — must still be read.
    assert _extract_thought_signature(_TCModelExtra(SIG)) == SIG


def test_capture_dict_form():
    assert _extract_thought_signature({'extra_content': {'google': {'thought_signature': SIG}}}) == SIG


def test_capture_absent_is_none():
    assert _extract_thought_signature(_TC()) is None
    assert _extract_thought_signature(None) is None


def test_capture_empty_string_is_none():
    # Never treat an empty signature as present — would emit an empty extra_content (400).
    assert _extract_thought_signature({'extra_content': {'google': {'thought_signature': ''}}}) is None


# ── schema round-trip (S1) ──────────────────────────────────────────────
def test_model_dump_round_trip_preserves_sig():
    m = Message(role='assistant', content='', function_call=FunctionCall(name='f', arguments='{}'),
                thought_signature=SIG, extra={'function_id': 'call_1'})
    d = m.model_dump()
    assert d['thought_signature'] == SIG
    m2 = Message(**d)
    assert m2.thought_signature == SIG


def test_model_dump_absent_sig_emits_no_key():
    m = Message(role='assistant', content='hi')
    assert 'thought_signature' not in m.model_dump()


# ── echo (S6) ───────────────────────────────────────────────────────────
def _two_turn_history():
    fc = Message(role='assistant', content='', function_call=FunctionCall(name='read_logs', arguments='{}'),
                 thought_signature=SIG, extra={'function_id': 'call_abc'})
    fr = Message(role='function', content='ok', extra={'function_id': 'call_abc'})
    return [fc, fr]


def test_echo_on_tool_call_exact_bytes():
    out = BaseChatModel._conv_agent_cascade_messages_to_oai(
        _two_turn_history(), echo_gemini_thought_signature=True)
    assistant = [m for m in out if m['role'] == 'assistant'][0]
    assert assistant['tool_calls'][0]['extra_content']['google']['thought_signature'] == SIG


def test_noop_flag_off_emits_no_extra_content_key():
    out = BaseChatModel._conv_agent_cascade_messages_to_oai(
        _two_turn_history(), echo_gemini_thought_signature=False)
    assistant = [m for m in out if m['role'] == 'assistant'][0]
    # Key-presence check, NOT a value check.
    assert 'extra_content' not in assistant['tool_calls'][0]


def test_no_extra_content_when_sig_absent():
    fc = Message(role='assistant', content='', function_call=FunctionCall(name='f', arguments='{}'),
                 extra={'function_id': 'c'})
    out = BaseChatModel._conv_agent_cascade_messages_to_oai([fc], echo_gemini_thought_signature=True)
    assistant = [m for m in out if m['role'] == 'assistant'][0]
    assert 'extra_content' not in assistant['tool_calls'][0]


def test_message_level_echo_non_fc():
    m = Message(role='assistant', content='hi', thought_signature=SIG)
    out = BaseChatModel._conv_agent_cascade_messages_to_oai(
        [m], echo_gemini_thought_signature=True)
    assert out[0]['extra_content']['google']['thought_signature'] == SIG


def test_function_role_ignored():
    fr = Message(role='function', content='ok', thought_signature=SIG, extra={'function_id': 'c'})
    out = BaseChatModel._conv_agent_cascade_messages_to_oai(
        [fr], echo_gemini_thought_signature=True)
    assert all('extra_content' not in m for m in out)


# ── state_builder plain-object fallback whitelist (S9) ──────────────────
def test_state_builder_plain_object_fallback_keeps_sig():
    class _PlainMsg:  # non-Pydantic: exercises the whitelist, not model_dump
        role = 'assistant'
        content = ''
        name = None
        function_call = None
        reasoning_content = None
        reasoning_blocks = None
        thought_signature = SIG

    d = serialize_message(_PlainMsg(), for_ui=False, use_cache=False)
    assert d is not None and d.get('thought_signature') == SIG


# ── compression keep (S11): real Message object survives deepcopy intact ─
def test_deepcopy_keeps_sig_on_kept_functioncall():
    # N2: proves a kept functionCall Message survives a deepcopy with its signature
    # intact. Compression keeps real Message objects intact (it replaces a discarded
    # range with a marker), so a surviving functionCall carries its signature through —
    # the policy is documented at compression/agent_invoker.py (S11). The dump→reconstruct
    # path is covered separately by test_model_dump_round_trip_preserves_sig.
    fc = Message(role='assistant', content='', function_call=FunctionCall(name='f', arguments='{}'),
                 thought_signature=SIG, extra={'function_id': 'c'})
    assert copy.deepcopy(fc).thought_signature == SIG


# ── M1 wiring: the qwenvl_oai override must pass the flag through (the bug B2) ──
def _minimal_qwenvl(flag):
    # Drive the REAL convert_messages_to_dicts override (qwenvl_oai.py:236) on a minimal
    # instance; text-only messages touch no other self attrs, so __new__ is sufficient and
    # pins the override wiring that B2 broke.
    inst = object.__new__(QwenVLChatAtOAI)
    inst.supports_thought_signature = flag
    return inst


def _fc_message():
    return Message(role='assistant', content='', function_call=FunctionCall(name='read_logs', arguments='{}'),
                   thought_signature=SIG, extra={'function_id': 'call_abc'})


def test_wiring_qwenvl_oai_override_echoes_sig_when_enabled():
    out = _minimal_qwenvl(True).convert_messages_to_dicts([_fc_message()])
    assistant = [m for m in out if m['role'] == 'assistant'][0]
    assert assistant['tool_calls'][0]['extra_content']['google']['thought_signature'] == SIG


def test_wiring_qwenvl_oai_override_noop_when_disabled():
    out = _minimal_qwenvl(False).convert_messages_to_dicts([_fc_message()])
    assistant = [m for m in out if m['role'] == 'assistant'][0]
    assert 'extra_content' not in assistant['tool_calls'][0]


# ── N3 stream capture: new-append AND matched-continuation delta paths ──
def _drive_stream_tool_calls(chunk_specs):
    """Drive _chat_stream with fake SSE chunks. Each spec is a dict of tool-call-delta
    attrs; thought_signature is delivered via a nested dict on extra_content."""
    from agent_cascade.llm.schema import ASSISTANT  # noqa: F401

    class _SSE:
        data = 'c'

        def json(self):
            return {}

    remaining = list(chunk_specs)

    class _Client:
        def _process_response_data(self, data, cast_to=None, response=None):
            spec = remaining.pop(0)

            class _Delta:
                pass

            d = _Delta()
            tcs = []
            for tc_spec in spec.get('tool_calls', []):
                tc = _Delta()
                for k, v in tc_spec.items():
                    setattr(tc, k, v)
                tcs.append(tc)
            if tcs:
                d.tool_calls = tcs
            c = type('C', (), {})()
            c.delta = d
            c.finish_reason = None
            ch = type('Ch', (), {})()
            ch.choices = [c]
            ch.model = None
            ch.usage = None
            return ch

    class _Resp:
        _client = _Client()
        _cast_to = None
        response = None

        def _iter_events(self):
            for _ in range(len(chunk_specs)):
                yield _SSE()

        def close(self):
            pass

    llm = TextChatAtOAI(_oai_cfg('http://127.0.0.1:9/v1'))
    llm._chat_complete_create = lambda **kw: _Resp()
    chunks = list(llm.chat(messages=[Message('user', 'q')], stream=True, delta_stream=False))
    # `res += full_tool_calls` yields cumulative snapshots each chunk; the FINAL snapshot is
    # the merged tool-call set, so take the last chunk that emitted function_call messages.
    fc_chunks = [[m for m in res if getattr(m, 'function_call', None)] for res in chunks]
    fc_chunks = [c for c in fc_chunks if c]
    return fc_chunks[-1] if fc_chunks else []


def _fn(name, args):
    return type('F', (), {'name': name, 'arguments': args})()


def _extra(sig):
    return {'google': {'thought_signature': sig}}


def test_capture_stream_sig_on_new_append():
    # Signature arrives on the FIRST (new-append) delta for the tool_call.
    msgs = _drive_stream_tool_calls([
        {'tool_calls': [{'id': 'call_1', 'function': _fn('read_logs', '{}'), 'extra_content': _extra(SIG)}]},
    ])
    assert msgs and msgs[0].thought_signature == SIG


def test_capture_stream_sig_on_matched_continuation():
    # Signature arrives on a LATER continuation delta (empty name/args) for the same index —
    # the R3 path that only the matched-branch capture handles.
    msgs = _drive_stream_tool_calls([
        {'tool_calls': [{'id': 'call_1', 'function': _fn('read_logs', '{}')}]},
        {'tool_calls': [{'id': 'call_1', 'function': _fn('', ''), 'extra_content': _extra(SIG)}]},
    ])
    kept = [m for m in msgs if m.thought_signature == SIG]
    assert kept, 'signature on a matched continuation delta was not captured'
    assert len(msgs) == 1, 'continuation should merge into one tool-call, not create a new one'
