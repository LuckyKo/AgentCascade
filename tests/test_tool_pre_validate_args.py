"""BUG_0411 — pre-validation normalizers run THROUGH the dispatch gate.

The gate must validate the SAME shape ``call()`` will see. The five tools with
lenient aliases (read_file, edit_file, write_file, delete_file, shell_cmd) override
``pre_validate_args`` so the alias coercion happens BEFORE schema validation. If the
gate validated the raw (pre-coercion) shape instead, it would reject a call that
``call()`` would happily accept — or, worse, accept the legacy alias the schema no
longer declares. These tests pin that the gate normalizes first, so a legacy-alias
call passes through and a bad alias value raises the tool's own error message.
"""
import pytest

from agent_cascade import settings
from agent_cascade.exceptions import ToolArgumentValidationError
from agent_cascade.tool_dispatcher import ToolDispatcher
from agent_cascade.tools.custom.file_ops import (
    DeleteFile,
    EditFile,
    ReadFile,
    WriteFile,
)
from agent_cascade.tools.custom.shell_cmd import ShellCmd


@pytest.fixture(autouse=True)
def _gate_on():
    settings.TOOL_ARG_VALIDATION_ENFORCED = True
    settings.TOOL_ARG_VALIDATION_MCP = True
    yield


def _disp():
    return object.__new__(ToolDispatcher)


# ── alias normalization succeeds THROUGH the gate (no reject) ──

def test_read_file_offset_alias_passes_gate_and_normalizes():
    tool = ReadFile()
    # 'offset' is not a schema property; raw schema validation would reject it.
    assert 'offset' not in ReadFile.parameters['properties']
    norm = tool.validate_args({'path': 'a/b.txt', 'offset': 5})
    assert norm.get('start_line') == 5 and 'offset' not in norm
    # Through the gate: returns None (accepted), not a rejection.
    assert _disp()._validate_tool_args(tool, 'read_file', {'path': 'a/b.txt', 'offset': 5}) is None


def test_shell_cmd_async_mode_alias_passes_gate_and_normalizes():
    tool = ShellCmd()
    assert 'async_mode' not in ShellCmd.parameters['properties']
    norm = tool.validate_args({'command': 'echo hi', 'justification': 't', 'async_mode': True})
    assert norm.get('execution_mode') == 'async' and 'async_mode' not in norm
    assert _disp()._validate_tool_args(tool, 'shell_cmd',
                                        {'command': 'echo hi', 'justification': 't', 'async_mode': False}) is None


def test_edit_file_string_aliases_pass_gate_and_normalize():
    tool = EditFile()
    norm = tool.validate_args({
        'path': 'a.txt', 'old_string': 'x', 'new_string': 'y', 'justification': 't',
    })
    assert norm.get('old_content') == 'x' and norm.get('new_content') == 'y'
    assert 'old_string' not in norm and 'new_string' not in norm
    assert _disp()._validate_tool_args(
        tool, 'edit_file', {'path': 'a.txt', 'old_string': 'x', 'new_string': 'y', 'justification': 't'}) is None


def test_write_file_content_alias_passes_gate_and_normalizes():
    tool = WriteFile()
    norm = tool.validate_args({'path': 'a.txt', 'new_content': 'hello'})
    assert norm.get('content') == 'hello' and 'new_content' not in norm
    assert _disp()._validate_tool_args(tool, 'write_file', {'path': 'a.txt', 'new_content': 'hi'}) is None


def test_delete_file_list_path_passes_gate():
    """A list 'path' is normalized to the hidden 'paths' kwarg, which is NOT a schema
    property — the gate must validate the post-coercion shape, not the raw one."""
    tool = DeleteFile()
    assert _disp()._validate_tool_args(tool, 'delete_file', {'path': ['a.txt', 'b.txt']}) is None


# ── pre_validate_args is idempotent ──

@pytest.mark.parametrize('tool, args', [
    (ReadFile(), {'path': 'a.txt', 'offset': 3}),
    (ShellCmd(), {'command': 'ls', 'justification': 't', 'async_mode': True}),
    (EditFile(), {'path': 'a.txt', 'old_string': 'o', 'new_string': 'n', 'justification': 't'}),
    (WriteFile(), {'path': 'a.txt', 'new_content': 'c'}),
])
def test_pre_validate_args_is_idempotent(tool, args):
    once = tool.pre_validate_args(dict(args))
    twice = tool.pre_validate_args(dict(once))
    assert once == twice, f'{tool.name}: pre_validate_args not idempotent on {args}'


# ── a bad alias VALUE raises the tool's own message (same text through the gate) ──

def test_read_file_bad_offset_value_raises_tool_message():
    tool = ReadFile()
    with pytest.raises(ToolArgumentValidationError) as ei:
        tool.validate_args({'path': 'a.txt', 'offset': 'not-an-int'})
    msg = str(ei.value)
    assert "'offset' must be an integer" in msg
    # The gate surfaces the SAME message text, not a generic schema dump.
    with pytest.raises(ToolArgumentValidationError) as ei2:
        _disp()._validate_tool_args(tool, 'read_file', {'path': 'a.txt', 'offset': 'not-an-int'})
    assert "'offset' must be an integer" in str(ei2.value)


def test_shell_cmd_bad_async_mode_value_raises_tool_message():
    tool = ShellCmd()
    with pytest.raises(ToolArgumentValidationError) as ei:
        tool.validate_args({'command': 'ls', 'justification': 't', 'async_mode': 'yes'})
    assert "'async_mode' must be a boolean" in str(ei.value)
    with pytest.raises(ToolArgumentValidationError) as ei2:
        _disp()._validate_tool_args(tool, 'shell_cmd', {'command': 'ls', 'justification': 't', 'async_mode': 'yes'})
    assert "'async_mode' must be a boolean" in str(ei2.value)
