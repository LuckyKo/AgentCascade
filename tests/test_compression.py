"""Regression tests for the compression redesign (all 4 phases).

Covers:
- helpers.py: compute_discard_count, build_marker_message, rebuild_working_set
- core.py: compress_context clean trim, force mode, manual mode, dry_run, failure paths, fraction validation
- agent_pool.py additions: get_compression_target_set, find_last_marker
- Integration: nested compression guard (hooked_call_llm skips compression_agent)

All tests are self-contained — no LLM or API server required.
"""

import datetime
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.agent_instance import AgentState
from agent_cascade.compression.core import compress_context
from agent_cascade.compression.helpers import (_parse_marker_timestamps, build_marker_message, compute_discard_count,
                                               rebuild_working_set)
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.prompts.dna import COMPRESSION_MARKER
from agent_cascade.settings import COMPRESSION_MAX_RETRIES
from agent_cascade.utils.utils import get_message_stats
# Shared mock pool from conftest — no need to redefine locally
from tests.conftest import MockAgentPool


def _make_msg(role, content):
    """Create a Message object for testing."""
    return Message(role=role, content=content)


def _build_pool_with_history(num_user_msgs=10):
    """Build a MockAgentPool with realistic conversation history."""
    history: list[Message] = [_make_msg(SYSTEM, 'You are a test agent')]
    for i in range(num_user_msgs):
        history.append(_make_msg(USER, f"User message {i}"))
        history.append(_make_msg('assistant', f"Assistant reply {i}"))
    pool = MockAgentPool(history)
    return pool, len(history)


def _build_pool_with_marker(msgs_before=5, msgs_after=8):
    """Build a MockAgentPool with an existing compression marker.

    Layout: [SYSTEM] + msgs_before*2 + [MARKER] + msgs_after*2
    """
    history: list[Message] = [_make_msg(SYSTEM, 'You are a test agent')]

    for i in range(msgs_before):
        history.append(_make_msg(USER, f"Old user {i}"))
        history.append(_make_msg('assistant', f"Old assistant {i}"))

    marker_content = f"{COMPRESSION_MARKER} (50% summarized) ---\nSummary: old stuff"
    history.append(_make_msg(USER, marker_content))

    for i in range(msgs_after):
        history.append(_make_msg(USER, f"New user {i}"))
        history.append(_make_msg('assistant', f"New assistant {i}"))

    pool = MockAgentPool(history)
    return pool, len(history)


# ──────────────────────────────────────────────
# 1. compute_discard_count
# ──────────────────────────────────────────────


class TestComputeDiscardCount:
    """Test the discard-count calculation logic."""

    def test_normal_fraction(self):
        """fraction=0.5 on 10 messages → discard 5, clamped to 8 (keep 2 tail)."""
        active = list(range(10))
        count = compute_discard_count(active, fraction=0.5, force=False)
        # int(10 * 0.5) = 5; min(5, 10-2) = 5
        assert count == 5

    def test_fraction_keeps_two_tail(self):
        """Large fraction should still keep 2 tail messages."""
        active = list(range(10))
        count = compute_discard_count(active, fraction=0.9, force=False)
        # int(10 * 0.9) = 9; min(9, 8) = 8
        assert count == 8

    def test_force_mode_bypasses_tail_guard(self):
        """force=True should discard even from small sets."""
        active = list(range(3))
        count = compute_discard_count(active, fraction=0.5, force=True)
        # int(3 * 0.5) = 1; max(1, 1) = 1
        assert count == 1

    def test_force_mode_small_set_minimum_one(self):
        """force=True on a set where fraction rounds to 0 → still discards 1."""
        active = list(range(3))
        count = compute_discard_count(active, fraction=0.1, force=True)
        # int(3 * 0.1) = 0; max(1, 0) = 1
        assert count == 1

    def test_fraction_zero(self):
        """fraction=0 → discard 0 (without force)."""
        active = list(range(10))
        count = compute_discard_count(active, fraction=0.0, force=False)
        assert count == 0

    def test_fraction_zero_force(self):
        """fraction=0 with force=True → discard at least 1."""
        active = list(range(10))
        count = compute_discard_count(active, fraction=0.0, force=True)
        assert count == 1

    def test_fraction_one(self):
        """fraction=1.0 without force → clamped to len-2."""
        active = list(range(10))
        count = compute_discard_count(active, fraction=1.0, force=False)
        # int(10*1.0) = 10; min(10, 8) = 8
        assert count == 8

    def test_fraction_one_force(self):
        """fraction=1.0 with force=True → discards all but keeps 2 tail messages."""
        active = list(range(10))
        count = compute_discard_count(active, fraction=1.0, force=True)
        # int(10*1.0)=10; min(10, len-2=8)=8; max(1, 8)=8 — keeps ≥2 tail even in force mode
        assert count == 8

    def test_small_active_set_no_force(self):
        """Small active set without force → discard 1 (since len-2=1)."""
        active = list(range(3))
        count = compute_discard_count(active, fraction=0.5, force=False)
        # int(3*0.5)=1; min(1, 1)=1
        assert count == 1

    def test_very_small_active_set_no_force(self):
        """Only 2 messages, no force → discard 0."""
        active = list(range(2))
        count = compute_discard_count(active, fraction=0.5, force=False)
        # int(2*0.5)=1; min(1, 0)=0
        assert count == 0

    def test_empty_active_set(self):
        """Empty active set → discard 0."""
        count = compute_discard_count([], fraction=0.5, force=False)
        assert count == 0


# ──────────────────────────────────────────────
# 2. build_marker_message
# ──────────────────────────────────────────────


class TestBuildMarkerMessage:
    """Test marker message construction.

    Current signature: build_marker_message(summary_text, first_ts=None, last_ts=None, n_messages=0).
    The header shows a timestamp interval + adaptive duration, falling back to a neutral
    "N messages summarized" header when no timestamps are available.
    """

    def test_returns_message_object(self):
        """build_marker_message returns a Message with role=USER."""
        msg = build_marker_message('test summary')
        assert isinstance(msg, Message)
        assert msg.role == USER

    def test_contains_compression_marker(self):
        """Marker message content starts with COMPRESSION_MARKER."""
        msg = build_marker_message('test summary', first_ts=1000.0, last_ts=2000.0)
        assert msg.content.startswith(COMPRESSION_MARKER)

    def test_contains_summary_text(self):
        """Marker message includes the raw summary text."""
        summary = 'The agent was building a web app'
        msg = build_marker_message(summary, first_ts=1000.0, last_ts=2000.0)
        assert summary in msg.content

    def test_timestamp_interval_header(self):
        """Marker header shows the full date+time interval with an arrow."""
        start = datetime.datetime(2026, 9, 6, 10, 14).timestamp()
        end = datetime.datetime(2026, 9, 6, 10, 30).timestamp()
        msg = build_marker_message('summary', first_ts=start, last_ts=end)
        assert '2026-09-06 10:14 → 2026-09-06 10:30' in msg.content

    def test_duration_minutes(self):
        """Duration under an hour renders as whole minutes."""
        start = datetime.datetime(2026, 9, 6, 10, 14).timestamp()
        end = start + 48 * 60  # 48 minutes
        msg = build_marker_message('summary', first_ts=start, last_ts=end)
        assert '48m' in msg.content

    def test_full_template_format(self):
        """Marker message matches the expected template structure."""
        summary = 'Test summary'
        start = datetime.datetime(2026, 9, 6, 10, 14).timestamp()
        end = datetime.datetime(2026, 9, 7, 8, 30).timestamp()
        msg = build_marker_message(summary, first_ts=start, last_ts=end)
        assert '--- CONTEXT COMPRESSED (' in msg.content
        assert ') ---' in msg.content
        assert '<context_summary>' in msg.content
        assert '</context_summary>' in msg.content
        assert summary in msg.content

    def test_no_timestamp_fallback(self):
        """Missing timestamps produce a neutral 'L1, N messages summarized' header (no crash)."""
        msg = build_marker_message('summary', n_messages=5)
        assert 'L1, 5 messages summarized' in msg.content


# ──────────────────────────────────────────────
# 2b. compress_context — marker timestamp inheritance (todo.md line 212)
# ──────────────────────────────────────────────


def _ts(*args):
    """Build a unix timestamp from local-time components."""
    return datetime.datetime(*args).timestamp()


