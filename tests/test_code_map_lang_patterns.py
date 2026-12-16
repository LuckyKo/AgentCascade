"""BUG_0594: code_map silently mapped C and post-AST-failure Python files with
JavaScript patterns, because the pattern registry lacked 'c' and 'python' keys
(both fell through to the JavaScript fallback). The registry is now the
module-level ``_LANG_PATTERNS`` constant in code_map.py.

Regression coverage:
- C files map with the C++ pattern set (functions + struct/enum), not JS.
- A Python file that fails ``ast.parse`` for a non-SyntaxError reason (deep
  nesting -> RecursionError, huge file -> MemoryError) surfaces the failure AND
  falls back to a Python-shaped heuristic map (def/class), never the JS fallback.
- A normal Python file still maps via the AST path (top-level defs + class
  methods), guarding the O(1) top-level-identity change.
- ``TestPatternsHoistByteIdentity`` pins _map_generic output byte-for-byte for
  all 12 languages across the per-call-dict -> module-constant hoist.
"""

import pytest

from agent_cascade.tools.custom.code_map import CodeMap


@pytest.fixture
def code_map():
    return CodeMap()


class TestCFileMapping:
    def test_c_functions_and_structs_are_mapped(self, code_map):
        content = (
            '#include <stdio.h>\n'
            'struct point { int x; int y; };\n'
            'int main(void) {\n'
            '    return 0;\n'
            '}\n'
            'void helper(int x) {\n'
            '}\n'
        )
        result = code_map._map_generic(content, 'c')
        assert 'main' in result
        assert 'helper' in result
        assert 'point' in result
        assert 'No recognizable structures' not in result

    def test_c_function_only_file_is_not_the_javascript_fallback(self, code_map):
        # The old JS-fallback path reported "No recognizable structures found for c."
        # for a plain C function; the C pattern set must find it.
        content = 'int add(int a, int b) {\n    return a + b;\n}\n'
        result = code_map._map_generic(content, 'c')
        assert 'add' in result
        assert 'No recognizable structures' not in result


class TestPythonAstFailureFallback:
    def test_ast_failure_surfaces_and_uses_python_patterns(self, code_map, monkeypatch):
        # Force a non-SyntaxError out of ast.parse (e.g. MemoryError on a huge
        # file) to exercise the heuristic-fallback branch deterministically.
        import agent_cascade.tools.custom.code_map as cm

        def fake_parse(source, *a, **k):
            raise MemoryError('simulated OOM')
        monkeypatch.setattr(cm.ast, 'parse', fake_parse)

        content = 'class Foo:\n    def bar(self):\n        pass\n'
        result = code_map._map_python(content)
        assert 'AST parse failed' in result        # surfaced, not silent
        assert 'MemoryError' in result             # names the exception
        assert 'class Foo' in result               # Python-shaped, not JS
        assert 'function bar' in result

    def test_python_fallback_is_not_the_javascript_map(self, code_map, monkeypatch):
        import agent_cascade.tools.custom.code_map as cm

        def fake_parse(source, *a, **k):
            raise MemoryError('simulated OOM')
        monkeypatch.setattr(cm.ast, 'parse', fake_parse)

        content = 'def standalone():\n    pass\n'
        result = code_map._map_python(content)
        # The JS fallback would report "No recognizable structures found for javascript."
        assert 'javascript' not in result.lower()
        assert 'standalone' in result


class TestPythonAstPath:
    def test_normal_python_maps_via_ast(self, code_map):
        content = (
            'def alpha():\n'
            '    pass\n'
            '\n'
            'class Beta:\n'
            '    def gamma(self):\n'
            '        pass\n'
        )
        result = code_map._map_python(content)
        assert 'L1: def alpha' in result
        assert 'L4: class Beta' in result
        assert 'def gamma' in result
        assert 'AST parse failed' not in result

    def test_async_top_level_function(self, code_map):
        content = 'async def fetch():\n    pass\n'
        result = code_map._map_python(content)
        assert 'L1: async def fetch' in result


class TestPatternsHoistByteIdentity:
    """Pin _map_generic output byte-for-byte across the pattern-registry hoist
    (per-call local dict -> module-level _LANG_PATTERNS). These golden strings were
    captured from the pre-hoist implementation; any drift in the pattern sets, the
    header line, or the fallback logic fails the test."""

    GOLDEN = [
        ('int main(void) {\n    return 0;\n}\n', 'c',
         '# C Code Map (Heuristic)\n\nL1: function main'),
        ('class Foo {\npublic:\n    int bar() { return 1; }\n};\n', 'cpp',
         '# Cpp Code Map (Heuristic)\n\nL1: class Foo\nL3: function bar'),
        ('class Foo:\n    def bar(self):\n        pass\n', 'python',
         '# Python Code Map (Heuristic)\n\nL1: class Foo\nL2: function bar'),
        ('function foo() {\n    return 1;\n}\n', 'javascript',
         '# Javascript Code Map (Heuristic)\n\nL1: function foo'),
        ('# Title\n\n## Sub\n\n```\ncode\n```\n', 'markdown',
         '# Markdown Code Map\n(ATX headings only; fenced code blocks ignored)\n\nL1: H1 Title\nL3: H2 Sub'),
        ('export class Foo {}\ninterface Bar {}\ntype Baz = number;\n', 'typescript',
         '# Typescript Code Map (Heuristic)\n\nL1: class Foo\nL2: interface Bar\nL3: type Baz'),
        ('public class Foo {\n    public void bar() {}\n}\n', 'java',
         '# Java Code Map (Heuristic)\n\nL1: class Foo\nL2: function bar'),
        ('public class Foo {\n    public void Bar() {}\n}\n', 'csharp',
         '# Csharp Code Map (Heuristic)\n\nL1: class Foo\nL2: function Bar'),
        ('type S struct{}\nfunc (s S) Run() {}\n', 'go',
         '# Go Code Map (Heuristic)\n\nL1: type S\nL2: function Run'),
        ('pub struct S;\nimpl Foo for S {}\n', 'rust',
         '# Rust Code Map (Heuristic)\n\nL1: type S\nL2: impl for S'),
        ("<h1 id='x'>Title</h1>\n", 'html',
         '# Html Code Map (Heuristic)\n\nL1: element with id: x\nL1: H1 Title'),
        ('@media screen {\n  .a { color: red; }\n}\n', 'css',
         '# Css Code Map (Heuristic)\n\nL1: @media screen '),
        # Unknown language falls back to the JavaScript pattern set.
        ('function foo() {\n    return 1;\n}\n', 'kotlin',
         '# Kotlin Code Map (Heuristic)\n\nL1: function foo'),
    ]

    def test_map_generic_output_is_byte_identical(self, code_map):
        for content, lang, expected in self.GOLDEN:
            assert code_map._map_generic(content, lang) == expected, f'drift for lang={lang!r}'

    def test_patterns_are_a_module_level_constant(self):
        # The registry is a module-level constant (not a per-call local); `c` shares
        # the C++ list object, so both keys must alias the same list.
        import agent_cascade.tools.custom.code_map as cm
        assert cm._LANG_PATTERNS['c'] is cm._LANG_PATTERNS['cpp']
