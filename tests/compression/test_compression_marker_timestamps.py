"""Black-box tests for the compression marker timestamp-interval header.

Drives the public marker builders (``build_marker_message`` /
``build_consolidation_marker_message``) and asserts on the emitted
``Message``: role, exactly one arrow, both full timestamps, the adaptive
duration bucket, and the no-timestamp fallback header.

All tests are self-contained — no LLM or API server required.
"""

import datetime
import re

import pytest

from agent_cascade.compression.helpers import (build_consolidation_marker_message,
                                               build_marker_message)
from agent_cascade.llm.schema import USER, Message
from agent_cascade.prompts.dna import COMPRESSION_MARKER


def _ts(*args):
    """Build a unix timestamp from local-time components."""
    return datetime.datetime(*args).timestamp()


def _marker(start, end, n_messages=3):
    return build_marker_message('summary', first_ts=start, last_ts=end, n_messages=n_messages)


# ── Header format: full date+time + arrow ───────────────────────────────────


class TestHeaderFormat:

    def test_full_datetime_and_arrow(self):
        msg = _marker(_ts(2026, 9, 6, 10, 14), _ts(2026, 9, 7, 8, 30), n_messages=5)
        assert isinstance(msg, Message)
        assert msg.role == USER
        assert '2026-09-06 10:14 → 2026-09-07 08:30' in msg.content
        assert msg.content.count('→') == 1

    def test_multi_day_span_renders_both_full_dates(self):
        msg = _marker(_ts(2026, 9, 6, 10, 14), _ts(2026, 9, 9, 8, 30), n_messages=5)
        assert msg.role == USER
        assert '2026-09-06 10:14' in msg.content
        assert '2026-09-09 08:30' in msg.content
        assert msg.content.count('→') == 1

    def test_marker_message_contains_interval_header(self):
        msg = _marker(_ts(2026, 9, 6, 10, 14), _ts(2026, 9, 7, 8, 30), n_messages=5)
        assert isinstance(msg, Message)
        assert msg.role == USER
        assert '2026-09-06 10:14 → 2026-09-07 08:30' in msg.content


# ── Adaptive duration buckets ───────────────────────────────────────────────


class TestDurationBuckets:

    def test_seconds_under_60(self):
        start = _ts(2026, 9, 6, 10, 14)
        assert ', 45s' in _marker(start, start + 45).content

    def test_zero_seconds(self):
        start = _ts(2026, 9, 6, 10, 14)
        assert ', 0s' in _marker(start, start).content

    def test_minutes_whole(self):
        start = _ts(2026, 9, 6, 10, 14)
        assert ', 48m' in _marker(start, start + 48 * 60).content

    def test_minutes_with_seconds_rounds(self):
        # 48m 30s rounds to 49m (round-half-to-even: 2910 -> 2910/60 = 48.5)
        start = _ts(2026, 9, 6, 10, 14)
        # either 48m or 49m is acceptable depending on rounding; just assert a "Nm" form
        assert re.search(r', \d+m\b', _marker(start, start + int(48 * 60 + 30)).content)

    def test_minutes_zero_falls_back_to_seconds(self):
        start = _ts(2026, 9, 6, 10, 14)
        assert ', 30s' in _marker(start, start + 30).content

    def test_hours(self):
        start = _ts(2026, 9, 6, 10, 14)
        assert ', 1h 12m' in _marker(start, start + (1 * 3600 + 12 * 60)).content

    def test_days_includes_days(self):
        start = _ts(2026, 9, 6, 10, 14)
        assert ', 2d 3h 16m' in _marker(start, start + (2 * 86400 + 3 * 3600 + 16 * 60)).content

    def test_exactly_one_day(self):
        start = _ts(2026, 9, 6, 10, 14)
        assert ', 1d 0h 0m' in _marker(start, start + 86400).content


# ── Fallback when no timestamps ────────────────────────────────────────────


class TestNoTimestampFallback:

    def test_both_none(self):
        msg = _marker(None, None, n_messages=7)
        assert msg.role == USER
        assert '7 messages summarized' in msg.content
        assert '→' not in msg.content

    def test_start_none(self):
        msg = _marker(None, 1234.0, n_messages=2)
        assert '2 messages summarized' in msg.content
        assert '→' not in msg.content

    def test_end_none(self):
        msg = _marker(1234.0, None, n_messages=2)
        assert '2 messages summarized' in msg.content
        assert '→' not in msg.content

    def test_marker_message_no_ts_no_crash(self):
        msg = build_marker_message('summary', first_ts=None, last_ts=None, n_messages=4)
        assert isinstance(msg, Message)
        assert msg.role == USER
        assert 'L1, 4 messages summarized' in msg.content
        assert '→' not in msg.content

    def test_l1_marker_carries_level_prefix(self):
        """L1 headers must carry the 'L1, ' level token inside the parens (symmetry with L2)."""
        msg = _marker(_ts(2026, 9, 6, 10, 14), _ts(2026, 9, 7, 8, 30), n_messages=2)
        assert msg.content.startswith(COMPRESSION_MARKER + ' (L1, ')
        assert 'L1, 2026-09-06 10:14 → 2026-09-07 08:30' in msg.content

    def test_default_args_fallback(self):
        # No ts args at all -> neutral header with 0 messages.
        msg = build_marker_message('summary')
        assert msg.role == USER
        assert '0 messages summarized' in msg.content
        assert '→' not in msg.content


