"""Tests for the self-debugging protocol module."""

from pathlib import Path

from agent_cascade.debug_protocol import (
    DEBUG_PROTOCOL_PROMPT,
    debug_context,
    stuck_trigger_message,
)

# Phase keywords the prompt must advertise (single source of truth for presence checks).
_PHASES = ['REPRODUCE', 'MINIMIZE', 'TRACE', 'HYPOTHESIZE', 'FIX']


def test_prompt_contains_all_phases():
    for phase in _PHASES:
        assert phase in DEBUG_PROTOCOL_PROMPT


def test_stuck_trigger_message_fills_count():
    count = 3
    msg = stuck_trigger_message(count)
    assert f"You've hit the same error {count} times." in msg
    for phase in _PHASES:
        assert phase in msg


def test_debug_context_existing_file(tmp_path: Path):
    src = tmp_path / 'sample.py'
    lines = [f"line {i}\n" for i in range(1, 21)]  # 20 lines
    src.write_text(''.join(lines), encoding='utf-8')

    target = 10
    result = debug_context(str(src), target, error='boom')

    assert result['file_exists'] is True
    assert result['line_count'] == 20
    assert result['error'] == 'boom'
    assert result['source_at_error'] == 'line 10'
    assert 'line 10' in result['surrounding_context']


def test_debug_context_surrounding_radius(tmp_path: Path):
    src = tmp_path / 'sample.py'
    lines = [f"line {i}\n" for i in range(1, 101)]  # 100 lines
    src.write_text(''.join(lines), encoding='utf-8')

    target = 50
    result = debug_context(str(src), target)

    # Target line's neighbours within radius are present; well outside are absent.
    assert 'line 43' in result['surrounding_context']  # radius-7 -> first included line
    assert 'line 57' in result['surrounding_context']  # radius+7 -> last included line
    assert 'line 42' not in result['surrounding_context']
    assert 'line 58' not in result['surrounding_context']


def test_debug_context_missing_file(tmp_path: Path):
    result = debug_context(str(tmp_path / 'nope.py'), 1, error='boom')

    assert result['file_exists'] is False
    assert result['line_count'] == 0
    assert result['source_at_error'] == ''
    assert result['surrounding_context'] == ''
    assert result['error'] == 'boom'


def test_debug_context_line_beyond_count(tmp_path: Path):
    src = tmp_path / 'sample.py'
    src.write_text('a\nb\nc\n', encoding='utf-8')  # 3 lines

    result = debug_context(str(src), 99, error='boom')

    assert result['file_exists'] is True
    assert result['line_count'] == 3
    assert result['source_at_error'] == ''
