"""Check that duration-based test shards are balanced and complete.

Reads a pytest-split durations file (JSON mapping nodeid -> seconds, as
written by ``pytest --store-durations``) and a collect-only nodeid list
(one nodeid per line), assigns nodeids to shards with a least-loaded
greedy rule mirroring pytest-split's ``least_duration`` algorithm
(heaviest first, least-loaded shard), then reports the per-shard
estimated durations.

Exit status is 0 only when every collect-only nodeid has a duration,
no nodeid appears twice, the shard union equals the collect-only set,
and the spread (max - min) / mean of shard estimates is within
``--max-spread`` percent (default 20). Any other outcome exits 1.

Usage:
    python scripts/shard_balance.py .test_durations nodeids.txt [--splits 4]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load_durations(path: str | Path) -> dict[str, float]:
    """Load a pytest-split durations JSON file into {nodeid: seconds}."""
    with open(path, encoding='utf-8') as fh:
        data = json.load(fh)
    if isinstance(data, list):  # pre-v1 format: list of [nodeid, duration] pairs
        data = dict(data)
    if not isinstance(data, dict):
        raise ValueError(f"durations file {path} is not a JSON object")
    durations: dict[str, float] = {}
    for nodeid, value in data.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"duration for {nodeid!r} is not a number: {value!r}")
        if value < 0:
            raise ValueError(f"duration for {nodeid!r} is negative: {value!r}")
        durations[str(nodeid)] = float(value)
    return durations


def load_collect_only(path: str | Path) -> list[str]:
    """Load a collect-only nodeid list, one nodeid per line, in file order."""
    nodeids = []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line:
            nodeids.append(line)
    return nodeids


def find_problems(nodeids: list[str], durations: dict[str, float]) -> list[str]:
    """Return human-readable input problems (duplicates, missing durations)."""
    problems: list[str] = []
    seen: set[str] = set()
    duplicates: set[str] = set()
    for nodeid in nodeids:
        if nodeid in seen:
            duplicates.add(nodeid)
        seen.add(nodeid)
    if duplicates:
        problems.append(f"duplicate nodeids in collect-only list: {sorted(duplicates)}")
    missing = sorted(seen - durations.keys())
    if missing:
        problems.append(f"nodeids missing from durations file: {missing}")
    return problems


def assign_shards(
    nodeids: list[str], durations: dict[str, float], splits: int
) -> list[list[str]]:
    """Assign each nodeid to the currently least-loaded shard (greedy).

    Nodeids without a recorded duration use the mean of the recorded
    durations, mirroring pytest-split's fallback. Ties go to the lowest
    shard index, so the assignment is deterministic for a given input.
    """
    if splits < 1:
        raise ValueError(f"splits must be >= 1, got {splits}")
    known = [d for d in durations.values()]
    fallback = sum(known) / len(known) if known else 1.0
    shards: list[list[str]] = [[] for _ in range(splits)]
    loads = [0.0] * splits
    # Heaviest first, mirroring pytest-split's least_duration algorithm;
    # the sort is stable, so equal durations keep collect-only order.
    for nodeid in sorted(nodeids, key=lambda n: durations.get(n, fallback), reverse=True):
        idx = min(range(splits), key=lambda i: loads[i])
        shards[idx].append(nodeid)
        loads[idx] += durations.get(nodeid, fallback)
    return shards


def shard_durations(
    shards: list[list[str]],
    durations: dict[str, float],
    fallback: float | None = None,
) -> list[float]:
    """Estimated total duration of each shard from recorded durations.

    Nodeids without a recorded duration use the mean of the recorded
    durations (the same fallback assign_shards uses), so the printed
    estimate matches the partition that was built.
    """
    if fallback is None:
        known = list(durations.values())
        fallback = sum(known) / len(known) if known else 1.0
    return [sum(durations.get(nodeid, fallback) for nodeid in shard) for shard in shards]


def compute_spread(shard_loads: list[float]) -> float:
    """Spread in percent: (max - min) / mean * 100. 0.0 when all loads equal."""
    if not shard_loads:
        return 0.0
    mean = sum(shard_loads) / len(shard_loads)
    if mean == 0:
        return 0.0
    return (max(shard_loads) - min(shard_loads)) / mean * 100.0


def check_balance(
    nodeids: list[str],
    durations: dict[str, float],
    splits: int = 4,
    max_spread: float = 20.0,
) -> dict:
    """Validate inputs and shard balance; return a report dict.

    The report always carries ``shards`` (nodeids per shard) and
    ``shard_durations`` when the partition can be built, plus ``ok``,
    ``problems``, ``spread``, and ``max_spread``. ``ok`` is True only
    when there are no problems, the shard union equals the collect-only
    set exactly once each, and the spread is within ``max_spread``.
    """
    problems = find_problems(nodeids, durations)
    shards = assign_shards(nodeids, durations, splits) if nodeids else []
    loads = shard_durations(shards, durations)
    spread = compute_spread(loads)

    union = [nodeid for shard in shards for nodeid in shard]
    if sorted(union) != sorted(nodeids) or len(union) != len(nodeids):
        problems.append('shard union does not equal the collect-only set exactly once')
    if problems:
        ok = False
    else:
        ok = spread <= max_spread
    return {
        'ok': ok,
        'problems': problems,
        'splits': splits,
        'max_spread': max_spread,
        'spread': spread,
        'shards': shards,
        'shard_durations': loads,
        'nodeid_count': len(nodeids),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('durations_path', help='pytest-split durations JSON file')
    parser.add_argument('collect_path', help='collect-only nodeid list, one per line')
    parser.add_argument('--splits', type=int, default=4, help='number of shards (default: 4)')
    parser.add_argument(
        '--max-spread',
        type=float,
        default=20.0,
        help='maximum allowed shard duration spread, percent (default: 20)',
    )
    args = parser.parse_args(argv)

    try:
        durations = load_durations(args.durations_path)
        nodeids = load_collect_only(args.collect_path)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if not nodeids:
        print('ERROR: collect-only list is empty', file=sys.stderr)
        return 1

    report = check_balance(nodeids, durations, args.splits, args.max_spread)
    for index, (shard, load) in enumerate(zip(report['shards'], report['shard_durations']), start=1):
        print(f"shard {index}/{args.splits}: {len(shard)} tests, estimated {load:.2f}s")
    print(
        f"{report['nodeid_count']} nodeids, spread {report['spread']:.2f}% "
        f"(max {args.max_spread:.2f}%)"
    )
    for problem in report['problems']:
        print(f"ERROR: {problem}", file=sys.stderr)
    if not report['problems'] and report['spread'] > args.max_spread:
        print(
            f"ERROR: shard spread {report['spread']:.2f}% exceeds {args.max_spread:.2f}%",
            file=sys.stderr,
        )
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
