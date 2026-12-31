"""Comprehensive tests for the memory consolidation feature.

Covers:
- agent_pool.py: count_markers(), find_all_marker_indices()
- helpers.py: is_compression_marker(), select_markers_for_consolidation(),
              extract_summary_from_marker(), build_consolidation_marker_message()
- core.py: _consolidate_markers() (unit tests with mocks, integration-style with real pool)

All unit tests are self-contained — no LLM or API server required.
Integration tests use mocked LLM calls to avoid external dependencies.
"""

import json
import os
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.agent_pool import AgentPool
from agent_cascade.compression.helpers import (build_consolidation_marker_message,
                                               build_marker_message, extract_summary_from_marker,
                                               get_marker_time_range, select_markers_for_consolidation)
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.prompts.dna import COMPRESSION_BASELINE_TEMPLATE, COMPRESSION_MARKER

# ── Helper factories ────────────────────────────────────────────────────────


def _make_msg(role: str, content: str) -> Message:
    """Create a Message object for testing."""
    return Message(role=role, content=content)


def _make_marker(summary_text: str, header: str = '50% summarized') -> Message:
    """Create a valid compression marker message with context_summary tags."""
    content = COMPRESSION_BASELINE_TEMPLATE.format(
        header=header,
        summary=summary_text,
    )
    return _make_msg(USER, content)


def _build_history_with_markers(num_markers: int, msgs_between: int = 3) -> List[Message]:
    """Build a conversation history with the specified number of compression markers.

    Layout: [SYSTEM] + [msgs_between*2] + [MARKER] + [msgs_between*2] + ... + [MARKER]
    Each marker is followed by msgs_between user/assistant pairs.
    """
    history: List[Message] = [_make_msg(SYSTEM, 'You are a test agent')]

    for i in range(num_markers):
        # Add some raw messages before this marker (except first iteration)
        if i > 0:
            for j in range(msgs_between):
                history.append(_make_msg(USER, f"User-{i}-{j}"))
                history.append(_make_msg('assistant', f"Assistant-{i}-{j}"))

        # Insert the marker
        marker = _make_marker(f"Summary from compression cycle {i}", header=f"{50}% summarized")
        history.append(marker)

    return history


def _is_compression_marker(msg: Any) -> bool:
    """Local marker-detection helper used by tests that don't need the production function.

    Mirrors helpers.is_compression_marker (which imports COMPRESSION_MARKER from
    agent_cascade.prompts.dna). Kept local so unit tests stay self-contained and don't
    depend on import side-effects; the production function is covered separately in
    TestProductionIsCompressionMarker.
    """
    from agent_cascade.llm.schema import USER as USER_ROLE
    role = msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '')
    content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
    return (role == USER_ROLE and isinstance(content, str)
            and content.startswith(COMPRESSION_MARKER)
            and '<context_summary>' in content)


# ────────────────────────────────────────────────────────────────────────────
# 1. Marker counting utilities (agent_pool.py)
# ────────────────────────────────────────────────────────────────────────────


class TestCountMarkers:
    """Test AgentPool.count_markers() utility."""

    def test_zero_markers(self):
        """Empty history and history with no markers should return 0."""
        assert AgentPool.count_markers([]) == 0

        history = [
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'Hello'),
            _make_msg('assistant', 'Hi there'),
        ]
        assert AgentPool.count_markers(history) == 0

    def test_counts_valid_markers(self):
        """Should count messages with COMPRESSION_MARKER prefix and <context_summary> tags."""
        history = [
            _make_msg(SYSTEM, 'System'),
            _make_marker('First summary'),
            _make_msg(USER, 'More stuff'),
            _make_marker('Second summary'),
        ]
        assert AgentPool.count_markers(history) == 2

    def test_ignores_non_user_role(self):
        """Messages with marker-like content but wrong role should not be counted."""
        content = COMPRESSION_MARKER + ' (test) ---\n<context_summary>test</context_summary>'
        history = [
            _make_msg(SYSTEM, content),  # Wrong role
            _make_msg('assistant', content),  # Wrong role
            _make_marker('Valid marker'),  # Correct
        ]
        assert AgentPool.count_markers(history) == 1

    def test_ignores_missing_context_summary_tags(self):
        """Messages starting with COMPRESSION_MARKER but lacking <context_summary> are not markers."""
        history = [
            _make_msg(USER, f"{COMPRESSION_MARKER} (test) ---\nNo tags here"),
            _make_marker('Valid marker'),
        ]
        assert AgentPool.count_markers(history) == 1

    def test_edge_case_user_message_starts_with_prefix_but_no_tags(self):
        """User message starting with marker prefix but no context_summary tags — not a marker."""
        history = [
            _make_msg(USER, f"{COMPRESSION_MARKER} this is just user text without tags"),
        ]
        assert AgentPool.count_markers(history) == 0

    def test_edge_case_non_string_content(self):
        """Messages with non-string content should not crash and should not be counted."""
        # Use dicts for non-string content since Message validates types strictly
        history = [
            {'role': USER, 'content': None},
            {'role': USER, 'content': 123},
            _make_marker('Valid'),
        ]
        assert AgentPool.count_markers(history) == 1


class TestFindAllMarkerIndices:
    """Test AgentPool.find_all_marker_indices() utility."""

    def test_no_markers_returns_empty(self):
        """Empty list when no markers present."""
        history = [
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'Hello'),
        ]
        assert AgentPool.find_all_marker_indices(history) == []

    def test_single_marker_index(self):
        """Returns correct index for a single marker."""
        history = [
            _make_msg(SYSTEM, 'System'),       # 0
            _make_msg(USER, 'User msg'),       # 1
            _make_marker('Summary'),           # 2
            _make_msg('assistant', 'Reply'),   # 3
        ]
        assert AgentPool.find_all_marker_indices(history) == [2]

    def test_multiple_markers_ordered_chronologically(self):
        """Returns indices in ascending (chronological) order."""
        history = []
        expected_count = 0
        for i in range(5):
            history.append(_make_msg(USER, f"Msg {i}"))
            if i % 2 == 0:
                history.append(_make_marker(f"Summary {i}"))
                expected_count += 1

        indices = AgentPool.find_all_marker_indices(history)
        # Behavior-based assertions instead of brittle hardcoded indices
        assert len(indices) == expected_count, \
            f"Expected {expected_count} markers, got {len(indices)}"
        assert indices == sorted(indices), 'Indices should be in ascending (chronological) order'

    def test_ignores_invalid_markers(self):
        """Only counts valid markers (with prefix AND context_summary tags)."""
        history = [
            _make_msg(SYSTEM, 'System'),                        # 0
            _make_marker('Valid 1'),                            # 1
            _make_msg(USER, f"{COMPRESSION_MARKER} no tags"),   # 2 — invalid
            _make_marker('Valid 2'),                            # 3
        ]
        assert AgentPool.find_all_marker_indices(history) == [1, 3]


# ────────────────────────────────────────────────────────────────────────────
# 2. Consolidation marker builder (helpers.py)
# ────────────────────────────────────────────────────────────────────────────


class TestBuildConsolidationMarkerMessage:
    """Test build_consolidation_marker_message() output format."""

    def test_returns_user_role_message(self):
        """Result should be a USER-role Message object."""
        msg = build_consolidation_marker_message('Merged summary')
        assert isinstance(msg, Message)
        assert msg.role == USER

    def test_contains_l2_header(self):
        """Header should carry the 'L2, ' level token and render the caption."""
        msg = build_consolidation_marker_message('Summary', caption='Consolidated work log')
        content = str(msg.content)
        assert content.startswith(COMPRESSION_MARKER + ' (L2, ')
        assert 'L2, Consolidated work log' in content

    def test_contains_context_summary_tags(self):
        """Content should be wrapped in <context_summary> tags."""
        msg = build_consolidation_marker_message('My summary text')
        content = str(msg.content)
        assert '<context_summary>' in content
        assert '</context_summary>' in content

    def test_contains_original_summary(self):
        """The provided summary text should appear inside the tags."""
        original = 'This is the consolidated content'
        msg = build_consolidation_marker_message(original)
        content = str(msg.content)
        assert original in content

    def test_starts_with_compression_marker_prefix(self):
        """Content should start with COMPRESSION_MARKER so it's detected as a marker."""
        msg = build_consolidation_marker_message('Summary')
        content = str(msg.content)
        assert content.startswith(COMPRESSION_MARKER)

    def test_is_detected_as_valid_marker(self):
        """Built consolidation marker should be recognized by AgentPool.count_markers."""
        msg = build_consolidation_marker_message('Summary')
        assert _is_compression_marker(msg) is True

    def test_header_without_timestamps_renders_caption_only(self):
        """With no timestamps, the header is the plain 'L2, <caption>' form (no arrow range)."""
        msg = build_consolidation_marker_message('Summary', caption='Topic label')
        content = str(msg.content)
        assert 'L2, Topic label' in content
        assert '→' not in content

    def test_header_without_timestamps_or_caption_keeps_l2_token(self):
        """Doubly-degenerate L2 (no ts, no caption) still leads with 'L2, ' for detection."""
        msg = build_consolidation_marker_message('Summary')
        assert str(msg.content).startswith(COMPRESSION_MARKER + ' (L2,')
        assert '→' not in str(msg.content)

    def test_header_with_timestamps_includes_range(self):
        """With both timestamps, header includes the time span and the caption."""
        start = 1757086440.0   # some fixed unix ts
        end = start + 80160     # ~22h 16m later
        msg = build_consolidation_marker_message(
            'Summary', first_ts=start, last_ts=end, caption='Spine topic'
        )
        content = str(msg.content)
        assert content.startswith(COMPRESSION_MARKER + ' (L2, ')
        assert '→' in content
        assert 'Spine topic' in content
        # The range portion should be parseable back to the same timestamps.
        parsed_start, parsed_end = get_marker_time_range(msg)
        assert parsed_start is not None and parsed_end is not None
        assert abs(parsed_start - start) < 60   # minute-resolution rounding
        assert abs(parsed_end - end) < 60

    def test_header_with_only_one_timestamp_uses_fallback(self):
        """If only one timestamp is provided, no interval renders — caption-only header, no arrow."""
        msg = build_consolidation_marker_message(
            'Summary', first_ts=1757086440.0, caption='One ts only'
        )
        content = str(msg.content)
        assert 'L2, One ts only' in content
        assert '→' not in content