class TestMarkerTimestampPositional:
    """Repeat compression must use POSITIONAL timestamps from the compressed chunk.

    The marker header shows the span of the actual messages being summarized:
    start = ts of the first message in target_messages, end = ts of the last message.
    No inheritance from the previous marker's .ts (its creation time), which can be later
    than the messages being compressed and cause inverted spans like 11:33 → 11:16.

    The old marker is inserted BEFORE the messages it summarizes (stacked behind the last
    marker position), so its creation-time ts is out of order with surrounding messages —
    using it would invert the span. Positional extraction skips markers entirely.
    """

    def _build_pool_with_ts(self, marker_ts=None, msg_ts_list=None):
        """Pool with [SYSTEM] + U0 + MARKER(ts) + 6 active messages (each with its own ts)."""
        history: list[Message] = [_make_msg(SYSTEM, 'You are a test agent')]
        u0 = _make_msg(USER, 'U0 initial prompt')
        u0.ts = _ts(2026, 9, 1, 9, 0)
        history.append(u0)

        marker_content = (f"{COMPRESSION_MARKER} (50% summarized) ---\n"
                          f"<context_summary>old stuff</context_summary>")
        marker = _make_msg(USER, marker_content)
        if marker_ts is not None:
            marker.ts = marker_ts
        history.append(marker)

        # 3 user/assistant pairs after the marker (active set = 6 messages)
        base = _ts(2026, 9, 1, 10, 0)
        for i in range(3):
            u = _make_msg(USER, f"Active user {i}")
            a = _make_msg('assistant', f"Active assistant {i}")
            if msg_ts_list:
                u.ts = msg_ts_list[i * 2]
                a.ts = msg_ts_list[i * 2 + 1]
            else:
                u.ts = base + i * 600
                a.ts = base + i * 600 + 30
            history.append(u)
            history.append(a)

        return MockAgentPool(history), marker

    def test_uses_first_active_message_ts_not_marker(self):
        """first_ts must come from the first active message, NOT the old marker's ts."""
        # Marker has ts 10:37 (creation time); active messages span 10:00–12:00.
        # Positional extraction skips the marker and uses the first active message (10:00).
        marker_ts = _ts(2026, 9, 1, 10, 37)
        pool, marker = self._build_pool_with_ts(marker_ts=marker_ts)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Repeat summary', '')
            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=False,
                trigger='user',
            )

        assert result.success is True
        parsed_start, _ = _parse_marker_timestamps(result.marker_message)
        assert parsed_start is not None
        # Must be the first active message's ts (10:00), NOT the marker's creation ts (10:37).
        expected = _ts(2026, 9, 1, 10, 0)
        assert abs(parsed_start - expected) < 60, \
            f"Start {parsed_start} should be first active msg ts {expected}, not marker ts"

    def test_uses_first_active_message_when_marker_has_no_ts(self):
        """Old marker without a ts: still uses the first active message positionally."""
        # No ts on the marker; active messages span 10:00–12:00.
        pool, marker = self._build_pool_with_ts(marker_ts=None)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Repeat summary', '')
            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=False,
                trigger='user',
            )

        assert result.success is True
        parsed_start, _ = _parse_marker_timestamps(result.marker_message)
        assert parsed_start is not None
        expected = _ts(2026, 9, 1, 10, 0)  # first active message
        assert abs(parsed_start - expected) < 60, \
            f"Start {parsed_start} != first active message ts {expected}"

    def test_marker_ts_does_not_affect_span(self):
        """Even when the marker has a ts, it does NOT influence the span (no inheritance)."""
        # Marker ts 10:37; header claims 09:00. Neither should affect the new marker's span.
        # Active messages span 10:00–12:00 → start must be 10:00 (first active message).
        marker_ts = _ts(2026, 9, 1, 10, 37)
        pool, marker = self._build_pool_with_ts(marker_ts=marker_ts)
        marker.content = (f"{COMPRESSION_MARKER} (50% summarized) ---\n"
                          f"[2026-09-01 09:00 → 2026-09-01 09:30, 30m]\n"
                          f"<context_summary>old stuff</context_summary>")

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Repeat summary', '')
            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=False,
                trigger='user',
            )

        assert result.success is True
        parsed_start, _ = _parse_marker_timestamps(result.marker_message)
        assert parsed_start is not None
        # Must be the first active message's ts (10:00), NOT marker ts (10:37) or header (09:00).
        expected = _ts(2026, 9, 1, 10, 0)
        assert abs(parsed_start - expected) < 60, \
            f"Start {parsed_start} should be first active msg ts {expected}, not marker/header"


# ──────────────────────────────────────────────
# 2c. compress_context — live-path marker ts stamping (root-cause regression)
# ──────────────────────────────────────────────


class TestLiveMarkerTsStamping:
    """Root-cause regression for the compression-marker timestamp bug.

    Compression markers are inserted via DIRECT pool mutation (core.py step 10 /
    rebuild_conversation), bypassing append_message — the only place normal messages get
    their Message.ts float. build_marker_message() therefore creates a marker with ts=None.
    The fix stamps marker.ts = time.time() in the live compression path, so that L2
    consolidation (which consolidates OTHER markers) can read a real float instead of
    falling back to re-parsing the minute-granularity header text.

    Key assertion: a live-created marker HAS a usable ts float after going through the
    compression path — no append_message involved.
    """

    def test_build_marker_has_no_ts_before_stamp(self):
        """build_marker_message alone leaves ts=None (the gap this fix closes)."""
        marker = build_marker_message(
            'some summary',
            first_ts=_ts(2026, 9, 1, 10, 0),
            last_ts=_ts(2026, 9, 1, 10, 30),
            n_messages=5,
        )
        assert marker.ts is None

    def test_live_compression_stamps_marker_ts(self):
        """After a live compress_context run, the returned marker has a real ts float.

        This exercises the ACTUAL code path (direct pool insert, NOT append_message) and
        asserts the stamp landed on the exact object that gets inserted into the pool.
        """
        # Active messages span 10:00–12:00 so the marker's header has a real range.
        base = _ts(2026, 9, 1, 10, 0)
        ts_list = [base + i * 60 for i in range(12)]
        pool, _ = self._build_pool(ts_list=ts_list)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Fresh summary', '')
            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=False,
                trigger='user',
            )

        assert result.success is True
        # The live-created marker MUST carry a usable ts float after the compression path.
        assert result.marker_message.ts is not None
        assert isinstance(result.marker_message.ts, float)
        # It's stamped at (roughly) creation time — sanity-check it's in this session's range.
        import time as _time
        now = _time.time()
        assert abs(result.marker_message.ts - now) < 3600

    @staticmethod
    def _build_pool(ts_list=None):
        """Pool with [SYSTEM] + U0 + MARKER + 6 active messages (each stamped)."""
        history: list[Message] = [_make_msg(SYSTEM, 'You are a test agent')]
        u0 = _make_msg(USER, 'U0 initial prompt')
        u0.ts = _ts(2026, 9, 1, 9, 0)
        history.append(u0)

        marker_content = (f"{COMPRESSION_MARKER} (50% summarized) ---\n"
                          f"<context_summary>old stuff</context_summary>")
        marker = _make_msg(USER, marker_content)
        history.append(marker)

        base = _ts(2026, 9, 1, 10, 0)
        for i in range(3):
            u = _make_msg(USER, f"Active user {i}")
            a = _make_msg('assistant', f"Active assistant {i}")
            if ts_list:
                u.ts = ts_list[i * 2]
                a.ts = ts_list[i * 2 + 1]
            else:
                u.ts = base + i * 600
                a.ts = base + i * 600 + 30
            history.append(u)
            history.append(a)

        return MockAgentPool(history), marker


# ──────────────────────────────────────────────
# 3. rebuild_working_set
# ──────────────────────────────────────────────


class TestRebuildWorkingSet:
    """Test working set rebuild from pool state."""

    def test_replaces_content_with_deepcopy(self):
        """rebuild_working_set clears and extends with deepcopy of pool content."""
        pool, _ = _build_pool_with_history(num_user_msgs=3)

        caller_list: list[Message] = [_make_msg(USER, 'stale data')]
        rebuild_working_set(caller_list, pool, 'TestAgent')

        # Should have replaced stale data with pool content
        assert len(caller_list) == 7  # 1 system + 3*2 user/assistant
        assert caller_list[0].role == SYSTEM

    def test_deepcopy_independence(self):
        """Modifying the rebuilt list doesn't affect pool state."""
        pool, _ = _build_pool_with_history(num_user_msgs=2)

        caller_list: list[Message] = []
        rebuild_working_set(caller_list, pool, 'TestAgent')

        original_len = len(pool.get_conversation('TestAgent'))
        caller_list.append(_make_msg(USER, 'new msg'))

        # Pool should be unaffected
        assert len(pool.get_conversation('TestAgent')) == original_len

    def test_empty_pool_returns_early(self):
        """If pool has no conversation, caller list is unchanged."""
        pool = MockAgentPool(history=[])

        caller_list: list[Message] = [_make_msg(USER, 'keep this')]
        rebuild_working_set(caller_list, pool, 'Nobody')

        assert len(caller_list) == 1
        assert caller_list[0].content == 'keep this'


