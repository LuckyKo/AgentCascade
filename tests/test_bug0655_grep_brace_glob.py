"""Regression test for BUG_0655.

grep ``include``/``exclude`` with brace alternation such as ``*.{cpp,h}`` used to
return a *silent* "No matches found" (false-zero): no backend expands brace
globs when the pattern arrives as argv, so every candidate was filtered out.
The fix rejects brace globs loudly through the public ``OperationManager.grep``
result (``ERROR:`` + parameter + brace/comma-separated reason, Q4), and the
comma-separated form keeps working on both the ripgrep fast path and the
Python fallback.
"""
from unittest.mock import patch

from agent_cascade.operation_manager import OperationManager


def _make_tree(tmp_path):
    (tmp_path / 'a.cpp').write_text('needle cpp\n', encoding='utf-8')
    (tmp_path / 'b.h').write_text('needle header\n', encoding='utf-8')
    (tmp_path / 'c.py').write_text('needle python\n', encoding='utf-8')
    return OperationManager(base_dir=str(tmp_path))


def _assert_error_result(out, param):
    assert out.startswith('ERROR:'), out
    assert f"'{param}'" in out, out
    assert 'brace' in out and 'comma-separated' in out, out
    assert 'No matches found' not in out, out


def test_grep_include_brace_globs_fail_loudly(tmp_path):
    om = _make_tree(tmp_path)
    for bad in ('*.{cpp,h}', '*.{html,js}', '{a,b}.py', '*.{a,{b,c}}'):
        _assert_error_result(om.grep(pattern='needle', path='.', include=bad, ignore_vcs=False), 'include')


def test_grep_exclude_brace_glob_fails_loudly(tmp_path):
    om = _make_tree(tmp_path)
    _assert_error_result(om.grep(pattern='needle', path='.', exclude='*.{cpp,h}', ignore_vcs=False), 'exclude')


def test_grep_count_only_brace_glob_fails_loudly(tmp_path):
    om = _make_tree(tmp_path)
    _assert_error_result(
        om.grep(pattern='needle', path='.', include='*.{cpp,h}', ignore_vcs=False, count_only=True), 'include')


def test_grep_comma_separated_globs_match_both_files_rg_path(tmp_path):
    om = _make_tree(tmp_path)
    out = om.grep(pattern='needle', path='.', include='*.cpp,*.h', ignore_vcs=False)
    assert 'a.cpp' in out and 'b.h' in out, out
    assert 'c.py' not in out, out


def test_grep_comma_separated_globs_match_both_files_python_fallback(tmp_path):
    om = _make_tree(tmp_path)
    # Force the Python fallback at the subprocess boundary: no rg binary.
    import shutil
    with patch.object(shutil, 'which', lambda name, **k: None):
        out = om.grep(pattern='needle', path='.', include='*.cpp,*.h', ignore_vcs=False)
    assert 'a.cpp' in out and 'b.h' in out, out
    assert 'c.py' not in out, out
