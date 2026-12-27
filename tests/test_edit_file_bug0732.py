#!/usr/bin/env python3
"""Regression tests for BUG_0732 (edit_file delete_and_insert def-swallow, F1/F2, and
the base.py param-drop diagnostic, F3).

Three surfaces:
  * d&i pre-write refuse (F1): a range that ran one line too far swallows a column-0
    def/class header and leaves the following indented body orphaned. Must ERROR, leave
    the file bytes UNCHANGED, and create no backup. Mutation: delete the BUG_0732 (F1)
    block in _edit_file_delete_and_insert -> test_di_last_line_def_swallow_is_refused
    goes RED (edit succeeds and corrupts).
  * additive post-edit ±2-line region snapshot (F2): rendered from the RESULTING file.
  * base.py required-key-present-in-raw reason code (F3): a missing required key whose
    NAME appears in the raw argument text is classified as a serialization/truncation
    drop, not a genuine omission.

Run: python -m pytest tests/test_edit_file_bug0732.py -v -p no:xdist -o addopts=""
"""

import tempfile
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _make_om(tmpdir):
    from agent_cascade.operation_manager import OperationManager
    return OperationManager(base_dir=str(tmpdir))


def _owned_file(om, tmpdir, name, content, agent='coder'):
    f = Path(tmpdir, name)
    f.write_text(content, encoding='utf-8')
    om._own(f.resolve(), agent)
    return f


def _d_and_i(om, f, new_content, range_param, agent='coder'):
    return om.edit_file(str(f), agent, old_content='', new_content=new_content,
                        match_mode='delete_and_insert', range_param=range_param)


# Two adjacent functions. Lines (1-indexed):
#   1  def build_full_repo(x):
#   2      a = 1
#   3      return a
#   4
#   5  def build_partial_repo(y):
#   6      b = 2
#   7      return b
TWO_FUNCS = (
    'def build_full_repo(x):\n'
    '    a = 1\n'
    '    return a\n'
    '\n'
    'def build_partial_repo(y):\n'
    '    b = 2\n'
    '    return b\n'
)


# ── F1: pre-write refuse on the orphaned-def swallow ────────────────────────

def test_di_last_line_def_swallow_is_refused():
    """range '1:5' deletes through the NEXT def's header (exclusive end), leaving
    its indented body orphaned. Must ERROR, leave bytes unchanged, create no .bak."""
    with tempfile.TemporaryDirectory() as d:
        om = _make_om(d)
        f = _owned_file(om, d, 'm.py', TWO_FUNCS)
        original = f.read_bytes()
        res = _d_and_i(om, f, new_content='replacement\n', range_param='1:5')
        assert res.startswith('ERROR'), f"expected swallow ERROR, got: {res!r}"
        assert 'build_partial_repo' in res or 'column-0 header' in res, \
            f"error should name the swallowed header: {res!r}"
        assert 'INDENTED' in res or 'indented' in res, \
            f"error should explain the orphaned indented body: {res!r}"
        assert f.read_bytes() == original, \
            'refuse must be pre-write: file bytes unchanged'
        baks = list(Path(d).rglob('*.bak'))
        assert not baks, f'refuse must not leave a backup, found: {baks}'


def test_di_last_line_def_guard_is_inert_for_valid_ranges():
    """range '1:3' deletes build_full_repo through its last body line (the blank +
    the next def survive). No ERROR, and the next def must survive."""
    with tempfile.TemporaryDirectory() as d:
        om = _make_om(d)
        f = _owned_file(om, d, 'm.py', TWO_FUNCS)
        res = _d_and_i(om, f, new_content='X\n', range_param='1:3')
        assert not res.startswith('ERROR'), f"valid range must not be refused: {res!r}"
        after = f.read_text(encoding='utf-8')
        assert 'def build_partial_repo(y):' in after, 'next def must survive'
        assert 'X\n' in after, 'insertion applied'


def test_di_last_line_def_guard_inert_when_new_content_restores_def():
    """Same swallow range '1:5' but new_content re-emits a def/class -> not refused."""
    with tempfile.TemporaryDirectory() as d:
        om = _make_om(d)
        f = _owned_file(om, d, 'm.py', TWO_FUNCS)
        res = _d_and_i(om, f, new_content='def replacement(z):\n    return z\n',
                       range_param='1:5')
        assert not res.startswith('ERROR'), \
            f"def-restoring insertion must not be refused: {res!r}"


def test_di_whole_function_deletion_is_inert():
    """range '1:4' deletes build_full_repo's def + body + trailing blank (a LEGITIMATE
    whole-function deletion): the first surviving line (5) is the NEXT def, dedented, so the
    indented-survivor condition must keep the guard INERT. No ERROR and
    def build_partial_repo survives. This pins the dedent-survivor check: if that condition
    is ever removed, the guard would flag this valid deletion RED."""
    with tempfile.TemporaryDirectory() as d:
        om = _make_om(d)
        f = _owned_file(om, d, 'm.py', TWO_FUNCS)
        res = _d_and_i(om, f, new_content='', range_param='1:4')
        assert not res.startswith('ERROR'), \
            f"whole-function deletion must be inert (next surviving line is dedented), got: {res!r}"
        after = f.read_text(encoding='utf-8')
        assert 'def build_partial_repo(y):' in after, 'next def must survive'
        assert 'def build_full_repo(x):' not in after, 'target function should be gone'


