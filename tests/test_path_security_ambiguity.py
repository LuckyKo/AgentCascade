"""BUG_0610 — _resolve_path ambiguity fail-fast (mutating) vs BUG_0087 advisory (read).

A relative path that resolves under ``base_dir`` AND has a same-named entry under an
extra work folder is *ambiguous*. Read tools keep the BUG_0087 contract: resolve to the
base guess + queue an advisory warning. Mutating tools opt into
``_resolve_path(..., ambiguous_fail_fast=True)`` so the resolver raises
``AmbiguousPathError`` (carrying the two candidate roots) instead — letting
``delete_file``/``write_file``/``edit_file`` abort fast rather than escalate a
non-owned base guess into a blocking approval that can stall forever (BUG_0610).

Uses a real OperationManager (which mixes in PathSecurityMixin) over temp dirs; no LLM.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

# Resolve project root relative to this test file (tests/ → project_root)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.operation_manager import OperationManager  # noqa: E402
from agent_cascade.operation_manager import path_security  # noqa: E402
from agent_cascade.operation_manager.path_security import AmbiguousPathError  # noqa: E402


def _make_om(base, extra):
    """Real OperationManager over temp ``base`` with one extra RW folder ``extra``."""
    om = OperationManager(base_dir=str(base))
    om.extra_work_folders_rw = [Path(extra).resolve()]
    return om


def _same(a, b) -> bool:
    """Path-equality via normcase (case/slash-insensitive, Windows-safe)."""
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def test_resolve_path_fail_fast_raises_on_ambiguous():
    """mode='rw' + ambiguous_fail_fast=True → AmbiguousPathError with [base_guess, shadow]."""
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om = _make_om(base, extra)
        base_copy = Path(base) / 'ambig.txt'
        shadow = Path(extra) / 'ambig.txt'
        base_copy.write_text('base guess')
        shadow.write_text('shadow')

        try:
            om._resolve_path('ambig.txt', mode='rw', ambiguous_fail_fast=True)
            raise AssertionError('expected AmbiguousPathError, none raised')
        except AmbiguousPathError as e:
            # Exactly two candidate roots, ordered base guess first, shadow second.
            assert len(e.candidates) == 2, f'expected 2 candidates, got {e.candidates}'
            assert _same(e.candidates[0], base_copy), f'candidate[0] should be the base guess'
            assert _same(e.candidates[1], shadow), f'candidate[1] should be the extra shadow'
            assert 'Use an absolute path' in str(e), f'message must advise absolute path: {e}'
    print('[PASS] test_resolve_path_fail_fast_raises_on_ambiguous')


def test_resolve_path_fail_fast_silent_when_unambiguous():
    """ambiguous_fail_fast=True must NOT raise when there is no extra-folder shadow."""
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om = _make_om(base, extra)
        only_base = Path(base) / 'solo.txt'
        only_base.write_text('only here')  # no shadow under extra
        resolved = om._resolve_path('solo.txt', mode='rw', ambiguous_fail_fast=True)
        assert _same(resolved, only_base), f'expected unambiguous base resolve, got {resolved}'
    print('[PASS] test_resolve_path_fail_fast_silent_when_unambiguous')


def test_resolve_path_readonly_keeps_advisory_warn_and_proceeds():
    """BUG_0087 preserved: default kwarg (mode='ro') still RETURNS base guess + queues warning, no raise."""
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om = _make_om(base, extra)
        base_copy = Path(base) / 'ambig.txt'
        (Path(extra) / 'ambig.txt').write_text('shadow')
        base_copy.write_text('base guess')  # base copy present → resolver lands on it

        queued = []
        original = path_security._queue_tool_warning
        # Capture the advisory warning (agent_pool is None in this harness → normally a no-op).
        path_security._queue_tool_warning = lambda pool, inst, text: queued.append(text) or False
        try:
            resolved = om._resolve_path('ambig.txt', mode='ro')  # default ambiguous_fail_fast=False
            assert _same(resolved, base_copy), f'read mode must still return base guess, got {resolved}'
            assert any('same name also exists' in t for t in queued), \
                f'BUG_0087 advisory warning must still be queued, got {queued}'
        finally:
            path_security._queue_tool_warning = original
    print('[PASS] test_resolve_path_readonly_keeps_advisory_warn_and_proceeds')


def _ambig_setup(base, extra):
    """OM over ``base`` with extra RW ``extra``; ``ambig.txt`` present in BOTH roots.

    Returns (om, base_guess, shadow). The base guess carries 'base guess' so every
    tool below would actually mutate it if the ambiguity guard were dropped.
    """
    om = _make_om(base, extra)
    base_guess = Path(base) / 'ambig.txt'
    shadow = Path(extra) / 'ambig.txt'
    base_guess.write_text('base guess')
    shadow.write_text('shadow')
    return om, base_guess, shadow


def _assert_fast_ambiguous(res, elapsed, base_guess, shadow):
    """Common assertions: fast ERROR naming both roots, base guess untouched."""
    assert res.startswith('ERROR:'), f'expected fast ERROR, got: {res}'
    assert elapsed < 5.0, f'must not block on approval, took {elapsed:.1f}s'
    assert 'ambiguous' in res, f'must name the ambiguity: {res}'
    assert 'absolute path' in res, f'must advise absolute path: {res}'
    n = os.path.normcase
    assert n(str(base_guess.resolve())) in n(res), f'must name the base root: {res}'
    assert n(str(shadow)) in n(res), f'must name the extra shadow root: {res}'
    assert base_guess.read_text() == 'base guess', f'base guess must NOT be mutated: {res}'


def test_write_file_fails_fast_on_ambiguous_path():
    """write_file on an ambiguous relative path: fast ERROR, no write, no approval stall."""
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om, base_guess, shadow = _ambig_setup(base, extra)
        t0 = time.time()
        res = om.write_file('ambig.txt', 'X', 'coder', justification='overwrite')
        elapsed = time.time() - t0
        _assert_fast_ambiguous(res, elapsed, base_guess, shadow)
    print('[PASS] test_write_file_fails_fast_on_ambiguous_path')


def test_edit_file_fails_fast_on_ambiguous_path():
    """edit_file on an ambiguous relative path: fast ERROR, no mutation, no approval stall."""
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om, base_guess, shadow = _ambig_setup(base, extra)
        t0 = time.time()
        # old_content matches the base guess so the guard (not a match miss) is what stops it.
        res = om.edit_file('ambig.txt', 'coder', 'base guess', 'X', justification='edit')
        elapsed = time.time() - t0
        _assert_fast_ambiguous(res, elapsed, base_guess, shadow)
    print('[PASS] test_edit_file_fails_fast_on_ambiguous_path')


def test_re_indent_fails_fast_on_ambiguous_path():
    """re_indent on an ambiguous relative path: fast ERROR, no mutation, no approval stall."""
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om, base_guess, shadow = _ambig_setup(base, extra)
        t0 = time.time()
        res = om.re_indent('ambig.txt', 'coder', '1:1', 2, 'space', justification='reformat')
        elapsed = time.time() - t0
        _assert_fast_ambiguous(res, elapsed, base_guess, shadow)
    print('[PASS] test_re_indent_fails_fast_on_ambiguous_path')


def test_copy_file_fails_fast_on_ambiguous_destination():
    """copy_file with an ambiguous destination: fast ERROR, destination not written, no stall."""
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om, base_guess, shadow = _ambig_setup(base, extra)
        src = Path(base) / 'src.txt'
        src.write_text('payload')
        t0 = time.time()
        res = om.copy_file('src.txt', 'ambig.txt', 'coder', justification='copy')
        elapsed = time.time() - t0
        _assert_fast_ambiguous(res, elapsed, base_guess, shadow)
        assert src.exists(), 'source must be intact (no partial op)'
    print('[PASS] test_copy_file_fails_fast_on_ambiguous_destination')


def test_move_file_fails_fast_on_ambiguous_source():
    """move_file with an ambiguous source: fast ERROR, source not moved, no stall."""
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om, base_guess, shadow = _ambig_setup(base, extra)
        dest = Path(base) / 'dest.txt'
        t0 = time.time()
        res = om.move_file('ambig.txt', 'dest.txt', 'coder', justification='move')
        elapsed = time.time() - t0
        _assert_fast_ambiguous(res, elapsed, base_guess, shadow)
        assert not dest.exists(), f'destination must not be created: {res}'
    print('[PASS] test_move_file_fails_fast_on_ambiguous_source')


def test_move_file_fails_fast_on_ambiguous_destination():
    """move_file with an ambiguous DESTINATION: fast ERROR, source intact, dest not created.

    Mirrors the source test; here source='src.txt' is unambiguous so the gated
    destination resolve is what must fail fast.
    """
    with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as extra:
        om, base_guess, shadow = _ambig_setup(base, extra)  # base/ambig.txt is the ambiguous dest
        src = Path(base) / 'src.txt'
        src.write_text('payload')
        t0 = time.time()
        res = om.move_file('src.txt', 'ambig.txt', 'coder', justification='move')
        elapsed = time.time() - t0
        _assert_fast_ambiguous(res, elapsed, base_guess, shadow)
        assert src.exists(), f'source must be intact (no partial move): {res}'
    print('[PASS] test_move_file_fails_fast_on_ambiguous_destination')


if __name__ == '__main__':
    test_resolve_path_fail_fast_raises_on_ambiguous()
    test_resolve_path_fail_fast_silent_when_unambiguous()
    test_resolve_path_readonly_keeps_advisory_warn_and_proceeds()
    test_write_file_fails_fast_on_ambiguous_path()
    test_edit_file_fails_fast_on_ambiguous_path()
    test_re_indent_fails_fast_on_ambiguous_path()
    test_copy_file_fails_fast_on_ambiguous_destination()
    test_move_file_fails_fast_on_ambiguous_source()
    test_move_file_fails_fast_on_ambiguous_destination()
    print('\nALL PASS')