class TestStrayTemplateTagSanitization:
    """BUG_0709: a stray <template> tag leaked by the compressor LLM (the DNA prompts forbid it
    but the model leaks a lone opener anyway) makes everything after it INVISIBLE in the UI,
    because HTML <template> content is inert. The marker builders must strip stray
    <template>/</template> tags from the raw summary before it enters the <context_summary> body
    (single source of truth = _strip_stray_template_tags, used by both build functions).
    """

    def test_l1_marker_strips_lone_opening_template_tag(self):
        msg = build_marker_message('Work done. <template>\nText after the stray tag.')
        content = str(msg.content)
        assert '<template>' not in content
        assert '</context_summary>' in content          # body stays renderable
        assert 'Text after the stray tag.' in content   # text after the leak survives

    def test_l2_marker_strips_lone_opening_template_tag(self):
        msg = build_consolidation_marker_message('Roll-up. <template>\nMore roll-up.')
        content = str(msg.content)
        assert '<template>' not in content
        assert 'More roll-up.' in content

    def test_strips_paired_template_tags_preserving_inner_text(self):
        content = str(build_marker_message('<template>inner body</template>').content)
        assert '<template>' not in content and '</template>' not in content
        assert 'inner body' in content

    def test_case_insensitive_and_whitespace_tolerant(self):
        for raw, inner in (('<TEMPLATE>x</Template>', 'x'), ('< template >y</ template >', 'y')):
            content = str(build_consolidation_marker_message(raw).content)
            assert '<template>' not in content.lower() and '</template>' not in content.lower()
            assert inner in content

    def test_does_not_strip_words_starting_with_template(self):
        content = str(build_marker_message('<templating> and templating').content)
        assert '<templating> and templating' in content

    def test_non_string_passthrough(self):
        # Non-string summaries pass through the builder's strip step unchanged
        # (stringified by the template), instead of crashing the builder.
        assert extract_summary_from_marker(build_marker_message(123)) == '123'

    def test_builder_leaves_clean_summary_unchanged(self):
        # No stray tags -> summary preserved byte-for-byte (no collateral stripping).
        original = 'Plain summary with no tags at all.'
        msg = build_marker_message(original)
        assert extract_summary_from_marker(msg) == original


class TestParseMarkerTimestamps:
    """Test get_marker_time_range() extraction and graceful failure."""

    def test_extracts_from_l1_marker(self):
        """Round-trips an L1 marker header produced by build_marker_message."""
        start = 1757086440.0
        end = start + 90000
        msg = build_marker_message('Summary', first_ts=start, last_ts=end, n_messages=10)
        parsed_start, parsed_end = get_marker_time_range(msg)
        assert parsed_start is not None and parsed_end is not None
        assert abs(parsed_start - start) < 60
        assert abs(parsed_end - end) < 60

    def test_extracts_from_l2_marker(self):
        """Matches the L2 header format (range prefixed by 'L2, ') too."""
        start = 1757086440.0
        end = start + 80160
        msg = build_consolidation_marker_message(
            'Summary', first_ts=start, last_ts=end
        )
        parsed_start, parsed_end = get_marker_time_range(msg)
        assert parsed_start is not None and parsed_end is not None
        assert abs(parsed_start - start) < 60
        assert abs(parsed_end - end) < 60

    def test_returns_none_for_no_range(self):
        """A marker with no timestamp range yields (None, None)."""
        msg = build_consolidation_marker_message('Summary')
        assert get_marker_time_range({'role': USER, 'content': str(msg.content)}) == (None, None)

    def test_returns_none_for_plain_text(self):
        """Non-marker / malformed content yields (None, None) without raising."""
        assert get_marker_time_range({'role': USER, 'content': 'just some text'}) == (None, None)

    def test_handles_dict_input(self):
        """Works when the marker is passed as a dict rather than a Message object."""
        start = 1757086440.0
        end = start + 90000
        msg = build_marker_message('Summary', first_ts=start, last_ts=end, n_messages=5)
        d = {'role': USER, 'content': str(msg.content)}
        parsed_start, parsed_end = get_marker_time_range(d)
        assert parsed_start is not None and parsed_end is not None


# ────────────────────────────────────────────────────────────────────────────
# 3. Marker utilities (helpers.py) — using local helper to avoid import bug
# ────────────────────────────────────────────────────────────────────────────


class TestIsCompressionMarker:
    """Test marker detection logic via AgentPool methods and local helper."""

    def test_valid_marker_object(self):
        """A Message object with proper prefix and tags is a marker."""
        msg = _make_marker('Test summary')
        assert _is_compression_marker(msg) is True

    def test_valid_marker_dict(self):
        """A dict with proper structure is also recognized as a marker."""
        content = COMPRESSION_BASELINE_TEMPLATE.format(header='test', summary='s')
        msg = {'role': USER, 'content': content}
        assert _is_compression_marker(msg) is True

    def test_user_message_without_tags(self):
        """User message starting with prefix but no tags — not a marker."""
        msg = _make_msg(USER, f"{COMPRESSION_MARKER} random text")
        assert _is_compression_marker(msg) is False

    def test_wrong_role_with_valid_content(self):
        """Assistant/system messages with marker-like content are not markers."""
        content = COMPRESSION_BASELINE_TEMPLATE.format(header='test', summary='s')
        assert _is_compression_marker(_make_msg(SYSTEM, content)) is False
        assert _is_compression_marker(_make_msg('assistant', content)) is False

    def test_empty_message(self):
        """Empty or None-like messages are not markers."""
        assert _is_compression_marker(_make_msg(USER, '')) is False
        assert _is_compression_marker({'role': USER}) is False

    def test_non_string_content(self):
        """Non-string content should not crash and should return False."""
        msg = {'role': USER, 'content': None}
        assert _is_compression_marker(msg) is False


class TestSelectMarkersForConsolidation:
    """Test select_markers_for_consolidation() strategy."""

    def test_keeps_newest_selects_oldest_n_minus_1(self):
        """With multiple markers, keep the newest (last), consolidate all others."""
        indices = [2, 5, 8, 11, 14]
        to_consolidate, keep = select_markers_for_consolidation(indices)
        assert to_consolidate == [2, 5, 8, 11]
        assert keep == 14

    def test_single_marker_no_consolidation(self):
        """With only one marker, nothing to consolidate."""
        indices = [7]
        to_consolidate, keep = select_markers_for_consolidation(indices)
        assert to_consolidate == []
        assert keep == 7

    def test_two_markers_consolidate_first_keep_second(self):
        """With two markers, consolidate the first, keep the second."""
        indices = [3, 9]
        to_consolidate, keep = select_markers_for_consolidation(indices)
        assert to_consolidate == [3]
        assert keep == 9

    def test_empty_list_raises_value_error(self):
        """Empty input should raise ValueError."""
        with pytest.raises(ValueError):
            select_markers_for_consolidation([])


class TestExtractSummaryFromMarker:
    """Test extract_summary_from_marker() parsing."""

    def test_valid_marker_returns_summary(self):
        """Should extract text between <context_summary> tags."""
        msg = _make_marker('This is the summary content')
        result = extract_summary_from_marker(msg)
        assert result == 'This is the summary content'

    def test_multiline_summary_preserved(self):
        """Multi-line summaries should be preserved (with whitespace stripped)."""
        summary = 'Line 1\nLine 2\nLine 3'
        msg = _make_marker(summary)
        result = extract_summary_from_marker(msg)
        assert result == summary

    def test_malformed_marker_no_closing_tag_returns_none(self):
        """Marker missing </context_summary> should return None."""
        content = COMPRESSION_MARKER + ' ---\n<context_summary>no closing tag'
        msg = _make_msg(USER, content)
        assert extract_summary_from_marker(msg) is None

    def test_malformed_marker_no_opening_tag_returns_none(self):
        """Marker missing <context_summary> should return None."""
        content = COMPRESSION_MARKER + ' ---\njust text</context_summary>'
        msg = _make_msg(USER, content)
        assert extract_summary_from_marker(msg) is None

    def test_empty_summary_between_tags_returns_none(self):
        """Tags present but empty content should return None."""
        content = COMPRESSION_MARKER + ' ---\n<context_summary>   </context_summary>'
        msg = _make_msg(USER, content)
        assert extract_summary_from_marker(msg) is None

    def test_non_marker_message_returns_none(self):
        """Regular user message should return None without crashing."""
        msg = _make_msg(USER, 'Hello world')
        assert extract_summary_from_marker(msg) is None

    def test_dict_format_marker(self):
        """Should also work with dict-format messages."""
        content = COMPRESSION_BASELINE_TEMPLATE.format(header='test', summary='dict summary')
        msg = {'role': USER, 'content': content}
        result = extract_summary_from_marker(msg)
        assert result == 'dict summary'


# ────────────────────────────────────────────────────────────────────────────
# 4. Consolidation logic (core.py) — Unit tests with mocked dependencies
# ────────────────────────────────────────────────────────────────────────────


