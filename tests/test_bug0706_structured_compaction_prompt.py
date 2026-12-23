"""BUG_0706: opencode-style structured compaction prompt + one-shot nudge.
BUG_0713: L1 prompts unified — one reference-only COMPRESSION_PROMPT / SELF_COMPRESS_PROMPT
(existing summary is reference-only; no cumulative update variants)."""
import threading
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.compression import agent_invoker
from agent_cascade.compression.agent_invoker import (
    _summary_has_template_heading,
    invoke_compression_agent,
)
from agent_cascade.compression.helpers import get_message_role
from agent_cascade.compression.self_compressor import (
    build_self_summarize_instruction,
    summarize_self_compression,
)
from agent_cascade.exceptions import AgentTerminatedError
from agent_cascade.llm.schema import ASSISTANT, USER, Message
from agent_cascade.prompts.dna import (
    COMPRESSION_END_MARKER,
    COMPRESSION_PROMPT,
    COMPRESSION_TEMPLATE_NUDGE,
    END_MARKER_INSTRUCTION,
    SELF_COMPRESS_PROMPT,
    compression_summary_template_and_rules,
)


def _msg_content(msg):
    return msg.get('content') if isinstance(msg, dict) else getattr(msg, 'content', None)


def _assistant(content, caption=None):
    suffix = f' CAPTION: {caption}' if caption is not None else ''
    return {'role': ASSISTANT, 'content': f'{content}{COMPRESSION_END_MARKER}{suffix}'}


class _FakeInstance:
    def __init__(self, view):
        self._cached_llm_messages = list(view)
        self.conversation = []
        self.instance_name = 'bug0706-test'
        self._compression_lock = threading.RLock()
        self._streaming_responses = []
        self._last_actual_token_count = 0
        self._allocated_max_input_tokens = None
        self._last_endpoint_config = None
        self.routed_tier = None


class _FakeEngine:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []
        self._idx = 0

    def _call_llm_with_injection(self, instance, messages, *, ephemeral=False):
        self.calls.append(list(messages))
        assert ephemeral is True
        if self._idx >= len(self._responses):
            resp = self._responses[-1]
        else:
            resp = self._responses[self._idx]
            self._idx += 1
        if isinstance(resp, BaseException):
            raise resp
        yield from resp


def _make_view():
    return [
        {'role': 'system', 'content': 'sys'},
        {'role': 'user', 'content': 'U0'},
        {'role': 'assistant', 'content': 'A1'},
    ]


def _make_invoker_pool():
    pool = MagicMock()
    pool.session_name = 'TestCaller'
    pool.stopped = False
    pool.instance_state = {}
    pool._execution._state_lock = threading.RLock()
    pool.get_instance.return_value = None
    pool.api_router = None
    return pool


def _run_invoker(exec_side_effect, *, existing_summary=None, capture_prompts=None,
                 comp_instance=None):
    inst = comp_instance or MagicMock()
    inst._compression_lock = MagicMock()
    inst._compression_lock.__enter__ = lambda s: None
    inst._compression_lock.__exit__ = lambda s, *a: None
    inst.conversation = [{'role': 'system', 'content': 'sys'}]
    inst.rebuild_conversation = MagicMock()
    inst.append_message = MagicMock()

    engine = MagicMock()
    engine.run = MagicMock()

    def _acquire(engine_arg, agent_class, reuse_name, fallback_name, task, caller, rid):
        if capture_prompts is not None:
            capture_prompts.append(task)
        return inst, False, 'Compressor_test'

    with patch.object(agent_invoker, '_ensure_compressor_loaded'), \
            patch.object(agent_invoker, '_configure_compressor_instance'), \
            patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                         side_effect=exec_side_effect), \
            patch.object(agent_invoker.compressor_reuse, 'acquire_compressor_agent',
                         side_effect=_acquire), \
            patch('agent_cascade.execution_engine.ExecutionEngine', return_value=engine):
        result = invoke_compression_agent(
            agent_pool=_make_invoker_pool(),
            target_messages=[Message(role=USER, content='hello')],
            existing_summary=existing_summary,
            caller_name='TestCaller',
        )
    return result, inst, engine


# ── Prompt rendering ──────────────────────────────────────────────────────────


def test_l1_prompt_is_single_incremental_reference_only():
    end = ' END INSTRUCTION'
    fresh = COMPRESSION_PROMPT.format(history_text='HIST', end_instruction=end)
    assert compression_summary_template_and_rules in fresh
    assert '--- START HISTORY ---\nHIST\n--- END HISTORY ---' in fresh
    assert fresh.endswith('Present the summary below.' + end)
    # Focus-oldest + reference-only framing is the ONLY framing (BUG_0713).
    assert 'concentrate on the oldest turns here' in fresh
    assert 'REFERENCE ONLY' in fresh
    assert 'do NOT restate, merge, reconcile, or re-litigate' in fresh
    # The window/boundary sentence: history given is what to summarize; the tail stays verbatim.
    assert 'The conversation after this history stays in context verbatim' in fresh
    # No residual cumulative "merge / consolidated / reconcile the prior summary" wording.
    assert 'Merge the existing summary' not in COMPRESSION_PROMPT
    assert 'one consolidated summary' not in COMPRESSION_PROMPT
    assert 'Newer history always takes precedence' not in COMPRESSION_PROMPT
    assert 'Reconcile Work State and Next Move' not in COMPRESSION_PROMPT


