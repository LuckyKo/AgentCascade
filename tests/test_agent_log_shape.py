import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.agent_log_shape import (
    DEFAULT_CHAR_CAP,
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_PAYLOAD,
    DEFAULT_MAX_TOTAL_BYTES,
    classify_shape,
    main,
    scan_logs,
)

ROOT = Path(__file__).resolve().parents[1]


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        for rec in records:
            fh.write(rec if isinstance(rec, str) else json.dumps(rec))
            fh.write('\n')
    return path


# ---------------------------------------------------------------- classify

@pytest.mark.parametrize('msg,expected', [
    ({'role': 'assistant', 'content': 'hello'}, 'text-only'),
    ({'role': 'assistant', 'content': 'hello', 'reasoning_content': 'thought'}, 'text-only'),
    ({'role': 'assistant', 'content': '', 'function_call': {'name': 'x'}}, 'tool-calling'),
    ({'role': 'assistant', 'content': 'text', 'tool_calls': [{'id': '1'}]}, 'tool-calling'),
    ({'role': 'assistant', 'content': '', 'extra': {'tool_calls': [{'id': '1'}]}}, 'tool-calling'),
    ({'role': 'assistant', 'content': '', 'reasoning_content': 'thinking'}, 'reasoning-only'),
    ({'role': 'assistant', 'content': ''}, 'other'),
    ({'role': 'assistant', 'content': '', 'reasoning_content': ''}, 'other'),
    ({'role': 'assistant'}, 'other'),
    ({'role': 'assistant', 'content': None}, 'other'),
    ({'role': 'assistant', 'content': ['not', 'a', 'string']}, 'other'),
    ({}, 'other'),
    (None, 'other'),
    ('assistant', 'other'),
    (42, 'other'),
    # Empty tool-call slots do not make a message tool-calling.
    ({'role': 'assistant', 'content': 'hi', 'function_call': None, 'tool_calls': [], 'extra': {'tool_calls': []}}, 'text-only'),
    ({'role': 'assistant', 'content': '', 'extra': 'not-a-dict'}, 'other'),
    # Tool call wins over text content.
    ({'role': 'assistant', 'content': 'announcing', 'function_call': {'name': 'x'}}, 'tool-calling'),
])
def test_classify_shape(msg, expected):
    assert classify_shape(msg) == expected


def test_defaults_documented():
    assert DEFAULT_MAX_FILE_BYTES == 32 * 1024 * 1024
    assert DEFAULT_MAX_TOTAL_BYTES == 256 * 1024 * 1024
    assert DEFAULT_CHAR_CAP == 6000
    assert DEFAULT_MAX_PAYLOAD == 10000


# ---------------------------------------------------------------- scan_logs

@pytest.fixture()
def mixed_log(tmp_path):
    return _write_jsonl(tmp_path / 'alpha.jsonl', [
        {'metadata': {'agent': 'coder'}},
        {'role': 'user', 'content': 'do it'},
        {'role': 'assistant', 'content': 'first answer'},
        {'role': 'assistant', 'content': '', 'function_call': {'name': 'shell_cmd'}},
        {'role': 'assistant', 'content': '', 'reasoning_content': 'hmm'},
        {'role': 'assistant', 'content': '', 'extra': {'tool_calls': [{'id': '1'}]}},
        {'role': 'assistant', 'content': ''},
        'not json {',
        {'role': 'function', 'content': 'result'},
        '[1, 2, 3]',
        '',
    ])


def test_scan_counts_only_assistant_and_malformed(mixed_log):
    result = scan_logs([mixed_log])
    assert result['counts'] == {
        'text-only': 1, 'tool-calling': 2, 'reasoning-only': 1, 'other': 1}
    assert result['malformed_lines'] == 2  # bad JSON + non-dict JSON
    assert result['files_scanned'] == 1
    assert result['truncated'] is False
    assert result['bytes_scanned'] == mixed_log.stat().st_size


def test_payload_rows_role_shape_content_source(mixed_log):
    result = scan_logs([mixed_log])
    assert [row['source'] for row in result['payload']] == [
        'alpha#3', 'alpha#4', 'alpha#5', 'alpha#6', 'alpha#7']
    assert result['payload'][0] == {
        'role': 'assistant', 'shape': 'text-only',
        'content': 'first answer', 'source': 'alpha#3'}
    assert result['payload'][1]['shape'] == 'tool-calling'
    assert result['payload'][2]['shape'] == 'reasoning-only'


def test_scan_dir_sorted_and_deterministic(tmp_path):
    _write_jsonl(tmp_path / 'b.jsonl', [{'role': 'assistant', 'content': 'b'}])
    _write_jsonl(tmp_path / 'a.jsonl', [{'role': 'assistant', 'content': 'a'}])
    _write_jsonl(tmp_path / 'ignore.txt', [{'role': 'assistant', 'content': 'x'}])
    _write_jsonl(tmp_path / 'sub' / 'c.jsonl', [{'role': 'assistant', 'content': 'c'}])
    result = scan_logs([tmp_path])
    assert [row['source'] for row in result['payload']] == ['a#1', 'b#1']
    assert result['counts']['text-only'] == 2