class TestConsolidateMarkersUnit:
    """Unit tests for _consolidate_markers() with fully mocked agent_pool."""

    @pytest.fixture(autouse=True)
    def reset_consolidation_state(self):
        """Reset the module-level recursion guard before and after each test."""
        from agent_cascade.compression.core import _consolidating_agents, _consolidation_lock
        with _consolidation_lock:
            _consolidating_agents.clear()
        yield
        with _consolidation_lock:
            _consolidating_agents.clear()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_does_not_run_when_marker_count_below_threshold(self):
        """Consolidation should skip when markers < COMPRESSION_CONSOLIDATION_THRESHOLD."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=3, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        # Patch AgentPool where it's imported inside _consolidate_markers
        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            # Patch threshold to 5 so 3 markers is below threshold
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                _consolidate_markers(mock_pool, 'TestAgent')

                # invoke_consolidation_agent should never be called
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_marker_selection_keeps_newest(self):
        """Should select oldest N-1 markers for consolidation, keep newest."""
        from agent_cascade.compression.core import _consolidate_markers

        num_markers = 8
        history = _build_history_with_markers(num_markers=num_markers, msgs_between=2)
        [i for i, m in enumerate(history) if _is_compression_marker(m)]

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            # Patch threshold to 5 so 8 markers triggers consolidation
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated summary', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

                    # Verify invoke was called with summaries from oldest N-1 markers
                    assert mock_invoke.called
                    call_args = mock_invoke.call_args
                    marker_summaries = call_args.kwargs.get('marker_summaries', []) or call_args.args[1]

                    # Should have consolidated num_markers - 1 summaries (oldest)
                    expected_count = num_markers - 1
                    assert len(marker_summaries) == expected_count, \
                        f"Expected {expected_count} summaries, got {len(marker_summaries)}"

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_l2_consolidation_resets_skill_hint_counts(self):
        """BUG_0409: an L2 roll-up discards the working set, so the per-skill hint
        counter (``_skill_hint_counts``) must be reset at the L2 boundary — it should
        reflect in-context hints only, not stale pre-compaction counts."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=8, msgs_between=2)
        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()
        # Pre-populate the per-skill counter with a stale (pre-L2) count.
        mock_inst._skill_hint_counts = {'stale_skill': 4, 'other_skill': 2}

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst
        mock_pool.get_logger.return_value._consolidate_markers_in_jsonl.return_value = True

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated', '')
                    _consolidate_markers(mock_pool, 'TestAgent')

        # L2 succeeded (rebuild ran) → the stale per-skill counter is reset.
        assert mock_inst.rebuild_conversation.called
        assert mock_inst._skill_hint_counts == {}

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_l2_skip_preserves_skill_hint_counts(self):
        """BUG_0409 guard: when consolidation is skipped (marker count below
        threshold), the per-skill counter must NOT be reset — only a *successful*
        L2 roll-up (which discards the working set) zeroes it."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=3, msgs_between=2)
        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()
        mock_inst._skill_hint_counts = {'stale_skill': 4}

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]
            # Threshold 5 > 3 markers → Phase-1 guard returns early (no L2 roll-up).
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                _consolidate_markers(mock_pool, 'TestAgent')

        # Skipped → rebuild never ran → the counter is untouched.
        assert not mock_inst.rebuild_conversation.called
        assert mock_inst._skill_hint_counts == {'stale_skill': 4}

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_pool_mutation_trims_consolidated_window(self):
        """Consolidation trims the consolidated window (raw segments between M0 and M7)
        so the fresh head is [SYS][tail][L2][M7], not a full-history copy (BUG_0472 §2).
        Only the pre-M0 tail survives; re-copying the raw tail into every new head is the
        duplicate-on-rotation growth this chapter system exists to stop."""
        from agent_cascade.compression.core import _consolidate_markers

        # Build history with identifiable raw segments between markers
        history = []
        history.append(_make_msg(SYSTEM, 'System'))

        for i in range(8):
            # Raw segment before marker
            history.append(_make_msg(USER, f"Raw-segment-{i}-user"))
            history.append(_make_msg('assistant', f"Raw-segment-{i}-assistant"))
            # Marker
            history.append(_make_marker(f"Summary {i}"))

        original_raw_count = sum(
            1 for m in history if not _is_compression_marker(m) and m.role != SYSTEM
        )

        mock_inst = MagicMock()
        mock_inst.conversation = list(history)
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst
        mock_pool.get_logger.return_value._consolidate_markers_in_jsonl.return_value = True

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

                    # Verify rebuild_conversation was called
                    assert mock_inst.rebuild_conversation.called
                    new_history = mock_inst.rebuild_conversation.call_args[0][0]

                    # Count raw messages in new history (excluding SYSTEM and markers)
                    new_raw_count = sum(
                        1 for m in new_history if not _is_compression_marker(m) and m.role != SYSTEM
                    )

                    # The pre-M0 tail (Raw-segment-0-user/assistant) survives; the
                    # consolidated window (Raw-segment-1..7) is trimmed by the L2 roll-up.
                    assert new_raw_count == 2, \
                        (f"consolidated window must be trimmed to the pre-M0 tail "
                         f"(expected 2 raw msgs, got {new_raw_count})")

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_l2_marker_includes_combined_timestamp_range(self):
        """L2 marker span = FIRST consolidated marker's start → LAST consolidated marker's end.

        Exercises the Phase-3 wiring: parse the first marker's start and the last
        marker's end (positional, not min/max over all markers) and pass them to
        build_consolidation_marker_message. The resulting L2 header must contain that
        positional span — the time sequence actually covered by this consolidation.
        """
        from agent_cascade.compression.core import _consolidate_markers

        # Build 8 markers, each with a REAL parseable timestamp header spanning distinct
        # windows. Marker i covers [base + i*day, base + i*day + 2h].
        day = 86400.0
        base = 1757000000.0  # arbitrary fixed unix ts (local-time rendering is consistent)

        history: List[Message] = [_make_msg(SYSTEM, 'System')]
        for i in range(8):
            first_ts = base + i * day
            last_ts = first_ts + 7200.0  # +2h
            marker = build_marker_message(f"Summary {i}", first_ts=first_ts, last_ts=last_ts, n_messages=3)
            history.append(marker)
            # A couple of raw messages after each marker
            history.append(_make_msg(USER, f"User-{i}"))
            history.append(_make_msg('assistant', f"Asst-{i}"))

        mock_inst = MagicMock()
        mock_inst.conversation = list(history)
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst
        mock_pool.get_logger.return_value._consolidate_markers_in_jsonl.return_value = True

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

        assert mock_inst.rebuild_conversation.called
        new_history = mock_inst.rebuild_conversation.call_args[0][0]

        # Exactly one L2 marker should be present (the consolidated one).
        l2_markers = [m for m in new_history if isinstance(m, Message) and 'L2,' in str(m.content)]
        assert len(l2_markers) == 1, f"Expected 1 L2 marker, got {len(l2_markers)}"
        l2_content = str(l2_markers[0].content)

        # The L2 header must carry a parseable time range (arrow + both dates).
        assert '→' in l2_content, f"L2 marker missing arrow range: {l2_content[:120]}"
        parsed_start, parsed_end = get_marker_time_range(l2_markers[0])
        assert parsed_start is not None and parsed_end is not None

        # The span must cover the FIRST consolidated marker's start and LAST consolidated
        # marker's end (positional endpoints). select_markers_for_consolidation keeps the
        # newest (marker 7), so markers 0..6 are merged: start = marker 0, end = marker 6.
        expected_start = base
        expected_end = base + 6 * day + 7200.0
        assert abs(parsed_start - expected_start) < 60, \
            f"L2 start {parsed_start} != earliest marker start {expected_start}"
        assert abs(parsed_end - expected_end) < 60, \
            f"L2 end {parsed_end} != latest marker end {expected_end}"

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_l2_marker_span_is_positional_first_start_last_end(self):
        """L2 span must be positional: first consolidated marker's start → last one's end.

        Regression guard against min/max-over-all-markers semantics. Markers are in
        chronological order, so the only way to distinguish the two implementations is
        an OUT-OF-ORDER middle marker (e.g. a hand-edited or stale header). With 8 markers
        and threshold=5, markers 0..6 are consolidated and marker 7 kept:

        - positional: start = marker 0's start (base), end = marker 6's end (base+6d+2h)
        - min/max:    start would be the out-of-order marker 3's start (base-1d) — WRONG

        If this test passes, the Phase-3 code is anchored to positional endpoints.
        """
        from agent_cascade.compression.core import _consolidate_markers

        day = 86400.0
        base = 1757000000.0

        history: List[Message] = [_make_msg(SYSTEM, 'System')]
        for i in range(8):
            first_ts = base + i * day
            last_ts = first_ts + 7200.0
            # Marker 3's header is out of order (claims a start one day BEFORE marker 0).
            if i == 3:
                first_ts = base - day
            marker = build_marker_message(f"Summary {i}", first_ts=first_ts, last_ts=last_ts, n_messages=3)
            history.append(marker)
            history.append(_make_msg(USER, f"User-{i}"))
            history.append(_make_msg('assistant', f"Asst-{i}"))

        mock_inst = MagicMock()
        mock_inst.conversation = list(history)
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst
        mock_pool.get_logger.return_value._consolidate_markers_in_jsonl.return_value = True

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

        assert mock_inst.rebuild_conversation.called
        new_history = mock_inst.rebuild_conversation.call_args[0][0]

        l2_markers = [m for m in new_history if isinstance(m, Message) and 'L2,' in str(m.content)]
        assert len(l2_markers) == 1, f"Expected 1 L2 marker, got {len(l2_markers)}"
        parsed_start, parsed_end = get_marker_time_range(l2_markers[0])
        assert parsed_start is not None and parsed_end is not None

        # Positional: start = marker 0's start (base), NOT the out-of-order marker 3's base-day.
        expected_start = base
        assert abs(parsed_start - expected_start) < 60, \
            f"L2 start {parsed_start} != first marker start {expected_start} " \
            f"(min/max semantics would give {base - day})"
        # Positional: end = marker 6's end (last consolidated).
        expected_end = base + 6 * day + 7200.0
        assert abs(parsed_end - expected_end) < 60, \
            f"L2 end {parsed_end} != last consolidated marker end {expected_end}"

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_recursion_guard_prevents_re_entry(self):
        """If consolidation is already running for an agent, second call should skip."""
        from agent_cascade.compression.core import _consolidate_markers, _consolidating_agents, _consolidation_lock

        # Manually set recursion guard
        with _consolidation_lock:
            _consolidating_agents.add('TestAgent')

        mock_inst = MagicMock()
        mock_inst.conversation = _build_history_with_markers(num_markers=8)
        mock_inst._compression_lock = threading.Lock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        # Invoke should not be called because recursion guard blocks early
        with patch(
            'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
        ) as mock_invoke:
            _consolidate_markers(mock_pool, 'TestAgent')
            mock_invoke.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_non_fatal_compressor_failure(self):
        """If consolidation agent raises RuntimeError, function returns without crashing."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=8)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.side_effect = RuntimeError('Compressor crashed')

                    # Should not raise
                    _consolidate_markers(mock_pool, 'TestAgent')

                    # Pool should not be mutated
                    mock_inst.rebuild_conversation.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_non_fatal_extraction_failure(self):
        """If all summaries fail to extract, consolidation aborts gracefully."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=8)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                # Patch extract_summary_from_marker where it's imported in core.py
                with patch(
                    'agent_cascade.compression.helpers.extract_summary_from_marker',
                    return_value=None,
                ):
                    _consolidate_markers(mock_pool, 'TestAgent')

                    # Should not proceed to LLM call or pool mutation
                    mock_inst.rebuild_conversation.assert_not_called()


# ────────────────────────────────────────────────────────────────────────────
# 5. Integration tests — Real AgentPool with mocked LLM
# ────────────────────────────────────────────────────────────────────────────


class TestConsolidationIntegration:
    """End-to-end consolidation flow using real MockAgentPool and mocked LLM."""

    @pytest.fixture(autouse=True)
    def reset_consolidation_state(self):
        """Reset the module-level recursion guard before and after each test."""
        from agent_cascade.compression.core import _consolidating_agents, _consolidation_lock
        with _consolidation_lock:
            _consolidating_agents.clear()
        yield
        with _consolidation_lock:
            _consolidating_agents.clear()

    @pytest.fixture
    def pool_with_many_markers(self):
        """Create a MockAgentPool instance with 8+ compression markers."""
        from tests.conftest import MockAgentPool, MockInstance

        history = _build_history_with_markers(num_markers=10, msgs_between=3)

        # Build the real MockAgentPool structure
        pool = MockAgentPool.__new__(MockAgentPool)
        pool.instance_name = 'TestAgent'
        inst = MockInstance(history)
        # Add attributes needed by _consolidate_markers
        inst._compression_lock = threading.Lock()
        inst.rebuild_conversation = lambda new_hist: setattr(inst, 'conversation', list(new_hist))
        pool.instances = {'TestAgent': inst}
        pool.instance_conversations = {}
        pool.instance_conversations['TestAgent'] = list(inst.conversation)

        return pool, history

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_end_to_end_consolidation_flow(self, pool_with_many_markers):
        """Trigger consolidation and verify marker count reduced, consolidated window trimmed."""
        from agent_cascade.compression.core import _consolidate_markers

        pool, original_history = pool_with_many_markers

        # Count original markers and raw messages
        original_marker_count = AgentPool.count_markers(original_history)
        assert original_marker_count >= 8

        original_raw_messages = [
            m for m in original_history if not _is_compression_marker(m)
        ]

        mock_logger = MagicMock()
        mock_logger._consolidate_markers_in_jsonl.return_value = True
        pool.get_logger = MagicMock(return_value=mock_logger)

        # Also patch get_instance to return the real instance
        pool.get_instance = lambda name: pool.instances.get(name)

        with patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
            mock_invoke.return_value = ('Fully consolidated summary of all cycles', '')

            _consolidate_markers(pool, 'TestAgent')

        # Verify consolidation was attempted
        assert mock_invoke.called

        # Get the new history from pool
        new_history = pool.get_conversation('TestAgent')

        # Marker count should be reduced (many markers -> 2: one L2 + one kept newest)
        new_marker_count = AgentPool.count_markers(new_history)
        assert new_marker_count < original_marker_count, \
            f"Markers not reduced: {original_marker_count} -> {new_marker_count}"

        # This fixture puts M0 immediately after SYS (no pre-M0 tail), so the fresh head
        # keeps only [SYS] as raw; the consolidated window is trimmed by the L2 roll-up
        # (BUG_0472 §2) — re-copying it into every new head is the growth we stop.
        new_raw_messages = [m for m in new_history if not _is_compression_marker(m)]
        assert len(new_raw_messages) == 1, \
            (f"consolidated window must be trimmed (expected 1 raw msg — SYS only, "
             f"got {len(new_raw_messages)})")

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_tail_sync_invariant(self, pool_with_many_markers):
        """After consolidation, tail past last marker has same count in pool and JSONL."""
        import tempfile

        from agent_cascade.compression.core import _consolidate_markers

        pool, original_history = pool_with_many_markers

        # Create a temp JSONL file to simulate real logger behavior
        with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
            jsonl_path = f.name
            # Write metadata line
            f.write(json.dumps({'metadata': {'instance_name': 'TestAgent'}}) + '\n')
            # Write all messages
            for msg in original_history:
                if isinstance(msg, Message):
                    f.write(json.dumps({'role': msg.role, 'content': msg.content}) + '\n')
                else:
                    f.write(json.dumps(msg) + '\n')

        try:
            mock_logger = MagicMock()
            mock_logger.log_path = jsonl_path
            mock_logger._consolidate_markers_in_jsonl.return_value = True
            pool.get_logger = MagicMock(return_value=mock_logger)
            pool.get_instance = lambda name: pool.instances.get(name)

            with patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
                mock_invoke.return_value = ('Consolidated', '')

                _consolidate_markers(pool, 'TestAgent')

            new_history = pool.get_conversation('TestAgent')

            # Find last marker in new pool history
            last_marker_idx = -1
            for i, m in enumerate(new_history):
                if _is_compression_marker(m):
                    last_marker_idx = i

            assert last_marker_idx >= 0, 'No markers found after consolidation'

            # Tail = messages after last marker
            tail_in_pool = new_history[last_marker_idx + 1:]

            # Read JSONL to verify tail matches
            jsonl_msgs = []
            with open(jsonl_path, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                        if 'metadata' not in item and 'event' not in item:
                            jsonl_msgs.append(item)
                    except json.JSONDecodeError:
                        pass

            # Find last marker in JSONL
            jsonl_last_marker_idx = -1
            for i, m in enumerate(jsonl_msgs):
                content = m.get('content', '')
                if isinstance(content, str) and content.startswith(COMPRESSION_MARKER):
                    jsonl_last_marker_idx = i

            assert jsonl_last_marker_idx >= 0, 'No markers found in JSONL'

            tail_in_jsonl = jsonl_msgs[jsonl_last_marker_idx + 1:]

            # Tail counts should match between pool and JSONL
            assert len(tail_in_pool) == len(tail_in_jsonl), \
                f"Tail mismatch: pool={len(tail_in_pool)}, jsonl={len(tail_in_jsonl)}"

        finally:
            os.unlink(jsonl_path)


class TestSettingsDrivenBehavior:
    """Test consolidation behavior with different threshold settings."""

    @pytest.fixture(autouse=True)
    def reset_consolidation_state(self):
        """Reset the module-level recursion guard before and after each test."""
        from agent_cascade.compression.core import _consolidating_agents, _consolidation_lock
        with _consolidation_lock:
            _consolidating_agents.clear()
        yield
        with _consolidation_lock:
            _consolidating_agents.clear()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_consolidation_fires_at_threshold(self):
        """With threshold=5 and exactly 5 markers, consolidation should trigger."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=5, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst
        mock_pool.get_logger.return_value._consolidate_markers_in_jsonl.return_value = True

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            # Patch threshold to 5
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

                    # Should have called the consolidation agent
                    assert mock_invoke.called

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_consolidation_skips_below_threshold(self):
        """With threshold=5 and only 4 markers, consolidation should skip."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=4, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            # Patch threshold to 5
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    _consolidate_markers(mock_pool, 'TestAgent')

                    # Should NOT have called the consolidation agent
                    mock_invoke.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_high_threshold_prevents_consolidation(self):
        """With a very high threshold, even many markers won't trigger consolidation."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=10, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            # Patch threshold to 20 (higher than our marker count)
            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 20):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    _consolidate_markers(mock_pool, 'TestAgent')

                    mock_invoke.assert_not_called()


