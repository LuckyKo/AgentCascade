"""Regression test for BUG_0592.

grep `include`/`exclude` with a path-prefixed (directory-scoped) glob such as
``.agent_lessons/*.md`` used to return a *silent* "No matches found" (false-zero)
because the ripgrep/GNU backends match the glob against the bare filename only.
The fix makes it fail **loudly** (an explicit parameter error naming the offending
arg and pointing to `path`), while `**`-recursive and bare filename globs keep working.
"""
from pathlib import Path

from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager.grep import GrepMixin


def _sanitize(pattern: str) -> str:
    return GrepMixin._sanitize_glob_pattern(pattern)


def test_sanitize_rejects_path_prefixed_glob():
    # A directory-scoped glob is not a file-name glob -> rejected loudly.
    for bad in ('.agent_lessons/*.md', 'sub/*.md', 'src/**/*.py'):
        try:
            _sanitize(bad)
        except ValueError as e:
            assert 'path separators' in str(e), f'{bad}: {e}'
        else:
            raise AssertionError(f'expected ValueError for path-prefixed glob {bad!r}')


def test_sanitize_allows_recursive_and_bare_globs():
    # `**`-recursive and bare filename globs stay allowed (no regression).
    assert _sanitize('**/*.py') == '**/*.py'
    assert _sanitize('*.py') == '*.py'
    assert _sanitize('*.py,*.md') == '*.py,*.md'
    assert _sanitize('*') == '*'


def test_sanitize_still_rejects_traversal_and_absolute():
    for bad in ('..', '../x', '/abs/x', 'C:/x'):
        try:
            _sanitize(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f'expected ValueError for {bad!r}')


def test_grep_include_path_glob_fails_loudly(tmp_path):
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'foo.md').write_text('needle here\n')
    om = OperationManager(base_dir=str(tmp_path))
    out = om.grep(pattern='needle', path='.', include='sub/*.md', ignore_vcs=False)
    # Non-silent: names the parameter, points to `path`, and is NOT a false-zero.
    assert out.startswith("ERROR: Invalid glob pattern in 'include'"), out
    assert 'path' in out
    assert 'No matches found' not in out


def test_grep_exclude_path_glob_fails_loudly(tmp_path):
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'foo.md').write_text('needle here\n')
    om = OperationManager(base_dir=str(tmp_path))
    out = om.grep(pattern='needle', path='.', exclude='sub/*.md', ignore_vcs=False)
    assert out.startswith("ERROR: Invalid glob pattern in 'exclude'"), out
    assert 'No matches found' not in out


def test_grep_recursive_glob_still_works(tmp_path):
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'nested.md').write_text('needle here\n')
    om = OperationManager(base_dir=str(tmp_path))
    out = om.grep(pattern='needle', path='.', include='**/*.md', ignore_vcs=False)
    assert 'nested.md' in out, out