# ── F2: additive post-edit region snapshot ──────────────────────────────────

def test_di_post_edit_region_snapshot():
    """The ±2-line post-edit snapshot appears and contains a surviving boundary line,
    rendered from the RESULTING file (so the surviving def header is present)."""
    with tempfile.TemporaryDirectory() as d:
        om = _make_om(d)
        f = _owned_file(om, d, 'm.py', TWO_FUNCS)
        # Replace only the body lines (2-3) of build_full_repo; header (line1) survives.
        res = _d_and_i(om, f, new_content='    a = 99\n    return a\n', range_param='2:3')
        assert not res.startswith('ERROR'), f"edit should succeed: {res!r}"
        assert 'post-edit region' in res, \
            f"post-edit region snapshot missing: {res!r}"
        # The surviving line 1 (the def header) must appear in the snapshot block.
        region = res.split('post-edit region', 1)[1]
        assert 'def build_full_repo(x):' in region, \
            f"snapshot should contain the surviving boundary line, got: {region!r}"


def test_di_post_edit_snapshot_inert_when_region_identical_to_diff():
    """Shape only: the additive snapshot never replaces or shortens the unified-diff
    block. Both blocks coexist; the diff fence is still present and the snapshot is
    appended after it."""
    with tempfile.TemporaryDirectory() as d:
        om = _make_om(d)
        f = _owned_file(om, d, 'm.py', TWO_FUNCS)
        res = _d_and_i(om, f, new_content='    a = 99\n    return a\n', range_param='2:3')
        assert 'post-edit region' in res, 'snapshot must be present'
        # A unified diff of a real edit carries at least one +/- line inside its fence;
        # that fence must still be there (diff block was not swallowed or truncated).
        assert ('+    a = 99' in res or '+    return a' in res or '-    a = 1' in res), \
            f"unified diff content must survive alongside the snapshot: {res!r}"
        # Snapshot is appended AFTER the diff block, not folded into it.
        assert res.rindex('post-edit region') > res.index('```'), \
            'snapshot must be appended after the fenced diff block'


# ── F3: required-key-present-in-raw truncation reason code ───────────────────

def _make_edit_tool():
    from agent_cascade.tools.custom.file_ops import EditFile

    class _OM:
        def edit_file(self, *a, **k):
            return 'never runs'

    class _Pool:
        operation_manager = _OM()

    return EditFile(agent_pool=_Pool(), agent_name='tester')


def _exc_reason(fn):
    from agent_cascade.tools.base import ToolArgumentValidationError
    try:
        fn()
    except ToolArgumentValidationError as e:
        return getattr(e, 'reason', None), str(e)
    return None, None


def test_required_key_mention_in_prose_is_not_misattributed_as_drop():
    """F3 polish: 'new_content' appears ONLY inside another value's prose, never as a JSON
    key token. The tightened `"key"\\s*:` pattern must NOT treat it as a serialization drop,
    so it stays the flat 'missing_required'. (The old bare-substring check misattributed this
    very string as required_key_present_in_raw — that false positive is what this pins.)"""
    t = _make_edit_tool()
    raw = '{"path": "m.py", "justification": "mention new_content in the body here"}'
    reason, msg = _exc_reason(lambda: t._verify_json_format_args(raw))
    assert reason == 'missing_required', \
        f"prose mention must NOT misattribute as drop, got {reason!r} ({msg!r})"


def test_f3_raw_key_pattern_fires_only_on_key_token_forms():
    """Deterministic positive for the tightened pattern. The end-to-end
    required_key_present_in_raw branch is NOT reliably constructible through json5: a real
    drop that keeps braces balanced leaves the key PRESENT in the parsed dict, and a drop
    that removes the value unbalances braces and is caught upstream by BUG_0050
    truncated_json. So assert the pattern itself: it matches a real JSON key token
    (incl. whitespace before the colon, as pretty-printed JSON emits) and never a bare
    prose mention."""
    import re
    pat = r'"new_content"\s*:'
    assert re.search(pat, '{"path": "m.py", "new_content": "x"}')
    assert re.search(pat, '{\n  "new_content" : "x"\n}')   # pretty-printed whitespace
    assert not re.search(pat, '{"justification": "mention new_content here"}')


def test_required_key_genuinely_omitted_keeps_flat_missing_reason():
    """Negative: the key name is absent from the raw text too => genuine omission keeps
    the flat 'missing_required' reason (byte-identical branch)."""
    t = _make_edit_tool()
    raw = '{"path": "m.py", "justification": "no relevant mention here"}'
    reason, msg = _exc_reason(lambda: t._verify_json_format_args(raw))
    assert reason == 'missing_required', \
        f"expected flat missing_required, got {reason!r} ({msg!r})"
