"""Nightly random-order pollution report (stdlib only).

Report format: JUnit XML (pytest's built-in ``--junitxml``), chosen over
pytest-json-report because the latter is not a dependency and JUnit needs
no extra pin. Testcases appear in execution order, so the XML document
order doubles as the recorded run order unless ``--order`` is given.

``find_pollution(results, order, rerun_verdicts)`` flags a polluter ->
victim pair when a test failed in the shuffled run, passes when re-run
alone, and fails again when re-run paired with the polluter. A test that
fails alone, or has no paired re-run evidence, is not order-coupled.

Rerun verdicts are keyed by ``(polluter, victim)`` tuples; the alone
re-run uses ``(None, victim)``. On disk (``--reruns`` JSON)::

    {"seed": 123,
     "alone": {"tests.x::test_victim": "passed"},
     "paired": {"tests.x::test_polluter|tests.x::test_victim": "failed"}}

``paired`` also accepts a list of ``[polluter, victim, outcome]`` rows.

CLI exit codes: 0 always on a successful parse (report-only, even when
pairs are found); 2 on usage errors (bad args, missing/malformed files).
"""

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

_PASSED = {'passed', 'pass', 'ok', 'success'}
_FAILED = {'failed', 'fail', 'failure', 'error', 'errors'}


def _outcome(value):
    if isinstance(value, str):
        low = value.strip().lower()
        if low in _PASSED:
            return 'passed'
        if low in _FAILED:
            return 'failed'
    return None


def find_pollution(results, order, rerun_verdicts):
    """Return ordered ``[(polluter, victim), ...]`` pairs.

    ``results`` maps test id -> outcome ("passed"/"failed"/"skipped");
    ``order`` is the shuffled execution order; ``rerun_verdicts`` maps
    ``(polluter_or_None, victim)`` -> outcome. Empty ``results`` (nothing
    collected) and results with no failing victims both yield ``[]``.
    """
    if not results:
        return []
    verdicts = rerun_verdicts or {}
    pairs, seen = [], set()
    for index, victim in enumerate(order or []):
        if _outcome(results.get(victim)) != 'failed':
            continue
        if _outcome(verdicts.get((None, victim))) != 'passed':
            continue  # fails alone (or no alone evidence): not order-coupled
        for polluter in order[:index]:
            if _outcome(verdicts.get((polluter, victim))) == 'failed':
                pair = (polluter, victim)
                if pair not in seen:
                    seen.add(pair)
                    pairs.append(pair)
    return pairs


def parse_junit(path):
    """Parse a JUnit XML file into ``(results, order)``.

    Test id is ``classname::name``; a testcase with a ``failure`` or
    ``error`` child is failed, ``skipped`` is skipped, else passed.
    """
    root = ET.parse(path).getroot()
    results, order = {}, []
    for case in root.iter('testcase'):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        if case.find('failure') is not None or case.find('error') is not None:
            outcome = 'failed'
        elif case.find('skipped') is not None:
            outcome = 'skipped'
        else:
            outcome = 'passed'
        results[test_id] = outcome
        order.append(test_id)
    return results, order


def load_rerun_verdicts(path):
    """Load a ``--reruns`` JSON file into ``{(polluter, victim): outcome}``."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    verdicts = {}
    for victim, outcome in (data.get('alone') or {}).items():
        verdicts[(None, victim)] = outcome
    paired = data.get('paired') or {}
    if isinstance(paired, dict):
        for key, outcome in paired.items():
            polluter, _, victim = key.partition('|')
            verdicts[(polluter, victim)] = outcome
    else:
        for row in paired:
            polluter, victim, outcome = row
            verdicts[(polluter, victim)] = outcome
    return verdicts


def summarize(results, order, rerun_verdicts, seed=None):
    pairs = find_pollution(results, order, rerun_verdicts)
    return {
        'seed': seed,
        'total': len(results),
        'failed': sorted(t for t, o in results.items() if _outcome(o) == 'failed'),
        'pairs': [{'polluter': p, 'victim': v} for p, v in pairs],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='Summarize random-order pollution.')
    parser.add_argument('--results', required=True, help='JUnit XML from the shuffled run')
    parser.add_argument('--order', help='Text file, one test id per line (default: JUnit order)')
    parser.add_argument('--reruns', help='JSON file of alone/paired re-run verdicts')
    parser.add_argument('--seed', type=int, help='Random-order seed recorded for the run')
    parser.add_argument('--output', help='Write the JSON summary here as well as stdout')
    args = parser.parse_args(argv)

    try:
        results, order = parse_junit(args.results)
        if args.order:
            order = [line.strip() for line in Path(args.order).read_text(encoding='utf-8').splitlines() if line.strip()]
        verdicts = load_rerun_verdicts(args.reruns) if args.reruns else {}
    except (OSError, ET.ParseError, json.JSONDecodeError, ValueError) as exc:
        print(f"pollution_report: error: {exc}", file=sys.stderr)
        return 2

    summary = summarize(results, order, verdicts, seed=args.seed)
    if not results:
        print('No results: no pollution found (empty results file).')
    elif not summary['pairs']:
        print(f"No polluter-victim pairs found among {summary['total']} results"
              + (f" (seed {args.seed})" if args.seed is not None else '') + '.')
    else:
        print(f"Pollution pairs (seed {args.seed}):")
        for pair in summary['pairs']:
            print(f"  {pair['polluter']} -> {pair['victim']}")
    if summary['failed']:
        print(f"Failed in shuffled run: {len(summary['failed'])}")
    if args.output:
        Path(args.output).write_text(json.dumps(summary, indent=2), encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