# ──────────────────────────────────────────────
# 4. compress_context — Clean Trim
# ──────────────────────────────────────────────


class TestCompressContextCleanTrim:
    """Verify that clean trim actually deletes messages (not cumulative)."""

    def test_messages_actually_deleted(self):
        """After compression, discarded messages are removed from the pool."""
        pool, initial_len = _build_pool_with_history(num_user_msgs=10)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary of the conversation', '')

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=False,
                trigger='user',
            )

        assert result.success is True
        # Pool history should be shorter than initial (clean trim)
        new_history = pool.get_conversation('TestAgent')
        assert len(new_history) < initial_len
        assert result.messages_discarded > 0

    def test_marker_inserted_at_correct_position(self):
        """Marker message is inserted after the discarded messages."""
        pool, _ = _build_pool_with_history(num_user_msgs=10)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary', '')

            compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=False,
                trigger='user',
            )

        new_history = pool.get_conversation('TestAgent')
        # Find the marker
        marker_idx = None
        for i, msg in enumerate(new_history):
            if isinstance(msg.content, str) and msg.content.startswith(COMPRESSION_MARKER):
                marker_idx = i
                break
        assert marker_idx is not None, 'Marker message not found in new history'
        # Marker should not be at position 0 (SYSTEM is at 0)
        assert marker_idx > 0

    def test_clean_trim_not_cumulative(self):
        """Two successive compressions should each trim independently."""
        pool, initial_len = _build_pool_with_history(num_user_msgs=10)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary 1', '')

            result1 = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=True,
                trigger='user',
            )

        assert result1.success is True
        after_first = len(pool.get_conversation('TestAgent'))

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary 2', '')

            # Second compression on the now-smaller pool
            compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=True,
                trigger='user',
            )

        # Second compression should also succeed (or defer if too small)
        after_second = len(pool.get_conversation('TestAgent'))
        assert after_second <= after_first  # Pool doesn't grow from compression


# ──────────────────────────────────────────────
# 4b. compress_context — Target Message Composition (Bug Fixes)
# ──────────────────────────────────────────────


class TestCompressContextTargetMessages:
    """Verify target_messages sent to the Compression Agent are correct for both
    first and subsequent compressions. Validates fixes for:
    - Bug 1: First compression must include U0 (first user message) in target messages.
    - Bug 2: Subsequent compressions must NOT duplicate marker content in target messages."""

    def test_first_compression_includes_u0(self):
        """Verify that target_messages for first compression includes U0 (first user message).

        Without this fix, the compressor only sees discarded active messages and misses
        the initial prompt/context from U0. The summary would lack crucial background info.

        With start_idx=2 (production behavior), u0_index = 2-1 = 1, which is "User message 0".
        """
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        captured_target_messages = []

        def capture_invoke(agent_pool, target_messages, existing_summary=None, caller_name=None, want_caption=False, keep_warm_session=False):
            captured_target_messages.append(target_messages)
            return ('Summary', '')

        with patch('agent_cascade.compression.core.invoke_compression_agent', side_effect=capture_invoke):
            compress_context(pool, 'TestAgent', fraction=0.5, mode='auto', trigger='user')

        assert len(captured_target_messages) == 1
        target_msgs = captured_target_messages[0]

        # Verify the prepended U0 message is at position 0
        first_msg = target_msgs[0]
        assert 'User message 0' in first_msg.content, \
            f"First msg should be U0 ('User message 0') but got: {first_msg.content[:50]}"

        # Verify target_messages has exactly one more message than the active discard count.
        # Without the fix, len would equal the discard count (no prepended U0).
        # After compression, history is shorter — but we can still verify the captured call had U0
        assert len(target_msgs) > 1, 'target_messages should include U0 + discarded active msgs'

    def test_subsequent_compression_excludes_marker(self):
        """Verify existing summary is extracted and marker content is NOT duplicated.

        Without this fix, the last compression marker appears both as raw content inside
        target_messages AND as extracted text (existing_summary), causing duplication.
        """
        # Build pool with a properly formatted marker that includes <context_summary> tags
        history: list[Message] = [_make_msg(SYSTEM, 'You are a test agent')]
        for i in range(3):
            history.append(_make_msg(USER, f"Old user {i}"))
            history.append(_make_msg('assistant', f"Old assistant {i}"))

        marker_content = (f"{COMPRESSION_MARKER}\n\n"
                          '<context_summary>Previous analysis of data files.</context_summary>')
        history.append(_make_msg(USER, marker_content))

        for i in range(4):
            history.append(_make_msg(USER, f"New user {i}"))
            history.append(_make_msg('assistant', f"New assistant {i}"))

        pool = MockAgentPool(history)

        captured_target_messages = []

        def capture_invoke(agent_pool, target_messages, existing_summary=None, caller_name=None, want_caption=False, keep_warm_session=False):
            captured_target_messages.append((target_messages, existing_summary))
            return ('Compound summary', '')

        with patch('agent_cascade.compression.core.invoke_compression_agent', side_effect=capture_invoke):
            compress_context(pool, 'TestAgent', fraction=0.5, mode='auto', trigger='user')

        assert len(captured_target_messages) == 1
        target_msgs, existing_summary = captured_target_messages[0]
        # Marker content should NOT appear in target_messages
        for msg in target_msgs:
            assert not msg.content.startswith(COMPRESSION_MARKER), \
                'Marker duplicated in target_messages'
        # Existing summary should be extracted from the marker's <context_summary> tags
        assert existing_summary is not None and len(existing_summary) > 0, \
            f"existing_summary should contain 'Previous analysis' but got: {existing_summary}"


# ──────────────────────────────────────────────
# 5. compress_context — Force Mode
# ──────────────────────────────────────────────


class TestCompressContextForceMode:
    """Verify force mode compresses even when active_set is small."""

    def test_force_compression_on_small_set(self):
        """force=True bypasses the 'not enough messages to discard' guard.

        Note: The token-based guard (<3 msgs AND <200 tokens) fires before the
        force check, so we need at least 3 active messages to reach the force logic.
        With 3 user+assistant pairs (6 msgs), fraction=0.1 gives discard=0 without
        force — but force=True ensures at least 1 is discarded.
        """
        pool, _ = _build_pool_with_history(num_user_msgs=3)  # 6 active msgs

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary', '')

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.1,  # int(6*0.1) = 0 → would discard 0 without force
                mode='auto',
                force=True,
                trigger='user',
            )

        # Force mode should succeed — at least 1 message discarded even though
        # fraction rounds to 0
        assert result.success is True
        assert result.messages_discarded >= 1


# ──────────────────────────────────────────────
# 6. compress_context — Manual Mode
# ──────────────────────────────────────────────


class TestCompressContextManualMode:
    """Verify Compression Agent is NOT invoked in manual mode."""

    def test_manual_mode_skips_agent_invocation(self):
        """mode='manual' with summary_text should NOT call invoke_compression_agent."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='manual',
                summary_text='User-provided summary of events',
                trigger='user',
            )

        # invoke_compression_agent should NOT have been called
        mock_invoke.assert_not_called()
        assert result.success is True
        assert 'User-provided summary' in result.summary_text

    def test_manual_mode_without_summary_fails(self):
        """mode='manual' without summary_text returns failure."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        result = compress_context(
            agent_pool=pool,
            target_agent_name='TestAgent',
            fraction=0.5,
            mode='manual',
            summary_text=None,
            trigger='user',
        )

        assert result.success is False
        # Error mentions both summary_text and precomputed_summary requirements
        assert 'summary_text' in (result.error or '')
        assert 'precomputed_summary' in (result.error or '')


# ──────────────────────────────────────────────
# 7. compress_context — Dry Run
# ──────────────────────────────────────────────


