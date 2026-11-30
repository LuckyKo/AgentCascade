#!/usr/bin/env python3
"""Regression: edit_file / write_file must preserve legitimate markdown code fences in
new_content / content. extract_code() previously stripped the outermost fence whenever the
value started with ```, silently dropping the fences the agent intended to write.

The fix removed the two extract_code() calls (and their now-unused local imports) from
WriteFile.call() and EditFile.call(). Content is now written exactly as delivered (the raw
parsed value). The legacy "path\\n```code```" non-JSON fallback in WriteFile.call() is a
separate path that intentionally strips the wrapper — it uses its own regex and must keep
working.

Unit approach: instantiate the real tool classes and inject a fake agent_pool whose
operation_manager records the exact args forwarded to the filesystem. No LLM, no network,
no real file I/O.
"""

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


class _RecordingOM:
    """Captures the exact args forwarded to the operation manager."""

    def __init__(self):
        self.write = None   # (path, content)
        self.edit = None    # (path, old_content, new_content, match_mode)

    def write_file(self, path, content, agent_name=None, justification=''):
        self.write = (path, content)
        return 'written'

    def edit_file(self, path, agent_name=None, old_content=None, new_content=None,
                  match_mode='exact', range_param=None, occurrence=None, justification=''):
        self.edit = (path, old_content, new_content, match_mode)
        return 'edited'


class _FakePool:
    def __init__(self, om, settings=None):
        self.operation_manager = om
        self.settings = settings


class _FakeSettings:
    """Minimal stand-in for PoolSettings with the opt-out flag."""
    def __init__(self, allow_tool_xml_in_edits=False):
        self.allow_tool_xml_in_edits = allow_tool_xml_in_edits


def _tool(tool_cls, om):
    """Construct a real tool wired to a recording operation manager."""
    return tool_cls(agent_pool=_FakePool(om), agent_name='tester')


def test_write_file_preserves_fenced_content():
    """JSON-string path: a fenced block in `content` must survive intact."""
    from agent_cascade.tools.custom.file_ops import WriteFile
    om = _RecordingOM()
    t = _tool(WriteFile, om)
    payload = "```python\nprint('hi')\n```"
    t.call(json.dumps({'path': 'x.md', 'content': payload, 'justification': 't'}))
    assert om.write is not None
    assert om.write[1] == payload, f"fences dropped: {om.write[1]!r}"


def test_write_file_preserves_fenced_content_dict_args():
    """Dict-params path (native function calling): fenced content must survive intact."""
    from agent_cascade.tools.custom.file_ops import WriteFile
    om = _RecordingOM()
    t = _tool(WriteFile, om)
    payload = '# Title\n\n```\nscore = 1\n```\n'
    t.call({'path': 'x.md', 'content': payload})      # dict path (native function calling)
    assert om.write is not None
    assert om.write[1] == payload, f"fences dropped: {om.write[1]!r}"


def test_edit_file_preserves_fenced_new_content():
    """JSON-string path: a fenced block in `new_content` must survive intact."""
    from agent_cascade.tools.custom.file_ops import EditFile
    om = _RecordingOM()
    t = _tool(EditFile, om)
    new = '```\nscore = compute(a)\n```'
    t.call(json.dumps({'path': 'doc.md', 'old_content': 'PLACEHOLDER',
                       'new_content': new, 'match_mode': 'exact'}))
    assert om.edit is not None
    assert om.edit[2] == new, f"fences dropped: {om.edit[2]!r}"


def test_edit_file_preserves_fenced_new_content_dict_args():
    """Dict-params path: a fenced block in `new_content` must survive intact."""
    from agent_cascade.tools.custom.file_ops import EditFile
    om = _RecordingOM()
    t = _tool(EditFile, om)
    new = '```python\nx = 1\n```\n'
    t.call({'path': 'doc.md', 'old_content': 'OLD', 'new_content': new})
    assert om.edit is not None
    assert om.edit[2] == new, f"fences dropped: {om.edit[2]!r}"


def test_write_file_nonjson_fallback_still_strips_wrapper():
    """The legacy non-JSON 'path\\n```code```' fallback is preserved (intended behavior).

    This path uses its own regex (not extract_code) and intentionally strips the wrapper,
    forwarding only the inner content. It must keep working after the fix.
    """
    from agent_cascade.tools.custom.file_ops import WriteFile
    om = _RecordingOM()
    t = _tool(WriteFile, om)
    t.call('x.md\n```python\nprint(1)\n```')   # str, not starting with '{'
    assert om.write is not None
    # The fallback regex `(.*?)\n?```` strips the wrapper AND the trailing newline,
    # so only the bare inner content is forwarded. This is pre-existing behavior —
    # the fix does not touch this path; we just pin it as a regression guard.
    assert om.write[1] == 'print(1)', f"fallback strip changed: {om.write[1]!r}"


