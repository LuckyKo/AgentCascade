r"""Regression tests for BUG_0630 — fix_paths mangles mixed-separator host paths.

The field failure: a snippet built a path by concatenating a mapped drive-letter
base with a backslash-leading RELATIVE remainder::

    p = r"N:\work\WD\ninfer-all\src\models\qwen3_5\program" + r"\storage\session_snapshot.cpp"

With ``N:/work/WD/ninfer-all`` -> ``/extra_rw_5`` active, the resolver translated the
drive-letter base to ``/extra_rw_5/...`` but left the relative remainder verbatim, so
the runtime concatenation produced a hybrid path
``/extra_rw_5/src/models/qwen3_5/program\storage\session_snapshot.cpp`` that no
filesystem can resolve (FileNotFoundError).

Root cause: ``_process_string_literal``'s regex matched drive-letter paths only, and
``_resolve_single_path``'s no-match fallback returned the input backslash-and-all.

Fix (two coordinated parts):
  1. ``_resolve_single_path`` no-match fallback now normalises separators to forward
     slashes, so an unmapped backslash-leading remainder never leaks backslashes.
  2. ``_process_string_literal``'s regex gained an alternative that catches
     backslash-leading RELATIVE paths (>= 2 segments) and routes them through the
     resolver. The ``+(?:...)+`` shape requires at least two segments so single-char
     escapes (\\n, \\t, \\r) and a lone \\\\ are never matched.

These tests are self-contained: the resolver's module-level mapping table is
saved/restored per test, and no Docker kernel or LLM is involved.
"""

import pytest

import agent_cascade.utils.code_path_resolver as resolver
from agent_cascade.utils.code_path_resolver import (
    _resolve_single_path,
    resolve_code_paths,
    set_active_mappings,
)

MOUNT = r'N:\work\WD\ninfer-all'
CONTAINER = '/extra_rw_5'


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
    set_active_mappings({'extra_rw_5': {'host': 'N:/work/WD/ninfer-all', 'container': CONTAINER}})


# ── The reported failure: drive-letter base + backslash-relative remainder ──────

def test_concatenated_backslash_remainder_is_all_forward_slash():
    """The verbatim ticket scenario: no backslashes may survive in the resolved code."""
    _mount()
    code = (
        'p = r"N:\\work\\WD\\ninfer-all\\src\\models\\qwen3_5\\program"'
        ' + r"\\storage\\session_snapshot.cpp"'
    )

    resolved, _ = resolve_code_paths(code)

    assert '\\' not in resolved, f"backslash leaked into resolved line: {resolved!r}"
    assert '/extra_rw_5/src/models/qwen3_5/program' in resolved


def test_runtime_concatenation_resolves_to_single_path():
    """End-to-end: the two resolved literals concatenated must equal one clean path.

    This is the actual defect the user hit: the base and remainder are joined with ``+``
    at runtime, so the hybrid only appears after concatenation. We reconstruct that
    concatenation from the resolved string literals and assert it is fully POSIX-style.
    """
    _mount()
    code = (
        'p = r"N:\\work\\WD\\ninfer-all\\src\\models\\qwen3_5\\program"'
        ' + r"\\storage\\session_snapshot.cpp"'
    )

    resolved, _ = resolve_code_paths(code)

    base = _resolve_single_path(r'N:\work\WD\ninfer-all\src\models\qwen3_5\program')
    remainder = _resolve_single_path(r'\storage\session_snapshot.cpp')
    expected = '/extra_rw_5/src/models/qwen3_5/program/storage/session_snapshot.cpp'

    assert base + remainder == expected
    # The resolved code contains both clean halves, and neither still has a backslash.
    assert '/extra_rw_5/src/models/qwen3_5/program' in resolved
    assert '/storage/session_snapshot.cpp' in resolved


def test_backslash_relative_remainder_resolves_to_forward_slash():
    """The unmapped tail alone: the fixed no-match fallback normalises it."""
    _mount()

    assert _resolve_single_path(r'\storage\session_snapshot.cpp') == '/storage/session_snapshot.cpp'


# ── Escape-sequence guard: single-char escapes must stay untouched ──────────────

def test_escape_sequences_are_not_treated_as_paths():
    """``x = "a\\nb"`` must be returned byte-for-byte (no false path match)."""
    _mount()
    code = 'x = "a\\nb"'

    resolved, count = resolve_code_paths(code)

    assert resolved == code
    assert count == 0


