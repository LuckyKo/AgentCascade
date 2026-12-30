"""Unit tests for scripts/run_regression.py (mocked git and subprocess)."""

import importlib.util
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / 'scripts' / 'run_regression.py'
_spec = importlib.util.spec_from_file_location('run_regression', _MODULE_PATH)
assert _spec and _spec.loader
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)

NOW = datetime(2026, 12, 30, 16, 48, 0, tzinfo=timezone.utc)
SHA = '2f7ed0cf6ca428f808d5bc7bb36f2873cf22a259'


def _fake_git(head=(0, SHA + '\n'), status=(0, '')):
    def run_git(args, cwd):
        if args[:2] == ['git', 'rev-parse']:
            return head
        if args[:2] == ['git', 'status']:
            return status
        raise AssertionError(args)

    return run_git


def test_git_info_clean_tree():
    info = rr.git_info(Path('.'), run_git=_fake_git())
    assert info == {'sha': SHA, 'short_sha': '2f7ed0cf', 'dirty': 'False'}


def test_git_info_dirty_tree():
    info = rr.git_info(Path('.'), run_git=_fake_git(status=(0, ' M foo.py\n')))
    assert info['dirty'] == 'True'
    assert info['short_sha'] == '2f7ed0cf'


def test_git_info_fail_soft_on_error():
    def run_git(args, cwd):
        return (128, '')

    info = rr.git_info(Path('.'), run_git=run_git)
    assert info == {'sha': 'unknown', 'short_sha': 'unknown', 'dirty': 'unknown'}


def test_git_info_fail_soft_on_exception():
    def run_git(args, cwd):
        raise FileNotFoundError('git')

    info = rr.git_info(Path('.'), run_git=run_git)
    assert info['sha'] == 'unknown' and info['dirty'] == 'unknown'


def test_build_header_contents():
    header = rr.build_header(
        now=NOW,
        info={'sha': SHA, 'short_sha': '2f7ed0cf', 'dirty': 'True'},
        command=['python', '-m', 'pytest', '-q'],
        repo_root=Path('N:/work/WD/AgentCascade'),
        log_path=Path('logs/regression/x.log'),
    )
    assert 'timestamp: 2026-12-30T16:48:00+00:00' in header
    assert f"git_head: {SHA}" in header
    assert 'git_head_short: 2f7ed0cf' in header
    assert 'dirty: True' in header
    assert 'command: python -m pytest -q' in header


def test_resolve_log_dir_from_repo_root_parent(tmp_path):
    repo = tmp_path / 'AgentCascade'
    repo.mkdir()
    assert rr.resolve_log_dir(repo) == tmp_path / 'AgentWorkspace' / 'logs' / 'regression'


def test_resolve_repo_root_is_parent_of_scripts():
    assert rr.resolve_repo_root(_MODULE_PATH) == Path(__file__).resolve().parents[1]


def test_unique_log_path_and_collision_suffix(tmp_path):
    first = rr.unique_log_path(tmp_path, NOW, '2f7ed0cf')
    assert first.name == '20261230_164800_2f7ed0cf.log'
    first.touch()
    assert rr.unique_log_path(tmp_path, NOW, '2f7ed0cf').name == '20261230_164800_2f7ed0cf-2.log'
    (tmp_path / '20261230_164800_2f7ed0cf-2.log').touch()
    assert rr.unique_log_path(tmp_path, NOW, '2f7ed0cf').name == '20261230_164800_2f7ed0cf-3.log'


def test_prune_logs_keeps_newest_and_spares_foreign_files(tmp_path):
    names = [f"20261230_16480{i}_abcdef0.log" for i in range(5)]
    for name in names:
        (tmp_path / name).touch()
    (tmp_path / 'notes.log').touch()
    (tmp_path / '20261230_164800_abcdef0.txt').touch()
    deleted = rr.prune_logs(tmp_path, keep=2)
    assert [p.name for p in deleted] == names[:3]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        names[3:] + ['20261230_164800_abcdef0.txt', 'notes.log']
    )


