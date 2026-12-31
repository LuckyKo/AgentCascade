"""Unit tests for scripts/run_regression.py (mocked git and subprocess)."""

import importlib.util
import os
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
    assert rr.parse_args([]) == (20, [], False, None, False)
    assert rr.parse_args(['--', 'tests/x.py', '-q']) == (20, ['tests/x.py', '-q'], False, None, False)
    assert rr.parse_args(['tests/x.py', '-q']) == (20, ['tests/x.py', '-q'], False, None, False)


def test_parse_args_keep_before_separator_only():
    assert rr.parse_args(['--keep', '5', '--', 'tests/x.py']) == (5, ['tests/x.py'], False, None, False)
    assert rr.parse_args(['--keep=3', '-q']) == (3, ['-q'], False, None, False)
    # After --, --keep is pytest's, forwarded verbatim.
    assert rr.parse_args(['--', '--keep', '1']) == (20, ['--keep', '1'], False, None, False)


def test_parse_args_resume_before_separator_only():
    assert rr.parse_args(['--resume', '--', 'tests/x.py']) == (20, ['tests/x.py'], False, '', False)
    assert rr.parse_args(['--resume=prev.log', '-q']) == (20, ['-q'], False, 'prev.log', False)
    # After --, --resume is pytest's, forwarded verbatim.
    assert rr.parse_args(['--', '--resume']) == (20, ['--resume'], False, None, False)
    assert rr.parse_args(['--', '--resume=x.log']) == (20, ['--resume=x.log'], False, None, False)


def test_parse_args_auto_before_separator_only():
    assert rr.parse_args(['--auto', '--', 'tests/x.py']) == (20, ['tests/x.py'], False, None, True)
    assert rr.parse_args(['--auto', '-q']) == (20, ['-q'], False, None, True)
    # After --, --auto is pytest's, forwarded verbatim.
    assert rr.parse_args(['--', '--auto']) == (20, ['--auto'], False, None, False)
    with pytest.raises(ValueError, match='mutually exclusive'):
        rr.parse_args(['--auto', '--resume'])
    with pytest.raises(ValueError, match='mutually exclusive'):
        rr.parse_args(['--resume=prev.log', '--auto'])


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

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(rr, 'datetime', _FrozenDatetime)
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


def _write_log(path, text):
    path.write_text(text, encoding='utf-8')
    return path


def test_parse_completed_green_both_line_formats(tmp_path):
    log = _write_log(tmp_path / 'prev.log', '\n'.join([
        'tests/foo.py::test_a PASSED [ 12%]',
        'tests/foo.py::test_b SKIPPED [ 25%]',
        '[gw0] [ 37%] PASSED tests/foo.py::test_c',
        '[gw1] [ 50%] XFAIL tests/foo.py::test_d',
        '[gw0] [ 62%] XPASS tests/foo.py::test_e',
        '',
    ]))
    assert rr.parse_completed_green(log) == {
        'tests/foo.py::test_a', 'tests/foo.py::test_b', 'tests/foo.py::test_c',
        'tests/foo.py::test_d', 'tests/foo.py::test_e',
    }


def test_parse_completed_green_excludes_failed_error_and_summary(tmp_path):
    log = _write_log(tmp_path / 'prev.log', '\n'.join([
        'tests/foo.py::test_a PASSED [ 12%]',
        'tests/foo.py::test_bad FAILED [ 25%]',
        '[gw0] [ 37%] ERROR tests/foo.py::test_err',
        'short test summary info',
        'FAILED tests/foo.py::test_bad - AssertionError',
        'FAILED tests/foo.py::test_a - AssertionError',
        '',
    ]))
    assert rr.parse_completed_green(log) == {'tests/foo.py::test_a'}


def test_parse_completed_green_q_log_is_empty(tmp_path):
    log = _write_log(tmp_path / 'prev.log', 'collected 3 items\n\n3 passed in 0.42s\n')
    assert rr.parse_completed_green(log) == set()


def _resume_main(tmp_path, monkeypatch, argv, prev_text, capsys):
    captured = {}

    def fake_popen(command, **kwargs):
        captured['command'] = command
        captured['env'] = kwargs.get('env')
        deselect_path = captured['env'].get('RUN_REGRESSION_DESELECT_FILE') if captured['env'] else None
        captured['deselect_path'] = deselect_path
        captured['deselect_contents'] = (
            Path(deselect_path).read_text(encoding='utf-8') if deselect_path else None
        )
        return _FakeProc(['1 passed\n'], 0)

    monkeypatch.setattr(rr.subprocess, 'Popen', fake_popen)
    log_dir = tmp_path / 'regression'
    log_dir.mkdir()
    previous = _write_log(log_dir / '20261230_160000_abcdef0.log', prev_text)
    code = rr.main(argv, repo_root=tmp_path, log_dir=log_dir, run_git=_fake_git())
    return code, captured, log_dir, previous


