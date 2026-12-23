"""BUG_0707: dedicated L2 consolidation structured summary template, nudge, and caption fallback."""
import threading
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.compression import agent_invoker
from agent_cascade.compression.agent_invoker import (
    _build_consolidation_prompt,
    _summary_has_consolidation_template_heading,
    _summary_has_template_heading,
    invoke_consolidation_agent,
)
from agent_cascade.compression.core import _l2_caption_fallback
from agent_cascade.exceptions import AgentTerminatedError
from agent_cascade.llm.schema import USER
from agent_cascade.prompts.dna import (
    COMPACTION_REVIEWER_PROMPT,
    COMPRESSION_TEMPLATE_NUDGE,
    CONSOLIDATION_CORRECTION_PROMPT,
    CONSOLIDATION_PROMPT,
    L2_END_MARKER_INSTRUCTION,
    compression_summary_template_and_rules,
    consolidation_summary_template_and_rules,
)


def _headings(fragment: str) -> set[str]:
    return {
        line.strip()
        for line in fragment.splitlines()
        if line.strip().startswith('##')
    }


def _make_invoker_pool():
    pool = MagicMock()
    pool.session_name = 'TestCaller'
    pool.stopped = False
    pool.instance_state = {}
    pool._execution._state_lock = threading.RLock()
    pool.get_instance.return_value = None
    pool.api_router = None
    return pool


def _run_consolidation(exec_side_effect, *, warm_session=None, marker_summaries=None):
    inst = MagicMock()
    inst.append_message = MagicMock()
    engine = MagicMock()
    acquire_args = {}

    def _acquire(engine_arg, agent_class, reuse_name, fallback_name, task, caller, rid):
        acquire_args['called'] = True
        return inst, False, 'Compressor_test'

    with ExitStack() as stack:
        stack.enter_context(patch.object(agent_invoker, '_ensure_compressor_loaded'))
        stack.enter_context(patch.object(agent_invoker, '_configure_compressor_instance'))
        stack.enter_context(patch.object(
            agent_invoker, '_execute_compressor_and_extract_summary',
            side_effect=exec_side_effect))
        stack.enter_context(patch.object(agent_invoker.compressor_reuse, 'release_claim'))
        stack.enter_context(patch.object(
            agent_invoker.compressor_reuse, 'acquire_compressor_agent',
            side_effect=_acquire))
        stack.enter_context(patch(
            'agent_cascade.execution_engine.ExecutionEngine', return_value=engine))
        result = invoke_consolidation_agent(
            agent_pool=_make_invoker_pool(),
            marker_summaries=marker_summaries or ['S1', 'S2'],
            caller_name='TestCaller',
            warm_session=warm_session,
        )
    return result, inst, acquire_args


# ── Prompt rendering ────────────────────────────────────────────────────────────────


def test_l2_prompt_embeds_dedicated_template_and_preserves_contract():
    end = ' END INSTRUCTION'
    rendered = CONSOLIDATION_PROMPT.format(
        summaries_text='SUMMARY 1:\nS1', end_instruction=end)
    assert consolidation_summary_template_and_rules in rendered
    assert ('--- START EXISTING SUMMARIES ---\nSUMMARY 1:\nS1\n'
            '--- END EXISTING SUMMARIES ---') in rendered
    assert rendered.endswith('Present the consolidated summary below.' + end)

    l2_headings = _headings(consolidation_summary_template_and_rules)
    assert l2_headings == {
        '## Segment Overview',
        '## Timeline / Milestones',
        '## Decisions & Outcomes',
        '## Open Threads at End of Segment',
        '## Relevant Files & References',
        '## Important Context',
    }
    assert l2_headings.issubset(set(rendered.splitlines()))

    l1_headings = _headings(compression_summary_template_and_rules)
    l1_only_headings = l1_headings - l2_headings
    assert l1_only_headings, 'L1 template must retain its own distinct headings'
    assert set(rendered.splitlines()).isdisjoint(l1_only_headings)

    for needle in (
        'legacy freeform',
        'chronological order (earliest events first)',
        'significantly shorter',
        'one level higher in abstraction',
        'prefer the most recent version',
        'never invent dates',
        'Preserve exact file paths, symbols, commands, error strings, URLs, and identifiers.',
        'Newer summaries always take precedence on conflict',
    ):
        assert needle in rendered, f'missing guidance: {needle!r}'


def test_build_consolidation_prompt_and_preserve_items_contract():
    p1 = _build_consolidation_prompt(['S1', 'S2'], None)
    p2 = _build_consolidation_prompt(['S1', 'S2'], None)
    assert p1 == p2
    assert consolidation_summary_template_and_rules in p1
    assert L2_END_MARKER_INSTRUCTION in p1
    assert 'MUST retain them verbatim' not in p1

    p3 = _build_consolidation_prompt(['S1'], None, ['KEEP_ME'])
    assert consolidation_summary_template_and_rules in p3
    assert L2_END_MARKER_INSTRUCTION in p3
    assert 'MUST retain them verbatim' in p3 and 'KEEP_ME' in p3