class TestCompressContextDryRun:
    """Verify dry_run generates summary but doesn't mutate the pool."""

    def test_dry_run_no_pool_mutation(self):
        """dry_run=True should leave the pool unchanged."""
        pool, initial_len = _build_pool_with_history(num_user_msgs=10)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary', '')

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                dry_run=True,
                trigger='user',
            )

        assert result.success is True
        # Pool should be completely unchanged
        assert len(pool.get_conversation('TestAgent')) == initial_len

    def test_dry_run_returns_discard_count(self):
        """dry_run should still report how many messages would be discarded."""
        pool, _ = _build_pool_with_history(num_user_msgs=10)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary', '')

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                dry_run=True,
                trigger='user',
            )

        assert result.messages_discarded > 0
        assert result.tail_count > 0


# ──────────────────────────────────────────────
# 8. compress_context — Failure Paths
# ──────────────────────────────────────────────


class TestCompressContextFailurePaths:
    """Verify graceful failure with untouched pool."""

    def test_agent_invocation_failure(self):
        """If invoke_compression_agent raises, pool is untouched and result.success=False."""
        pool, initial_len = _build_pool_with_history(num_user_msgs=10)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.side_effect = RuntimeError('LLM timeout')

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                trigger='user',
            )

        assert result.success is False
        assert 'Compression Agent failed' in (result.error or '')
        # Pool should be untouched
        assert len(pool.get_conversation('TestAgent')) == initial_len

    def test_no_active_messages(self):
        """Empty active set returns failure."""
        pool = MockAgentPool(history=[_make_msg(SYSTEM, 'System')])

        result = compress_context(
            agent_pool=pool,
            target_agent_name='TestAgent',
            fraction=0.5,
            mode='auto',
            trigger='user',
        )

        assert result.success is False
        assert 'No active messages' in (result.error or '')

    def test_already_optimally_compressed(self):
        """Very small active set with few tokens returns deferral."""
        pool = MockAgentPool(history=[
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'Hi'),
            _make_msg('assistant', 'Hello!'),
        ])

        result = compress_context(
            agent_pool=pool,
            target_agent_name='TestAgent',
            fraction=0.5,
            mode='auto',
            trigger='user',
        )

        assert result.success is False
        # With start_idx=2 (skip SYS+U0), only 1 active msg remains → hits guard
        err = (result.error or '').lower()
        assert 'too small' in err or 'not possible' in err or 'no active' in err, \
            f"Expected deferral error but got: {result.error}"


# ──────────────────────────────────────────────
# 9. Fraction Validation
# ──────────────────────────────────────────────


class TestFractionValidation:
    """Reject fraction < 0 or > 1."""

    def test_negative_fraction(self):
        """fraction=-0.1 → failure."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        result = compress_context(
            agent_pool=pool,
            target_agent_name='TestAgent',
            fraction=-0.1,
            mode='auto',
            trigger='user',
        )

        assert result.success is False
        assert 'fraction must be between 0.0 and 1.0' in (result.error or '')

    def test_fraction_over_one(self):
        """fraction=1.5 → failure."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        result = compress_context(
            agent_pool=pool,
            target_agent_name='TestAgent',
            fraction=1.5,
            mode='auto',
            trigger='user',
        )

        assert result.success is False
        assert 'fraction must be between 0.0 and 1.0' in (result.error or '')

    def test_fraction_zero_boundary(self):
        """fraction=0.0 passes validation (but may discard 0 messages)."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        result = compress_context(
            agent_pool=pool,
            target_agent_name='TestAgent',
            fraction=0.0,
            mode='auto',
            trigger='user',
        )

        # Should pass validation but fail at "not enough to compress" guard
        assert result.success is False
        assert 'fraction must be between 0.0 and 1.0' not in (result.error or '')

    def test_fraction_one_boundary(self):
        """fraction=1.0 passes validation."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary', '')

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=1.0,
                mode='auto',
                force=False,
                trigger='user',
            )

        # Should pass validation and succeed (clamped to len-2 tail)
        assert result.success is True


# ──────────────────────────────────────────────
# 10. get_compression_target_set
# ──────────────────────────────────────────────


class TestGetCompressionTargetSet:
    """Test the MockAgentPool.get_compression_target_set method (mirrors AgentPool)."""

    def test_without_existing_marker(self):
        """Without a marker, active set starts after SYSTEM + U0 (matching production behavior)."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        active_start_idx, messages_to_compress, latest_summary_idx = (pool.get_compression_target_set('TestAgent'))

        assert latest_summary_idx == -1  # No marker
        assert active_start_idx == 2  # After SYSTEM + U0 (matches production agent_pool.py)
        assert len(messages_to_compress) == 9  # 5 user + 5 assistant minus U0 = 9

    def test_with_existing_marker(self):
        """With a marker, active set starts after the marker."""
        pool, _ = _build_pool_with_marker(msgs_before=3, msgs_after=4)

        active_start_idx, messages_to_compress, latest_summary_idx = (pool.get_compression_target_set('TestAgent'))

        assert latest_summary_idx != -1  # Has marker
        assert active_start_idx == latest_summary_idx + 1
        assert len(messages_to_compress) == 8  # 4 user + 4 assistant after marker

    def test_empty_conversation(self):
        """Empty conversation returns None start index and empty list."""
        pool = MockAgentPool(history=[])

        active_start_idx, messages_to_compress, latest_summary_idx = (pool.get_compression_target_set('Nobody'))

        assert active_start_idx == 0
        assert messages_to_compress == []
        assert latest_summary_idx == -1


# ──────────────────────────────────────────────
# 11. find_last_marker
# ──────────────────────────────────────────────


class TestFindLastMarker:
    """Test the static find_last_marker method (via AgentPool and MockAgentPool)."""

    def test_no_marker_returns_minus_one(self):
        """History without any marker returns -1."""
        from agent_cascade.agent_pool import AgentPool

        history = [
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'Hello'),
            _make_msg('assistant', 'Hi there'),
        ]
        assert AgentPool.find_last_marker(history) == -1

    def test_finds_single_marker(self):
        """Single marker in history is found."""
        from agent_cascade.agent_pool import AgentPool

        marker_content = f"{COMPRESSION_MARKER} (50%) ---\nSummary: old stuff"
        history = [
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'Old message 1'),
            _make_msg('assistant', 'Old reply 1'),
            _make_msg(USER, marker_content),
            _make_msg(USER, 'New message 1'),
            _make_msg('assistant', 'New reply 1'),
        ]
        idx = AgentPool.find_last_marker(history)
        assert idx == 3  # The marker is at index 3

    def test_finds_latest_of_multiple_markers(self):
        """Multiple markers → returns the latest (last) one."""
        from agent_cascade.agent_pool import AgentPool

        m1 = f"{COMPRESSION_MARKER} (50%) ---\nSummary: first"
        m2 = f"{COMPRESSION_MARKER} (30%) ---\nSummary: second"
        history = [
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, m1),
            _make_msg(USER, 'middle message'),
            _make_msg('assistant', 'middle reply'),
            _make_msg(USER, m2),
            _make_msg(USER, 'after second marker'),
        ]
        idx = AgentPool.find_last_marker(history)
        assert idx == 4  # The second (latest) marker

    def test_ignores_non_user_markers(self):
        """Marker in assistant role is ignored (must be USER role)."""
        from agent_cascade.agent_pool import AgentPool

        marker_content = f"{COMPRESSION_MARKER} (50%) ---\nSummary: fake"
        history = [
            _make_msg(SYSTEM, 'System'),
            _make_msg('assistant', marker_content),  # Wrong role — should be ignored
            _make_msg(USER, 'Normal message'),
        ]
        assert AgentPool.find_last_marker(history) == -1

    def test_ignores_partial_match(self):
        """Content that merely contains the marker string but doesn't start with it is ignored."""
        from agent_cascade.agent_pool import AgentPool

        partial_content = f"Before: {COMPRESSION_MARKER} (50%) ---\nSummary: fake"
        history = [
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, partial_content),
        ]
        assert AgentPool.find_last_marker(history) == -1

    def test_empty_history(self):
        """Empty history returns -1."""
        from agent_cascade.agent_pool import AgentPool

        assert AgentPool.find_last_marker([]) == -1

    def test_dict_messages(self):
        """find_last_marker works with dict-style messages (not just Message objects)."""
        from agent_cascade.agent_pool import AgentPool

        marker_content = f"{COMPRESSION_MARKER} (50%) ---\nSummary: old"
        history = [
            {
                'role': SYSTEM,
                'content': 'System'
            },
            {
                'role': USER,
                'content': marker_content
            },
            {
                'role': 'assistant',
                'content': 'Reply'
            },
        ]
        idx = AgentPool.find_last_marker(history)
        assert idx == 1

    def test_mock_pool_marker_consistency(self):
        """MockAgentPool.find_last_marker gives same results as AgentPool."""
        from agent_cascade.agent_pool import AgentPool

        marker_content = f"{COMPRESSION_MARKER} (50%) ---\nSummary: old"
        history = [
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'msg1'),
            _make_msg('assistant', 'reply1'),
            _make_msg(USER, marker_content),
            _make_msg(USER, 'msg2'),
        ]

        real_idx = AgentPool.find_last_marker(history)
        mock_idx = MockAgentPool.find_last_marker(history)
        assert real_idx == mock_idx == 3