# ────────────────────────────────────────────────────────────────────────────
# 6. compress_context consolidation trigger (core.py) — Integration
# ────────────────────────────────────────────────────────────────────────────


class TestCompressContextConsolidationTrigger:
    """Test that compress_context triggers consolidation when threshold is met."""

    @pytest.fixture(autouse=True)
    def reset_consolidation_state(self):
        from agent_cascade.compression.core import _consolidating_agents, _consolidation_lock
        with _consolidation_lock:
            _consolidating_agents.clear()
        yield
        with _consolidation_lock:
            _consolidating_agents.clear()

    @pytest.mark.blackbox_exempt('JWB: patches _consolidate_markers seam to observe compress_context trigger wiring; real run needs LLM boundary stubs')
    def test_consolidation_triggered_after_compression_when_threshold_met(self):
        """compress_context should call _consolidate_markers if post-compression marker count >= threshold."""
        from agent_cascade.compression.core import compress_context
        from tests.conftest import MockAgentPool

        # Build pool with many existing markers + fresh messages to compress after last marker
        history = _build_history_with_markers(num_markers=7, msgs_between=2)

        # Add more messages AFTER the last marker so there's active content to compress
        for i in range(5):
            history.append(_make_msg(USER, f"Post-marker user {i}"))
            history.append(_make_msg('assistant', f"Post-marker assistant {i}"))

        pool = MockAgentPool(history)

        mock_logger = MagicMock()
        mock_logger._consolidate_markers_in_jsonl.return_value = True
        pool.get_logger = MagicMock(return_value=mock_logger)

        # Create a fake compressor agent with required attributes (for token budget estimation)
        mock_comp_agent = MagicMock()
        mock_comp_agent.llm.generate_cfg = {'max_input_tokens': 128000}

        # Override get_agent to return the compressor when asked for 'Compressor'
        original_get_agent = pool.get_agent
        def patched_get_agent(name):
            if name == 'Compressor':
                return mock_comp_agent
            return original_get_agent(name)
        pool.get_agent = patched_get_agent

        # Patch invoke_compression_agent at the point where core.py uses it (module-level import)
        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Fresh compression summary', '')

            # Patch _consolidate_markers to track if it was called
            with patch('agent_cascade.compression.core._consolidate_markers') as mock_consolidate:
                result = compress_context(
                    agent_pool=pool,
                    target_agent_name='TestAgent',
                    fraction=0.5,
                    mode='auto',
                    force=True,  # Force to bypass validation
                )

                assert result.success is True

                # _consolidate_markers should have been called since we have >= 8 markers after compression
                mock_consolidate.assert_called_once()
                call_args = mock_consolidate.call_args
                assert call_args[0][1] == 'TestAgent'

    @pytest.mark.blackbox_exempt('JWB: patches _consolidate_markers seam to observe compress_context trigger wiring; real run needs LLM boundary stubs')
    def test_no_consolidation_when_dry_run(self):
        """compress_context with dry_run=True should NOT trigger consolidation."""
        from agent_cascade.compression.core import compress_context
        from tests.conftest import MockAgentPool

        # Build pool with markers + active messages to compress
        history = _build_history_with_markers(num_markers=7, msgs_between=2)

        # Add more messages AFTER the last marker so there's active content to compress
        for i in range(5):
            history.append(_make_msg(USER, f"Post-marker user {i}"))
            history.append(_make_msg('assistant', f"Post-marker assistant {i}"))

        pool = MockAgentPool(history)

        mock_logger = MagicMock()
        pool.get_logger = MagicMock(return_value=mock_logger)

        # Create a fake compressor agent with required attributes (for token budget estimation)
        mock_comp_agent = MagicMock()
        mock_comp_agent.llm.generate_cfg = {'max_input_tokens': 128000}

        # Override get_agent to return the compressor when asked for 'Compressor'
        original_get_agent = pool.get_agent
        def patched_get_agent(name):
            if name == 'Compressor':
                return mock_comp_agent
            return original_get_agent(name)
        pool.get_agent = patched_get_agent

        # Patch invoke_compression_agent at the point where core.py uses it (module-level import)
        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary', '')

            with patch('agent_cascade.compression.core._consolidate_markers') as mock_consolidate:
                result = compress_context(
                    agent_pool=pool,
                    target_agent_name='TestAgent',
                    fraction=0.5,
                    mode='auto',
                    force=True,
                    dry_run=True,
                )

                assert result.success is True
                mock_consolidate.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: patches _consolidate_markers seam to observe compress_context trigger wiring; real run needs LLM boundary stubs')
    def test_repeat_compression_uses_positional_chunk_timestamps(self):
        """Regression: on a 2nd compression the new marker's span reflects the actual chunk.

        The marker header shows the timestamp span of the compressed chunk itself — start is
        the ts of the first message in target_messages, end is the ts of the last message.
        No inheritance from the previous marker's .ts (its creation time), which can be later
        than the messages being compressed and cause inverted spans like 11:33 → 11:16.

        This test asserts the 2nd marker's start/end match the first/last message of the new
        batch (~base+100h), NOT marker1's creation-time ts or its header text (base+10h).
        """
        from agent_cascade.compression.core import compress_context
        from tests.conftest import MockAgentPool

        hour = 3600.0
        base = 1757000000.0  # arbitrary fixed unix ts; local-time rendering is consistent

        def _msg_with_ts(role: str, text: str, ts: float) -> Message:
            m = _make_msg(role, text)
            m.ts = ts
            return m

        # Initial history: SYSTEM + U0 (kept as initial prompt) + 8 timestamped messages.
        history: List[Message] = [
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'Initial user prompt'),
        ]
        for i in range(8):
            role = USER if i % 2 == 0 else 'assistant'
            history.append(_msg_with_ts(role, f"Msg {i}", base + (10 + i) * hour))

        pool = MockAgentPool(history)
        mock_logger = MagicMock()
        pool.get_logger = MagicMock(return_value=mock_logger)

        # NOTE: no api_router on the mock, so compress_context's token-budget branch is
        # skipped (available_for_messages stays None). Payloads are tiny; that path is
        # covered separately in test_compression_marker_timestamps.py.

        # ── Compression 1 ── (no existing marker → latest_summary_idx == -1)
        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('First compression summary', '')
            with patch('agent_cascade.compression.core._consolidate_markers'):
                result1 = compress_context(
                    agent_pool=pool, target_agent_name='TestAgent',
                    fraction=0.5, mode='auto', force=True,
                )
        assert result1.success is True
        marker1 = result1.marker_message
        start1, end1 = get_marker_time_range(marker1)
        assert start1 is not None and end1 is not None, '1st marker must have a parseable range'

        # Add fresh messages with NEWER timestamps after the 1st marker.
        conv = pool.get_conversation('TestAgent')
        for i in range(8):
            role = USER if i % 2 == 0 else 'assistant'
            conv.append(_msg_with_ts(role, f"New msg {i}", base + (100 + i) * hour))
        pool.instance_conversations['TestAgent'] = conv

        # ── Compression 2 ── (existing marker present → latest_summary_idx != -1)
        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Second compression summary', '')
            with patch('agent_cascade.compression.core._consolidate_markers'):
                result2 = compress_context(
                    agent_pool=pool, target_agent_name='TestAgent',
                    fraction=0.5, mode='auto', force=True,
                )
        assert result2.success is True
        marker2 = result2.marker_message
        start2, end2 = get_marker_time_range(marker2)
        assert start2 is not None and end2 is not None, '2nd marker must have a parseable range'

        # Positional span: the 2nd marker's start/end must reflect the actual compressed chunk,
        # NOT inherit from marker1's creation-time .ts or its header text (base+10h).
        # After comp1, active set = [Msg 4..7 (tail), New msg 0..7] = 12 messages with ts
        # base+{14..17}h then base+{100..107}h. The discard count is TOKEN-based
        # (compute_discard_count), NOT int(len*fraction), so index the expected span by the
        # ACTUAL discarded count (result2.messages_discarded) rather than hardcoding it.
        active_ts = [base + (14 + i) * hour for i in range(4)] + [base + (100 + i) * hour for i in range(8)]
        n_discard = result2.messages_discarded
        assert 1 <= n_discard < len(active_ts), f"discard count {n_discard} out of range for 12-msg active set"
        expected_start = active_ts[0]
        expected_end = active_ts[n_discard - 1]
        assert abs(start2 - expected_start) < 60, \
            f"2nd marker start {start2} should be first discarded msg (~{expected_start}), " \
            f"not inherited from marker1"
        assert abs(end2 - expected_end) < 60, \
            f"2nd marker end {end2} should be last discarded msg (~{expected_end})"

        # Sanity: the span is NOT marker1's header text (base+10h) — proves inheritance was
        # removed and the chunk's own timestamps are used.
        assert abs(start2 - start1) > 60, \
            f"2nd marker start {start2} matches marker1's header {start1} — " \
            f"positional span not in effect"