def test_oversized_file_skipped(tmp_path):
    big = _write_jsonl(tmp_path / 'big.jsonl', [{'role': 'assistant', 'content': 'big' * 20}])
    small = _write_jsonl(tmp_path / 'small.jsonl', [{'role': 'assistant', 'content': 'small'}])
    assert big.stat().st_size > small.stat().st_size
    result = scan_logs([big, small], max_file_bytes=small.stat().st_size)
    assert result['files_skipped_oversized'] == 1
    assert result['files_scanned'] == 1
    assert result['counts']['text-only'] == 1
    assert result['payload'][0]['source'] == 'small#1'


def test_total_budget_truncates_and_reports(tmp_path):
    first = _write_jsonl(tmp_path / 'a.jsonl', [{'role': 'assistant', 'content': 'a'}])
    second = _write_jsonl(tmp_path / 'b.jsonl', [{'role': 'assistant', 'content': 'b'}])
    budget = first.stat().st_size  # exactly one file fits
    result = scan_logs([first, second], max_total_bytes=budget)
    assert result['truncated'] is True
    assert result['files_scanned'] == 1
    assert result['counts']['text-only'] == 1
    assert result['payload'][0]['source'] == 'a#1'


def test_char_cap_truncates_payload_content(tmp_path):
    path = _write_jsonl(tmp_path / 'cap.jsonl',
                        [{'role': 'assistant', 'content': 'abcdefghij'}])
    result = scan_logs([path], char_cap=4)
    assert result['payload'][0]['content'] == 'abcd'
    assert result['counts']['text-only'] == 1


def test_max_payload_caps_rows_but_counts_continue(tmp_path):
    path = _write_jsonl(tmp_path / 'many.jsonl',
                        [{'role': 'assistant', 'content': f'turn {i}'} for i in range(5)])
    result = scan_logs([path], max_payload=2)
    assert len(result['payload']) == 2
    assert result['payload_truncated'] is True
    assert result['counts']['text-only'] == 5


def test_shape_filter_filters_payload_only(tmp_path):
    path = _write_jsonl(tmp_path / 'mix.jsonl', [
        {'role': 'assistant', 'content': 'text'},
        {'role': 'assistant', 'content': '', 'tool_calls': [{'id': '1'}]},
    ])
    result = scan_logs([path], shape='tool-calling')
    assert result['counts'] == {
        'text-only': 1, 'tool-calling': 1, 'reasoning-only': 0, 'other': 0}
    assert [row['shape'] for row in result['payload']] == ['tool-calling']


def test_scan_empty_and_missing(tmp_path):
    assert scan_logs([tmp_path / 'nope.jsonl'])['files_scanned'] == 0
    assert scan_logs([])['counts'] == {
        'text-only': 0, 'tool-calling': 0, 'reasoning-only': 0, 'other': 0}


def test_scan_invalid_shape_raises(tmp_path):
    with pytest.raises(ValueError):
        scan_logs([tmp_path], shape='nope')


# ---------------------------------------------------------------- CLI

def _run_cli(*args):
    return subprocess.run(
        [sys.executable, '-m', 'tools.agent_log_shape', *map(str, args)],
        cwd=ROOT, capture_output=True, text=True)


def test_cli_counts_and_exit_zero(mixed_log, tmp_path):
    out = tmp_path / 'payload.jsonl'
    proc = _run_cli(mixed_log, '--payload', out)
    assert proc.returncode == 0, proc.stderr
    assert 'text-only: 1' in proc.stdout
    assert 'tool-calling: 2' in proc.stdout
    assert 'reasoning-only: 1' in proc.stdout
    assert 'malformed_lines: 2' in proc.stdout
    assert 'truncated: false' in proc.stdout
    rows = [json.loads(line) for line in out.read_text(encoding='utf-8').splitlines()]
    assert len(rows) == 5
    assert rows[0]['source'] == 'alpha#3'


def test_cli_shape_and_char_cap(mixed_log, tmp_path):
    out = tmp_path / 'payload.jsonl'
    proc = _run_cli(mixed_log, '--shape', 'text-only', '--char-cap', '3', '--payload', out)
    assert proc.returncode == 0, proc.stderr
    rows = [json.loads(line) for line in out.read_text(encoding='utf-8').splitlines()]
    assert rows == [{'role': 'assistant', 'shape': 'text-only',
                     'content': 'fir', 'source': 'alpha#3'}]
    # Counts still cover all shapes.
    assert 'tool-calling: 2' in proc.stdout


def test_cli_usage_errors_exit_2(mixed_log):
    assert _run_cli().returncode == 2
    assert _run_cli(mixed_log, '--shape', 'bogus').returncode == 2
    assert _run_cli(mixed_log, '--char-cap', '-1').returncode == 2
    assert _run_cli(mixed_log / 'missing.jsonl').returncode == 2


def test_main_returns_zero_on_truncated_scan(tmp_path, capsys):
    first = _write_jsonl(tmp_path / 'a.jsonl', [{'role': 'assistant', 'content': 'a'}])
    second = _write_jsonl(tmp_path / 'b.jsonl', [{'role': 'assistant', 'content': 'b'}])
    assert main([str(first), str(second), '--max-total-mb', '0.000001']) == 0
    assert 'truncated: true' in capsys.readouterr().out
