#!/usr/bin/env python3
"""BUG_0614 — the file-operation catch-all handlers must carry a real diagnostic.

The five file-operation tools (write_file / edit_file / re_indent / copy_file /
move_file) returned f"ERROR: Approved but execution failed: {str(e)}" on any
approved-but-failed operation. When the exception carried no message (e.g. a
message-less OSError from a bad path, a permission fault, or an encoding fault)
that collapsed to a bare colon: no exception type, no operation name, no target
file — the agent could not tell which file or which step failed.

These tests mirror the BUG_0603 shell counterpart
(tests/test_shell_cmd_safe_mode.py::TestShellFailureDiagnostic) and guard the
fix in FileOpsMixin._file_failure_diagnostic on BOTH layers:

  * helper-direct: a message-less exception must still name the type, the
    operation, and the target; a message-bearing one must still show the message;
    an empty context must omit the target line.
  * one end-to-end path (write_file): a message-less OSError injected into the
    write must surface the exception type + operation + target, not a bare colon.

Run: python -m pytest tests/test_file_operations_failure_diagnostic.py -q
"""

from pathlib import Path

from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager.file_operations import FileOpsMixin


class TestFileFailureDiagnostic:

    def test_messageless_exception_names_type_operation_and_target(self):
        """The core BUG_0614 case: str(e) == '' must NOT collapse to a bare colon.

        The diagnostic must name the exception type, the operation, and the target
        so the agent knows which file/step failed.
        """
        text = FileOpsMixin()._file_failure_diagnostic(
            OSError(), 'write_file', 'path=/tmp/gone.txt')
        assert 'Approved but execution failed — OSError (no message)' in text, repr(text)
        assert '  operation: write_file' in text, repr(text)
        assert '  target: path=/tmp/gone.txt' in text, repr(text)
        # The old bare-colon form must be gone.
        assert 'Approved but execution failed: ' not in text, repr(text)

    def test_message_bearing_exception_still_shows_its_message(self):
        """A message-carrying exception must render the message, not only the type.

        Guards against a regression that would swap the type for the message and
        throw away the actionable text.
        """
        text = FileOpsMixin()._file_failure_diagnostic(
            PermissionError('read-only filesystem'), 'edit_file',
            'path=/tmp/ro.txt, mode=exact')
        assert ('Approved but execution failed — PermissionError: '
                'read-only filesystem') in text, repr(text)
        assert '  operation: edit_file' in text, repr(text)
        assert '  target: path=/tmp/ro.txt, mode=exact' in text, repr(text)

    def test_empty_context_omits_target_line(self):
        """`context` is optional; when empty the target line must be absent (no
        dangling '  target: ')."""
        text = FileOpsMixin()._file_failure_diagnostic(
            ValueError('bad indent'), 're_indent', '')
        assert 'Approved but execution failed — ValueError: bad indent' in text, repr(text)
        assert '  operation: re_indent' in text, repr(text)
        assert '  target:' not in text, repr(text)

    def test_write_file_failure_reports_type_operation_and_target(self, monkeypatch):
        """End-to-end (representative path): inject a message-less OSError into the
        actual write and assert the returned ERROR: string carries the exception
        type + 'operation: write_file' + 'target: path=...'.

        Only the write-mode open is faked (the new-file flow performs no prior
        Path.open), so the failure lands in write_file's catch-all and the target
        file is never created.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            om = OperationManager(base_dir=str(d))
            om.file_ownership = {}
            f = Path(d, 'diag_target.txt')

            real_open = Path.open

            def _boom_open(self, *args, **kwargs):
                mode = kwargs.get('mode') or (args[0] if args else 'r')
                if 'w' in mode or 'a' in mode:
                    raise OSError()  # message-less — the old bare-colon case
                return real_open(self, *args, **kwargs)

            monkeypatch.setattr(Path, 'open', _boom_open)
            result = om.write_file(str(f), 'hello\n', 'coder')

            assert result.startswith('ERROR: '), repr(result)
            assert ('Approved but execution failed — OSError (no message)') in result, repr(result)
            assert '  operation: write_file' in result, repr(result)
            assert f'  target: path={f}' in result, repr(result)
            assert not f.exists(), 'failed write must not have created the target file'
