r"""Regression tests for BUG_0718 — up-front notice when fix_paths will rewrite a
drive-shaped literal.

The field problem: with ``fix_paths=True`` (the default), a Windows-drive-shaped
path literal in submitted ``code_interpreter`` code is silently rewritten to a
container path BEFORE execution. The only signal was the post-run note
(`"[SYSTEM] N path(s) auto-resolved before execution…"`), appended AFTER stdout —
so a path resolver / test harness whose "path never matched" read like a logic bug
in its own code.

Fix (additive only): a pure helper ``build_upfront_fix_paths_notice``
(``code_path_resolver.py``) builds a one-line notice, and ``CodeInterpreter.call``
PREPENDS it to the tool result so it appears before the execution output. The
fire condition is the rewrite predicate itself (``path_resolve_count > 0``) — the
same value ``resolve_code_paths`` returns and ``build_path_resolution_notice``
consumes — so the notice can never advertise a rewrite that did not occur. The
post-run note is kept (both serve different moments).

Discriminating cases (the whole point — a naive "is there a drive-shaped literal?"
regex scan would FAIL these):
  * unmapped drive-shaped sibling  -> count 0 -> NO notice (regex hits, no rewrite)
  * branch-C-only (``r"\styles.css"``) -> notice, but NOT labelled drive-shaped
  * normal snippet / fix_paths=false -> no notice

These tests are self-contained: the resolver's module-level mapping table is
saved/restored per test, and no real Docker kernel is started — the wiring tests
drive the real ``call()`` with ``object.__new__`` (to bypass ``_check_docker_availability``)
plus a seeded stub kernel and a patched ``_execute_code`` (the transport).
"""

import os
import time

import pytest

import agent_cascade.tools.code_interpreter as ci
import agent_cascade.utils.code_path_resolver as resolver
from agent_cascade.utils.code_path_resolver import (
    build_upfront_fix_paths_notice,
    resolve_code_paths,
    set_active_mappings,
)

MOUNT_HOST = 'N:/work/WD/ninfer-all'          # as set_active_mappings expects (forward slash)
CONTAINER = '/extra_rw_5'
# The same mount expressed as a Windows literal (what a user actually submits).
DRIVE_PATH = r'N:\work\WD\ninfer-all\src\main.py'
# A drive-shaped literal whose prefix is NOT mounted -> resolver returns it verbatim.
UNMAPPED_DRIVE_PATH = r'N:\work\WD\ninfer-all-typo\src\main.py'

NOTICE_PREFIX = '[fix_paths notice]'


@pytest.fixture(autouse=True)
def _isolate_mappings():
    """Keep the resolver's module-level state out of other tests (and vice versa)."""
    saved = dict(resolver._ACTIVE_PATH_MAPPINGS)
    saved_warned = resolver._warnings_issued
    resolver._ACTIVE_PATH_MAPPINGS = {}
    resolver._warnings_issued = True  # silence the "no mappings" one-shot warning
    try:
        yield
    finally:
        resolver._ACTIVE_PATH_MAPPINGS = saved
        resolver._warnings_issued = saved_warned


def _mount():
    set_active_mappings({'extra_rw_5': {'host': MOUNT_HOST, 'container': CONTAINER}})


# ── Behaviour layer: drive the REAL resolver + the pure helper ─────────────────

def test_upfront_notice_on_drive_literal():
    """Mapped drive literal -> a non-empty notice naming the ORIGINAL host literal."""
    _mount()
    code = f'p = r"{DRIVE_PATH}"'
    resolved, count = resolve_code_paths(code)

    assert count == 1, 'the drive literal must actually be rewritten (else vacuous)'
    assert CONTAINER in resolved, 'rewrite must produce the container path'

    notice = build_upfront_fix_paths_notice(code, resolved, count)
    assert notice, 'a real rewrite must produce a notice'
    assert notice.startswith(NOTICE_PREFIX)
    # Lists the ORIGINAL host literal, NOT the resolved container path.
    assert DRIVE_PATH in notice, f'original host literal not listed: {notice!r}'
    assert CONTAINER not in notice, f'resolved container path leaked into notice: {notice!r}'
    # Guidance string: fix_paths=false is the documented escape hatch.
    assert 'fix_paths=false' in notice
    # It is presented as drive-shaped (branch A).
    assert 'drive-shaped' in notice


