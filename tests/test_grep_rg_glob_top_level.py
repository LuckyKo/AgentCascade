"""Regression for the F2 grep-backend divergence.

The Python fallback's include-glob matching must be rg-consistent for ``**`` globs:
``**/*.md`` must match TOP-LEVEL files (zero directory segments), not just nested ones.

Before the fix, ``fnmatch``'s ``**`` required a literal ``/`` in the path, so the Python
fallback silently dropped top-level files that ripgrep (whose ``**`` spans zero or more
segments) reports. The fix is ``_rg_glob_match`` in
``agent_cascade/operation_manager/grep.py``.
"""
import tempfile
from pathlib import Path
from unittest import mock

from agent_cascade.operation_manager import grep as grep_module
from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager.grep import _rg_glob_match


class TestRgGlobMatch:
    def test_doublestar_matches_top_level(self):
        # The F2 case: '**/*.md' must match a top-level file (zero segments).
        assert _rg_glob_match('top.md', '**/*.md') is True

    def test_doublestar_matches_nested(self):
        assert _rg_glob_match('sub/nested.md', '**/*.md') is True
        assert _rg_glob_match('a/b/c.md', '**/*.md') is True

    def test_doublestar_no_false_positive(self):
        assert _rg_glob_match('top.txt', '**/*.md') is False

    def test_plain_glob_unchanged(self):
        # Non-'**' globs behave exactly as fnmatch(basename) OR fnmatch(rel).
        assert _rg_glob_match('top.md', '*.md') is True
        assert _rg_glob_match('sub/nested.md', '*.md') is True
        assert _rg_glob_match('top.txt', '*.md') is False

    def test_doublestar_py_top_level(self):
        assert _rg_glob_match('main.py', '**/*.py') is True
        assert _rg_glob_match('pkg/mod.py', '**/*.py') is True


def test_python_fallback_doublestar_finds_top_level():
    """End-to-end: forcing the Python fallback, ``include='**/*.md'`` must report a
    top-level .md file (rg-consistent). Guards the F2 divergence."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / 'top.md').write_text('needle\n')
        (root / 'sub').mkdir()
        (root / 'sub' / 'nested.md').write_text('needle\n')
        (root / 'other.txt').write_text('needle\n')

        om = OperationManager(base_dir=str(root))
        with mock.patch.object(grep_module, '_check_tool_availability',
                               return_value=(False, False)):
            out = om.grep(pattern='needle', path='.', include='**/*.md')

        assert 'top.md' in out, f'top-level .md missing from Python-fallback ** glob: {out[:300]}'
        assert 'nested.md' in out, f'nested .md missing: {out[:300]}'
        assert 'other.txt' not in out, f'non-.md file should be excluded: {out[:300]}'
