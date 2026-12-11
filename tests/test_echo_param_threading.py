"""BUG_0544 — echo-param threading through the `model_type` converter overrides.

The base converter `_conv_agent_cascade_messages_to_oai` takes two echo params
(`echo_reasoning_blocks`, `echo_gemini_thought_signature`). The base OAI path threads
both, but the `model_type` subclasses that re-invoke the converter dropped them, so the
echo features were silent no-ops for any endpoint routed through an override.

These wiring-layer tests drive the REAL override / transport path (not the base
converter) and assert the echo keys are present when the flag is ON and ABSENT when
OFF — the key-presence negative is the discriminative control that proves the param is
actually threaded, not just that the converter can produce it. Mirrors BUG_0543's M1
pattern (`test_wiring_qwenvl_oai_override_echoes_sig_when_enabled`).

Classes covered (the four conv drive-points from the ticket):
  - QwenVLChatAtOAI.convert_messages_to_dicts        (instance attrs inherited from OAI base)
  - QwenChatAtDS._chat_stream / _chat_no_stream      (reads self.cfg + call-time generate_cfg)
  - QwenVLChatAtDS._chat_stream (_do_stream)         (same flag source as QwenChatAtDS)
"""
import inspect
from unittest import mock

import pytest

from agent_cascade.llm import qwenvl_dashscope as qvl_mod
from agent_cascade.llm import qwen_dashscope as qds_mod
from agent_cascade.llm.qwenvl_oai import QwenVLChatAtOAI
from agent_cascade.llm.qwen_dashscope import QwenChatAtDS
from agent_cascade.llm.qwenvl_dashscope import QwenVLChatAtDS
from agent_cascade.llm.schema import FunctionCall, Message

SIG = 'CtABabc123==base64=='
BLOB = 'opaque_encrypted_blob_abc=='


def _echo_bearing_message():
    """One assistant turn carrying BOTH an encrypted-reasoning blob AND a functionCall
    thought_signature, so a single drive exercises both echo keys."""
    return Message(role='assistant',
                   content='hi',
                   reasoning_blocks=[{'encrypted_content': BLOB, 'id': 'r1'}],
                   function_call=FunctionCall(name='read_logs', arguments='{}'),
                   thought_signature=SIG,
                   extra={'function_id': 'call_abc'})


def _assert_both_echoes(out, present):
    assistant = [m for m in out if m['role'] == 'assistant'][0]
    if present:
        assert assistant['reasoning'] == {'encrypted_content': BLOB, 'id': 'r1'}
        assert assistant['tool_calls'][0]['extra_content']['google']['thought_signature'] == SIG
    else:
        # Key-presence negatives, NOT value checks: proves the OFF arm is byte-identical
        # to the pre-echo behavior (no empty/None echo keys forced).
        assert 'reasoning' not in assistant
        assert 'extra_content' not in assistant['tool_calls'][0]


# ── site 1: QwenVLChatAtOAI.convert_messages_to_dicts ────────────────────
def _minimal_qwenvl_oai(enc, sig):
    # object.__new__ skips the heavy OAI client/network __init__; the text-only override
    # body reads only the two inherited capability attrs, so this pins the override wiring.
    inst = object.__new__(QwenVLChatAtOAI)
    inst.supports_encrypted_reasoning = enc
    inst.supports_thought_signature = sig
    return inst


def test_wiring_qwenvl_oai_override_echoes_both_when_enabled():
    out = _minimal_qwenvl_oai(True, True).convert_messages_to_dicts([_echo_bearing_message()])
    _assert_both_echoes(out, present=True)


def test_wiring_qwenvl_oai_override_noop_both_when_disabled():
    out = _minimal_qwenvl_oai(False, False).convert_messages_to_dicts([_echo_bearing_message()])
    _assert_both_echoes(out, present=False)


# ── dashscope sites: drive the real transport path, capture the conv output ─
def _drive_dashscope(cls, module, cfg, generate_cfg, stream):
    """Call the real _chat_stream / _chat_no_stream, patching only the dashscope SDK call
    to record the `messages` it was handed. The conv + echo threading runs before that
    call; any response-handling exception (a mock response is never HTTP 200) is after
    the capture and is intentionally swallowed."""
    inst = object.__new__(cls)
    inst.cfg = cfg
    inst.model = 'test-model'
    captured = {}

    def _record(*args, **kwargs):
        captured['messages'] = kwargs['messages']
        return mock.Mock()

    holder = mock.Mock()
    holder.Generation.call.side_effect = _record
    holder.MultiModalConversation.call.side_effect = _record
    with mock.patch.object(module, 'dashscope', holder):
        try:
            if stream:
                # QwenVLChatAtDS defers the conv + SDK call into a lazy _do_stream()
                # generator, so consume it to reach the threading under test; QwenChatAtDS
                # calls eagerly but consuming is harmless (capture precedes any raise).
                list(inst._chat_stream([_echo_bearing_message()], delta_stream=False, generate_cfg=generate_cfg))
            else:
                inst._chat_no_stream([_echo_bearing_message()], generate_cfg=generate_cfg)
        except Exception:
            pass
    assert 'messages' in captured, 'dashscope call never reached — conv path did not run (non-vacuity)'
    return captured['messages']


