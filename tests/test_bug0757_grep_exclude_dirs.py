"""Regression tests for BUG_0757 (grep `exclude_dirs` directory-tree exclusion).

Covers:
  * pure helper semantics: `_normalize_exclude_dirs` (normalization, dedupe,
    single-string input, loud rejection of absolute / drive / '..' entries) and
    `_exclude_dir_matches` (bare-name any-depth matching, path-prefix pruning,
    '*' segments);
  * end-to-end via OperationManager on the ripgrep fast path (rg is a hard
    dependency) AND, with `_check_tool_availability` patched off, on the Python
    fallback walk — same exclusion result both paths;
  * count_only parity and the unchanged basename `exclude` behaviour;
  * the invalid-entry ERROR surface.
"""
from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager.grep import (
    _exclude_dir_matches,
    _normalize_exclude_dirs,
)

# ─── pure helpers ────────────────────────────────────────────────────────────


def test_normalize_none_and_basics():
    assert _normalize_exclude_dirs(None) == []
    assert _normalize_exclude_dirs([]) == []
    assert _normalize_exclude_dirs(['runs', 'logs']) == ['runs', 'logs']


def test_normalize_backslash_trailing_strip_dedupe():
    # Backslashes normalize to '/', trailing slashes are stripped, empty
    # fragments are skipped, duplicates collapse keeping first order.
    assert _normalize_exclude_dirs(['runs\\', 'logs/', 'runs', '', '  ']) == ['runs', 'logs']
    assert _normalize_exclude_dirs(['runs\\sub\\']) == ['runs/sub']
    assert _normalize_exclude_dirs(['./runs']) == ['runs']


def test_normalize_single_comma_separated_string():
    assert _normalize_exclude_dirs('runs, logs') == ['runs', 'logs']
    assert _normalize_exclude_dirs('runs') == ['runs']


def test_normalize_rejects_dangerous_entries():
    for bad in ('/abs', 'C:/x', 'C:', '//server/share', '../evil', 'a/../b', 'runs/..'):
        try:
            _normalize_exclude_dirs([bad])
        except ValueError:
            pass
        else:
            raise AssertionError(f'expected ValueError for {bad!r}')
    try:
        _normalize_exclude_dirs(['runs', 5])
    except ValueError:
        pass
    else:
        raise AssertionError('expected ValueError for a non-string entry')
    try:
        _normalize_exclude_dirs(5)
    except ValueError:
        pass
    else:
        raise AssertionError('expected ValueError for a non-list input')


def test_exclude_dir_matches_bare_any_depth():
    assert _exclude_dir_matches('runs', ['runs'])
    assert _exclude_dir_matches('src/runs', ['runs'])
    assert _exclude_dir_matches('x/y/logs', ['runs', 'logs'])
    assert not _exclude_dir_matches('src/live', ['runs'])
    assert not _exclude_dir_matches('runs_backup', ['runs'])  # not a substring match
    assert _exclude_dir_matches('src/ru?s', ['ru?s'])  # fnmatch segment


def test_exclude_dir_matches_path_prefix():
    # Path-prefixed entry matches as a relative prefix from the search root.
    assert _exclude_dir_matches('runs/sub', ['runs/sub'])
    assert _exclude_dir_matches('runs/sub/deep', ['runs/sub'])
    assert not _exclude_dir_matches('sub', ['runs/sub'])
    assert not _exclude_dir_matches('other/sub', ['runs/sub'])
    assert _exclude_dir_matches('runs/anything/deep', ['runs/*'])
    assert not _exclude_dir_matches('runs', ['runs/*'])  # prefix needs one more segment


# ─── fixtures ────────────────────────────────────────────────────────────────


def _make_tree(tmp_path):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'live.py').write_text('needle in live source\n')
    (tmp_path / 'runs').mkdir()
    (tmp_path / 'runs' / 'artifact.py').write_text('needle in artifact\n')
    (tmp_path / 'runs' / 'sub').mkdir()
    (tmp_path / 'runs' / 'sub' / 'deep.py').write_text('needle in deep artifact\n')


