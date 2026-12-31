"""BUG_0193: syntax_check false-positives on valid C++ (brace balance).

The C/C++ path now runs a shared bracket scan over a ``cpp_lex.neutralize``d
view (strings/comments/raw-strings blanked) plus an optional compiler gate.
Verdicts are asserted through the public ``SyntaxCheck`` tool (``OK:`` /
``ERROR:`` result + advisory label), not checker internals. A missing include
must never be reported as a *syntax* finding — it degrades to the labelled
heuristic. The other C-family languages keep the shared scanner, guarded here
by control tests.
"""
import os
from pathlib import Path

import pytest

from agent_cascade.tools.custom import cpp_lex
from agent_cascade.tools.custom import syntax_check as sc
from agent_cascade.utils import tool_path_resolver as tpr

CONV = r'N:\work\WD\Strata\src\core\conversation_file.cpp'
QWEN = r'N:\work\WD\ninfer-all\tests\models\qwen3_5\test_engine_stages_real.cpp'


@pytest.fixture
def check(tmp_path, monkeypatch):
    """Public-tool helper: write content to a tmp file, resolve it, call the tool."""
    tool = sc.SyntaxCheck()

    def _run(name, content):
        path = Path(tmp_path) / name
        path.write_text(content, encoding='utf-8')
        monkeypatch.setattr(tpr, 'resolve_tool_path', lambda rel, mode='ro', agent_pool=None: path)
        return tool.call({'path': name})

    def _run_path(path):
        monkeypatch.setattr(tpr, 'resolve_tool_path', lambda rel, mode='ro', agent_pool=None: Path(path))
        return tool.call({'path': path})

    _run.path = _run_path
    return _run


def test_conversation_file_valid(check):
    if not os.path.isfile(CONV):
        pytest.skip(f"External fixture not available: {CONV}")
    assert check.path(CONV).startswith('OK:'), check.path(CONV)


def test_qwen3_5_real_valid(check):
    if not os.path.isfile(QWEN):
        pytest.skip(f"External fixture not available: {QWEN}")
    assert check.path(QWEN).startswith('OK:'), check.path(QWEN)


def test_lambda_and_brace_string_valid(check):
    # Unbalanced brace inside the string literal: only a neutralized view
    # (string blanked) is Valid; scanning raw content reports Unclosed '{'.
    content = (
        'auto f = [](int x) { return x; };\n'
        'std::string s = "{";\n'
        'void g() { int a = 1; }\n'
    )
    out = check('x.cpp', content)
    assert out.startswith('OK:'), out


def test_unbalanced_still_reported(check):
    out = check('x.cpp', 'void g() { int a = 1;\n')
    assert out.startswith('ERROR:'), out
    assert "Unclosed '{'" in out, out


def test_missing_include_is_advisory_not_finding(check, monkeypatch):
    monkeypatch.setattr(cpp_lex, 'find_compiler', lambda: ('fake_cl.exe', []))
    monkeypatch.setattr(sc, '_run_compiler',
                        lambda exe, path: (1, 'fatal error: C:\\inc\\vector: No such file or directory'))
    out = check('x.cpp', 'void g() { int a = 1; }\n')
    assert out.startswith('OK:'), out
    assert 'includes unresolved' in out, out


def test_fatal_compiler_error_reported(check, monkeypatch):
    monkeypatch.setattr(cpp_lex, 'find_compiler', lambda: ('fake_cl.exe', []))
    monkeypatch.setattr(sc, '_run_compiler',
                        lambda exe, path: (1, "error: expected ';' before '}'"))
    out = check('x.cpp', 'void g() { int a = 1; }\n')
    assert out.startswith('ERROR:'), out
    assert 'Compiler Issues' in out, out


def test_clean_compiler_exit_is_valid(check, monkeypatch):
    monkeypatch.setattr(cpp_lex, 'find_compiler', lambda: ('fake_cl.exe', []))
    monkeypatch.setattr(sc, '_run_compiler', lambda exe, path: (0, ''))
    out = check('x.cpp', 'void g() { int a = 1; }\n')
    assert out.startswith('OK:'), out


def test_no_compiler_falls_back_to_labelled_heuristic(check, monkeypatch):
    monkeypatch.setattr(cpp_lex, 'find_compiler', lambda: None)
    out = check('x.cpp', 'void g() { int a = 1; }\n')
    assert out.startswith('OK:'), out
    assert 'no C++ compiler found' in out, out


def test_js_string_with_single_quote_valid(check):
    assert check('x.js', 'var s = "it\'s { fine }";\nfunction f() { return 1; }\n').startswith('OK:')


def test_ts_template_literal_valid(check):
    assert check('x.ts', 'const t = `a ${ { } } b`;\nfunction f() { return 1; }\n').startswith('OK:')


def test_csharp_char_and_string_valid(check):
    assert check('x.cs', 'string s = "a \\" b";\nchar c = \'x\';\nclass A { void M() {} }\n').startswith('OK:')


def test_java_string_with_escaped_quote_valid(check):
    assert check('x.java', 'String s = "a \\" b";\nclass A { void m() {} }\n').startswith('OK:')


def test_unbalanced_js_still_reported(check, monkeypatch):
    # No node gate: exercise the shared bracket-scan heuristic via the public tool.
    monkeypatch.setattr(sc.shutil, 'which', lambda _n: None)
    out = check('x.js', 'function f() { return 1;\n')
    assert out.startswith('ERROR:'), out
    assert "Unclosed '{'" in out, out