def test_wiring_qwen_ds_chat_stream_echoes_both_from_cfg():
    cfg = {'supports_encrypted_reasoning': True, 'supports_thought_signature': True}
    _assert_both_echoes(_drive_dashscope(QwenChatAtDS, qds_mod, cfg, {}, stream=True), present=True)


def test_wiring_qwen_ds_chat_stream_noop_both_when_disabled():
    _assert_both_echoes(_drive_dashscope(QwenChatAtDS, qds_mod, {}, {}, stream=True), present=False)


def test_wiring_qwen_ds_chat_stream_flags_from_call_time_generate_cfg():
    # Proves the OR arm unique to the dashscope sites: the flag reaches the conv via the
    # merged call-time generate_cfg param, not only the constructor self.cfg.
    gen_cfg = {'supports_encrypted_reasoning': True, 'supports_thought_signature': True}
    _assert_both_echoes(_drive_dashscope(QwenChatAtDS, qds_mod, {}, gen_cfg, stream=True), present=True)


def test_wiring_qwen_ds_chat_no_stream_echoes_both_from_cfg():
    cfg = {'supports_encrypted_reasoning': True, 'supports_thought_signature': True}
    _assert_both_echoes(_drive_dashscope(QwenChatAtDS, qds_mod, cfg, {}, stream=False), present=True)


def test_wiring_qwen_ds_chat_no_stream_noop_both_when_disabled():
    _assert_both_echoes(_drive_dashscope(QwenChatAtDS, qds_mod, {}, {}, stream=False), present=False)


def test_wiring_qwenvl_ds_chat_stream_source_guard_echo_kwargs_present():
    # Anti-drop guard for the QwenVLChatAtDS conv site. This site's real runtime path
    # (_chat_stream -> _do_stream) was UNREACHABLE due to a pre-existing UnboundLocalError
    # (_do_stream reassigned the closure var `messages` without `nonlocal`); BUG_0545 fixed
    # that (the `nonlocal messages` statement in _do_stream), so the path is now live.
    # The flag expression threaded into this conv call is byte-identical to the one
    # exercised at runtime by the QwenChatAtDS._chat_stream/_chat_no_stream tests, so
    # correctness of the expression is proven dynamically; this guard only fails if a
    # future refactor drops one of the two echo kwargs from this site.
    src = inspect.getsource(QwenVLChatAtDS._chat_stream)
    assert 'echo_reasoning_blocks=' in src, 'echo_reasoning_blocks dropped from vl site'
    assert 'echo_gemini_thought_signature=' in src, 'echo_gemini_thought_signature dropped from vl site'


# ── BUG_0545: QwenVLChatAtDS._chat_stream runtime fix + _chat_no_stream routing ──
# The source-presence guard above was the only coverage for this site because its real
# runtime path (_chat_stream -> _do_stream) was UNREACHABLE due to an UnboundLocalError.
# These tests turn that guard into runtime coverage and pin the conditional no_stream routing.

def _vl_function_call_message():
    """Assistant turn with a function_call. The converter reshapes `function_call` ->
    `tool_calls` and echoes `thought_signature` onto the tool_call, while the raw AC-dump
    keeps `function_call`/`partial`/top-level `thought_signature`. That difference is the
    observable discriminator between converter-skipped (raw) and converter-applied output."""
    return Message(role='assistant',
                   content='done',
                   function_call=FunctionCall(name='read_logs', arguments='{}'),
                   thought_signature=SIG)


def _capture_vl_no_stream(cfg, generate_cfg):
    """Drive the real QwenVLChatAtDS._chat_no_stream and capture the `messages` handed to the
    mocked dashscope call. `cfg` is a REAL dict so `.get()` returns real values, not truthy
    child mocks — avoiding the MagicMock auto-truth trap that would flip echo flags on. The
    mock response is never HTTP 200, so response handling raises AFTER the capture; swallow it."""
    inst = object.__new__(QwenVLChatAtDS)
    inst.cfg = cfg
    inst.model = 'test-model'
    captured = {}

    def _record(*args, **kwargs):
        captured['messages'] = kwargs['messages']
        return mock.Mock()

    holder = mock.Mock()
    holder.MultiModalConversation.call.side_effect = _record
    with mock.patch.object(qvl_mod, 'dashscope', holder):
        try:
            inst._chat_no_stream([_vl_function_call_message()], generate_cfg=generate_cfg)
        except Exception:
            pass
    assert 'messages' in captured, 'dashscope call never reached — conv path did not run (non-vacuity)'
    return captured['messages']