def test_main_resume_deselects_green_and_enforces_verbose(tmp_path, monkeypatch):
    prev = ('tests/foo.py::test_a PASSED [ 12%]\n'
            'tests/foo.py::test_b FAILED [ 25%]\n')
    code, captured, log_dir, previous = _resume_main(
        tmp_path, monkeypatch, ['--resume', '--', 'tests/foo.py', '-q'], prev, None)
    assert code == 0
    assert captured['command'] == [
        rr.sys.executable, '-m', 'pytest', 'tests/foo.py', '-v',
        '-p', 'regression_deselect_plugin',
    ]
    assert '--deselect' not in captured['command']
    assert captured['deselect_contents'] == 'tests/foo.py::test_a\n'
    assert captured['env']['PYTHONPATH'].split(os.pathsep)[0] == str(
        Path(__file__).resolve().parents[1] / 'scripts')
    logs = sorted(p for p in log_dir.glob('*.log') if p != previous)
    assert len(logs) == 1
    assert Path(captured['deselect_path']).name == f"{logs[0].stem}.deselect.txt"
    assert not Path(captured['deselect_path']).exists()
    assert list(log_dir.glob('*.deselect.txt')) == []
    text = logs[0].read_text(encoding='utf-8')
    assert f'resumed_from: {previous}' in text
    assert 'resumed_deselected: 1' in text


def test_main_resume_explicit_path_appends_v(tmp_path, monkeypatch):
    prev = '[gw0] [ 12%] PASSED tests/foo.py::test_a\n'
    captured = {}

    def fake_popen(command, **kwargs):
        captured['command'] = command
        captured['env'] = kwargs.get('env')
        deselect_path = captured['env'].get('RUN_REGRESSION_DESELECT_FILE') if captured['env'] else None
        captured['deselect_path'] = deselect_path
        captured['deselect_contents'] = (
            Path(deselect_path).read_text(encoding='utf-8') if deselect_path else None
        )
        return _FakeProc(['0 passed\n'], 5)

    monkeypatch.setattr(rr.subprocess, 'Popen', fake_popen)
    previous = _write_log(tmp_path / 'old.log', prev)
    code = rr.main(['--resume=' + str(previous), 'tests/foo.py'],
                   repo_root=tmp_path, log_dir=tmp_path / 'r', run_git=_fake_git())
    assert code == 5
    assert captured['command'] == [
        rr.sys.executable, '-m', 'pytest', 'tests/foo.py', '-v',
        '-p', 'regression_deselect_plugin',
    ]
    assert captured['deselect_contents'] == 'tests/foo.py::test_a\n'
    logs = list((tmp_path / 'r').glob('*.log'))
    assert len(logs) == 1
    assert Path(captured['deselect_path']).name == f"{logs[0].stem}.deselect.txt"
    assert not Path(captured['deselect_path']).exists()


