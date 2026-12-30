"""Tests for scripts/shard_balance.py.

Fixture files are built in tmp_path; the helper is imported by path
(scripts/ is not a package).
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'shard_balance.py'

_spec = importlib.util.spec_from_file_location('shard_balance', SCRIPT)
shard_balance = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shard_balance)


def write_inputs(tmp_path, durations, nodeids):
    dur_path = tmp_path / '.test_durations'
    dur_path.write_text(json.dumps(durations), encoding='utf-8')
    collect_path = tmp_path / 'nodeids.txt'
    collect_path.write_text('\n'.join(nodeids) + '\n', encoding='utf-8')
    return dur_path, collect_path


def run_cli(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True, text=True, check=False,
    )


# 8 equal tests over 4 shards: 2 per shard, identical loads.
BALANCED_DURATIONS = {f'tests/test_x.py::test_{i}': 1.0 for i in range(8)}
BALANCED_NODEIDS = list(BALANCED_DURATIONS)


def test_balanced_partition_ok():
    report = shard_balance.check_balance(BALANCED_NODEIDS, BALANCED_DURATIONS, splits=4)
    assert report['ok'] is True
    assert report['problems'] == []
    assert report['spread'] == 0.0
    assert report['shard_durations'] == [2.0, 2.0, 2.0, 2.0]
    assert [len(s) for s in report['shards']] == [2, 2, 2, 2]
    union = [n for shard in report['shards'] for n in shard]
    assert sorted(union) == sorted(BALANCED_NODEIDS)


def test_balanced_cli_exits_zero(tmp_path):
    dur_path, collect_path = write_inputs(tmp_path, BALANCED_DURATIONS, BALANCED_NODEIDS)
    result = run_cli(dur_path, collect_path, '--splits', '4')
    assert result.returncode == 0, result.stderr
    assert 'spread 0.00%' in result.stdout


def test_missing_nodeid_fails():
    durations = dict(BALANCED_DURATIONS)
    del durations[BALANCED_NODEIDS[-1]]
    report = shard_balance.check_balance(BALANCED_NODEIDS, durations, splits=4)
    assert report['ok'] is False
    assert any('missing from durations' in p for p in report['problems'])


def test_missing_nodeid_cli_exits_one(tmp_path):
    durations = dict(BALANCED_DURATIONS)
    del durations[BALANCED_NODEIDS[0]]
    dur_path, collect_path = write_inputs(tmp_path, durations, BALANCED_NODEIDS)
    assert run_cli(dur_path, collect_path).returncode == 1


def test_duplicate_nodeid_fails():
    report = shard_balance.check_balance(
        BALANCED_NODEIDS + [BALANCED_NODEIDS[0]], BALANCED_DURATIONS, splits=4
    )
    assert report['ok'] is False
    assert any('duplicate' in p for p in report['problems'])


def test_duplicate_nodeid_cli_exits_one(tmp_path):
    dur_path, collect_path = write_inputs(
        tmp_path, BALANCED_DURATIONS, BALANCED_NODEIDS + [BALANCED_NODEIDS[0]]
    )
    assert run_cli(dur_path, collect_path).returncode == 1


def test_spread_over_20_fails():
    # One heavy test: greedy puts it alone, other shards get ~1s each.
    durations = {'tests/test_x.py::test_heavy': 20.0}
    durations.update({f'tests/test_x.py::test_{i}': 1.0 for i in range(3)})
    nodeids = list(durations)
    report = shard_balance.check_balance(nodeids, durations, splits=4)
    assert report['shard_durations'] == [20.0, 1.0, 1.0, 1.0]
    assert report['spread'] > 20.0
    assert report['ok'] is False


def test_spread_over_20_cli_exits_one(tmp_path):
    durations = {'tests/test_x.py::test_heavy': 20.0}
    durations.update({f'tests/test_x.py::test_{i}': 1.0 for i in range(3)})
    dur_path, collect_path = write_inputs(tmp_path, durations, list(durations))
    assert run_cli(dur_path, collect_path).returncode == 1


def test_spread_at_20_boundary_passes():
    # Loads 11, 10, 10, 9 -> (11 - 9) / 10 * 100 == 20.0, within the limit.
    durations = {}
    nodeids = []
    for index, total in enumerate((11, 10, 10, 9)):
        nodeid = f'tests/test_x.py::test_shard{index}'
        durations[nodeid] = float(total)
        nodeids.append(nodeid)
    report = shard_balance.check_balance(nodeids, durations, splits=4)
    assert report['spread'] == 20.0
    assert report['ok'] is True


def test_max_spread_configurable():
    durations = {'tests/test_x.py::test_heavy': 20.0}
    durations.update({f'tests/test_x.py::test_{i}': 1.0 for i in range(3)})
    nodeids = list(durations)
    assert shard_balance.check_balance(nodeids, durations, splits=4, max_spread=400.0)['ok']
    assert not shard_balance.check_balance(nodeids, durations, splits=4, max_spread=10.0)['ok']


def test_assign_shards_least_loaded_first():
    durations = {'a': 5.0, 'b': 1.0, 'c': 1.0, 'd': 1.0}
    shards = shard_balance.assign_shards(['a', 'b', 'c', 'd'], durations, splits=2)
    assert shards == [['a'], ['b', 'c', 'd']]


def test_assign_shards_heaviest_first_not_collection_order():
    # Heaviest-first puts 'b' alone in shard 0; collection-order greedy
    # would instead give [['a', 'c', 'd'], ['b']].
    durations = {'a': 1.0, 'b': 5.0, 'c': 1.0, 'd': 1.0}
    shards = shard_balance.assign_shards(['a', 'b', 'c', 'd'], durations, splits=2)
    assert shards == [['b'], ['a', 'c', 'd']]


def test_load_durations_rejects_bad_values(tmp_path):
    bad = tmp_path / 'bad.json'
    bad.write_text(json.dumps({'a': -1.0}), encoding='utf-8')
    try:
        shard_balance.load_durations(bad)
    except ValueError:
        return
    raise AssertionError('negative duration was accepted')