def test_chat_no_stream_qwenvl_flags_off_keeps_raw_ac_dump():
    # Behavior-safety arm: both echo flags off (the default) -> byte-identical raw AC-dump,
    # converter NOT applied. If routing were unconditional this test would FAIL (the converter
    # normalizes away function_call/partial) — that failure mode is the regression guard.
    msgs = _capture_vl_no_stream({}, {})
    last = msgs[-1]
    assert 'function_call' in last and 'tool_calls' not in last
    assert 'partial' in last
    assert last.get('thought_signature') == SIG  # raw field, not consumed into extra_content


def test_chat_no_stream_qwenvl_flags_on_routes_through_converter():
    # Flags ON -> routed through the real converter: function_call reshaped to tool_calls,
    # thought_signature echoed onto the tool_call, partial dropped.
    cfg = {'supports_encrypted_reasoning': True, 'supports_thought_signature': True}
    msgs = _capture_vl_no_stream(cfg, {})
    last = msgs[-1]
    assert 'function_call' not in last and 'partial' not in last
    assert last['tool_calls'][0]['extra_content']['google']['thought_signature'] == SIG


def test_chat_no_stream_qwenvl_flags_on_from_generate_cfg():
    # Non-vacuity of the OR arm: the flag reaches the conv via the call-time generate_cfg,
    # not only self.cfg (mirrors the QwenChatAtDS generate_cfg test).
    msgs = _capture_vl_no_stream({}, {'supports_thought_signature': True})
    assert msgs[-1]['tool_calls'][0]['extra_content']['google']['thought_signature'] == SIG


def _drive_no_stream_with_conv_spy(cfg):
    """Run _chat_no_stream with the converter replaced by a spy, returning the spy."""
    inst = object.__new__(QwenVLChatAtDS)
    inst.cfg = cfg
    inst.model = 'test-model'
    with mock.patch.object(QwenVLChatAtDS, '_conv_agent_cascade_messages_to_oai') as conv, \
            mock.patch.object(qvl_mod, 'dashscope', mock.Mock()):
        try:
            inst._chat_no_stream([_vl_function_call_message()], generate_cfg={})
        except Exception:
            pass
    return conv


def test_chat_no_stream_qwenvl_flags_off_does_not_call_converter():
    # Explicit wiring control: OFF skips the converter entirely, so the raw-format assertions
    # above cannot hold merely because the converter is a no-op for this input.
    _drive_no_stream_with_conv_spy({}).assert_not_called()


def test_chat_no_stream_qwenvl_flags_on_calls_converter_with_both_kwargs():
    # Symmetric control: ON invokes the converter once with both echo kwargs True.
    conv = _drive_no_stream_with_conv_spy(
        {'supports_encrypted_reasoning': True, 'supports_thought_signature': True})
    conv.assert_called_once()
    kwargs = conv.call_args.kwargs
    assert kwargs['echo_reasoning_blocks'] is True
    assert kwargs['echo_gemini_thought_signature'] is True


def test_chat_stream_qwenvl_clears_unboundlocalerror():
    """BUG_0545 regression guard — the key runtime test.

    _chat_stream's nested _do_stream() rebinds the captured `messages` param on every
    following line. Without `nonlocal messages`, Python makes `messages` a LOCAL of
    _do_stream, so its very first read (_format_local_files(messages)) raises
    UnboundLocalError on EVERY call — the whole vl streaming path was dead code.

    NON-VACUITY: deleting `nonlocal messages` from _do_stream makes THIS test fail. The
    crash line runs before the (mocked) dashscope call, so the mocked call is reached only
    when the crash is cleared; the `called` assertion proves we got past line 58.

    Mocking approach: dashscope.MultiModalConversation.call is patched to return [] — an
    empty stream. watch_stream() over an empty iterable terminates cleanly (the daemon reader
    sends the sentinel, the consumer returns), so _stream_generator yields nothing and list()
    finishes without any real network call.
    """
    inst = object.__new__(QwenVLChatAtDS)
    inst.cfg = {}
    inst.model = 'test-model'
    holder = mock.Mock()
    holder.MultiModalConversation.call.return_value = []
    with mock.patch.object(qvl_mod, 'dashscope', holder):
        try:
            list(inst._chat_stream([_vl_function_call_message()], delta_stream=False, generate_cfg={}))
        except UnboundLocalError as exc:
            pytest.fail(f'BUG_0545 UnboundLocalError still raised in _do_stream: {exc}')
    assert holder.MultiModalConversation.call.called, (
        'dashscope call never reached — conv path (past the former crash line) did not run')
