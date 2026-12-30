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


def test_narrow_candidates_fails_one_passes_other_prefix_difference():
    # Failing order: polluter, filler, victim. Passing order: filler, victim.
    out = pollution_report.narrow_candidates(
        {1: {POLLUTER: 'passed', FILLER1: 'passed', VICTIM: 'failed'},
         2: {FILLER1: 'passed', VICTIM: 'passed'}},
        {1: [POLLUTER, FILLER1, VICTIM], 2: [FILLER1, VICTIM]})
    assert out == {'candidates': [{'victim': VICTIM, 'failing_seed': 1, 'passing_seed': 2,
                                  'candidates': [POLLUTER]}], 'real_failures': []}


def test_narrow_candidates_fails_both_is_real_failure_not_candidate():
    out = pollution_report.narrow_candidates(
        {1: {VICTIM: 'failed'}, 2: {VICTIM: 'failed'}},
        {1: [POLLUTER, VICTIM], 2: [FILLER1, VICTIM]})
    assert out == {'candidates': [], 'real_failures': [VICTIM]}


def test_narrow_candidates_passes_both_nothing():
    out = pollution_report.narrow_candidates(
        {1: {VICTIM: 'passed'}, 2: {VICTIM: 'passed'}},
        {1: [VICTIM], 2: [VICTIM]})
    assert out == {'candidates': [], 'real_failures': []}


def test_narrow_candidates_empty_prefix_difference_honest():
    # Polluter ran before victim in BOTH prefixes: difference is empty.
    out = pollution_report.narrow_candidates(
        {1: {POLLUTER: 'passed', VICTIM: 'failed'},
         2: {POLLUTER: 'passed', VICTIM: 'passed'}},
        {1: [POLLUTER, VICTIM], 2: [POLLUTER, VICTIM]})
    assert out['candidates'] == [{'victim': VICTIM, 'failing_seed': 1, 'passing_seed': 2,
                                 'candidates': []}]
    assert out['real_failures'] == []


def test_cli_prior_results_narrowing_sections(tmp_path):
    first = tmp_path / 'first.xml'
    first.write_text('<testsuites><testsuite>'
                     '<testcase classname="tests.x" name="test_polluter"/>'
                     '<testcase classname="tests.x" name="test_victim"><failure/></testcase>'
                     '<testcase classname="tests.x" name="test_broken"><failure/></testcase>'
                     '</testsuite></testsuites>', encoding='utf-8')
    second = tmp_path / 'second.xml'
    second.write_text('<testsuites><testsuite>'
                      '<testcase classname="tests.x" name="test_victim"/>'
                      '<testcase classname="tests.x" name="test_broken"><failure/></testcase>'
                      '</testsuite></testsuites>', encoding='utf-8')
    out_json = tmp_path / 'report.json'
    proc = _run_cli('--results', first, '--prior-results', second,
                    '--seed', 11, '--prior-seed', 12, '--output', out_json)
    assert proc.returncode == 0, proc.stderr
    assert 'Narrowed candidates' in proc.stdout
    assert f"{VICTIM}: {POLLUTER}" in proc.stdout
    assert 'Real failures (both seeds): 1' in proc.stdout
    assert 'tests.x::test_broken' in proc.stdout
    summary = json.loads(out_json.read_text(encoding='utf-8'))
    assert summary['narrowed_candidates'] == [
        {'victim': VICTIM, 'failing_seed': 11, 'passing_seed': 12, 'candidates': [POLLUTER]}]
    assert summary['real_failures'] == ['tests.x::test_broken']
    assert summary['prior_seed'] == 12


def test_cli_prior_results_empty_difference_honest(tmp_path):
    first = tmp_path / 'first.xml'
    first.write_text('<testsuites><testsuite>'
                     '<testcase classname="tests.x" name="test_polluter"/>'
                     '<testcase classname="tests.x" name="test_victim"><failure/></testcase>'
                     '</testsuite></testsuites>', encoding='utf-8')
    second = tmp_path / 'second.xml'
    second.write_text('<testsuites><testsuite>'
                      '<testcase classname="tests.x" name="test_polluter"/>'
                      '<testcase classname="tests.x" name="test_victim"/>'
                      '</testsuite></testsuites>', encoding='utf-8')
    proc = _run_cli('--results', first, '--prior-results', second, '--seed', 1, '--prior-seed', 2)
    assert proc.returncode == 0, proc.stderr
    assert f"{VICTIM}: (no candidates:" in proc.stdout


def test_distance_n_victim_fails_alone_not_flagged():
    results = {POLLUTER: 'passed', FILLER1: 'passed', FILLER2: 'passed', VICTIM: 'failed'}
    verdicts = {(None, VICTIM): 'failed', (POLLUTER, VICTIM): 'failed',
                (FILLER1, VICTIM): 'failed', (FILLER2, VICTIM): 'failed'}
    assert pollution_report.find_pollution(
        results, [POLLUTER, FILLER1, FILLER2, VICTIM], verdicts) == []