# ────────────────────────────────────────────────────────────────────────────
# 7. Production is_compression_marker tests (helpers.py) — BLOCKER #1
# ────────────────────────────────────────────────────────────────────────────


class TestProductionIsCompressionMarker:
    """Direct tests for the production is_compression_marker from helpers.py.

    These exercise the real function (which imports COMPRESSION_MARKER from
    agent_cascade.prompts.dna) to guard against import regressions and to verify
    detection behavior on Message objects, dicts, and edge cases.
    """

    def test_import_works_or_fails_consistently(self):
        """The production function must be importable and callable."""
        try:
            from agent_cascade.compression.helpers import is_compression_marker
            assert callable(is_compression_marker)
        except ImportError as e:
            pytest.fail(
                f"Production is_compression_marker failed to import: {e}. "
                f"It should import COMPRESSION_MARKER from agent_cascade.prompts.dna."
            )

    def test_valid_marker_message_object(self):
        """A Message object with proper prefix and tags is detected as a marker."""
        from agent_cascade.compression.helpers import is_compression_marker
        msg = _make_marker('Test summary')
        assert is_compression_marker(msg) is True

    def test_valid_marker_dict_format(self):
        """A dict with proper structure is recognized as a marker."""
        from agent_cascade.compression.helpers import is_compression_marker
        content = COMPRESSION_BASELINE_TEMPLATE.format(header='test', summary='s')
        msg = {'role': USER, 'content': content}
        assert is_compression_marker(msg) is True

    def test_non_marker_user_message(self):
        """Regular user message without tags is not a marker."""
        from agent_cascade.compression.helpers import is_compression_marker
        msg = _make_msg(USER, 'Hello world')
        assert is_compression_marker(msg) is False

    def test_user_message_starts_with_prefix_but_no_tags(self):
        """User message starting with marker prefix but no context_summary tags — not a marker."""
        from agent_cascade.compression.helpers import is_compression_marker
        msg = _make_msg(USER, f"{COMPRESSION_MARKER} this has no tags")
        assert is_compression_marker(msg) is False

    def test_wrong_role_system(self):
        """System message with marker-like content is not a marker."""
        from agent_cascade.compression.helpers import is_compression_marker
        content = COMPRESSION_BASELINE_TEMPLATE.format(header='test', summary='s')
        msg = _make_msg(SYSTEM, content)
        assert is_compression_marker(msg) is False

    def test_wrong_role_assistant(self):
        """Assistant message with marker-like content is not a marker."""
        from agent_cascade.compression.helpers import is_compression_marker
        content = COMPRESSION_BASELINE_TEMPLATE.format(header='test', summary='s')
        msg = _make_msg('assistant', content)
        assert is_compression_marker(msg) is False

    def test_empty_content(self):
        """Empty content message is not a marker."""
        from agent_cascade.compression.helpers import is_compression_marker
        msg = _make_msg(USER, '')
        assert is_compression_marker(msg) is False

    def test_none_content(self):
        """None content should not crash and should return False."""
        from agent_cascade.compression.helpers import is_compression_marker
        msg = {'role': USER, 'content': None}
        assert is_compression_marker(msg) is False

    def test_missing_role_field(self):
        """Message without role field is not a marker."""
        from agent_cascade.compression.helpers import is_compression_marker
        content = COMPRESSION_BASELINE_TEMPLATE.format(header='test', summary='s')
        msg = {'content': content}  # no role
        assert is_compression_marker(msg) is False

    def test_consolidation_marker_is_valid(self):
        """A consolidation marker built by build_consolidation_marker_message is detected."""
        from agent_cascade.compression.helpers import is_compression_marker
        msg = build_consolidation_marker_message('Consolidated')
        assert is_compression_marker(msg) is True


# ────────────────────────────────────────────────────────────────────────────
# 8. _consolidate_markers failure modes and edge cases — BLOCKERS + MAJOR
# ────────────────────────────────────────────────────────────────────────────


