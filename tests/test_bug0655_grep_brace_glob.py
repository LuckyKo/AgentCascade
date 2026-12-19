"""Regression test for BUG_0655.

grep `include`/`exclude` with brace alternation such as ``*.{cpp,h}`` used to
return a *silent* "No matches found" (false-zero): no backend expands brace
globs when the pattern arrives as argv, so every candidate was filtered out.
The fix rejects brace globs loudly (an explicit parameter error naming the
offending arg and pointing at comma-separated globs, which all backends
support), and the comma-separated form keeps working on both the ripgrep fast
path and the Python fallback.
"""
from unittest.mock import patch

from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager.grep import GrepMixin


def _sanitize(pattern: str) -> str:
    return GrepMixin._sanitize_glob_pattern(pattern)


def test_sanitize_rejects_brace_alternation():
    for bad in ('*.{cpp,h}', '*.{html,js}', '{a,b}.py', '*.{a,{b,c}}'):
        try:
            _sanitize(bad)
        except ValueError as e:
            msg = str(e)
            assert 'brace' in msg, f'{bad}: {e}'
            assert 'comma-separated' in msg, f'{bad}: {e}'
        else:
            raise AssertionError(f'expected ValueError for brace glob {bad!r}')


def test_sanitize_allows_comma_separated_and_simple_globs():
    for good in ('*.cpp,*.h', '*.py', '**/*.py', '*.[ch]', '*'):
        assert _sanitize(good) == good


def _make_tree(tmp_path):
    (tmp_path / 'a.cpp').write_text('needle cpp\n', encoding='utf-8')
    (tmp_path / 'b.h').write_text('needle header\n', encoding='utf-8')
    (tmp_path / 'c.py').write_text('needle python\n', encoding='utf-8')
    return OperationManager(base_dir=str(tmp_path))


def test_grep_include_brace_glob_fails_loudly(tmp_path):
    om = _make_tree(tmp_path)
    out = om.grep(pattern='needle', path='.', include='*.{cpp,h}', ignore_vcs=False)
    assert out.startswith("ERROR: Invalid glob pattern in 'include'"), out
    assert 'brace' in out and 'comma-separated' in out
    assert 'No matches found' not in out


def test_grep_exclude_brace_glob_fails_loudly(tmp_path):
    om = _make_tree(tmp_path)
    out = om.grep(pattern='needle', path='.', exclude='*.{cpp,h}', ignore_vcs=False)
    assert out.startswith("ERROR: Invalid glob pattern in 'exclude'"), out
    assert 'brace' in out
    assert 'No matches found' not in out


def test_grep_count_only_brace_glob_fails_loudly(tmp_path):
    om = _make_tree(tmp_path)
    out = om.grep(pattern='needle', path='.', include='*.{cpp,h}',
                  ignore_vcs=False, count_only=True)
    assert out.startswith("ERROR: Invalid glob pattern in 'include'"), out
    assert 'No matches found' not in out


def test_grep_comma_separated_globs_match_both_files_rg_path(tmp_path):
    om = _make_tree(tmp_path)
    out = om.grep(pattern='needle', path='.', include='*.cpp,*.h', ignore_vcs=False)
    assert 'a.cpp' in out and 'b.h' in out, out
    assert 'c.py' not in out, out


def test_grep_comma_separated_globs_match_both_files_python_fallback(tmp_path):
    om = _make_tree(tmp_path)
    # Force the Python fallback (rg unavailable / unusable) to prove the
    # suggested comma-separated form works there too.
    unavailable = (None, 0, False, False, 0, None, 0, 0)
    with patch.object(OperationManager, '_try_subprocess_grep', return_value=unavailable):
        out = om.grep(pattern='needle', path='.', include='*.cpp,*.h', ignore_vcs=False)
    assert 'a.cpp' in out and 'b.h' in out, out
    assert 'c.py' not in out, out