@pytest.mark.parametrize('esc', ['\\n', '\\t', '\\r'], ids=['newline', 'tab', 'carriage'])
def test_single_char_escapes_are_never_paths(esc):
    """The >=2-segment requirement protects single-char escape sequences."""
    _mount()
    code = f'y = "x{esc}y"'

    resolved, count = resolve_code_paths(code)

    assert resolved == code
    assert count == 0


def test_lone_double_backslash_is_not_a_path():
    """A lone ``\\\\`` (no real segments) must not be rewritten."""
    _mount()
    code = 'z = "a\\\\b"'

    resolved, count = resolve_code_paths(code)

    assert resolved == code
    assert count == 0


@pytest.mark.parametrize('regex_src', [
    r"re.search(r'\d+\.\d+', text)",
    r"re.findall(r'\w+\.\w+', text)",
    r"re.sub(r'\s+\d+\.\d+', '', s)",
], ids=['float', 'word-dot', 'whitespace-float'])
def test_regex_metachar_literals_are_not_mangled(regex_src):
    r"""The >=2-char path-plausible segment rule must not rewrite regex literals.

    Regression for review finding 1: a naive backslash-relative pattern corrupted
    r'\d+\.\d+' into r'/d+/./d+', turning a silent "costs a turn" bug into silent
    WRONG code. Regex metachar tokens (\\d, \\w, \\s, \\.) are single-char and must
    never be treated as path segments.
    """
    _mount()

    resolved, count = resolve_code_paths(regex_src)

    assert resolved == regex_src, f"regex literal corrupted: {resolved!r}"
    assert count == 0


# ── Scope guard: unmapped drive-letter ABSOLUTE paths stay verbatim (BUG_0100) ──

def test_unmapped_drive_letter_absolute_path_stays_verbatim():
    """The narrowed no-match fallback must NOT touch a drive-letter absolute path.

    BUG_0100 relies on this: an unmapped lookalike such as a sibling of a mount is
    returned verbatim so the caller sees the real host path in any error. Only a
    backslash-leading RELATIVE remainder is normalised.
    """
    _mount()
    sibling = r'N:\work\WD\ninfer-all-typo\file.py'

    assert _resolve_single_path(sibling) == sibling


# ── No regressions: drive-letter path + idempotency ─────────────────────────────

def test_drive_letter_path_still_translates():
    """The existing drive-letter alternative must remain intact."""
    _mount()

    assert _resolve_single_path(r'N:\work\WD\ninfer-all\src\x.cpp') == '/extra_rw_5/src/x.cpp'


def test_resolution_is_idempotent():
    """Running the resolver twice must not double-translate or reintroduce slashes."""
    _mount()
    code = (
        'p = r"N:\\work\\WD\\ninfer-all\\src\\models\\qwen3_5\\program"'
        ' + r"\\storage\\session_snapshot.cpp"'
    )

    resolved, first_count = resolve_code_paths(code)
    resolved2, second_count = resolve_code_paths(resolved)

    assert resolved == resolved2
    assert second_count == 0


# ── BUG_0708: extension-gated single-segment backslash-relative remainder ──────
#
# The class BUG_0630 left open: a SINGLE-segment backslash-relative literal
# (e.g. r"\styles.css") is never routed by branch B, which demands >=2 segments,
# so concatenating it with a mapped prefix produced a hybrid path like
# '/extra_rw_5/src/web_ui\styles.css' that no filesystem resolves.
#
# Fix (branch C, single-site): the routing regex gained a third alternative that
# matches a lone segment ONLY when it carries a ".ext" (>=2 alnum chars) — a
# shape a Python escape prefix cannot form ("\subdir" ~ \s+ubdir, "\README" ~
# \r+EADM). The ticket's '+->*' relaxation is DELIBERATELY NOT applied: it
# corrupts \nfoo / x\ty / x\subdir / file\.txt (silent wrong code — see plan §3).
# The shared escape+extension residual (a\nfoo.log) is ACCEPTED as status quo:
# branch B already rewrites the equivalent multi-segment form (a\nsubdir\file.py)
# at HEAD, so branch C introduces no NEW failure class.

def test_single_segment_relative_remainder_is_normalised():
    """The no-match fallback already normalises a routed single-segment remainder."""
    _mount()
    assert _resolve_single_path(r'\styles.css') == '/styles.css'


def test_single_segment_relative_remainder_is_routed():
    """New behaviour: branch C now ROUTES a single-segment remainder (was never routed)."""
    _mount()
    code = 'x = r"\\styles.css"'
    resolved, count = resolve_code_paths(code)
    assert resolved == 'x = r"/styles.css"'
    assert count == 1