# ─── end-to-end (rg fast path: rg is a hard dependency in this suite) ───────


def test_exclude_dirs_drops_whole_tree_end_to_end(tmp_path):
    _make_tree(tmp_path)
    om = OperationManager(base_dir=str(tmp_path))
    out = om.grep(pattern='needle', path='.', exclude_dirs=['runs'], ignore_vcs=False)
    assert 'live.py' in out, out
    assert 'runs' not in out, out


def test_exclude_dirs_count_only_end_to_end(tmp_path):
    _make_tree(tmp_path)
    om = OperationManager(base_dir=str(tmp_path))
    out = om.grep(pattern='needle', path='.', exclude_dirs=['runs'],
                  ignore_vcs=False, count_only=True)
    assert 'src/live.py: 1' in out, out
    assert 'runs' not in out, out


def test_nested_path_prefix_excludes_only_that_subtree(tmp_path):
    _make_tree(tmp_path)
    om = OperationManager(base_dir=str(tmp_path))
    out = om.grep(pattern='needle', path='.', exclude_dirs=['runs/sub'], ignore_vcs=False)
    assert 'runs/artifact.py' in out, out
    assert 'deep.py' not in out, out


def test_invalid_exclude_dirs_fails_loudly(tmp_path):
    _make_tree(tmp_path)
    om = OperationManager(base_dir=str(tmp_path))
    out = om.grep(pattern='needle', path='.', exclude_dirs=['../evil'], ignore_vcs=False)
    assert out.startswith('ERROR: Invalid exclude_dirs entry'), out


def test_basename_exclude_unchanged_without_exclude_dirs(tmp_path):
    (tmp_path / 'live.py').write_text('needle py\n')
    (tmp_path / 'live.log').write_text('needle log\n')
    om = OperationManager(base_dir=str(tmp_path))
    out = om.grep(pattern='needle', path='.', exclude='*.log', ignore_vcs=False)
    assert 'live.py' in out, out
    assert 'live.log' not in out, out


# ─── Python-fallback parity (established switch: patch tool availability off) ─


def test_exclude_dirs_python_fallback_parity(tmp_path):
    """Same result on the Python fallback walk when rg is forced off."""
    from unittest.mock import patch
    from agent_cascade.operation_manager import grep as grep_mod

    _make_tree(tmp_path)
    om = OperationManager(base_dir=str(tmp_path))
    with patch.object(grep_mod, '_check_tool_availability', return_value=(False, False)):
        out = om.grep(pattern='needle', path='.', exclude_dirs=['runs'], ignore_vcs=False)
        assert 'live.py' in out, out
        assert 'runs' not in out, out
        out_count = om.grep(pattern='needle', path='.', exclude_dirs=['runs'],
                            ignore_vcs=False, count_only=True)
        assert 'src/live.py: 1' in out_count, out_count
        assert 'runs' not in out_count, out_count


def test_scope_walker_prunes_subtree_directly():
    """Unit-check the fallback choke point itself: a pruned dir is never pushed,
    so the whole subtree (not just the dir node) disappears from candidates."""
    import tempfile
    import time
    from pathlib import Path

    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        (p / 'keep').mkdir()
        (p / 'keep' / 'a.txt').write_text('x')
        (p / 'cut').mkdir()
        (p / 'cut' / 'b.txt').write_text('x')
        (p / 'cut' / 'nested').mkdir()
        (p / 'cut' / 'nested' / 'c.txt').write_text('x')
        om = OperationManager(base_dir=td)
        got = [rel for _fp, rel, _s in om._iter_grep_scope_entries(
            p, '*', '', False, time.monotonic() + 5, exclude_dirs=('cut',))]
        assert got == ['keep/a.txt'], got
