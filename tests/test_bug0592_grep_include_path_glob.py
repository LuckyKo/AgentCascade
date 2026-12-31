"""Regression test for BUG_0592.

grep ``include``/``exclude`` with a path-prefixed (directory-scoped) glob such as
``.agent_lessons/*.md`` used to return a *silent* "No matches found" (false-zero)
because the ripgrep/GNU backends match the glob against the bare filename only.
The fix makes it fail **loudly** through the public ``OperationManager.grep``
result: an ``ERROR:`` result naming the offending parameter and pointing to
``path`` (the grep tool's documented error-result interface, Q4: prefix +
parameter + reason keyword, never the full production sentence), while
``**``-recursive and bare filename globs keep working.
"""
from agent_cascade.operation_manager import OperationManager


def _grep(tmp_path, **kw):
    (tmp_path / 'sub').mkdir(exist_ok=True)
    (tmp_path / 'sub' / 'foo.md').write_text('needle here\n')
    (tmp_path / 'top.md').write_text('needle here\n')
    return OperationManager(base_dir=str(tmp_path)).grep(
        pattern='needle', path='.', ignore_vcs=False, **kw)


def _assert_error_result(out, param, reason):
    # Structured rejection via the public result: error prefix, named
    # parameter, reason keyword, and no false-zero success text.
    assert out.startswith('ERROR:'), out
    assert f"'{param}'" in out, out
    assert reason in out, out
    assert 'No matches found' not in out, out


def test_grep_include_path_prefixed_globs_fail_loudly(tmp_path):
    for bad in ('.agent_lessons/*.md', 'sub/*.md', 'src/**/*.py'):
        _assert_error_result(_grep(tmp_path, include=bad), 'include', 'path separators')


def test_grep_exclude_path_prefixed_glob_fails_loudly(tmp_path):
    _assert_error_result(_grep(tmp_path, exclude='sub/*.md'), 'exclude', 'path separators')


def test_grep_traversal_and_absolute_globs_fail_loudly(tmp_path):
    for bad in ('..', '../x', '/abs/x', 'C:/x'):
        _assert_error_result(_grep(tmp_path, include=bad), 'include', 'Invalid glob pattern')


def test_grep_recursive_and_bare_globs_still_work(tmp_path):
    out = _grep(tmp_path, include='**/*.md')
    assert 'foo.md' in out and 'top.md' in out, out
    out = _grep(tmp_path, include='*.md')
    assert 'top.md' in out, out