def test_prune_logs_prunes_unknown_sha_logs(tmp_path):
    (tmp_path / '20261230_164800_unknown.log').touch()
    (tmp_path / '20261230_164801_abcdef0.log').touch()
    assert [p.name for p in rr.prune_logs(tmp_path, keep=1)] == [
        '20261230_164800_unknown.log'
    ]


def test_prune_logs_noop_when_under_keep_and_missing_dir(tmp_path):
    (tmp_path / '20261230_164800_abcdef0.log').touch()
    assert rr.prune_logs(tmp_path, keep=20) == []
    assert rr.prune_logs(tmp_path / 'missing', keep=20) == []


def test_parse_args_defaults_and_passthrough():
    assert rr.parse_args([]) == (20, [], False)
    assert rr.parse_args(['--', 'tests/x.py', '-q']) == (20, ['tests/x.py', '-q'], False)
    assert rr.parse_args(['tests/x.py', '-q']) == (20, ['tests/x.py', '-q'], False)


def test_parse_args_keep_before_separator_only():
    assert rr.parse_args(['--keep', '5', '--', 'tests/x.py']) == (5, ['tests/x.py'], False)
    assert rr.parse_args(['--keep=3', '-q']) == (3, ['-q'], False)
    # After --, --keep is pytest's, forwarded verbatim.
    assert rr.parse_args(['--', '--keep', '1']) == (20, ['--keep', '1'], False)


def test_parse_args_help_and_bad_keep():
    assert rr.parse_args(['--help'])[2] is True
    with pytest.raises(ValueError):
        rr.parse_args(['--keep'])
    with pytest.raises(ValueError):
        rr.parse_args(['--keep', 'many'])
    with pytest.raises(ValueError):
        rr.parse_args(['--keep', '-1'])


class _FakeProc:
    def __init__(self, lines, returncode):
        self.stdout = iter(lines)
        self._returncode = returncode

    def wait(self):
        return self._returncode


@pytest.mark.parametrize('returncode', [0, 5])
def test_main_exit_code_propagation_and_log(tmp_path, monkeypatch, capsys, returncode):
    captured = {}

    def fake_popen(command, **kwargs):
        captured['command'] = command
        assert kwargs['stderr'] == subprocess.STDOUT
        return _FakeProc(['collected 1 item\n', '1 passed\n'], returncode)

    monkeypatch.setattr(rr.subprocess, 'Popen', fake_popen)
    log_dir = tmp_path / 'regression'
    code = rr.main(
        ['--keep', '20', '--', 'tests/test_shard_balance.py', '-q'],
        repo_root=tmp_path,
        log_dir=log_dir,
        run_git=_fake_git(),
    )
    assert code == returncode
    assert captured['command'] == [
        rr.sys.executable, '-m', 'pytest', 'tests/test_shard_balance.py', '-q',
    ]
    assert '1 passed' in capsys.readouterr().out
    logs = list(log_dir.glob('*.log'))
    assert len(logs) == 1
    text = logs[0].read_text(encoding='utf-8')
    assert f"git_head: {SHA}" in text
    assert 'dirty: False' in text
    assert 'collected 1 item' in text
    assert f"exit_code: {returncode}" in text
    assert 'wall_clock_seconds:' in text
    assert logs[0].name.startswith('20261230_')


def test_main_help_runs_nothing(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError('Popen must not run for --help')

    monkeypatch.setattr(rr.subprocess, 'Popen', boom)
    assert rr.main(['--help'], repo_root=tmp_path, log_dir=tmp_path / 'r') == 0


def test_main_bad_keep_returns_2(tmp_path):
    assert rr.main(['--keep', 'x'], repo_root=tmp_path, log_dir=tmp_path / 'r') == 2