def test_self_compress_prompt_render_is_history_block_free():
    end = ' END INSTRUCTION'
    fresh = SELF_COMPRESS_PROMPT.format(compress_pct=70, end_instruction=end)
    assert compression_summary_template_and_rules in fresh
    assert '{history_text}' not in SELF_COMPRESS_PROMPT
    assert 'START HISTORY' not in SELF_COMPRESS_PROMPT
    assert fresh.endswith('Present the summary below.' + end)
    # X% focus line (oldest-first, newest kept verbatim) survives unification (BUG_0713).
    assert 'Summarize the earliest ~70% of it' in fresh
    assert 'most recent messages are kept verbatim' in fresh
    # Incremental + reference-only framing, with no cumulative merge wording.
    assert 'REFERENCE ONLY' in fresh
    assert 'do NOT restate, merge, reconcile, or re-litigate' in fresh
    assert 'Merge the existing summary' not in SELF_COMPRESS_PROMPT
    assert 'one consolidated summary' not in SELF_COMPRESS_PROMPT
    assert 'Newer history always takes precedence' not in SELF_COMPRESS_PROMPT


def test_build_self_summarize_instruction_single_incremental():
    msg = build_self_summarize_instruction(want_caption=False, compress_pct=60)
    assert msg.role == USER
    assert compression_summary_template_and_rules in msg.content
    assert 'Summarize the conversation already in your context.' in msg.content
    assert '60%' in msg.content
    assert f'Present the summary below. {END_MARKER_INSTRUCTION}' in msg.content
    assert 'START HISTORY' not in msg.content
    # Single incremental instruction — reference-only, no cumulative merge wording.
    assert 'REFERENCE ONLY' in msg.content
    assert 'do NOT restate, merge, reconcile, or re-litigate' in msg.content
    assert 'Merge the existing summary' not in msg.content


def test_template_heading_detection_is_derived_from_shared_template():
    headings = [
        line.strip()
        for line in compression_summary_template_and_rules.splitlines()
        if line.strip().startswith('##')
    ]
    assert headings, 'shared template fragment must define at least one heading'
    for heading in headings:
        assert _summary_has_template_heading(f'{heading}\n- thing')
    assert _summary_has_template_heading(f'prefix\n{headings[-1]}\n- detail')
    assert not _summary_has_template_heading('freeform prose without headings')
    assert '## Additional Context' not in headings
    assert not _summary_has_template_heading('## Additional Context\n- legacy heading')


# ── L1 single incremental prompt selection ───────────────────────────────────


def test_l1_uses_fresh_prompt_without_existing_summary():
    prompts = []
    result, _inst, _eng = _run_invoker(
        lambda *a, **k: ('## Objective\n- fresh summary', ''),
        capture_prompts=prompts,
    )
    assert result == ('## Objective\n- fresh summary', '')
    assert len(prompts) == 1
    assert prompts[0].startswith('Summarize the following conversation history.')
    assert compression_summary_template_and_rules in prompts[0]
    assert END_MARKER_INSTRUCTION in prompts[0]


def test_l1_uses_single_incremental_prompt_with_existing_summary():
    prompts = []
    result, _inst, _eng = _run_invoker(
        lambda *a, **k: ('## Objective\n- new window summary', ''),
        existing_summary='OLD SUMMARY TEXT',
        capture_prompts=prompts,
    )
    assert result == ('## Objective\n- new window summary', '')
    assert len(prompts) == 1
    # Same prompt as the fresh case (no cumulative "merge" variant).
    assert prompts[0].startswith('Summarize the following conversation history.')
    assert 'concentrate on the oldest turns here' in prompts[0]
    assert 'REFERENCE ONLY' in prompts[0]
    assert 'Merge the existing summary' not in prompts[0]
    # existing_summary is still prepended as EXISTING SUMMARY reference context.
    assert 'EXISTING SUMMARY:\nOLD SUMMARY TEXT' in prompts[0]
    assert 'NEW CONVERSATION TO SUMMARIZE:' in prompts[0]
    assert compression_summary_template_and_rules in prompts[0]
    assert END_MARKER_INSTRUCTION in prompts[0]


# ── L1 one-shot template nudge ───────────────────────────────────────────────