def test_single_segment_concat_yields_clean_path():
    """The reported open(base + r"\\file.ext") class resolves fully forward-slash."""
    _mount()
    code = 'p = r"N:\\work\\WD\\ninfer-all\\src\\web_ui" + r"\\styles.css"'
    resolved, _ = resolve_code_paths(code)
    assert '\\' not in resolved, f"backslash leaked into resolved line: {resolved!r}"
    assert '/extra_rw_5/src/web_ui' in resolved
    assert '/styles.css' in resolved


@pytest.mark.parametrize('remainder', [
    r'\index.html',
    r'\report.pdf',
    r'\data.v1.json',
], ids=['html', 'pdf', 'dot-versioned'])
def test_single_segment_various_extensions_are_routed(remainder):
    """Any single segment carrying a >=2-char extension is routed (count == 1)."""
    _mount()
    code = f'x = r"{remainder}"'
    resolved, count = resolve_code_paths(code)
    expected = 'x = r"' + remainder.replace('\\', '/') + '"'
    assert resolved == expected, f"single-segment remainder not routed: {resolved!r}"
    assert count == 1


def test_single_segment_resolution_is_idempotent():
    """A resolved /styles.css matches nothing on a second pass (branch C needs a backslash)."""
    _mount()
    code = 'x = r"\\styles.css"'
    resolved, first_count = resolve_code_paths(code)
    resolved2, second_count = resolve_code_paths(resolved)
    assert first_count == 1  # the first pass must actually route (else the guard is vacuous)
    assert resolved == resolved2
    assert second_count == 0


# ── Inertness guards: the shape discriminator must never touch non-path literals ─

def test_escape_char_glued_to_word_is_not_a_path():
    r"""``\nfoo`` (escape at string start, no extension) must stay byte-identical.

    This is the case the ticket's '+->*' fix corrupted to ``/nfoo``; it proves
    branch C is gated on a real ".ext" and does not degrade to the unsafe form.
    """
    _mount()
    code = 'x = "\\nfoo"'
    resolved, count = resolve_code_paths(code)
    assert resolved == code
    assert count == 0


@pytest.mark.parametrize('literal', [r'\subdir', r'\README'], ids=['bare-dir', 'bare-upper'])
def test_bare_single_segment_without_extension_untouched(literal):
    r"""Deliberate scope boundary: a single segment WITHOUT an extension is
    genuinely ambiguous with a Python escape prefix (``\subdir`` ~ ``\s``+ubdir,
    ``\README`` ~ ``\r``+EADM). No lexical rule separates them, and the project
    prioritises not corrupting code over catching every path — so these stay inert.
    """
    _mount()
    code = f'q = r"{literal}"'
    resolved, count = resolve_code_paths(code)
    assert resolved == code, f"bare segment rewritten: {resolved!r}"
    assert count == 0


def test_literal_escaped_dot_is_not_a_path():
    """``re.search(r'file\\.txt', s)`` must stay byte-identical."""
    _mount()
    code = "re.search(r'file\\.txt', s)"
    resolved, count = resolve_code_paths(code)
    assert resolved == code, f"escaped-dot literal corrupted: {resolved!r}"
    assert count == 0


def test_escape_glued_to_extension_token_matches_known_residual():
    r"""LOCKS the accepted residual (plan §9) — NOT a must-not-match guard.

    An escape char glued to an extension-bearing token IS rewritten: branch C
    matches ``\nfoo.log`` inside ``"a\nfoo.log"`` -> ``"a/nfoo.log"``. This is the
    SAME class branch B already exhibits at HEAD for the multi-segment form
    ``a\nsubdir\file.py`` -> ``a/nsubdir/file.py``; branch C only extends the
    already-accepted trade-off to the single-segment-with-extension shape. Making
    the limitation executable means a future change to it is a conscious decision,
    not a silent surprise. See .agent_lessons/bug0630-* and plan §9.
    """
    _mount()
    code = 'x = "a\\nfoo.log"'
    resolved, count = resolve_code_paths(code)
    assert resolved == 'x = "a/nfoo.log"'
    assert count == 1
    # Branch-B parity: the equivalent multi-segment form already behaves this way.
    branch_b_code = 'x = "a\\nsubdir\\file.py"'
    assert resolve_code_paths(branch_b_code)[0] == 'x = "a/nsubdir/file.py"'