def test_main_resume_no_log_returns_2(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError('Popen must not run on resume error')

    monkeypatch.setattr(rr.subprocess, 'Popen', boom)
    assert rr.main(['--resume'], repo_root=tmp_path, log_dir=tmp_path / 'missing') == 2
    assert rr.main(['--resume=nope.log'], repo_root=tmp_path, log_dir=tmp_path / 'r') == 2


def test_main_resume_empty_completed_set_returns_2(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError('Popen must not run on resume error')

    monkeypatch.setattr(rr.subprocess, 'Popen', boom)
    log_dir = tmp_path / 'regression'
    log_dir.mkdir()
    _write_log(log_dir / '20261230_160000_abcdef0.log',
               'collected 3 items\n\n3 passed in 0.42s\n')  # -q log: no per-test lines
    assert rr.main(['--resume'], repo_root=tmp_path, log_dir=log_dir) == 2


def test_parse_failed_nodeids_both_formats_deduped_sorted(tmp_path):
    log = _write_log(tmp_path / 'run.log', '\n'.join([
        'tests/foo.py::test_b FAILED [ 25%]',
        '[gw0] [ 37%] ERROR tests/foo.py::test_err',
        'tests/foo.py::test_b FAILED [ 25%]',
        '[gw1] [ 50%] FAILED tests/foo.py::test_a',
        'tests/foo.py::test_ok PASSED [ 62%]',
        '',
    ]))
    assert rr.parse_failed_nodeids(log) == [
        'tests/foo.py::test_a', 'tests/foo.py::test_b', 'tests/foo.py::test_err',
    ]


def test_parse_failed_nodeids_excludes_summary_and_green(tmp_path):
    log = _write_log(tmp_path / 'run.log', '\n'.join([
        'tests/foo.py::test_a PASSED [ 12%]',
        'short test summary info',
        'FAILED tests/foo.py::test_a - AssertionError',
        'ERROR tests/foo.py::test_err - boom',
        '',
    ]))
    assert rr.parse_failed_nodeids(log) == []


@pytest.mark.parametrize('args,expected', [
    (['-n', '2'], ['-n', 'auto']),
    (['-n=2'], ['-n', 'auto']),
    (['--numprocesses', '4'], ['-n', 'auto']),
    (['--numprocesses=4'], ['-n', 'auto']),
    (['tests/x.py', '-n', '2', '-q'], ['tests/x.py', '-q', '-n', 'auto']),
    (['-n', '2', '--numprocesses=3'], ['-n', 'auto']),
    ([], ['-n', 'auto']),
])
def test_normalize_auto_parallel(args, expected):
    assert rr._normalize_auto_parallel(args) == expected


def test_strip_numprocesses():
    assert rr._strip_numprocesses(['-n', '2', 'x', '--numprocesses=3', '--numprocesses', '1']) == ['x']


def _auto_main(tmp_path, monkeypatch, argv, pass1_lines, pass1_rc, pass2_rc=0):
    """Mock Popen: first call emits pass1_lines/rc, second rc=pass2_rc."""
    calls = []

    def fake_popen(command, **kwargs):
        calls.append(list(command))
        if len(calls) == 1:
            return _FakeProc(pass1_lines, pass1_rc)
        return _FakeProc(['2 passed\n'], pass2_rc)

    monkeypatch.setattr(rr.subprocess, 'Popen', fake_popen)
    log_dir = tmp_path / 'regression'
    code = rr.main(argv, repo_root=tmp_path, log_dir=log_dir, run_git=_fake_git())
    return code, calls, sorted(log_dir.glob('*.log'))


def test_main_auto_retests_failures_serially(tmp_path, monkeypatch, capsys):
    pass1 = [
        'tests/foo.py::test_b FAILED [ 25%]\n',
        '[gw0] [ 37%] ERROR tests/foo.py::test_err\n',
        'FAILED tests/foo.py::test_b - AssertionError\n',
    ]
    code, calls, logs = _auto_main(
        tmp_path, monkeypatch, ['--auto', '--', 'tests/foo.py', '-n', '2', '-q'],
        pass1, 1, pass2_rc=0)
    assert code == 0  # pass 2 green wins
    assert len(calls) == 2
    assert calls[0] == [rr.sys.executable, '-m', 'pytest', 'tests/foo.py', '-v', '-n', 'auto']
    assert calls[1] == [
        rr.sys.executable, '-m', 'pytest', 'tests/foo.py', '-v',
        '-n', '0', '-p', 'no:cacheprovider', '-v',
        'tests/foo.py::test_b', 'tests/foo.py::test_err',
    ]
    assert len(logs) == 2
    retest = [p for p in logs if 'auto_retest_of:' in p.read_text(encoding='utf-8')]
    assert len(retest) == 1
    second = retest[0]
    first = [p for p in logs if p != second][0]
    assert 'auto: True' in first.read_text(encoding='utf-8')
    text2 = second.read_text(encoding='utf-8')
    assert f'auto_retest_of: {first}' in text2
    assert 'retest_nodeids: 2' in text2
    assert 'auto: True' in text2
    assert 'exit_code: 0' in text2


def test_main_auto_pass2_exit_code_wins(tmp_path, monkeypatch):
    code, calls, _ = _auto_main(
        tmp_path, monkeypatch, ['--auto', '--', 'tests/foo.py'],
        ['tests/foo.py::test_a FAILED [ 12%]\n'], 1, pass2_rc=1)
    assert code == 1 and len(calls) == 2


def test_main_auto_green_pass1_no_pass2(tmp_path, monkeypatch):
    code, calls, logs = _auto_main(
        tmp_path, monkeypatch, ['--auto', '--', 'tests/foo.py'],
        ['tests/foo.py::test_a PASSED [ 12%]\n'], 0)
    assert code == 0 and len(calls) == 1 and len(logs) == 1
    assert 'auto: True' in logs[0].read_text(encoding='utf-8')


def test_main_auto_no_parseable_failures_no_pass2(tmp_path, monkeypatch, capsys):
    code, calls, logs = _auto_main(
        tmp_path, monkeypatch, ['--auto', '--', 'tests/foo.py'],
        ['collected 0 items\nno tests ran\n'], 5)
    assert code == 5 and len(calls) == 1 and len(logs) == 1
    assert 'no parseable' in capsys.readouterr().err
