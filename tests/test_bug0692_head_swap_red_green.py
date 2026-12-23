"""BUG_0692 — head-swap red/green runner helper."""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import head_swap_red_green as hsr  # noqa: E402

HELPER = Path(__file__).resolve().parents[1] / 'scripts' / 'head_swap_red_green.py'


def _run_helper(repo, *args):
    return subprocess.run([sys.executable, str(HELPER), '--repo', str(repo), *args],
                          capture_output=True, text=True, encoding='utf-8',
                          errors='replace', timeout=180)


def test_module_name_for_packages_and_leaves():
    assert hsr.module_name_for('agent_cascade/foo.py') == 'agent_cascade.foo'
    assert hsr.module_name_for('agent_cascade/tools/__init__.py') == 'agent_cascade.tools'
    assert hsr.module_name_for(r'pkg\sub\leaf.py') == 'pkg.sub.leaf'


def test_module_name_for_rejects_non_py_and_non_identifier():
    with pytest.raises(ValueError):
        hsr.module_name_for('agent_cascade/README.md')
    with pytest.raises(ValueError):
        hsr.module_name_for('my-pkg/mod.py')


def test_map_rc_only_genuine_red_is_success():
    assert hsr.map_rc(1) == 0
    assert hsr.map_rc(0) == 2   # vacuous pass on HEAD
    assert hsr.map_rc(2) == 2   # collection/usage error
    assert hsr.map_rc(5) == 2   # no tests collected


@pytest.fixture()
def head_repo(tmp_path):
    """pkg/mod.py at HEAD lacks `answer`; working tree adds it; test pins it."""
    repo = tmp_path / 'repo'
    (repo / 'pkg').mkdir(parents=True)
    (repo / 'pkg' / '__init__.py').write_text('', encoding='utf-8')
    (repo / 'pkg' / 'mod.py').write_text('def answer():\n    return 41\n', encoding='utf-8')
    (repo / 'test_mod.py').write_text(
        'from pkg.mod import answer\n\n'
        'def test_answer_is_42():\n    assert answer() == 42\n', encoding='utf-8')
    env = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
    for args in (['init', '-q'], ['add', '-A'],
                 ['commit', '-qm', 'head']):
        subprocess.run(['git', '-C', str(repo), *args], check=True,
                       env={**__import__('os').environ, **env}, capture_output=True)
    # Working tree (uncommitted) fixes it; HEAD still returns 41.
    (repo / 'pkg' / 'mod.py').write_text('def answer():\n    return 42\n', encoding='utf-8')
    return repo


def test_genuine_red_exits_zero(head_repo):
    result = _run_helper(head_repo, '--file', 'pkg/mod.py', '--', 'test_mod.py', '-q')
    assert result.returncode == 0, result.stdout + result.stderr


def test_green_on_head_exits_two(head_repo):
    (head_repo / 'test_mod.py').write_text(
        'from pkg.mod import answer\n\n'
        'def test_answer_is_41_on_head():\n    assert answer() == 41\n', encoding='utf-8')
    result = _run_helper(head_repo, '--file', 'pkg/mod.py', '--', 'test_mod.py', '-q')
    assert result.returncode == 2, result.stdout + result.stderr


def test_expect_absent_fails_when_symbol_present_on_head(head_repo):
    result = _run_helper(head_repo, '--file', 'pkg/mod.py',
                         '--expect-absent', 'pkg.mod:answer',
                         '--', 'test_mod.py', '-q')
    assert result.returncode == 2
    assert 'already has' in result.stderr
