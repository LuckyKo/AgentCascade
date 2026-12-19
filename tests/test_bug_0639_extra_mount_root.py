"""BUG_0639 — file tools must accept a bare extra-work mount root (no subpath).

Passing a bare mount root (``/extra_rw_0`` / ``/extra_ro_0``) was rejected by
``_parse_extra_prefix``: a separator-less suffix had no subpath component, so it
raised "requires an index and subpath" even though the prefix -> host mapping
already resolves. The fix treats a bare integer suffix as index + empty subpath,
so ``_resolve_path`` joins to the mount root itself; ``list_dir`` / ``grep`` on the
root succeed. Empty / non-integer / out-of-range suffixes still raise.

Uses a real OperationManager (which mixes in PathSecurityMixin) over temp dirs; no LLM.
"""

import os
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.operation_manager import OperationManager  # noqa: E402


def _same(a, b) -> bool:
    """Path-equality via normcase (case/slash-insensitive, Windows-safe)."""
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _make_om(base, rw_dir, ro_dir):
    """Real OperationManager with one extra RW and one extra RO folder."""
    om = OperationManager(base_dir=str(base))
    om.extra_work_folders_rw = [Path(rw_dir).resolve()]
    om.extra_work_folders_ro = [Path(ro_dir).resolve()]
    return om


# ── bare mount root resolves to the folder itself ────────────────────────────

def test_bare_rw_root_resolves_to_mount(tmp_path):
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    (rw / 'serve_me.txt').write_text('serve\n')
    om = _make_om(base, rw, ro)

    resolved = om._resolve_path('/extra_rw_0', mode='rw')
    assert _same(resolved, rw), f"expected mount root {rw}, got {resolved}"


def test_bare_ro_root_resolves_to_mount(tmp_path):
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    (ro / 'serve_me.txt').write_text('serve\n')
    om = _make_om(base, rw, ro)

    resolved = om._resolve_path('/extra_ro_0', mode='ro')
    assert _same(resolved, ro), f"expected mount root {ro}, got {resolved}"


def test_rw_root_with_subpath_still_works(tmp_path):
    """Regression: a concrete subpath under the same root resolves as before."""
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    target = rw / 'serve_me.txt'
    target.write_text('serve\n')
    om = _make_om(base, rw, ro)

    resolved = om._resolve_path('/extra_rw_0/serve_me.txt', mode='rw')
    assert _same(resolved, target), f"expected {target}, got {resolved}"


# ── acceptance: list_dir / grep succeed on the bare root ─────────────────────

def test_list_dir_bare_rw_root_lists_contents(tmp_path):
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    marker = 'marker_file_abcdef.txt'
    (rw / marker).write_text('hello\n')
    om = _make_om(base, rw, ro)

    out = om.list_directory(path='/extra_rw_0')
    assert marker in out, f"bare mount root listing must contain the marker, got: {out[:400]}"


def test_grep_bare_rw_root_succeeds(tmp_path):
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    (rw / 'serve_me.txt').write_text('serve the autoloader\n')
    om = _make_om(base, rw, ro)

    out = om.grep(pattern='serve', path='/extra_rw_0', count_only=True)
    assert not out.startswith('Error'), f"grep on bare root must not error, got: {out[:400]}"
    assert 'serve_me.txt' in out, f"expected hit on serve_me.txt, got: {out[:400]}"


def test_grep_bare_ro_root_succeeds(tmp_path):
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    (ro / 'serve_me.txt').write_text('serve the autoloader\n')
    om = _make_om(base, rw, ro)

    out = om.grep(pattern='serve', path='/extra_ro_0', count_only=True)
    assert not out.startswith('Error'), f"grep on bare ro root must not error, got: {out[:400]}"
    assert 'serve_me.txt' in out, f"expected hit on serve_me.txt, got: {out[:400]}"


# ── malformed suffixes still raise ───────────────────────────────────────────

def test_empty_suffix_still_raises(tmp_path):
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    om = _make_om(base, rw, ro)
    try:
        om._resolve_path('/extra_rw_', mode='rw')
        raise AssertionError('empty suffix after prefix must raise')
    except ValueError as e:
        assert 'requires an index and subpath' in str(e), str(e)


def test_noninteger_suffix_still_raises(tmp_path):
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    om = _make_om(base, rw, ro)
    try:
        om._resolve_path('/extra_rw_abc/foo.py', mode='rw')
        raise AssertionError('non-integer index must raise')
    except ValueError as e:
        assert 'invalid index' in str(e), str(e)


def test_out_of_range_index_still_raises(tmp_path):
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    om = _make_om(base, rw, ro)
    try:
        om._resolve_path('/extra_rw_5', mode='rw')
        raise AssertionError('out-of-range index must raise')
    except ValueError as e:
        assert 'index 5' in str(e), str(e)


def test_bare_ro_root_rejected_in_rw_mode(tmp_path):
    """The RO guard is unchanged: a bare /extra_ro_* path with mode='rw' still refuses."""
    base, rw, ro = tmp_path / 'base', tmp_path / 'rw', tmp_path / 'ro'
    for d in (base, rw, ro):
        d.mkdir()
    om = _make_om(base, rw, ro)
    try:
        om._resolve_path('/extra_ro_0', mode='rw')
        raise AssertionError('RO mount with mode=rw must raise')
    except ValueError as e:
        assert 'read-only extra folder' in str(e), str(e)
