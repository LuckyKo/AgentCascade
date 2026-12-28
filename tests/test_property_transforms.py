"""BUG_0737 — property-based invariants for pure compaction transforms (Hypothesis).

Pure/near-pure transforms on the compression path previously had only hand-picked
example tests. These properties generate edge cases and persist counterexamples
(see ``DB_DIR``) so a found counterexample freezes as a regression.

Only guaranteed invariants are asserted. Where a transform is intentionally NOT
idempotent / round-trip-free, the weaker-but-provable invariant is used instead:

- ``_strip_stray_template_tags``: fixpoint (not idempotence) — one pass can splice
  a new tag into existence (e.g. ``<<template>template>`` -> ``<template>``).
- Summary round-trip: precondition is on the POST-strip string, because stripping
  can splice a ``</context_summary>`` into existence.
- L2 caption round-trip: BOTH ``<l2_caption>`` and ``</l2_caption>`` are excluded
  (an opener echoes into the header and hijacks the caption regex).
- No timestamp round-trip property: ``format_marker_timestamp`` is lossy at
  minute granularity and timezone-dependent.

No excluded marker is applied, so this file runs in the default suite.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from hypothesis.database import DirectoryBasedExampleDatabase

from agent_cascade import content_parse as CP
from agent_cascade.compression import helpers as H

# Absolute, cwd-independent examples DB, under repo root. The volatile
# .hypothesis/caches/ and .hypothesis/unicode_data/ siblings are gitignored;
# this database dir is intentionally tracked as a regression guard.
DB_DIR = Path(__file__).resolve().parents[1] / '.hypothesis' / 'bug0737_transforms'

_COMMON = settings(
    max_examples=100,
    deadline=None,  # pytest --timeout=60 is the overall guard; per-example deadlines flake
    database=DirectoryBasedExampleDatabase(DB_DIR),
    suppress_health_check=[HealthCheck.too_slow],
)


# ---------------------------------------------------------------------------
# 1 (E). Summary round-trip: build_marker_message -> extract_summary_from_marker
# ---------------------------------------------------------------------------

@_COMMON
@given(s=st.text())
def test_summary_round_trip(s):
    stripped = H._strip_stray_template_tags(s)
    # Post-strip precondition: extraction splits on the first closing tag, so a
    # closer present after stripping (including one spliced into existence by
    # stripping) would truncate the round-trip.
    assume('</context_summary>' not in stripped)
    msg = H.build_marker_message(s, first_ts=None, last_ts=None, n_messages=0)
    assert H.extract_summary_from_marker(msg) == (stripped.strip() or None)


# ---------------------------------------------------------------------------
# 2 (F). L2 caption round-trip: build_consolidation_marker_message ->
#        extract_l2_caption_from_marker
# ---------------------------------------------------------------------------

@_COMMON
@given(c=st.text())
def test_l2_caption_round_trip(c):
    # Exclude BOTH tags: the opener echoes into the <=80-char header via
    # _one_line_header_field and becomes _L2_CAPTION_RE's first match; the
    # closer truncates the non-greedy caption body.
    assume('<l2_caption>' not in c and '</l2_caption>' not in c)
    msg = H.build_consolidation_marker_message(
        'summary', first_ts=None, last_ts=None, caption=c)
    assert H.extract_l2_caption_from_marker(msg) == (c.strip() or None)


# ---------------------------------------------------------------------------
# 3 (C). _strip_stray_template_tags: fixpoint, not idempotence
# ---------------------------------------------------------------------------

@_COMMON
@given(s=st.text())
def test_strip_stray_template_tags_reaches_fixpoint(s):
    # Each changing application removes >= 10 chars (shortest match
    # ``<template>``), so length is a well-founded measure: iteration must
    # terminate at a tag-free fixed point. Bound by the input length.
    prev = H._strip_stray_template_tags(s)
    for _ in range(len(s) + 2):
        nxt = H._strip_stray_template_tags(prev)
        if nxt == prev:
            break
        prev = nxt
    # Fixpoint implies tag-free: any remaining match would change under re.sub.
    assert H._strip_stray_template_tags(prev) == prev


@_COMMON
@given(x=st.one_of(st.none(), st.integers(), st.booleans(), st.floats()))
def test_strip_stray_template_tags_non_string_passthrough(x):
    assert H._strip_stray_template_tags(x) is x


# ---------------------------------------------------------------------------
# 4 (D). _rewrite_goal_command: idempotence, passthrough, prefix stability
# ---------------------------------------------------------------------------

@_COMMON
@given(x=st.one_of(st.text(), st.none(), st.integers()))
def test_rewrite_goal_command_idempotent(x):
    once = CP._rewrite_goal_command(x)
    assert CP._rewrite_goal_command(once) == once


@_COMMON
@given(x=st.one_of(st.text(), st.none(), st.integers()))
def test_rewrite_goal_command_non_match_and_prefix(x):
    if not isinstance(x, str):
        assert CP._rewrite_goal_command(x) == x
        return
    low = x.lstrip().lower()
    if low != '/goal' and not low.startswith('/goal '):
        # Non-match (incl. '/goals', '/goalx', mid-string '/goal'): byte-identical.
        assert CP._rewrite_goal_command(x) == x
    else:
        # Rewritten output must carry the prefix is_supervisor_task_message detects.
        assert CP._rewrite_goal_command(x).startswith(H._TASK_PREFIX)


# ---------------------------------------------------------------------------
# 5 (A). _one_line_header_field: single-line, length bound (mc >= 1), idempotent
# ---------------------------------------------------------------------------

@_COMMON
@given(text=st.text(), max_chars=st.integers(min_value=1, max_value=120))
def test_one_line_header_field_invariants(text, max_chars):
    result = H._one_line_header_field(text, max_chars)
    assert '\n' not in result
    assert len(result) <= max_chars
    assert H._one_line_header_field(result, max_chars) == result


# ---------------------------------------------------------------------------
# 6 (B). select_markers_for_consolidation: partition, newest kept
# ---------------------------------------------------------------------------

@_COMMON
@given(xs=st.lists(st.integers(), min_size=1))
def test_select_markers_for_consolidation_partition(xs):
    cons, keep = H.select_markers_for_consolidation(xs)
    assert keep == xs[-1]
    assert cons == (xs[:-1] if len(xs) >= 2 else [])
    assert sorted(cons + [keep]) == sorted(xs)


def test_select_markers_for_consolidation_empty_raises():
    with pytest.raises(ValueError):
        H.select_markers_for_consolidation([])