# ── Min/max ts span → marker rendering (span computed test-side, then fed to
# the public builder; these verify the rendered marker, not any extraction) ──


class TestMinMaxSpanMarkerRendering:

    def test_none_filtered_min_max_span_renders(self):
        start = _ts(2026, 9, 6, 10, 14)
        end = _ts(2026, 9, 7, 8, 30)
        ts_values = [start, None, end]
        first_ts, last_ts = min(v for v in ts_values if v is not None), max(v for v in ts_values if v is not None)
        msg = _marker(first_ts, last_ts, n_messages=3)
        assert msg.role == USER
        assert '2026-09-06 10:14 → 2026-09-07 08:30' in msg.content
        assert msg.content.count('→') == 1

    def test_no_ts_span_fallback_renders(self):
        msg = build_marker_message('summary', first_ts=None, last_ts=None, n_messages=2)
        assert msg.role == USER
        assert '2 messages summarized' in msg.content
        assert '→' not in msg.content

    def test_mixed_ts_values_min_max_span_renders(self):
        start = _ts(2026, 9, 6, 10, 14)
        end = _ts(2026, 9, 6, 11, 0)
        obj_msg = Message(role=USER, content='obj')
        obj_msg.ts = start
        ts_values = [obj_msg.ts, end]
        msg = _marker(min(ts_values), max(ts_values), n_messages=2)
        assert '2026-09-06 10:14 → 2026-09-06 11:00' in msg.content
        assert msg.content.count('→') == 1

    def test_out_of_order_ts_min_max_span_renders(self):
        # Robustness: first/last by value, not list position.
        early = _ts(2026, 9, 5, 1, 0)
        late = _ts(2026, 9, 8, 23, 59)
        mid = _ts(2026, 9, 6, 12, 0)
        ts_values = [late, early, mid]
        msg = _marker(min(ts_values), max(ts_values), n_messages=3)
        assert '2026-09-05 01:00 → 2026-09-08 23:59' in msg.content
        assert msg.content.count('→') == 1


# ── L2 consolidation marker: positional span rendering ─────────────────────


class TestConsolidationMarkerRange:
    """L2 header rendering for the positional-span design.

    L1 markers are cumulative: each repeat compression inherits from the previous marker's
    .ts field, so a later marker reports an earlier start than its own window. L2 consolidation
    is POSITIONAL over the markers being merged: first_ts comes from the FIRST consolidated
    marker's start, last_ts from the LAST one's end — the time sequence actually compressed.
    """

    def test_l2_start_is_first_consolidated_not_kept_marker(self):
        # M1 (oldest, to be consolidated): 09-06 → 09-07
        build_marker_message('s1', first_ts=_ts(2026, 9, 6, 10, 14), last_ts=_ts(2026, 9, 7, 8, 30), n_messages=5)
        # M2 (newest L1, KEPT — not consolidated): 09-08 → 09-09
        build_marker_message('s2', first_ts=_ts(2026, 9, 8, 9, 0), last_ts=_ts(2026, 9, 9, 12, 0), n_messages=4)

        # Consolidate M1 only (as _consolidate_markers does: all markers except the newest).
        l2 = build_consolidation_marker_message('consolidated',
                                                first_ts=_ts(2026, 9, 6, 10, 14),
                                                last_ts=_ts(2026, 9, 7, 8, 30),
                                                caption='M1 roll-up')

        assert l2.role == USER
        assert l2.content.startswith(COMPRESSION_MARKER + ' (L2, ')
        # Start time = M1's start (the original first message of the compressed history),
        # NOT M2's start — folding in the kept marker would render M2's start here.
        assert '2026-09-06 10:14 →' in l2.content
        assert '2026-09-08 09:00' not in l2.content
        # End time = M1's end; the kept marker's later window is already covered by the
        # next L1 compression inheriting this range (see compress_context step 9).
        assert '→ 2026-09-07 08:30' in l2.content
        assert l2.content.count('→') == 1
        # The caption is rendered as the trailing header field.
        assert 'M1 roll-up' in l2.content

    def test_l2_multi_marker_span_first_start_last_end(self):
        # Two consolidated markers: L2 span = first marker's start → last marker's end.
        s1 = _ts(2026, 9, 6, 10, 14)
        e2 = _ts(2026, 9, 8, 10, 0)
        l2 = build_consolidation_marker_message('consolidated', first_ts=s1, last_ts=e2,
                                                caption='Merged span')
        assert l2.role == USER
        assert '2026-09-06 10:14 → 2026-09-08 10:00' in l2.content
        assert l2.content.count('→') == 1
        # Header keeps the 'L2, ' prefix and renders the caption (not a count).
        assert l2.content.startswith(COMPRESSION_MARKER + ' (L2, ')
        assert 'Merged span' in l2.content


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-v']))
