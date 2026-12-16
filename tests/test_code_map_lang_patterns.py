"""BUG_0594: code_map silently mapped C and post-AST-failure Python files with
JavaScript patterns, because the ``patterns`` dict lacked 'c' and 'python' keys
(both fell through to ``patterns.get(lang, patterns.get('javascript'))``).

Regression coverage:
- C files map with the C++ pattern set (functions + struct/enum), not JS.
- A Python file that fails ``ast.parse`` for a non-SyntaxError reason (a null
  byte -> ValueError) surfaces the failure AND falls back to a Python-shaped
  heuristic map (def/class), never the JS fallback.
- A normal Python file still maps via the AST path (top-level defs + class
  methods), guarding the O(1) top-level-identity change.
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