def test_edit_file_rejects_tool_xml_tag_injection():
    """A payload carrying the tool's own closing-tag/justification fragments must be
    rejected (not written to disk). Regression for silent source corruption where a
    mangled edit_file payload leaked `</new_string>` etc. into the target file."""
    from agent_cascade.tools.custom.file_ops import EditFile
    om = _RecordingOM()
    t = _tool(EditFile, om)
    # The exact fragment observed in the field: a closing tag glued to code content.
    bad_new = '    }, models_dir)</new_string>'
    result = t.call(json.dumps({'path': 'doc.py', 'old_content': 'OLD',
                                'new_content': bad_new, 'match_mode': 'exact'}))
    assert om.edit is None, f"forbidden payload was forwarded to the filesystem: {om.edit!r}"
    assert 'ERROR' in result and '</new_string>' in result


def test_edit_file_rejects_justification_fragment_in_old_content():
    """The guard covers old_content too (not just new_content)."""
    from agent_cascade.tools.custom.file_ops import EditFile
    om = _RecordingOM()
    t = _tool(EditFile, om)
    result = t.call(json.dumps({'path': 'doc.py', 'old_content': 'x <justification>y',
                                'new_content': 'NEW', 'match_mode': 'exact'}))
    assert om.edit is None, 'forbidden payload was forwarded to the filesystem'
    assert 'ERROR' in result and '<justification>' in result


def test_edit_file_allows_clean_payload():
    """A legitimate edit whose content has no forbidden fragment must pass through
    untouched — the guard must not be a false positive on normal code."""
    from agent_cascade.tools.custom.file_ops import EditFile
    om = _RecordingOM()
    t = _tool(EditFile, om)
    clean = 'def f():\n    return compute(a)  # ordinary line\n'
    t.call(json.dumps({'path': 'doc.py', 'old_content': 'OLD', 'new_content': clean}))
    assert om.edit is not None, 'a clean payload was wrongly rejected'
    assert om.edit[2] == clean


def test_edit_file_optout_bypasses_tag_guard():
    """When allow_tool_xml_in_edits=True, a payload that mentions a tool-XML tag
    is no longer rejected — the edit passes through to the filesystem."""
    from agent_cascade.tools.custom.file_ops import EditFile
    om = _RecordingOM()
    settings = _FakeSettings(allow_tool_xml_in_edits=True)
    t = EditFile(agent_pool=_FakePool(om, settings), agent_name='tester')
    # Content that would be rejected by the default guard.
    tag_mention = 'The closing tag </new_content> is forbidden by default.\n'
    result = t.call(json.dumps({'path': 'doc.md', 'old_content': 'OLD',
                                'new_content': tag_mention, 'match_mode': 'exact'}))
    assert om.edit is not None, f'opt-out did not bypass the guard: {result!r}'
    assert om.edit[2] == tag_mention


def test_edit_file_optout_default_still_rejects():
    """When allow_tool_xml_in_edits is False (default), the guard is still active."""
    from agent_cascade.tools.custom.file_ops import EditFile
    om = _RecordingOM()
    settings = _FakeSettings(allow_tool_xml_in_edits=False)
    t = EditFile(agent_pool=_FakePool(om, settings), agent_name='tester')
    bad = '    }, models_dir)</new_string>'
    result = t.call(json.dumps({'path': 'doc.py', 'old_content': 'OLD',
                                'new_content': bad, 'match_mode': 'exact'}))
    assert om.edit is None, 'guard was bypassed with default settings'
    assert 'ERROR' in result and '</new_string>' in result


def test_edit_file_no_settings_attr_still_rejects():
    """Backward compat: a pool with no settings attribute (None) keeps the guard active."""
    from agent_cascade.tools.custom.file_ops import EditFile
    om = _RecordingOM()
    t = EditFile(agent_pool=_FakePool(om, None), agent_name='tester')
    bad = 'x <justification>y'
    result = t.call(json.dumps({'path': 'doc.py', 'old_content': bad,
                                'new_content': 'NEW', 'match_mode': 'exact'}))
    assert om.edit is None, 'guard was bypassed when settings is None'
    assert 'ERROR' in result and '<justification>' in result