class TestConsolidateMarkersFailureModes:
    """Tests for failure paths in _consolidate_markers() identified by reviewer."""

    @pytest.fixture(autouse=True)
    def reset_consolidation_state(self):
        from agent_cascade.compression.core import _consolidating_agents, _consolidation_lock
        with _consolidation_lock:
            _consolidating_agents.clear()
        yield
        with _consolidation_lock:
            _consolidating_agents.clear()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_instance_not_found_returns_gracefully(self):
        """BLOCKER #2: When get_instance returns None, consolidation exits with warning."""
        from agent_cascade.compression.core import _consolidate_markers

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = None

        with patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
            # Should not crash, should exit early
            _consolidate_markers(mock_pool, 'NonExistentAgent')
            mock_invoke.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_empty_consolidation_result_no_pool_mutation(self):
        """MAJOR #4: When invoke_consolidation_agent returns empty/whitespace, no mutation occurs."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=8, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    # Return empty string
                    mock_invoke.return_value = ('', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

                    # Pool should not be mutated
                    mock_inst.rebuild_conversation.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_whitespace_only_consolidation_result_no_mutation(self):
        """MAJOR #4 variant: Whitespace-only result also aborts."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=8, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    # Return whitespace only
                    mock_invoke.return_value = ('   \n\n   ', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

                    mock_inst.rebuild_conversation.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_rebuild_conversation_exception_handled_gracefully(self):
        """MAJOR #5: When rebuild_conversation raises, consolidation returns without crashing."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=8, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.conversation = history
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock(side_effect=RuntimeError('Pool corruption'))

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated summary', '')

                    # Should not raise — exception is caught internally
                    _consolidate_markers(mock_pool, 'TestAgent')

                    # rebuild was attempted
                    assert mock_inst.rebuild_conversation.called

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_phase3_defensive_recheck_aborts_on_marker_count_drop(self):
        """MAJOR #6: When markers are removed during LLM call (concurrent compression), abort."""
        from agent_cascade.compression.core import _consolidate_markers

        # Start with enough markers to trigger consolidation
        history_with_many = _build_history_with_markers(num_markers=10, msgs_between=2)
        # After concurrent compression, only 3 markers remain (below threshold=5)
        history_after_concurrent = _build_history_with_markers(num_markers=3, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.rebuild_conversation = MagicMock()

        # Use a wrapper object that returns different values based on lock acquisition count.
        class DynamicConversation:
            """List-like wrapper that changes content after first lock release."""
            def __init__(self, initial, final, lock_counter):
                self._initial = list(initial)
                self._final = list(final)
                self._lock_counter = lock_counter

            def __iter__(self):
                # After Phase 1 completes (lock acquired twice), return the reduced history
                if self._lock_counter[0] >= 2:
                    return iter(self._final)
                return iter(self._initial)

        lock_acquisitions = [0]
        mock_lock = MagicMock()
        mock_lock.__enter__ = lambda self: (lock_acquisitions.__setitem__(0, lock_acquisitions[0] + 1), None)[1]
        mock_inst._compression_lock = mock_lock

        dynamic_conv = DynamicConversation(history_with_many, history_after_concurrent, lock_acquisitions)
        mock_inst.conversation = dynamic_conv

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

                    # LLM was called (Phase 2 ran) but pool mutation should NOT happen
                    assert mock_invoke.called
                    mock_inst.rebuild_conversation.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_logger_sync_failure_does_not_corrupt_pool(self):
        """MAJOR #7: When _consolidate_markers_in_jsonl returns False, pool state remains correct."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=8, msgs_between=2)
        len(history)

        mock_inst = MagicMock()
        mock_inst.conversation = list(history)
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst
        # Logger returns False indicating sync failure
        mock_logger = MagicMock()
        mock_logger._consolidate_markers_in_jsonl.return_value = False
        mock_pool.get_logger.return_value = mock_logger

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated', '')

                    _consolidate_markers(mock_pool, 'TestAgent')

                    # Pool mutation still happened (rebuild was called)
                    assert mock_inst.rebuild_conversation.called
                    # Logger sync failure is non-fatal — function completes normally

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_logger_sync_exception_does_not_crash(self):
        """MAJOR #7 variant: When _consolidate_markers_in_jsonl raises, no crash."""
        from agent_cascade.compression.core import _consolidate_markers

        history = _build_history_with_markers(num_markers=8, msgs_between=2)

        mock_inst = MagicMock()
        mock_inst.conversation = list(history)
        mock_inst._compression_lock = threading.Lock()
        mock_inst.rebuild_conversation = MagicMock()

        mock_pool = MagicMock()
        mock_pool.get_instance.return_value = mock_inst
        # Logger raises exception during sync
        mock_logger = MagicMock()
        mock_logger._consolidate_markers_in_jsonl.side_effect = IOError('Disk full')
        mock_pool.get_logger.return_value = mock_logger

        with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
            MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
                i for i, m in enumerate(h) if _is_compression_marker(m)
            ]

            with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
                with patch(
                    'agent_cascade.compression.agent_invoker.invoke_consolidation_agent'
                ) as mock_invoke:
                    mock_invoke.return_value = ('Consolidated', '')

                    # Should not raise — logger failure is non-fatal
                    _consolidate_markers(mock_pool, 'TestAgent')

                    assert mock_inst.rebuild_conversation.called


# ────────────────────────────────────────────────────────────────────────────
# 8b. BUG_0633 — L2 consolidation bounded retry + char-based oversized guard
# ────────────────────────────────────────────────────────────────────────────


@contextmanager
def _consolidation_mock_env(num_markers: int = 8):
    """Shared harness for _consolidate_markers unit tests (BUG_0633).

    Yields (mock_pool, mock_inst) with AgentPool's marker finder and the count threshold
    patched so consolidation always proceeds past the Phase-1 gate. The caller patches
    invoke_consolidation_agent inside the returned context. The data-integrity reviewer gate
    is left to the caller (retry-success tests disable it so invoke call-counts stay
    attributable to the Phase-2 retry loop alone)."""
    history = _build_history_with_markers(num_markers=num_markers, msgs_between=2)
    mock_inst = MagicMock()
    mock_inst.conversation = history
    mock_inst._compression_lock = threading.Lock()
    mock_inst.rebuild_conversation = MagicMock()

    mock_pool = MagicMock()
    mock_pool.get_instance.return_value = mock_inst

    with patch('agent_cascade.agent_pool.AgentPool') as MockAgentPoolClass:
        MockAgentPoolClass.find_all_marker_indices.side_effect = lambda h: [
            i for i, m in enumerate(h) if _is_compression_marker(m)
        ]
        with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 5):
            yield mock_pool, mock_inst


class TestConsolidationBoundedRetry:
    """BUG_0633: Phase-2 consolidation retries a failed/empty summary up to
    CONSOLIDATION_MAX_RETRIES extra times; the no-retry path stays byte-identical. BUG_0640
    removed the oversized-input veto, so a pile over the per-call budget now rolls up instead of
    being skipped. All outcomes remain non-fatal (markers stay on failure)."""

    @pytest.fixture(autouse=True)
    def reset_consolidation_state(self):
        from agent_cascade.compression.core import _consolidating_agents, _consolidation_lock
        with _consolidation_lock:
            _consolidating_agents.clear()
        yield
        with _consolidation_lock:
            _consolidating_agents.clear()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_missing_end_marker_then_success(self):
        """1. First attempt raises a missing-end-marker RuntimeError, second succeeds.

        The roll-up must be committed (pool mutated) and the function return True. Pin
        CONSOLIDATION_MAX_RETRIES=2 so the attempt count is env-independent."""
        from agent_cascade.compression.core import _consolidate_markers

        with _consolidation_mock_env() as (mock_pool, mock_inst):
            with patch('agent_cascade.compression.core.CONSOLIDATION_MAX_RETRIES', 2), \
                 patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', False), \
                 patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
                mock_invoke.side_effect = [
                    RuntimeError('Consolidation failed: output missing JSON summary block'),
                    ('Consolidated summary', 'caption'),
                ]
                result = _consolidate_markers(mock_pool, 'TestAgent')

                assert result is True, 'retry-then-success must commit the L2 roll-up'
                assert mock_invoke.call_count == 2, 'failed attempt 1 then success on attempt 2'
                mock_inst.rebuild_conversation.assert_called_once()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_all_retries_exhausted_returns_false(self):
        """2. Every attempt raises → return False, no exception propagates, pool untouched."""
        from agent_cascade.compression.core import _consolidate_markers

        err = RuntimeError('Consolidation failed: output missing JSON summary block')
        with _consolidation_mock_env() as (mock_pool, mock_inst):
            with patch('agent_cascade.compression.core.CONSOLIDATION_MAX_RETRIES', 2), \
                 patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
                mock_invoke.side_effect = [err, err, err]
                # Must NOT raise out of _consolidate_markers.
                result = _consolidate_markers(mock_pool, 'TestAgent')

                assert result is False, 'exhausted retries are non-fatal → False'
                assert mock_invoke.call_count == 3, '1 initial + 2 retries (CONSOLIDATION_MAX_RETRIES=2)'
                mock_inst.rebuild_conversation.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_byte_identical_no_retry_path_and_warm_lifecycle(self):
        """3. Attempt 0 uses the acquired warm session with NO preserve_items; a retry uses
        warm_session=None (fresh spawn) and the tightening end-marker preserve_items."""
        from agent_cascade.compression.core import _consolidate_markers

        fake_session = MagicMock(name='warm_session')
        with _consolidation_mock_env() as (mock_pool, mock_inst):
            with patch('agent_cascade.compression.core.CONSOLIDATION_MAX_RETRIES', 2), \
                 patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', False), \
                 patch('agent_cascade.compressor_reuse.acquire_warm_consolidation',
                       return_value=fake_session), \
                 patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
                mock_invoke.side_effect = [
                    RuntimeError('Consolidation failed: output missing JSON summary block'),
                    ('Consolidated summary', 'caption'),
                ]
                result = _consolidate_markers(mock_pool, 'TestAgent')

                assert result is True
                first, second = mock_invoke.call_args_list[0], mock_invoke.call_args_list[1]
                # Attempt 0: byte-identical (no preserve_items) + reuse the warm session.
                assert first.kwargs['preserve_items'] is None
                assert first.kwargs['warm_session'] is fake_session
                # Retry: fresh spawn (warm_session dropped); JSON-only — no marker
                # preserve item (BUG_0739).
                assert second.kwargs['preserve_items'] is None
                assert second.kwargs['warm_session'] is None
                # Warm claim released exactly once by the outer finally (no leak).
                fake_session.release.assert_called_once()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_empty_summary_then_success(self):
        """5. First attempt returns an empty/whitespace summary, second returns a real
        summary → success (the empty check is retryable, not an immediate abort)."""
        from agent_cascade.compression.core import _consolidate_markers

        with _consolidation_mock_env() as (mock_pool, mock_inst):
            with patch('agent_cascade.compression.core.CONSOLIDATION_MAX_RETRIES', 2), \
                 patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', False), \
                 patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
                mock_invoke.side_effect = [('   \n  ', ''), ('Consolidated summary', 'caption')]
                result = _consolidate_markers(mock_pool, 'TestAgent')

                assert result is True, 'empty first attempt recovers on the retry'
                assert mock_invoke.call_count == 2
                mock_inst.rebuild_conversation.assert_called_once()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_retry_win_does_not_refine_stale_warm_session(self):
        """BUG_0633 regression guard: when a retry (fresh spawn) wins, the Phase-2.5 gate must
        NOT be handed the outer warm session — its last generation is the rejected attempt-0
        context, so refining it would corrupt the LOSS correction. The warm-win control (gate
        DOES receive the session when attempt 0 succeeds) is covered by
        test_compressor_instance_reuse::test_pass_path_releases."""
        from agent_cascade.compression.core import _consolidate_markers

        fake_session = MagicMock(name='warm_session')
        with _consolidation_mock_env() as (mock_pool, mock_inst):
            with patch('agent_cascade.compression.core.CONSOLIDATION_MAX_RETRIES', 2), \
                 patch('agent_cascade.compressor_reuse.acquire_warm_consolidation',
                       return_value=fake_session), \
                 patch('agent_cascade.compression.core._validate_and_reconsolidate',
                       return_value=('Consolidated summary', 'caption')) as mock_gate, \
                 patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
                mock_invoke.side_effect = [
                    RuntimeError('Consolidation failed: output missing JSON summary block'),
                    ('Consolidated summary', 'caption'),
                ]
                result = _consolidate_markers(mock_pool, 'TestAgent')

                assert result is True
                assert mock_gate.call_count == 1, 'roll-up reached Phase 2.5'
                # A retry won via a fresh spawn → the stale warm session is not passed to refine.
                assert mock_gate.call_args.kwargs['warm_session'] is None
                # The acquired warm claim is still released exactly once by the finally.
                fake_session.release.assert_called_once()