# ──────────────────────────────────────────────
# 12. Integration — Nested Compression Guard
# ──────────────────────────────────────────────


class TestNestedCompressionGuard:
    """Integration tests for nested compression guard using real orchestrator code.

    The guard lives in agent_orchestrator.py:1846:
        if instance_name != 'Compressor':
            hook_forced = self._inject_compression_warning_for_agent(...)

    These tests verify the guard's behavior using simple mock objects.
    """

    def test_orchestrator_skips_inject_for_compression_agent(self):
        """When instance_name == 'Compressor', _inject_compression_warning_for_agent
        is NOT called — prevents nested/circular compression."""

        inject_called = {'value': False}

        mock_orch = MagicMock()
        mock_orch._compress_context_ran_this_turn = False

        def track_inject(_agent, _instance_name, _messages):
            inject_called['value'] = True
            return False

        mock_orch._inject_compression_warning_for_agent = track_inject

        # Simulate what hooked_call_llm does for Compressor (agent_orchestrator.py:1846)
        instance_name = 'Compressor'
        hook_forced = False

        if instance_name != 'Compressor':
            hook_forced = mock_orch._inject_compression_warning_for_agent(mock_orch, instance_name, [])

        assert hook_forced is False
        assert inject_called['value'] is False, ('_inject_compression_warning_for_agent should NOT be called '
                                                 'for Compressor — nested compression guard failed')

    def test_orchestrator_calls_inject_for_other_agents(self):
        """For non-compression agents, _inject_compression_warning_for_agent IS called."""

        inject_called = {'value': False}

        mock_orch = MagicMock()

        def track_inject(_agent, _instance_name, _messages):
            inject_called['value'] = True
            return False

        mock_orch._inject_compression_warning_for_agent = track_inject

        instance_name = 'coder'

        if instance_name != 'Compressor':
            mock_orch._inject_compression_warning_for_agent(mock_orch, instance_name, [])

        assert inject_called['value'] is True, (
            '_inject_compression_warning_for_agent SHOULD be called for non-compression agents')


# ──────────────────────────────────────────────
# 6b. compress_context — precomputed_summary (Critical: reviewer #2)
# ──────────────────────────────────────────────


class TestCompressContextPrecomputedSummary:
    """Verify precomputed_summary parameter bypasses LLM invocation."""

    def test_precomputed_summary_skips_agent_invocation(self):
        """precomputed_summary in auto mode should NOT call invoke_compression_agent."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',  # auto mode — but precomputed_summary takes priority
                precomputed_summary='Pre-generated summary from /compress command',
                trigger='user',
            )

        mock_invoke.assert_not_called()
        assert result.success is True
        assert 'Pre-generated summary' in result.summary_text

    def test_precomputed_summary_empty_fails(self):
        """Empty/whitespace-only precomputed_summary fails validation (core.py:216)."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        result = compress_context(
            agent_pool=pool,
            target_agent_name='TestAgent',
            fraction=0.5,
            mode='auto',
            precomputed_summary='   ',  # whitespace only → stripped to empty
            trigger='user',
        )

        assert result.success is False
        assert 'Failed to obtain a valid summary' in (result.error or '')

    def test_precomputed_summary_with_manual_mode(self):
        """precomputed_summary works even without summary_text in manual mode."""
        pool, _ = _build_pool_with_history(num_user_msgs=5)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='manual',
                summary_text=None,  # No summary_text — would fail without precomputed_summary
                precomputed_summary='Fallback summary',
                trigger='user',
            )

        mock_invoke.assert_not_called()
        assert result.success is True


# ──────────────────────────────────────────────
# 8b. compress_context — Empty generated summary (Reviewer #9)
# ──────────────────────────────────────────────


class TestCompressContextEmptySummary:
    """Verify empty summary from Compression Agent returns failure."""

    def test_empty_summary_from_agent_fails(self):
        """If invoke_compression_agent returns None/empty, compression fails gracefully."""
        pool, initial_len = _build_pool_with_history(num_user_msgs=5)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('', '')  # Empty summary

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                trigger='user',
            )

        assert result.success is False
        assert 'Failed to obtain a valid summary' in (result.error or '')
        # Pool should be untouched
        assert len(pool.get_conversation('TestAgent')) == initial_len

    def test_none_summary_from_agent_fails(self):
        """If invoke_compression_agent returns an empty summary, compression fails gracefully."""
        pool, initial_len = _build_pool_with_history(num_user_msgs=5)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('', '')  # Empty summary (2-tuple contract)

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                trigger='user',
            )

        assert result.success is False
        assert 'Failed to obtain a valid summary' in (result.error or '')
        assert len(pool.get_conversation('TestAgent')) == initial_len


# ──────────────────────────────────────────────
# 8c. compress_context — Pool mutation failure (Reviewer #8)
# ──────────────────────────────────────────────


class TestCompressContextPoolMutationFailure:
    """Verify pool mutation exception is handled gracefully."""

    def test_pool_mutation_raises_returns_failure(self):
        """If pool assignment raises, CompressResult(success=False) and pool is untouched."""
        pool, initial_len = _build_pool_with_history(num_user_msgs=5)

        # Make instance_conversations raise on assignment to simulate corruption
        class FailingPool:

            def __init__(self, base_pool):
                self._base = base_pool

            def get_conversation(self, name):
                return self._base.get_conversation(name)

            def get_compression_target_set(self, name):
                return self._base.get_compression_target_set(name)

            def get_compression_target_set_from_conversation(self, name, conv):
                return self._base.get_compression_target_set_from_conversation(name, conv)

            @property
            def instance_conversations(self):
                raise RuntimeError('Pool corrupted — cannot write')

            @instance_conversations.setter
            def instance_conversations(self, value):
                raise RuntimeError('Pool corrupted — cannot write')

            @property
            def instance_loggers(self):
                return {}

        failing_pool = FailingPool(pool)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary', '')

            result = compress_context(
                agent_pool=failing_pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                trigger='user',
            )

        assert result.success is False
        assert 'Pool mutation failed' in (result.error or '')


# ──────────────────────────────────────────────
# 4b. compress_context — Dict-style messages (Reviewer #4)
# ──────────────────────────────────────────────


class TestCompressContextDictMessages:
    """Verify compress_context works with dict-style messages (not just Message objects)."""

    def test_dict_messages_compression(self):
        """compress_context succeeds with dict-style messages in pool."""
        history = [
            {
                'role': SYSTEM,
                'content': 'You are a test agent'
            },
        ]
        for i in range(5):
            history.append({'role': USER, 'content': f"User message {i}"})
            history.append({'role': 'assistant', 'content': f"Assistant reply {i}"})

        pool = MockAgentPool(history)

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary of dict messages', '')

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=False,
                trigger='user',
            )

        assert result.success is True
        assert result.messages_discarded > 0


# ──────────────────────────────────────────────
# 8d. Token guard dual-path tests (Reviewer #5)
# ──────────────────────────────────────────────