def test_no_notice_on_normal_snippet():
    """A snippet with no path literal -> count 0 -> empty notice."""
    _mount()
    code = 'x = 1 + 2'
    resolved, count = resolve_code_paths(code)
    assert count == 0
    assert build_upfront_fix_paths_notice(code, resolved, count) == ''


def test_unmapped_drive_sibling_no_notice():
    """Discriminating guard: regex-matching but UNMAPPED -> count 0 -> NO notice.

    A naive drive-shaped regex scan would false-fire here; the rewrite predicate
    (count) correctly says there is nothing to warn about.
    """
    _mount()
    code = f'p = r"{UNMAPPED_DRIVE_PATH}"'
    resolved, count = resolve_code_paths(code)

    # Precondition: the literal LOOKS drive-shaped but is not rewritten.
    assert count == 0, f'unmapped sibling should not be rewritten (got count={count})'
    assert UNMAPPED_DRIVE_PATH in resolved, 'unmapped sibling must stay verbatim'
    assert build_upfront_fix_paths_notice(code, resolved, count) == ''


def test_branch_bc_only_not_labeled_drive():
    """Branch-C (separator-normalise only) -> notice, but NOT called drive-shaped."""
    _mount()
    code = r'x = r"\styles.css"'
    resolved, count = resolve_code_paths(code)

    assert count == 1, 'branch-C must actually be rewritten (else vacuous)'
    assert resolved == r'x = r"/styles.css"'

    notice = build_upfront_fix_paths_notice(code, resolved, count)
    assert notice.startswith(NOTICE_PREFIX)
    assert 'fix_paths=false' in notice
    # The rewritten literal is separator-normalised, NOT drive-shaped: do not mislabel it.
    assert 'drive-shaped' not in notice


def test_count_zero_is_always_inert():
    """count <= 0 short-circuits regardless of the literal-looking source."""
    assert build_upfront_fix_paths_notice(f'p = r"{DRIVE_PATH}"', f'p = r"{DRIVE_PATH}"', 0) == ''
    assert build_upfront_fix_paths_notice('x = 1', 'x = 1', 0) == ''


def test_many_literals_are_capped_but_count_is_exact():
    """More than 3 literals -> first 3 named + '…+N more'; the count is the total."""
    _mount()
    paths = [
        r'N:\work\WD\ninfer-all\a.py',
        r'N:\work\WD\ninfer-all\b.py',
        r'N:\work\WD\ninfer-all\c.py',
        r'N:\work\WD\ninfer-all\d.py',
    ]
    code = '\n'.join(f'p{i} = r"{p}"' for i, p in enumerate(paths))
    resolved, count = resolve_code_paths(code)
    assert count == len(paths), 'each mapped literal is a separate rewrite'

    notice = build_upfront_fix_paths_notice(code, resolved, count)
    assert f'{count} Windows path literal(s)' in notice, 'count must be the exact total'
    assert '…+1 more' in notice, 'the 4th literal must be summarised, not listed inline'
    assert paths[0] in notice and paths[2] in notice
    assert paths[3] not in notice, 'beyond-cap literals must not be named inline'


# ── Wiring layer: drive the REAL call() and assert placement ───────────────────

