#!/usr/bin/env python3
"""BUG_0394 — behavioral pins for the delete_and_insert EOF-append advisory path.

The BUG_0394 false reject came from the LLM Security advisor (not the in-tree code
guard): it saw only the raw ``range_param="0"`` string and misread it as a whole-file
wipe. These tests pin the facts the advisor is given, behaviorally (no magic strings):

  * test_security_prompt_carries_empty_span_note — mirrors security_handler.py:642's
    ``prompt_template.format(...)``: the description computed from the real range
    parser and the raw JSON arguments both reach the advisor's prompt, and the
    parsed span for '0' is classified as an empty (nothing-removed) delete span.
  * test_edit_parse_range_eof_append_semantics — the real contract of
    ``_edit_parse_range``: '0'/'0:' are EOF appends (nothing removed), a single line
    number is INSERT-BEFORE that line (not EOF), ':' deletes the entire file (not an
    append), and '3:3' deletes exactly line 3.

The schema-interpretation guidance (what '0'/'0:'/single-number/':' mean) lives in
the ``edit_file.range`` schema description, not in SECURITY_ADVISOR_PROMPT.
"""

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.operation_manager.file_operations import (  # noqa: E402
    _di_span_summary,
    _edit_parse_range,
)
from agent_cascade.prompts.dna import SECURITY_ADVISOR_PROMPT  # noqa: E402


# ── §b + security_handler.py:642 — the description reaches the advisor's prompt ──


def _di_edit_description(path, range_param, total_lines):
    """Rebuild the edit_file approval description exactly as file_operations.edit_file
    does for delete_and_insert (parse the range, then enrich with the span summary)."""
    start_idx, end_idx = _edit_parse_range(range_param, total_lines)
    span = _di_span_summary(start_idx, end_idx, total_lines)
    return f"Surgical edit to: {path} (mode: delete_and_insert) — {span}"


def test_security_prompt_carries_empty_span_note():
    """The assembled advisor prompt for an edit_file d&i range '0' append must carry
    the computed description (with its span classification) and the raw arguments.
    Mirrors the prompt-format step at security_handler.py:642-648 (same template,
    same slot kwargs) — deterministic, no LLM."""
    assert '{description}' in SECURITY_ADVISOR_PROMPT, \
        'advisor template must keep the {description} slot the span note rides through'
    path = '/w/reports/doc.md'
    total_lines = 25
    description = _di_edit_description(path, '0', total_lines=total_lines)
    args = json.dumps({
        'path': path,
        'match_mode': 'delete_and_insert',
        'range_param': '0',
        'new_content': 'APPEND_A\n',
    })
    prompt = SECURITY_ADVISOR_PROMPT.format(
        tool_name='edit_file',
        description=description,
        arguments=args,
        os_info='Linux 5.0',
        workspace_info='Main workspace: /w\n',
    )
    assert description in prompt, \
        f"computed description must reach the advisor's prompt: {prompt!r}"
    assert args in prompt, \
        f"raw arguments must still be visible to the advisor: {prompt!r}"
    # Behavioral: the parsed '0' span is an empty delete span — nothing removed.
    start_idx, end_idx = _edit_parse_range('0', total_lines)
    assert start_idx == end_idx == total_lines, \
        f"'0' must parse to the empty tail span: {(start_idx, end_idx)}"
    summary = _di_span_summary(start_idx, end_idx, total_lines)
    assert 'EMPTY' in summary and 'removes NOTHING' in summary, \
        f"span summary must classify the tail span as nothing-removed: {summary!r}"


# ── _edit_parse_range semantics — the real range contract (no schema-prose pins) ──


def test_edit_parse_range_eof_append_semantics():
    """Ground the range spec semantics on _edit_parse_range's actual return:
    (start_idx, end_idx) as 0-based slice indices, start inclusive / end exclusive."""
    total_lines = 25
    lines = [f'line{i}' for i in range(1, total_lines + 1)]

    # '0' and '0:' are EOF appends: empty trailing span, nothing removed.
    for spec in ('0', '0:'):
        start_idx, end_idx = _edit_parse_range(spec, total_lines)
        assert lines[start_idx:end_idx] == [], \
            f"spec {spec!r} must remove nothing: {(start_idx, end_idx)}"
    assert _edit_parse_range('0', total_lines) == (total_lines, total_lines), \
        "'0' must append at the tail (empty span after the last line)"
    assert _edit_parse_range('0:', total_lines) == (total_lines, total_lines + 1), \
        "'0:' must append at the tail (beyond-EOF start clamps to an empty span)"

    # A single line number is insert-BEFORE that line, NOT an EOF append.
    start_idx, end_idx = _edit_parse_range('5', total_lines)
    assert (start_idx, end_idx) == (4, 4), \
        f"'5' must be an empty insert point before line 5: {(start_idx, end_idx)}"
    assert start_idx != total_lines, \
        "'5' is insert-before-line-5, not an EOF append"

    # ':' deletes the ENTIRE file (start of file through end), NOT an append.
    start_idx, end_idx = _edit_parse_range(':', total_lines)
    assert (start_idx, end_idx) == (0, total_lines + 1), \
        f"':' must span the whole file: {(start_idx, end_idx)}"
    assert start_idx == 0 and end_idx >= total_lines, \
        "':' must not be an append — it removes every line"

    # '3:3' deletes exactly line 3 (0-based index 2, one line).
    start_idx, end_idx = _edit_parse_range('3:3', total_lines)
    assert (start_idx, end_idx) == (2, 3), \
        f"'3:3' must delete exactly line 3: {(start_idx, end_idx)}"
    assert lines[start_idx:end_idx] == ['line3'], \
        f"'3:3' must remove exactly 'line3': {lines[start_idx:end_idx]!r}"
