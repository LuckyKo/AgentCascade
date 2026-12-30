"""Synthetic tests for scripts/pollution_report.py (no live failing test)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import pollution_report  # noqa: E402

POLLUTER = 'tests.x::test_polluter'
VICTIM = 'tests.x::test_victim'


def _verdicts(alone='passed', paired='failed'):
    return {(None, VICTIM): alone, (POLLUTER, VICTIM): paired}


def test_polluter_precedes_victim_flagged():
    results = {POLLUTER: 'passed', VICTIM: 'failed'}
    assert pollution_report.find_pollution(results, [POLLUTER, VICTIM], _verdicts()) == [(POLLUTER, VICTIM)]


def test_reverse_order_not_flagged():
    results = {POLLUTER: 'passed', VICTIM: 'failed'}
    assert pollution_report.find_pollution(results, [VICTIM, POLLUTER], _verdicts()) == []


def test_victim_fails_alone_not_flagged():
    results = {POLLUTER: 'passed', VICTIM: 'failed'}
    assert pollution_report.find_pollution(results, [POLLUTER, VICTIM], _verdicts(alone='failed')) == []


def test_paired_pass_not_flagged():
    results = {POLLUTER: 'passed', VICTIM: 'failed'}
    assert pollution_report.find_pollution(results, [POLLUTER, VICTIM], _verdicts(paired='passed')) == []


def test_empty_results_and_no_failures():
    assert pollution_report.find_pollution({}, [POLLUTER], {}) == []
    assert pollution_report.find_pollution({POLLUTER: 'passed'}, [POLLUTER], {}) == []


def test_parse_junit_and_load_reruns(tmp_path):
    junit = tmp_path / 'results.xml'
    junit.write_text(
        '<testsuites><testsuite><testcase classname="tests.x" name="test_polluter"/>'
        '<testcase classname="tests.x" name="test_victim"><failure/></testcase></testsuite></testsuites>',
        encoding='utf-8',
    )
    results, order = pollution_report.parse_junit(junit)
    assert order == [POLLUTER, VICTIM]
    assert results == {POLLUTER: 'passed', VICTIM: 'failed'}

    reruns = tmp_path / 'reruns.json'
    reruns.write_text(json.dumps({'alone': {VICTIM: 'passed'}, 'paired': [[POLLUTER, VICTIM, 'failed']]}), encoding='utf-8')
    assert pollution_report.load_rerun_verdicts(reruns) == _verdicts()


def _run_cli(*args):
    return subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts' / 'pollution_report.py'), *map(str, args)],
                          capture_output=True, text=True)


def _order_file(tmp_path, order):
    path = tmp_path / 'order.txt'
    path.write_text('\n'.join(order), encoding='utf-8')
    return path


def test_cli_exit_zero_with_pairs_and_empty(tmp_path):
    junit = tmp_path / 'r.xml'
    junit.write_text('<testsuites><testsuite><testcase classname="tests.x" name="test_victim"><failure/></testcase></testsuite></testsuites>', encoding='utf-8')
    reruns = tmp_path / 'reruns.json'
    reruns.write_text(json.dumps({'alone': {VICTIM: 'passed'}, 'paired': {f"{POLLUTER}|{VICTIM}": 'failed'}}), encoding='utf-8')
    proc = _run_cli('--results', junit, '--reruns', reruns, '--order', _order_file(tmp_path, [POLLUTER, VICTIM]), '--seed', 7)
    assert proc.returncode == 0 and POLLUTER in proc.stdout

    empty = tmp_path / 'empty.xml'
    empty.write_text('<testsuites/>', encoding='utf-8')
    proc = _run_cli('--results', empty)
    assert proc.returncode == 0 and 'No results' in proc.stdout


def test_cli_exit_two_on_usage_error(tmp_path):
    assert _run_cli('--results', tmp_path / 'missing.xml').returncode == 2
    assert _run_cli('--bogus').returncode == 2


@pytest.mark.parametrize('outcome', ['passed', 'skipped'])
def test_non_failed_victim_not_flagged(outcome):
    assert pollution_report.find_pollution({VICTIM: outcome}, [POLLUTER, VICTIM], _verdicts()) == []


# Distance-N: polluter 2+ positions before victim, with fillers between.
# find_pollution scans order[:index], so only the polluter's paired
# failure flags it; fillers paired-pass and must not be flagged.
FILLER1 = 'tests.x::test_filler1'
FILLER2 = 'tests.x::test_filler2'


def test_distance_n_polluter_flagged_only():
    results = {POLLUTER: 'passed', FILLER1: 'passed', FILLER2: 'passed', VICTIM: 'failed'}
    verdicts = {(None, VICTIM): 'passed', (POLLUTER, VICTIM): 'failed',
                (FILLER1, VICTIM): 'passed', (FILLER2, VICTIM): 'passed'}
    assert pollution_report.find_pollution(
        results, [POLLUTER, FILLER1, FILLER2, VICTIM], verdicts) == [(POLLUTER, VICTIM)]


def test_distance_n_victim_fails_alone_not_flagged():
    results = {POLLUTER: 'passed', FILLER1: 'passed', FILLER2: 'passed', VICTIM: 'failed'}
    verdicts = {(None, VICTIM): 'failed', (POLLUTER, VICTIM): 'failed',
                (FILLER1, VICTIM): 'failed', (FILLER2, VICTIM): 'failed'}
    assert pollution_report.find_pollution(
        results, [POLLUTER, FILLER1, FILLER2, VICTIM], verdicts) == []