def _seeded_instance(monkeypatch, stdout_text):
    """Return (instance, session_name, kernel_id) wired so call() reaches assembly.

    object.__new__ bypasses __init__ (_check_docker_availability); a ready stub
    kernel is seeded so Phase 2 (docker start) is skipped; _execute_code (the
    transport) is patched to return *stdout_text* verbatim and record the exact
    code it was handed. The caller must run inside _isolate_mappings and call
    _mount() before invoking call().
    """
    inst = object.__new__(ci.CodeInterpreter)
    inst.work_dir = '.'
    inst.cfg = {}
    inst._operation_manager = None
    inst.extra_work_folders_rw = []
    inst.extra_work_folders_ro = []

    session_name = 'bug0718_wiring'
    safe_session = ''.join(c if c.isalnum() or c == '_' else '_' for c in session_name)
    session_hash = str(hash(session_name))[:6]
    kernel_id = f'ci_{safe_session}_{session_hash}_{os.getpid()}'

    class StubKC:
        def execute(self, code):
            pass

    ci._KERNEL_CLIENTS[kernel_id] = StubKC()
    ci._DOCKER_CONTAINERS[kernel_id] = 'stub_container'
    ci._KERNEL_ACTIVITY[kernel_id] = {
        'last_active': time.time(),
        'work_dir': '.',
        'watchdog_timeout': ci.CONTAINER_WATCHDOG_TIMEOUT,
        'stale_ttl': ci.STALE_CONTAINER_TTL,
    }
    monkeypatch.setattr(inst, '_execute_code', lambda *a, **k: stdout_text)
    # Neutralize GC-eviction: CodeInterpreter.__del__ (line 1789) sweeps all
    # _KERNEL_CLIENTS entries matching _{pid} via _cleanup_single_kernel.
    # A no-op prevents a neighbor's GC'd instance from evicting our stub.
    monkeypatch.setattr(ci, '_cleanup_single_kernel', lambda *a, **k: None)

    def _cleanup():
        ci._KERNEL_CLIENTS.pop(kernel_id, None)
        ci._DOCKER_CONTAINERS.pop(kernel_id, None)
        ci._KERNEL_ACTIVITY.pop(kernel_id, None)
    return inst, session_name, kernel_id, _cleanup


def test_notice_is_prepended_before_execution_output(monkeypatch):
    """Product seam: the up-front notice lands BEFORE stdout; post-run note kept.

    This is the assertion that is red at HEAD: there is no prepend yet, so
    '[fix_paths notice]' never appears. It also proves the fire condition is wired
    to the real path_resolve_count (a rewrite that happens -> notice that precedes
    the output), not just that the pure helper exists.
    """
    _mount()
    inst, session_name, _kid, cleanup = _seeded_instance(monkeypatch, 'STDOUT_MARKER')
    try:
        result = inst.call({'code': f'p = r"{DRIVE_PATH}"'}, session_name=session_name)
    finally:
        cleanup()

    assert NOTICE_PREFIX in result, f'up-front notice missing from result: {result!r}'
    # Placement: notice strictly before the execution output.
    assert result.find(NOTICE_PREFIX) < result.find('STDOUT_MARKER'), \
        f'notice not before stdout: {result!r}'
    assert result.startswith(NOTICE_PREFIX), 'notice must be a preamble (index 0)'
    # Supervisor decision: BOTH notices coexist.
    assert 'auto-resolved before execution' in result, 'post-run note must still be present'


def test_no_notice_when_fix_paths_false(monkeypatch):
    """Product seam: fix_paths=false -> resolver skipped -> no notice at all."""
    _mount()  # mappings active, but fix_paths=false must still skip the resolver
    inst, session_name, _kid, cleanup = _seeded_instance(monkeypatch, 'STDOUT_MARKER')
    try:
        result = inst.call({'code': f'p = r"{DRIVE_PATH}"', 'fix_paths': False},
                           session_name=session_name)
    finally:
        cleanup()

    assert NOTICE_PREFIX not in result, f'notice fired with fix_paths=false: {result!r}'
    assert 'auto-resolved before execution' not in result, 'post-run note must also be inert'


def test_notice_emitted_on_empty_result(monkeypatch):
    """Plan §5f: a rewrite with no printed output still emits the notice up front.

    Without this, the empty-result early-return path drops the signal entirely.
    """
    _mount()
    inst, session_name, _kid, cleanup = _seeded_instance(monkeypatch, '')  # empty stdout
    try:
        result = inst.call({'code': f'p = r"{DRIVE_PATH}"'}, session_name=session_name)
    finally:
        cleanup()

    assert NOTICE_PREFIX in result, f'notice missing on empty-result path: {result!r}'
    assert result.startswith(NOTICE_PREFIX), f'notice must precede Finished execution: {result!r}'
    assert 'Finished execution.' in result


def test_normal_snippet_unchanged_at_product_seam(monkeypatch):
    """No rewrite -> no notice anywhere in the result (byte-shape preserved)."""
    inst, session_name, _kid, cleanup = _seeded_instance(monkeypatch, 'STDOUT_MARKER')
    try:
        result = inst.call({'code': 'x = 1 + 2'}, session_name=session_name)
    finally:
        cleanup()

    assert result == 'STDOUT_MARKER', f'unexpected preamble/append for a plain snippet: {result!r}'


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