def test_l2_headings_detected_from_l2_fragment_only():
    for heading in _headings(consolidation_summary_template_and_rules):
        summary = f'{heading}\n- detail'
        assert _summary_has_consolidation_template_heading(summary)
        assert _summary_has_template_heading(summary, consolidation_summary_template_and_rules)

    l2_headings = _headings(consolidation_summary_template_and_rules)
    for heading in _headings(compression_summary_template_and_rules) - l2_headings:
        assert not _summary_has_consolidation_template_heading(f'{heading}\n- detail')

    # Shared heading (Important Context) is intentionally recognized for both templates.
    assert '## Important Context' in l2_headings
    assert _summary_has_consolidation_template_heading('## Important Context\n- shared')

    assert not _summary_has_consolidation_template_heading('freeform prose without headings')
    assert _summary_has_template_heading('## Objective\n- L1 still detected')


def test_reviewer_and_correction_prompts_align_with_l2_template():
    reviewer = COMPACTION_REVIEWER_PROMPT.format(
        incoming_summaries='I', outgoing_summary='O', max_retries=2,
        end_instruction=' END')
    assert 'L2 structured summary template' in reviewer
    assert 'reformatted' in reviewer and 'reorganization' in reviewer
    assert 'superseded or resolved by a newer summary' in reviewer
    for heading in _headings(consolidation_summary_template_and_rules):
        assert heading.lstrip('#').strip() in reviewer
    assert 'ALLOWED to be dropped or rewritten' in reviewer

    correction = CONSOLIDATION_CORRECTION_PROMPT.format(
        preserve_items_instruction='', end_instruction=' END')
    assert 'DROPPED required items' in correction
    assert 'required structured format' in correction


# ── L2 one-shot template nudge ─────────────────────────────────────────────────────


def test_l2_structured_reply_does_not_nudge():
    structured = '## Segment Overview\n- consolidated work'
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        return (structured, 'cap')

    result, inst, _ = _run_consolidation(fake_execute)
    assert result == (structured, 'cap')
    assert len(calls) == 1
    inst.append_message.assert_not_called()


def test_l2_freeform_reply_nudges_once_and_returns_structured_retry():
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return ('freeform first reply', '')
        return ('## Timeline / Milestones\n- 2026-12-23: finished work', 'cap')

    with patch.object(agent_invoker, '_reset_terminated_compressor_for_retry') as reset:
        result, inst, _ = _run_consolidation(fake_execute)
    assert result == ('## Timeline / Milestones\n- 2026-12-23: finished work', 'cap')
    assert len(calls) == 2
    reset.assert_called_once()
    inst.append_message.assert_called_once()
    nudge = inst.append_message.call_args.args[0]
    assert nudge.role == USER
    assert nudge.content == COMPRESSION_TEMPLATE_NUDGE


def test_l2_second_freeform_reply_returns_valid_freeform():
    replies = iter([
        ('freeform first reply', 'first-cap'),
        ('still freeform retry reply', 'retry-cap'),
    ])
    result, inst, _ = _run_consolidation(lambda *a, **k: next(replies))
    assert result == ('still freeform retry reply', 'retry-cap')
    inst.append_message.assert_called_once()


def test_l2_nudge_failure_fails_open_to_original_freeform():
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return ('original freeform', 'cap')
        raise RuntimeError('nudge attempt failed')

    result, inst, _ = _run_consolidation(fake_execute)
    assert result == ('original freeform', 'cap')
    assert len(calls) == 2
    inst.append_message.assert_called_once()


def test_l2_nudge_termination_propagates():
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return ('original freeform', 'cap')
        raise AgentTerminatedError('Compressor_test')

    with pytest.raises(AgentTerminatedError):
        _run_consolidation(fake_execute)
    assert len(calls) == 2


def test_l2_nudge_uses_warm_session_instance_without_reacquire():
    warm = MagicMock()
    warm.instance = MagicMock()
    warm.instance.append_message = MagicMock()
    warm.actual_name = 'Compressor_warm'
    calls = []

    def fake_execute(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return ('freeform warm reply', '')
        return ('## Decisions & Outcomes\n- kept the fix', 'cap')

    result, _inst, acquire_args = _run_consolidation(fake_execute, warm_session=warm)
    assert result == ('## Decisions & Outcomes\n- kept the fix', 'cap')
    assert 'called' not in acquire_args
    warm.instance.append_message.assert_called_once()


# ── Fallback spine caption ─────────────────────────────────────────────────────────


def test_l2_caption_fallback_skips_markdown_headings():
    summary = '## Segment Overview\n\n### Details\n- Built the feature\n- Ran tests'
    caption = _l2_caption_fallback(summary, 3)
    assert caption == '- Built the feature'
    assert not caption.startswith('#')


def test_l2_caption_fallback_all_headings_or_empty_uses_positional_label():
    assert _l2_caption_fallback('## Segment Overview\n### Notes\n', 4) == 'L2 segment 4'
    assert _l2_caption_fallback('', 5) == 'L2 segment 5'
    assert _l2_caption_fallback(None, 6) == 'L2 segment 6'


def test_l2_caption_fallback_legacy_freeform_first_line_unchanged():
    assert _l2_caption_fallback('Freeform legacy summary line\n- details', 2) == (
        'Freeform legacy summary line')
    assert _l2_caption_fallback('x' * 80, 2) == 'x' * 60
