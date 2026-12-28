"""BUG_0749 (WISH_0018) — tests for scripts/affected_tests.py.

Hermetic: fixture tests/ trees are built in tmp_path; the helper is
imported by path (scripts/ is not a package), mirroring
test_collected_test_count.py. The CLI is exercised via main().
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'affected_tests.py'

_spec = importlib.util.spec_from_file_location('affected_tests', SCRIPT)
at = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(at)


def make_repo(tmp_path, files):
    """files: {relative path under tests/, source} -> repo root."""
    repo = tmp_path / 'repo'
    for name, source in files.items():
        path = repo / 'tests' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8')
    return repo


PATCH_SRC = '''
from unittest.mock import patch

def test_patched():
    with patch('pkg.mod.foo', return_value=1) as m:
        assert m() == 1
'''

PATCH_OBJECT_SRC = '''
from unittest.mock import patch

def test_patch_object():
    with patch.object(obj, 'foo'):
        pass
'''

BARE_SRC = '''
from pkg.mod import foo

def test_bare():
    assert foo() == 1

def test_attr():
    assert mod.foo() == 1
'''

SUBSTRING_SRC = '''
def test_foobar():
    assert foobar() == 1

# foo mentioned in a comment, and "foo" in a string, must not count
X = "foo"
'''

MONKEY_SRC = '''
def test_monkey(monkeypatch):
    monkeypatch.setattr(mod, 'foo', lambda: 1)
'''

FAKE_SRC = '''
def fake_foo():
    return 1

def test_fake():
    assert fake_foo() == 1
'''


def _files(result, symbol='foo'):
    entry = next(r for r in result if r['symbol'] == symbol)
    return entry


def test_patch_found_kind_patch(tmp_path):
    repo = make_repo(tmp_path, {'test_a.py': PATCH_SRC, 'test_b.py': PATCH_OBJECT_SRC})
    result = at.find_affected(repo, ['foo'])
    entry = _files(result)
    assert entry['matched'] is True
    assert [f['path'] for f in entry['files']] == ['tests/test_a.py', 'tests/test_b.py']
    assert all(m['kind'] == 'patch' for f in entry['files'] for m in f['matches'])
    assert all(m['line'] > 1 for f in entry['files'] for m in f['matches'])


def test_bare_reference_found(tmp_path):
    repo = make_repo(tmp_path, {'test_a.py': BARE_SRC})
    entry = _files(at.find_affected(repo, ['foo']))
    assert entry['matched'] is True
    kinds = {m['kind'] for m in entry['files'][0]['matches']}
    assert kinds == {'reference'}
    assert len(entry['files'][0]['matches']) >= 2  # import + bare use / attribute


def test_substring_only_not_matched(tmp_path):
    repo = make_repo(tmp_path, {'test_a.py': SUBSTRING_SRC})
    entry = _files(at.find_affected(repo, ['foo']))
    assert entry['matched'] is False
    assert entry['files'] == []


def test_monkeypatch_and_fake_def(tmp_path):
    repo = make_repo(tmp_path, {'test_m.py': MONKEY_SRC, 'test_f.py': FAKE_SRC})
    entry = _files(at.find_affected(repo, ['foo']))
    by_path = {f['path']: f for f in entry['files']}
    assert {m['kind'] for m in by_path['tests/test_m.py']['matches']} == {'monkeypatch'}
    assert {m['kind'] for m in by_path['tests/test_f.py']['matches']} == {'fake-def'}


def test_unknown_symbol_exit_1(tmp_path):
    repo = make_repo(tmp_path, {'test_a.py': PATCH_SRC})
    assert at.main(['--repo', str(repo), 'no_such_symbol']) == 1


def test_all_matched_exit_0_and_usage_errors(tmp_path):
    repo = make_repo(tmp_path, {'test_a.py': PATCH_SRC})
    assert at.main(['--repo', str(repo), 'foo']) == 0
    assert at.main(['--repo', str(repo), '--symbol', 'foo']) == 0
    assert at.main(['--repo', str(repo), 'foo', 'missing_sym']) == 1
    assert at.main(['--repo', str(tmp_path / 'nope'), 'foo']) == 2
    bare = tmp_path / 'bare_repo'  # exists, but no tests/ -> exit 2
    bare.mkdir()
    assert at.main(['--repo', str(bare), 'foo']) == 2
    assert at.main(['--repo', str(repo), 'not a symbol!']) == 2
    with pytest.raises(SystemExit) as exc:  # no symbols -> argparse usage
        at.main(['--repo', str(repo)])
    assert exc.value.code == 2


def test_json_shape(tmp_path, capsys):
    repo = make_repo(tmp_path, {'test_a.py': PATCH_SRC})
    assert at.main(['--repo', str(repo), '--json', 'foo', 'no_such_symbol']) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload['exit'] == 1
    assert payload['totals'] == {'symbols': 2, 'matched': 1, 'unmatched': 1, 'files': 1}
    assert [s['symbol'] for s in payload['symbols']] == ['foo', 'no_such_symbol']
    assert payload['symbols'][0]['matched'] is True
    assert payload['symbols'][0]['files'][0]['matches'][0]['kind'] == 'patch'
    assert payload['symbols'][1] == {'symbol': 'no_such_symbol', 'matched': False, 'files': []}


def test_text_fallback_for_unparsable_file(tmp_path):
    repo = make_repo(tmp_path, {'test_bad.py': 'def test_x(:\n    with patch("pkg.mod.foo"):\n        pass\n'})
    entry = _files(at.find_affected(repo, ['foo']))
    assert entry['matched'] is True
    assert entry['files'][0]['matches'][0]['kind'] == 'patch'


def test_cli_subprocess_live_example_shape(tmp_path):
    repo = make_repo(tmp_path, {'test_a.py': PATCH_SRC})
    proc = subprocess.run([sys.executable, str(SCRIPT), '--repo', str(repo), 'foo'],
                          capture_output=True, text=True)
    assert proc.returncode == 0
    assert 'tests/test_a.py' in proc.stdout
    assert '(patch)' in proc.stdout