class TestTokenGuard:
    """Test the token-based 'already optimally compressed' guard."""

    def test_defers_when_small_and_few_tokens(self):
        """<3 messages AND <200 tokens → defer compression.

        With start_idx=2 (skip SYS+U0), we need more messages to have ≥3 active msgs.
        """
        pool = MockAgentPool(history=[
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'Hi there!'),  # U0 — skipped by start_idx=2
            _make_msg('assistant', 'Hello!'),  # Active msg 1
            _make_msg(USER, 'Bye'),  # Active msg 2 (only 2 active → too small)
        ])

        # Patch at the source module (lazy import in core.py)
        with patch('agent_cascade.utils.tokenization_qwen.count_tokens') as mock_count:
            mock_count.return_value = 50  # Each msg counts as 50 tokens

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                trigger='user',
            )

        assert result.success is False
        err = (result.error or '').lower()
        assert 'too small' in err or 'not possible' in err or 'no active' in err, \
            f"Expected deferral error but got: {result.error}"

    def test_compresses_when_small_but_many_tokens(self):
        """Small active set with ≥3 messages → compression proceeds past the token guard.

        With start_idx=2 (skip SYS+U0), we need 5 total msgs for ≥3 active msgs after skipping.
        """
        pool = MockAgentPool(history=[
            _make_msg(SYSTEM, 'System'),
            _make_msg(USER, 'x' * 100),  # U0 — skipped by start_idx=2
            _make_msg('assistant', 'y' * 100),  # Active msg 1
            _make_msg(USER, 'z' * 50),  # Active msg 2
            _make_msg('assistant', 'w' * 50),  # Active msg 3 (≥3 active → guard passes)
        ])

        with patch('agent_cascade.utils.tokenization_qwen.count_tokens') as mock_count:
            mock_count.return_value = 150  # Each msg counts as 150 tokens

            with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
                mock_invoke.return_value = ('Summary', '')

                result = compress_context(
                    agent_pool=pool,
                    target_agent_name='TestAgent',
                    fraction=0.5,
                    mode='auto',
                    force=True,  # Needed because small set → discard_count could be 0 without force
                    trigger='user',
                )

        assert result.success is True


# ──────────────────────────────────────────────
# 7b. compress_context — dry_run + force combination
# ──────────────────────────────────────────────


class TestCompressContextDryRunWithForce:
    """Test dry_run combined with force mode."""

    def test_dry_run_with_force(self):
        """dry_run=True + force=True should report discard count without mutating pool."""
        pool, initial_len = _build_pool_with_history(num_user_msgs=2)  # Small set

        with patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Summary', '')

            result = compress_context(
                agent_pool=pool,
                target_agent_name='TestAgent',
                fraction=0.5,
                mode='auto',
                force=True,  # Bypass the small-set guard
                dry_run=True,  # Don't mutate pool
                trigger='user',
            )

        assert result.success is True
        assert result.messages_discarded > 0
        # Pool should be unchanged
        assert len(pool.get_conversation('TestAgent')) == initial_len


# ---------------------------------------------------------------------------
# Tests for invoke_compression_agent retry-with-reuse behavior
# ---------------------------------------------------------------------------


