"""syntax_check: extension-based auto-detect regression guards.

The ``force_as`` override parameter was removed from the model-facing schema
(BUG_0573) — auto-detect from the file extension is now the sole language
selector (its handler read is retained defensively for direct internal callers).
These tests pin the surviving auto-detect path: a recognized extension drives
the matching checker, and an unrecognized/absent extension still reaches the
"Unsupported file type" error branch.

Unit approach: ``SyntaxCheck.call()`` resolves the path via a per-invocation
import of ``resolve_tool_path``, so the fixture patches that attribute on its
home module and points it at a real tmp file — no real workspace resolution and
no dependence on the file's location.

The selected language is asserted from the ``(lang...)`` token echoed in the
returned header, comma-agnostic so it matches both the valid header
(``(python, N lines)``) and the invalid header (``(python)``), i.e. which
language was *selected*, not whether it passed.
"""

import pytest

from agent_cascade.tools.custom import syntax_check as sc
from agent_cascade.utils import tool_path_resolver as tpr


VALID_PY = 'def f():\n    return 1\n'
BALANCED_JS = 'function f() { return 1; }\n'


def _reported_lang(out: str, lang: str) -> bool:
    """True if *lang* is the language token echoed in a checker header.

    Matches both ``({lang}, N lines)`` (valid) and ``({lang}) — ...`` (invalid),
    so it asserts the selected language regardless of pass/fail.
    """
    return f'({lang}' in out


@pytest.fixture
def make_file(tmp_path, monkeypatch):
    """Return a factory that writes a tmp file and points resolve_tool_path at it.

    ``call()`` re-imports ``resolve_tool_path`` per invocation, so patching the
    attribute on its home module redirects the *next* call — no real workspace
    path resolution and no dependence on the file's location.
    """
    tool = sc.SyntaxCheck()

    def _make(name: str, content: str = ''):
        p = tmp_path / name
        p.write_text(content, encoding='utf-8')
        monkeypatch.setattr(
            tpr, 'resolve_tool_path',
            lambda rel, mode='ro', agent_pool=None: p,
        )
        return p

    return tool, _make


class TestAutoDetect:
    """Extension-based detection selects the checker and errors on unknown extensions."""

    def test_extension_drives_detection(self, make_file, monkeypatch):
        """Regression guard: a recognized extension drives the matching checker."""
        tool, _make = make_file
        _make('a.js', BALANCED_JS)
        # Keep hermetic: stub the node gate so the javascript checker runs deterministically.
        monkeypatch.setattr(sc.shutil, 'which', lambda _n: r'C:\node\node.exe')
        monkeypatch.setattr(sc, '_run_node_check', lambda node, content: (0, ''))
        out = tool.call({'path': 'a.js'})
        assert _reported_lang(out, 'javascript')

    def test_unrecognized_extension_still_errors(self, make_file):
        """The auto-detect error branch is intact for a file with no recognized extension."""
        tool, _make = make_file
        _make('payload', VALID_PY)
        out = tool.call({'path': 'payload'})
        assert 'Unsupported file type' in out