# ────────────────────────────────────────────────────────────────────────────
# 9. Minor fixes — brittle assertion in existing test
# ────────────────────────────────────────────────────────────────────────────


class TestFindAllMarkerIndicesFixed:
    """Minor #8: Fixed version of the brittle index assertion."""

    def test_multiple_markers_ordered_chronologically_behavior_based(self):
        """Markers are returned in ascending chronological order (behavior-based check)."""
        history = []
        expected_indices = []
        for i in range(5):
            history.append(_make_msg(USER, f"Msg {i}"))
            if i % 2 == 0:
                history.append(_make_marker(f"Summary {i}"))
                expected_indices.append(len(history) - 1)

        indices = AgentPool.find_all_marker_indices(history)

        # Behavior-based assertions instead of brittle hardcoded indices:
        assert len(indices) == len(expected_indices), \
            f"Expected {len(expected_indices)} marker indices, got {len(indices)}"
        assert indices == sorted(indices), 'Indices should be in ascending (chronological) order'
        assert all(isinstance(idx, int) and 0 <= idx < len(history) for idx in indices), \
            'All indices should be valid positions within the history'
        # Verify each returned index actually points to a marker
        for idx in indices:
            assert _is_compression_marker(history[idx]), \
                f"Index {idx} does not point to a compression marker"


# ────────────────────────────────────────────────────────────────────────────
# 10. Regression — consolidation JSONL sync (core.py get_logger keying)
# ────────────────────────────────────────────────────────────────────────────