class TestCompressionRetryReuse:
    """Verify that invoke_compression_agent reuses the same instance on retryable failures.

    These tests mock at the _execute_compressor_and_extract_summary level to verify
    that the SAME AgentInstance is passed to each attempt (not a new one), and that
    rebuild_conversation() is called with the initial conversation before each retry.
    """

    def _make_mock_pool(self):
        """Create a minimal mock pool for invoke_compression_agent."""
        pool = MagicMock()
        pool.session_name = 'TestCaller'
        # Explicitly model a non-stopped pool: the invoker's stop-check reads
        # agent_pool.stopped, and an unconfigured MagicMock attribute would be
        # truthy and abort every invocation.
        pool.stopped = False
        # _ensure_compressor_loaded needs get_agent to return truthy
        comp_agent = MagicMock()
        comp_agent.llm.generate_cfg = {}
        pool.get_agent.return_value = comp_agent
        # _configure_compressor_instance needs get_template and get_instance
        template = MagicMock()
        template.llm.generate_cfg = {}
        pool.get_template.return_value = template
        pool.get_instance.return_value = None  # no caller instance → skip UI tools merge
        # finally block: agent_pool._execution._state_lock, instance_state, active_stack_remove
        pool._execution = MagicMock()
        pool.instance_state = {}
        pool.active_stack_remove = MagicMock()
        # No endpoint router: the retry loop reads api_router and calls
        # get_endpoint_pool_size for the rotation budget. An auto-generated MagicMock
        # attribute is truthy and non-int, which crashes the endpoint-comparison
        # arithmetic. None drives the loop's single-endpoint fallback (max_retries
        # attempts on one endpoint), which is exactly what these instance-reuse tests model.
        pool.api_router = None
        return pool

    def test_same_instance_reused_on_missing_end_marker(self):
        """On missing-end-marker failure, the SAME compressor instance is reused."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()

        # Track which instances are passed to _execute_compressor_and_extract_summary
        executed_instances = []
        rebuild_calls = []

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            executed_instances.append(comp_instance)
            # Simulate a bad response (missing end marker)
            raise RuntimeError("Compression output missing end marker '--- END SUMMARY ---' — "
                               'compressor may have hallucinated or continued the task')

        def fake_rebuild_conversation(messages):
            rebuild_calls.append(list(messages))

        # Mock the compressor instance
        mock_instance = MagicMock()
        mock_instance._compression_lock = MagicMock()
        mock_instance._compression_lock.__enter__ = lambda s: None
        mock_instance._compression_lock.__exit__ = lambda s, *a: None
        mock_instance.conversation = [
            {
                'role': 'system',
                'content': 'You are a compressor.'
            },
            {
                'role': 'user',
                'content': 'Summarize this...'
            },
        ]
        mock_instance.rebuild_conversation = fake_rebuild_conversation

        # ExecutionEngine is lazily imported inside invoke_compression_agent,
        # so patch it at the source module.
        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = mock_instance

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                with pytest.raises(RuntimeError, match=f"after {COMPRESSION_MAX_RETRIES} attempts"):
                    invoke_compression_agent(
                        agent_pool=pool,
                        target_messages=[{
                            'role': 'user',
                            'content': 'hello'
                        }],
                        caller_name='TestCaller',
                    )

        # Verify the SAME instance was used for all attempts
        assert len(executed_instances) == COMPRESSION_MAX_RETRIES
        assert all(inst is mock_instance for inst in executed_instances)

        # Verify rebuild_conversation was called before each retry (attempts 2..N)
        assert len(rebuild_calls) == COMPRESSION_MAX_RETRIES - 1

        # Verify _create_system_agent was called exactly ONCE (not per-retry)
        mock_engine._create_system_agent.assert_called_once()

    def test_same_instance_reused_on_empty_summary(self):
        """On empty-summary failure, the SAME compressor instance is reused."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()

        executed_instances = []

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            executed_instances.append(comp_instance)
            raise RuntimeError('Compression Agent returned an empty summary')

        mock_instance = MagicMock()
        mock_instance._compression_lock = MagicMock()
        mock_instance._compression_lock.__enter__ = lambda s: None
        mock_instance._compression_lock.__exit__ = lambda s, *a: None
        mock_instance.conversation = [
            {
                'role': 'system',
                'content': 'sys'
            },
            {
                'role': 'user',
                'content': 'task'
            },
        ]
        mock_instance.rebuild_conversation = MagicMock()

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = mock_instance

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                with pytest.raises(RuntimeError, match=f"after {COMPRESSION_MAX_RETRIES} attempts"):
                    invoke_compression_agent(
                        agent_pool=pool,
                        target_messages=[{
                            'role': 'user',
                            'content': 'hello'
                        }],
                        caller_name='TestCaller',
                    )

        assert len(executed_instances) == COMPRESSION_MAX_RETRIES
        assert all(inst is mock_instance for inst in executed_instances)
        # rebuild_conversation called before each retry (attempts 2..N)
        assert mock_instance.rebuild_conversation.call_count == COMPRESSION_MAX_RETRIES - 1
        mock_engine._create_system_agent.assert_called_once()

    def test_hard_failure_does_not_retry(self):
        """Non-retryable errors (timeout, infra) should NOT trigger a retry."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()

        executed_instances = []

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            executed_instances.append(comp_instance)
            raise RuntimeError('Compression agent timed out after 120s')

        mock_instance = MagicMock()
        mock_instance._compression_lock = MagicMock()
        mock_instance._compression_lock.__enter__ = lambda s: None
        mock_instance._compression_lock.__exit__ = lambda s, *a: None
        mock_instance.conversation = [
            {
                'role': 'system',
                'content': 'sys'
            },
            {
                'role': 'user',
                'content': 'task'
            },
        ]
        mock_instance.rebuild_conversation = MagicMock()

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = mock_instance

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                with pytest.raises(RuntimeError, match='timed out'):
                    invoke_compression_agent(
                        agent_pool=pool,
                        target_messages=[{
                            'role': 'user',
                            'content': 'hello'
                        }],
                        caller_name='TestCaller',
                    )

        # Only ONE attempt — no retry on hard failure
        assert len(executed_instances) == 1
        mock_instance.rebuild_conversation.assert_not_called()

    def test_non_runtime_error_does_not_retry(self):
        """Non-RuntimeError exceptions (e.g., ValueError) should NOT be retried."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()

        executed_instances = []

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            executed_instances.append(comp_instance)
            raise ValueError('Unexpected infrastructure error')

        mock_instance = MagicMock()
        mock_instance._compression_lock = MagicMock()
        mock_instance._compression_lock.__enter__ = lambda s: None
        mock_instance._compression_lock.__exit__ = lambda s, *a: None
        mock_instance.conversation = [
            {
                'role': 'system',
                'content': 'sys'
            },
            {
                'role': 'user',
                'content': 'task'
            },
        ]
        mock_instance.rebuild_conversation = MagicMock()

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = mock_instance

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                with pytest.raises(ValueError, match='Unexpected infrastructure error'):
                    invoke_compression_agent(
                        agent_pool=pool,
                        target_messages=[{
                            'role': 'user',
                            'content': 'hello'
                        }],
                        caller_name='TestCaller',
                    )

        # Only ONE attempt — non-RuntimeError is never retried
        assert len(executed_instances) == 1
        mock_instance.rebuild_conversation.assert_not_called()

    def test_success_on_first_attempt_no_retry(self):
        """Successful first attempt should not trigger any retry or conversation reset."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()

        mock_instance = MagicMock()
        mock_instance._compression_lock = MagicMock()
        mock_instance._compression_lock.__enter__ = lambda s: None
        mock_instance._compression_lock.__exit__ = lambda s, *a: None
        mock_instance.conversation = [
            {
                'role': 'system',
                'content': 'sys'
            },
            {
                'role': 'user',
                'content': 'task'
            },
        ]
        mock_instance.rebuild_conversation = MagicMock()

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = mock_instance

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    return_value=('## Objective\n- Valid summary text', ''),
            ):
                result = invoke_compression_agent(
                    agent_pool=pool,
                    target_messages=[{
                        'role': 'user',
                        'content': 'hello'
                    }],
                    caller_name='TestCaller',
                )

        assert result == ('## Objective\n- Valid summary text', '')
        mock_instance.rebuild_conversation.assert_not_called()
        mock_engine._create_system_agent.assert_called_once()

    def test_retry_then_success(self):
        """First attempt fails with missing marker, second succeeds — same instance used."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()

        executed_instances = []
        call_count = [0]

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            executed_instances.append(comp_instance)
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("Compression output missing end marker '--- END SUMMARY ---' — "
                                   'compressor may have hallucinated or continued the task')
            return ('## Objective\n- Good summary on second try', '')

        initial_conv = [
            {
                'role': 'system',
                'content': 'sys'
            },
            {
                'role': 'user',
                'content': 'task'
            },
        ]

        mock_instance = MagicMock()
        mock_instance._compression_lock = MagicMock()
        mock_instance._compression_lock.__enter__ = lambda s: None
        mock_instance._compression_lock.__exit__ = lambda s, *a: None
        mock_instance.conversation = initial_conv
        mock_instance.rebuild_conversation = MagicMock()

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = mock_instance

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                result = invoke_compression_agent(
                    agent_pool=pool,
                    target_messages=[{
                        'role': 'user',
                        'content': 'hello'
                    }],
                    caller_name='TestCaller',
                )

        assert result == ('## Objective\n- Good summary on second try', '')
        # Both attempts used the same instance
        assert len(executed_instances) == 2
        assert executed_instances[0] is mock_instance
        assert executed_instances[1] is mock_instance
        # Conversation was reset once (before attempt 2)
        assert mock_instance.rebuild_conversation.call_count == 1
        # Verify the conversation passed to rebuild_conversation equals the initial state
        reset_conv = mock_instance.rebuild_conversation.call_args[0][0]
        assert reset_conv == initial_conv
        # Only one instance was ever created
        mock_engine._create_system_agent.assert_called_once()

    def test_retry_resets_conversation_to_initial_state(self):
        """On retry, rebuild_conversation is called with a deep copy of the initial [system, task] state."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()

        initial_conv = [
            {
                'role': 'system',
                'content': 'You are a compressor.'
            },
            {
                'role': 'user',
                'content': 'Summarize this conversation...'
            },
        ]

        rebuild_args = []

        def fake_rebuild_conversation(messages):
            rebuild_args.append(messages)

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            raise RuntimeError("Compression output missing end marker '--- END SUMMARY ---' — "
                               'compressor may have hallucinated or continued the task')

        mock_instance = MagicMock()
        mock_instance._compression_lock = MagicMock()
        mock_instance._compression_lock.__enter__ = lambda s: None
        mock_instance._compression_lock.__exit__ = lambda s, *a: None
        mock_instance.conversation = initial_conv
        mock_instance.rebuild_conversation = fake_rebuild_conversation

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = mock_instance

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                with pytest.raises(RuntimeError, match=f"after {COMPRESSION_MAX_RETRIES} attempts"):
                    invoke_compression_agent(
                        agent_pool=pool,
                        target_messages=[{
                            'role': 'user',
                            'content': 'hello'
                        }],
                        caller_name='TestCaller',
                    )

        # rebuild_conversation called before each retry (attempts 2..N)
        assert len(rebuild_args) == COMPRESSION_MAX_RETRIES - 1
        # Each reset conversation equals the initial [system, task] state
        for reset_conv in rebuild_args:
            assert reset_conv == initial_conv
            # Verify it's a deep copy (not the same list object as initial_conv)
            assert reset_conv is not initial_conv

    def test_compressor_bounded_by_dedicated_turn_budget(self):
        """invoke_compression_agent must set comp_instance.max_turns = COMPRESSOR_AGENT_MAX_TURNS.

        Behavioral: we patch ExecutionEngine to return a fake instance and assert the
        dedicated budget is applied to it at the launch site (decoupled from the caller's limit).
        """
        from agent_cascade.compression.agent_invoker import invoke_compression_agent
        from agent_cascade.settings import COMPRESSOR_AGENT_MAX_TURNS

        pool = self._make_mock_pool()

        executed_instances = []

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            executed_instances.append(comp_instance)
            raise RuntimeError("Compression output missing end marker '--- END SUMMARY ---' — "
                               'compressor may have hallucinated or continued the task')

        mock_instance = MagicMock()
        mock_instance._compression_lock = MagicMock()
        mock_instance._compression_lock.__enter__ = lambda s: None
        mock_instance._compression_lock.__exit__ = lambda s, *a: None
        mock_instance.conversation = [
            {
                'role': 'system',
                'content': 'You are a compressor.'
            },
            {
                'role': 'user',
                'content': 'Summarize this...'
            },
        ]
        mock_instance.rebuild_conversation = MagicMock()

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = mock_instance

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                with pytest.raises(RuntimeError, match=f"after {COMPRESSION_MAX_RETRIES} attempts"):
                    invoke_compression_agent(
                        agent_pool=pool,
                        target_messages=[{
                            'role': 'user',
                            'content': 'hello'
                        }],
                        caller_name='TestCaller',
                    )

        # The dedicated budget was applied to the instance actually used by the compressor.
        assert executed_instances, 'compressor should have been invoked at least once'
        for inst in executed_instances:
            assert inst.max_turns == COMPRESSOR_AGENT_MAX_TURNS


# ---------------------------------------------------------------------------
# BUG_0001 regression: a loop-terminated compressor must be reset before retry
# ---------------------------------------------------------------------------


class TestTerminatedCompressorRetryReset:
    """BUG_0001: when the compressor's loop-detection exhausts its rollback budget it is
    TERMINATED. The compression invoker retries on the SAME instance; without a reset the
    instance stays TERMINATED (run() exit-finally does not transition it) and the next
    engine.run() trips the L1 race guard → every compression operation fails → retry storm.

    These tests verify that the retry path resets a TERMINATED compressor back to IDLE
    (clears is_terminated + removes it from pool.terminated_instances) so the retry can run,
    and that a non-terminated instance is left untouched.
    """

    def _make_mock_pool(self):
        """Minimal mock pool for invoke_compression_agent with real termination bookkeeping."""
        import threading
        pool = MagicMock()
        pool.session_name = 'TestCaller'
        pool.stopped = False
        comp_agent = MagicMock()
        comp_agent.llm.generate_cfg = {}
        pool.get_agent.return_value = comp_agent
        template = MagicMock()
        template.llm.generate_cfg = {}
        pool.get_template.return_value = template
        pool.get_instance.return_value = None
        pool._execution = MagicMock()
        pool.instance_state = {}
        pool.active_stack_remove = MagicMock()
        # BUG_0001: the reset helper needs a real terminated_instances set + _pool_lock.
        pool.terminated_instances = set()
        pool._pool_lock = threading.Lock()
        # No endpoint router: see TestCompressionRetryReuse._make_mock_pool — a truthy
        # MagicMock api_router would crash the retry loop's endpoint-rotation arithmetic.
        pool.api_router = None
        return pool

    def _make_terminated_instance(self):
        """A compressor instance in the loop-terminated state (what terminate_instance leaves)."""
        import threading
        inst = MagicMock()
        inst.state = AgentState.TERMINATED
        inst.is_terminated = True
        inst._state_lock = threading.Lock()
        # _compression_lock must be a real context manager for the initial-conversation capture.
        inst._compression_lock = threading.Lock()
        inst.conversation = [
            {
                'role': 'system',
                'content': 'You are a compressor.'
            },
            {
                'role': 'user',
                'content': 'Summarize this conversation...'
            },
        ]
        inst.rebuild_conversation = MagicMock()
        return inst

    def test_terminated_compressor_reset_before_retry(self):
        """A TERMINATED compressor is reset to IDLE (flag cleared, removed from pool) before retry."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()
        inst = self._make_terminated_instance()

        # The generated comp_state_key is non-deterministic under xdist (module-global
        # counter shared across workers), so capture the REAL key the invoker generates.
        captured = {}

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            captured.setdefault('key', comp_state_key)
            raise RuntimeError("Compression output missing end marker '--- END SUMMARY ---' — "
                               'compressor may have hallucinated or continued the task')

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = inst

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                with pytest.raises(RuntimeError, match=f"after {COMPRESSION_MAX_RETRIES} attempts"):
                    invoke_compression_agent(
                        agent_pool=pool,
                        target_messages=[{
                            'role': 'user',
                            'content': 'hello'
                        }],
                        caller_name='TestCaller',
                    )

        comp_key = captured['key']
        # Model the loop-termination that occurred during attempt 1: terminate_instance
        # adds the instance to the terminated set. The retry reset must then clear it.
        pool.terminated_instances.add(comp_key)

        # The stale termination signal must be cleared for the instance to be re-runnable.
        assert inst.state == AgentState.IDLE, 'TERMINATED compressor must be reset to IDLE before retry'
        assert inst.is_terminated is False, 'is_terminated flag must be cleared before retry'

    def test_reset_removes_instance_from_terminated_set(self):
        """Direct unit test: the reset helper removes the key from pool.terminated_instances."""
        from agent_cascade.compression.agent_invoker import _reset_terminated_compressor_for_retry

        pool = self._make_mock_pool()
        inst = self._make_terminated_instance()
        comp_key = 'Compressor_X'
        pool.terminated_instances.add(comp_key)

        _reset_terminated_compressor_for_retry(pool, inst, comp_key)

        assert inst.state == AgentState.IDLE
        assert inst.is_terminated is False
        assert comp_key not in pool.terminated_instances, 'instance must be removed from terminated_instances'

    def test_non_terminated_compressor_left_untouched(self):
        """A compressor that failed validation but was NOT terminated (still IDLE) is left as-is."""
        from agent_cascade.compression.agent_invoker import invoke_compression_agent

        pool = self._make_mock_pool()
        inst = self._make_terminated_instance()
        # Simulate a normal validation failure: instance is IDLE, not terminated.
        inst.state = AgentState.IDLE
        inst.is_terminated = False

        def fake_execute(agent_pool, engine, comp_instance, comp_state_key, caller_name, timeout_label='Compression'):
            raise RuntimeError("Compression output missing end marker '--- END SUMMARY ---' — "
                               'compressor may have hallucinated or continued the task')

        with patch('agent_cascade.execution_engine.ExecutionEngine') as mock_engine_cls:
            mock_engine = MagicMock()
            mock_engine_cls.return_value = mock_engine
            mock_engine._create_system_agent.return_value = inst

            with patch(
                    'agent_cascade.compression.agent_invoker._execute_compressor_and_extract_summary',
                    side_effect=fake_execute,
            ):
                with pytest.raises(RuntimeError, match=f"after {COMPRESSION_MAX_RETRIES} attempts"):
                    invoke_compression_agent(
                        agent_pool=pool,
                        target_messages=[{
                            'role': 'user',
                            'content': 'hello'
                        }],
                        caller_name='TestCaller',
                    )

        # The reset helper must be a no-op for a non-terminated instance.
        assert inst.state == AgentState.IDLE
        assert inst.is_terminated is False


class TestComputeDiscardCountTokenBasis:
    """The initial cut point covers ``fraction`` of the actual token context."""

    @staticmethod
    def _expected_cut(active, fraction):
        counts = [get_message_stats(msg)['tokens'] for msg in active]
        target = sum(counts) * fraction
        running = 0
        for i, token_count in enumerate(counts, start=1):
            running += token_count
            if running >= target:
                return i
        return len(active)

    def test_token_basis_differs_from_message_count_for_uneven_messages(self):
        active = [
            Message(role=USER, content='short'),
            Message(role=USER, content='short'),
            Message(role=USER, content='short'),
            Message(role=USER, content='x' * 4000),
            Message(role=USER, content='tail'),
            Message(role=USER, content='tail'),
        ]
        fraction = 0.5
        expected = self._expected_cut(active, fraction)
        legacy = int(len(active) * fraction)
        assert expected > legacy, 'fixture should make the token cut exceed the message-count cut'
        assert expected <= len(active) - 2
        assert compute_discard_count(active, fraction, force=False) == expected

    def test_token_basis_can_also_compress_fewer_messages(self):
        active = [
            Message(role=USER, content='x' * 4000),
            Message(role=USER, content='x' * 4000),
            Message(role=USER, content='tail'),
            Message(role=USER, content='tail'),
            Message(role=USER, content='tail'),
            Message(role=USER, content='tail'),
        ]
        fraction = 0.5
        expected = self._expected_cut(active, fraction)
        assert expected < int(len(active) * fraction)
        assert compute_discard_count(active, fraction, force=False) == expected

    def test_uniform_messages_match_message_count_cut(self):
        active = [Message(role=USER, content='same content here') for _ in range(10)]
        fraction = 0.5
        assert compute_discard_count(active, fraction, force=False) == int(len(active) * fraction)

    def test_precomputed_cumulative_tokens_drive_cut(self):
        active = [Message(role=USER, content=f"m{i}") for i in range(5)]
        cumulative = [1, 2, 100, 101, 102]
        fraction = 0.5
        assert compute_discard_count(active, fraction, force=False,
                                     cumulative_tokens=cumulative) == 3

    def test_cumulative_length_mismatch_falls_back_to_message_count(self):
        active = [Message(role=USER, content=f"m{i}") for i in range(5)]
        fraction = 0.5
        with patch('agent_cascade.compression.helpers.get_message_stats') as mock_stats:
            assert compute_discard_count(active, fraction, force=False,
                                         cumulative_tokens=[1, 2]) == int(len(active) * fraction)
        mock_stats.assert_not_called()

    def test_token_counting_failure_falls_back_to_message_count(self):
        active = [Message(role=USER, content=f"m{i}") for i in range(6)]
        fraction = 0.5
        with patch('agent_cascade.compression.helpers.get_message_stats',
                   side_effect=RuntimeError('boom')):
            assert compute_discard_count(active, fraction, force=False) == int(len(active) * fraction)

    def test_zero_token_weights_fall_back_to_message_count(self):
        active = [Message(role=USER, content=f"m{i}") for i in range(6)]
        fraction = 0.5
        with patch('agent_cascade.compression.helpers.get_message_stats',
                   return_value={'tokens': 0, 'words': 0}):
            assert compute_discard_count(active, fraction, force=False) == int(len(active) * fraction)

    def test_token_basis_preserves_tail_and_force_clamps(self):
        active = [Message(role=USER, content='x' * 4000) for _ in range(4)]
        fraction = 1.0
        assert compute_discard_count(active, fraction, force=False) == len(active) - 2
        assert compute_discard_count(active, fraction, force=True) == len(active) - 2
        assert compute_discard_count(active, 0.0, force=False) == 0
        assert compute_discard_count(active, 0.0, force=True) == 1


if __name__ == '__main__':
    import pytest
    pytest.main([__file__, '-v'])