def test_l1_freeform_reply_nudges_once_and_returns_structured_retry():
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return ('freeform first reply', '')
        return ('## Objective\n- structured retry', 'cap')

    with patch.object(agent_invoker, '_reset_terminated_compressor_for_retry') as reset:
        result, inst, _eng = _run_invoker(fake_execute)
    assert result == ('## Objective\n- structured retry', 'cap')
    assert len(calls) == 2
    reset.assert_called_once()
    inst.append_message.assert_called_once()
    nudge = inst.append_message.call_args.args[0]
    assert nudge.role == USER
    assert nudge.content == COMPRESSION_TEMPLATE_NUDGE


def test_l1_second_freeform_reply_fails_open():
    replies = iter([
        ('freeform first reply', 'first-cap'),
        ('still freeform retry reply', 'retry-cap'),
    ])
    result, inst, _eng = _run_invoker(lambda *a, **k: next(replies))
    assert result == ('still freeform retry reply', 'retry-cap')
    inst.append_message.assert_called_once()


def test_l1_nudge_failure_fails_open_to_original_freeform():
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return ('original freeform', 'cap')
        raise RuntimeError('nudge attempt failed')

    result, inst, _eng = _run_invoker(fake_execute)
    assert result == ('original freeform', 'cap')
    assert len(calls) == 2
    inst.append_message.assert_called_once()


def test_l1_nudge_termination_propagates():
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return ('original freeform', 'cap')
        raise AgentTerminatedError('Compressor_test')

    with pytest.raises(AgentTerminatedError):
        _run_invoker(fake_execute)
    assert len(calls) == 2


def test_l1_structured_reply_does_not_nudge():
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        return ('## Objective\n- already structured', '')

    result, inst, _eng = _run_invoker(fake_execute)
    assert result == ('## Objective\n- already structured', '')
    assert len(calls) == 1
    inst.append_message.assert_not_called()


# ── Self-compression one-shot template nudge ─────────────────────────────────


def test_self_freeform_reply_nudges_once_with_prior_reply_in_context():
    freeform = 'freeform self summary'
    engine = _FakeEngine([
        [_assistant(freeform)],
        [_assistant('## Objective\n- structured self summary')],
    ])
    inst = _FakeInstance(_make_view())
    body, caption = summarize_self_compression(
        engine, inst, want_caption=False, max_turns=1)

    assert body == '## Objective\n- structured self summary'
    assert caption == ''
    assert len(engine.calls) == 2
    first_request, nudge_request = engine.calls
    assert nudge_request[:len(first_request)] == first_request
    prior_assistant = nudge_request[len(first_request)]
    assert get_message_role(prior_assistant) == ASSISTANT
    assert _msg_content(prior_assistant) == f'{freeform}{COMPRESSION_END_MARKER}'
    nudge = nudge_request[len(first_request) + 1]
    assert get_message_role(nudge) == USER
    assert _msg_content(nudge) == COMPRESSION_TEMPLATE_NUDGE


def test_self_second_freeform_reply_fails_open():
    engine = _FakeEngine([
        [_assistant('first freeform')],
        [_assistant('second freeform')],
    ])
    inst = _FakeInstance(_make_view())
    body, _caption = summarize_self_compression(
        engine, inst, want_caption=False, max_turns=3)
    assert body == 'second freeform'
    assert len(engine.calls) == 2


def test_self_nudge_failure_fails_open_to_original_freeform():
    engine = _FakeEngine([
        [_assistant('original freeform')],
        RuntimeError('nudge transport failed'),
    ])
    inst = _FakeInstance(_make_view())
    body, _caption = summarize_self_compression(
        engine, inst, want_caption=False, max_turns=3)
    assert body == 'original freeform'
    assert len(engine.calls) == 2


def test_self_nudge_termination_propagates():
    engine = _FakeEngine([
        [_assistant('original freeform')],
        AgentTerminatedError('bug0706-test'),
    ])
    inst = _FakeInstance(_make_view())
    with pytest.raises(AgentTerminatedError):
        summarize_self_compression(engine, inst, want_caption=False, max_turns=1)
    assert len(engine.calls) == 2


def test_self_structured_reply_does_not_nudge():
    engine = _FakeEngine([
        [_assistant('## Objective\n- already structured')],
    ])
    inst = _FakeInstance(_make_view())
    body, _caption = summarize_self_compression(
        engine, inst, want_caption=False, max_turns=3)
    assert body == '## Objective\n- already structured'
    assert len(engine.calls) == 1


def test_self_compress_instruction_is_single_incremental():
    engine = _FakeEngine([
        [_assistant('## Objective\n- new window self summary')],
    ])
    inst = _FakeInstance(_make_view())
    body, _caption = summarize_self_compression(
        engine, inst, want_caption=False, max_turns=3)
    assert body == '## Objective\n- new window self summary'
    instruction = _msg_content(engine.calls[0][-1])
    assert 'Summarize the conversation already in your context.' in instruction
    assert 'REFERENCE ONLY' in instruction
    assert 'do NOT restate, merge, reconcile, or re-litigate' in instruction
    assert 'Merge the existing summary' not in instruction
    assert compression_summary_template_and_rules in instruction
    assert 'START HISTORY' not in instruction