class TestConsolidationJsonlSyncRegression:
    """End-to-end regression test for the consolidation JSONL sync bug.

    The bug: ``_consolidate_markers`` called ``agent_pool.get_logger(name, None)``,
    which created a NEW empty logger (keyed by ``(name, '')``) instead of retrieving
    the existing one keyed by ``(name, agent_class)``. The real JSONL file for the
    agent was therefore never updated; consolidation only mutated the in-memory pool.

    This test uses the REAL ``AgentInstanceLogger._consolidate_markers_in_jsonl``
    (NOT mocked) against a REAL log directory and verifies BOTH:
      1. the agent pool's conversation history is rebuilt correctly, and
      2. the ACTUAL JSONL file on disk (keyed by ``(instance_name, agent_class)``)
         is surgically updated — intermediate markers removed, L2 marker inserted,
         raw messages preserved — instead of a new/wrong empty file being created.

    If the fix at core.py:214 is reverted to ``get_logger(name, None)``, this test
    fails because consolidation writes to a different (empty) logger/file and the
    real agent's JSONL is left untouched.
    """

    AGENT_NAME = 'TestAgent'
    AGENT_CLASS = 'coder'

    @pytest.fixture(autouse=True)
    def reset_consolidation_state(self):
        """Reset the module-level recursion guard before and after each test."""
        from agent_cascade.compression.core import _consolidating_agents, _consolidation_lock
        with _consolidation_lock:
            _consolidating_agents.clear()
        yield
        with _consolidation_lock:
            _consolidating_agents.clear()

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_consolidation_updates_real_jsonl_file(self, tmp_path, monkeypatch):
        """Consolidation must update the pool AND the real JSONL file for the agent.

        Legacy-path test: the in-place JSONL sync only runs on the flag-OFF path;
        the ON path rotates to a sealed chapter instead (BUG_0472 P2–P6).
        """
        monkeypatch.setattr('agent_cascade.settings.LOG_CHAPTERS_ENABLED', False)
        from agent_cascade.compression.core import _consolidate_markers
        from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger

        # ── Build a history with 8 compression markers (>= threshold of 8) ──
        history = _build_history_with_markers(num_markers=8, msgs_between=2)
        original_marker_count = AgentPool.count_markers(history)
        assert original_marker_count == 8

        # Raw (non-marker) messages that must survive consolidation.
        raw_contents = [
            str(getattr(m, 'content', m.get('content', '')))
            for m in history if not _is_compression_marker(m)
        ]
        assert len(raw_contents) > 0

        # ── Real logger with a real JSONL file under tmp_path ──
        log_dir = str(tmp_path / 'logs')
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"{self.AGENT_CLASS}_{self.AGENT_NAME}.jsonl")

        logger_inst = AgentInstanceLogger(
            agent_class=self.AGENT_CLASS,
            instance_name=self.AGENT_NAME,
            log_dir=log_dir,
            log_path=log_path,
        )
        # Pre-populate the JSONL with the full history (as real logging would have).
        for msg in history:
            logger_inst.log_message(msg)

        def _read_jsonl_msgs(path):
            """Return message dicts from a JSONL file (skip metadata/event lines)."""
            msgs = []
            if not os.path.exists(path):
                return msgs
            with open(path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and 'metadata' not in item and 'event' not in item:
                        msgs.append(item)
            return msgs

        # Sanity: the real file now holds all messages including every marker.
        pre_msgs = _read_jsonl_msgs(log_path)
        pre_marker_count = sum(
            1 for m in pre_msgs
            if isinstance(m.get('content', ''), str) and m['content'].startswith(COMPRESSION_MARKER)
        )
        assert pre_marker_count == original_marker_count, \
            f"Setup: expected {original_marker_count} markers in JSONL, got {pre_marker_count}"

        # ── Minimal pool wiring around the REAL logger ──
        inst = MagicMock()
        inst.conversation = list(history)
        inst._compression_lock = threading.Lock()
        inst.agent_class = self.AGENT_CLASS
        inst.rebuild_conversation = lambda new_hist: setattr(inst, 'conversation', list(new_hist))

        # A SECOND, empty logger for the (name, '') key — exactly what the real
        # LoggerManager creates when get_logger is called with agent_class=None.
        # It points at a DIFFERENT file so we can prove consolidation did NOT write
        # to the agent's real log.
        stray_log_path = os.path.join(log_dir, f"stray_{self.AGENT_NAME}.jsonl")
        stray_logger = AgentInstanceLogger(
            agent_class=None,
            instance_name=self.AGENT_NAME,
            log_dir=log_dir,
            log_path=stray_log_path,
        )

        # Reproduce the real LoggerManager keying: (instance_name, normalized class)
        # → logger. The fixed code passes target_inst.agent_class and lands on the
        # real logger; a regression passing None lands on the empty stray logger.
        def _fake_get_logger(instance_name, agent_class):
            if instance_name != self.AGENT_NAME:
                raise AssertionError(f"Unexpected get_logger name: {instance_name!r}")
            normalized = (agent_class or '').strip().lower()
            return logger_inst if normalized == self.AGENT_CLASS else stray_logger

        pool = MagicMock()
        pool.get_instance.return_value = inst
        pool.get_logger.side_effect = _fake_get_logger

        # Pin the threshold explicitly so the test doesn't depend on the default.
        with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 8), \
             patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
            mock_invoke.return_value = ('REGRESSION-CONSOLIDATED-SUMMARY', '')
            _consolidate_markers(pool, self.AGENT_NAME)

        # Consolidation actually ran (LLM was invoked).
        assert mock_invoke.called, 'Consolidation LLM was not invoked — test setup broken'

        # ── 1. Pool state: rebuilt with L2 marker + recent messages (not full history) ──
        new_history = list(inst.conversation)
        assert len(new_history) < len(history), \
            f"Pool history should shrink after consolidation ({len(history)} → {len(new_history)})"

        # Exactly 2 markers remain: the new L2 marker + the kept newest marker.
        new_marker_indices = AgentPool.find_all_marker_indices(new_history)
        assert len(new_marker_indices) == 2, \
            f"Expected exactly 2 markers after consolidation, got {len(new_marker_indices)}"

        # The first remaining marker is the L2 consolidated marker (references the count).
        l2_msg = new_history[new_marker_indices[0]]
        assert 'L2' in str(l2_msg.content), \
            f"First marker should be the L2 consolidation marker, got: {str(l2_msg.content)[:80]}"

        # This fixture puts M0 immediately after SYS (no pre-M0 tail), so the fresh head
        # keeps only [SYS] as raw; the consolidated window is trimmed by the L2 roll-up
        # (BUG_0472 §2) — even on the flag-OFF in-place path, the shared consolidation
        # trims the window, so the raw tail is no longer re-copied whole.
        new_raw_contents = [
            str(getattr(m, 'content', m.get('content', '')))
            for m in new_history if not _is_compression_marker(m)
        ]
        assert len(new_raw_contents) == 1, \
            (f"consolidated window must be trimmed (expected 1 raw msg — SYS only, "
             f"got {len(new_raw_contents)})")

        # ── 2. JSONL file on disk: surgically updated, NOT a new/wrong file ──
        # Exactly one JSONL file exists in the log dir (no stray empty file created).
        jsonl_files = [f for f in os.listdir(log_dir) if f.endswith('.jsonl')]
        assert len(jsonl_files) == 1, \
            f"Expected exactly 1 JSONL file, got {jsonl_files} — a new/wrong file was created"
        assert jsonl_files[0] == os.path.basename(log_path), \
            f"The updated file must be the agent's real log file, got {jsonl_files[0]}"

        post_msgs = _read_jsonl_msgs(log_path)

        # Marker count dropped: 8 → 2 (L2 + kept newest).
        post_marker_count = sum(
            1 for m in post_msgs
            if isinstance(m.get('content', ''), str) and m['content'].startswith(COMPRESSION_MARKER)
        )
        assert post_marker_count == 2, \
            f"JSONL should have 2 markers after consolidation (was {pre_marker_count}), got {post_marker_count}"

        # The new L2 marker is present in the file.
        l2_in_file = any(
            isinstance(m.get('content', ''), str) and 'REGRESSION-CONSOLIDATED-SUMMARY' in m['content']
            for m in post_msgs
        )
        assert l2_in_file, 'The new L2 consolidated marker is missing from the JSONL file'

        # Raw messages preserved in the file.
        file_raw_contents = [
            str(m.get('content', ''))
            for m in post_msgs
            if not (isinstance(m.get('content', ''), str) and m['content'].startswith(COMPRESSION_MARKER))
        ]
        assert file_raw_contents == raw_contents, \
            'JSONL must preserve all raw messages during consolidation'

        # The file is NOT a fresh empty file — it still holds the full retained history.
        assert len(post_msgs) > 0, 'The JSONL file was emptied (wrong logger targeted)'

    @pytest.mark.blackbox_exempt('JWB: drives _consolidate_markers directly; only public caller is LLM-boundary compress_context')
    def test_consolidation_when_newest_marker_not_in_jsonl(self, tmp_path, monkeypatch):
        """Regression: newest L1 marker not yet in JSONL at consolidation time.

        In production, consolidation runs BEFORE reset_history writes the newest
        marker to the file. The JSONL has M0..M6 but NOT M7. The pool state has
        L2 + M7. The function must NOT keep M6 (the last marker in the file) —
        it should consolidate ALL file markers into L2, leaving only L2 in the
        file. M7 will be added later by reset_history.

        If this test fails (2 markers in JSONL after consolidation — L2 + a kept M6),
        the bug is: last_marker_idx was determined from the file instead of pool state.

        Legacy-path test: the in-place JSONL sync only runs on the flag-OFF path;
        the ON path rotates to a sealed chapter instead (BUG_0472 P2–P6).
        """
        monkeypatch.setattr('agent_cascade.settings.LOG_CHAPTERS_ENABLED', False)
        from agent_cascade.compression.core import _consolidate_markers
        from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger

        # ── Build a history with 8 compression markers (>= threshold of 8) ──
        history = _build_history_with_markers(num_markers=8, msgs_between=2)
        original_marker_count = AgentPool.count_markers(history)
        assert original_marker_count == 8

        # Locate the newest marker (M7) and the one before it (M6). The JSONL is
        # pre-populated with everything up to and including M6, but NOT M7 — this
        # mirrors production where reset_history(rewrite=True) writes M7 only AFTER
        # consolidation has already run.
        all_marker_indices = AgentPool.find_all_marker_indices(history)
        assert len(all_marker_indices) == original_marker_count
        m6_idx = all_marker_indices[-2]   # second-newest marker (M6)
        all_marker_indices[-1]   # newest marker (M7), NOT yet in the file

        # Messages that will be written to the JSONL: SYSTEM + M0..M6 + their raw
        # segments, but excluding M7 and any messages after it.
        jsonl_msgs = history[: m6_idx + 1]
        # Sanity: the newest marker must NOT be in the pre-populated JSONL slice.
        jsonl_marker_count = sum(1 for m in jsonl_msgs if _is_compression_marker(m))
        assert jsonl_marker_count == original_marker_count - 1, \
            f"Setup: expected {original_marker_count - 1} markers in JSONL slice, got {jsonl_marker_count}"

        # Raw (non-marker) messages that must survive consolidation. These are the raw
        # segments from M0..M6 only — M7's trailing segment is not in the file yet and
        # will be appended later by reset_history, so it is NOT expected here.
        raw_contents = [
            str(getattr(m, 'content', m.get('content', '')))
            for m in jsonl_msgs if not _is_compression_marker(m)
        ]
        assert len(raw_contents) > 0

        # ── Real logger with a real JSONL file under tmp_path ──
        log_dir = str(tmp_path / 'logs')
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"{self.AGENT_CLASS}_{self.AGENT_NAME}.jsonl")

        logger_inst = AgentInstanceLogger(
            agent_class=self.AGENT_CLASS,
            instance_name=self.AGENT_NAME,
            log_dir=log_dir,
            log_path=log_path,
        )
        # Pre-populate the JSONL with ONLY M0..M6 + their raw segments (NOT M7).
        for msg in jsonl_msgs:
            logger_inst.log_message(msg)

        def _read_jsonl_msgs(path):
            """Return message dicts from a JSONL file (skip metadata/event lines)."""
            msgs = []
            if not os.path.exists(path):
                return msgs
            with open(path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and 'metadata' not in item and 'event' not in item:
                        msgs.append(item)
            return msgs

        # Sanity: the real file holds M0..M6 but NOT the newest marker (M7).
        pre_msgs = _read_jsonl_msgs(log_path)
        pre_marker_count = sum(
            1 for m in pre_msgs
            if isinstance(m.get('content', ''), str) and m['content'].startswith(COMPRESSION_MARKER)
        )
        assert pre_marker_count == original_marker_count - 1, \
            f"Setup: expected {original_marker_count - 1} markers in JSONL (no M7), got {pre_marker_count}"

        # ── Minimal pool wiring around the REAL logger ──
        inst = MagicMock()
        inst.conversation = list(history)  # FULL history: all 8 markers in the pool
        inst._compression_lock = threading.Lock()
        inst.agent_class = self.AGENT_CLASS
        inst.rebuild_conversation = lambda new_hist: setattr(inst, 'conversation', list(new_hist))

        # A SECOND, empty logger for the (name, '') key — exactly what the real
        # LoggerManager creates when get_logger is called with agent_class=None.
        stray_log_path = os.path.join(log_dir, f"stray_{self.AGENT_NAME}.jsonl")
        stray_logger = AgentInstanceLogger(
            agent_class=None,
            instance_name=self.AGENT_NAME,
            log_dir=log_dir,
            log_path=stray_log_path,
        )

        # Reproduce the real LoggerManager keying: (instance_name, normalized class)
        # → logger. The fixed code passes target_inst.agent_class and lands on the
        # real logger; a regression passing None lands on the empty stray logger.
        def _fake_get_logger(instance_name, agent_class):
            if instance_name != self.AGENT_NAME:
                raise AssertionError(f"Unexpected get_logger name: {instance_name!r}")
            normalized = (agent_class or '').strip().lower()
            return logger_inst if normalized == self.AGENT_CLASS else stray_logger

        pool = MagicMock()
        pool.get_instance.return_value = inst
        pool.get_logger.side_effect = _fake_get_logger

        # Pin the threshold explicitly so the test doesn't depend on the default.
        with patch('agent_cascade.settings.COMPRESSION_CONSOLIDATION_THRESHOLD', 8), \
             patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent') as mock_invoke:
            mock_invoke.return_value = ('TIMING-CONSOLIDATED-SUMMARY', '')
            _consolidate_markers(pool, self.AGENT_NAME)

        # Consolidation actually ran (LLM was invoked).
        assert mock_invoke.called, 'Consolidation LLM was not invoked — test setup broken'

        # ── 1. Pool state: rebuilt with L2 marker + kept newest marker (M7) ──
        new_history = list(inst.conversation)
        assert len(new_history) < len(history), \
            f"Pool history should shrink after consolidation ({len(history)} → {len(new_history)})"

        # Exactly 2 markers remain in the pool: the new L2 marker + the kept newest (M7).
        new_marker_indices = AgentPool.find_all_marker_indices(new_history)
        assert len(new_marker_indices) == 2, \
            f"Expected exactly 2 markers in pool after consolidation, got {len(new_marker_indices)}"

        # The first remaining marker is the L2 consolidated marker.
        l2_msg = new_history[new_marker_indices[0]]
        assert 'L2' in str(l2_msg.content), \
            f"First pool marker should be the L2 consolidation marker, got: {str(l2_msg.content)[:80]}"

        # ── 2. JSONL file on disk: ALL file markers consolidated into L2 ──
        # Exactly one JSONL file exists in the log dir (no stray empty file created).
        jsonl_files = [f for f in os.listdir(log_dir) if f.endswith('.jsonl')]
        assert len(jsonl_files) == 1, \
            f"Expected exactly 1 JSONL file, got {jsonl_files} — a new/wrong file was created"
        assert jsonl_files[0] == os.path.basename(log_path), \
            f"The updated file must be the agent's real log file, got {jsonl_files[0]}"

        post_msgs = _read_jsonl_msgs(log_path)

        # KEY ASSERTION: only ONE marker remains in the file (the new L2). M6 must NOT
        # be kept as-is (old bug), and M7 is also NOT here yet (reset_history adds it
        # later). If this reads 2, last_marker_idx was wrongly taken from the file.
        post_marker_count = sum(
            1 for m in post_msgs
            if isinstance(m.get('content', ''), str) and m['content'].startswith(COMPRESSION_MARKER)
        )
        assert post_marker_count == 1, \
            f"JSONL should have exactly 1 marker after consolidation (only L2), got {post_marker_count} " \
            f"— M6 was kept as-is, meaning last_marker_idx came from the file instead of pool state"

        # The new L2 marker is present in the file.
        l2_in_file = any(
            isinstance(m.get('content', ''), str) and 'TIMING-CONSOLIDATED-SUMMARY' in m['content']
            for m in post_msgs
        )
        assert l2_in_file, 'The new L2 consolidated marker is missing from the JSONL file'

        # M6 (the last marker that WAS in the file) must have been removed/consolidated.
        m6_content = str(getattr(history[m6_idx], 'content', history[m6_idx].get('content', '')))
        m6_still_in_file = any(
            isinstance(m.get('content', ''), str) and m['content'] == m6_content
            for m in post_msgs
        )
        assert not m6_still_in_file, \
            'M6 (last marker in the file) must NOT survive — all file markers consolidate into L2'

        # All raw messages from the M0..M6 segments are preserved in the JSONL.
        file_raw_contents = [
            str(m.get('content', ''))
            for m in post_msgs
            if not (isinstance(m.get('content', ''), str) and m['content'].startswith(COMPRESSION_MARKER))
        ]
        assert file_raw_contents == raw_contents, \
            'JSONL must preserve all raw messages from the M0..M6 segments during consolidation'

        # The file is NOT a fresh empty file — it still holds the retained history.
        assert len(post_msgs) > 0, 'The JSONL file was emptied (wrong logger targeted)'
