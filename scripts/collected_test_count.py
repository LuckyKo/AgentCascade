#!/usr/bin/env python3
"""Static collected-test census per file, without running pytest (BUG_0744).

Pass test file(s) (or directories, scanned recursively for ``*.py``) and get
back, per file::

    {defs, textual_defs, parametrize_cases, collected}

* ``defs`` -- AST ``test_*`` function definitions (module- and class-nested,
  sync and async).  This is authoritative.
* ``textual_defs`` -- naive grep-style count of lines containing
  ``def test_``.  Reported alongside ``defs`` only as a cross-check; a
  mismatch (comment / string literal mentioning ``def test_``, etc.) is
  flagged, never used to override the AST count.
* ``parametrize_cases`` -- extra collected instances beyond one per def,
  i.e. ``collected - defs``.  A def with no parametrize counts 1.
* ``collected`` -- ``defs`` expanded by parametrize.  Stacked
  ``@pytest.mark.parametrize`` decorators expand as a **cartesian product**
  (pytest semantics), not a sum: ``[1, 2]`` x ``['a', 'b', 'c']`` = 6 cases.

Parametrize detection is by ``ast.Attribute`` (``.attr == 'parametrize'``):
real usage is ``pytest.mark.parametrize(...)``, so a bare ``ast.Name``
check matches nothing.  The case count comes from the values list at
``decorator.args[1]`` (``args[0]`` is the arg name(s)); ``ids=`` and other
keyword arguments do not affect the count.  If ``args[1]`` is not a
literal list/tuple, the def conservatively counts as 1 case and the file
is flagged ``nonliteral_parametrize`` -- the count is then a lower bound.

Stdlib only.  Exit codes: 0 clean, 1 textual/AST mismatch or non-literal
parametrize (count uncertain), 2 usage/IO error (missing path, unparsable
file).  See ``.agent_lessons/ast-parametrize-census-false-disagreement.md``.
"""

import argparse
import ast
import json
import re
import sys
from pathlib import Path

_TEXTUAL_DEF_RE = re.compile(r'def\s+test_')
_FUNC_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _is_parametrize_call(decorator):
    """True for ``@pytest.mark.parametrize(...)`` (an Attribute call).

    A bare ``ast.Name`` check (``id == 'parametrize'``) is the classic trap:
    real decorators are attributes, so it silently counts zero.
    """
    return (
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == 'parametrize'
    )


def _parametrize_case_count(decorator):
    """Return (case count, nonliteral) for one parametrize decorator.

    ``args[1]`` is the values list; ``args[0]`` is the arg name(s).
    Non-literal values (a Name, a call, a starred expression, ...) fall
    back conservatively to 1 and flag ``nonliteral``.  ``args[1:-0]`` is
    an empty slice (``-0 == 0``) -- never use it; index ``args[1]``.
    """
    if len(decorator.args) < 2:
        return 1, True
    values = decorator.args[1]
    if isinstance(values, (ast.List, ast.Tuple)) and not any(
            isinstance(elt, ast.Starred) for elt in values.elts):
        return len(values.elts), False
    return 1, True


def _expanded_count(node):
    """Collected instances for one test def (product over stacked parametrize)."""
    expanded, nonliteral = 1, False
    for decorator in node.decorator_list:
        if _is_parametrize_call(decorator):
            cases, flag = _parametrize_case_count(decorator)
            expanded *= cases
            nonliteral = nonliteral or flag
    return expanded, nonliteral


def count_file(path):
    """Census one file. Raises OSError / SyntaxError on unreadable input."""
    path = Path(path)
    source = path.read_text(encoding='utf-8')
    tree = ast.parse(source, filename=str(path))

    defs = 0
    collected = 0
    nonliteral = False
    for node in ast.walk(tree):
        if isinstance(node, _FUNC_NODES) and node.name.startswith('test_'):
            defs += 1
            expanded, flag = _expanded_count(node)
            collected += expanded
            nonliteral = nonliteral or flag

    textual_defs = sum(1 for line in source.splitlines() if _TEXTUAL_DEF_RE.search(line))
    return {
        'path': str(path),
        'defs': defs,
        'textual_defs': textual_defs,
        'parametrize_cases': collected - defs,
        'collected': collected,
        'mismatch': textual_defs != defs,
        'nonliteral_parametrize': nonliteral,
    }


def _expand_paths(paths):
    """Files from file/dir arguments; directories recurse for ``*.py``."""
    files = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files.extend(sorted(path.rglob('*.py')))
        elif path.is_file():
            files.append(path)
        else:
            raise FileNotFoundError(f'no such file or directory: {raw}')
    return files


def _render_text(results, totals):
    lines = []
    for r in results:
        line = (f"{r['path']}: defs={r['defs']} textual={r['textual_defs']} "
                f"parametrize_cases={r['parametrize_cases']} collected={r['collected']}")
        if r['mismatch']:
            line += '  [MISMATCH: textual != AST]'
        if r['nonliteral_parametrize']:
            line += '  [non-literal parametrize: collected is a lower bound]'
        lines.append(line)
    lines.append(
        f"TOTAL: files={totals['files']} defs={totals['defs']} "
        f"textual_defs={totals['textual_defs']} "
        f"parametrize_cases={totals['parametrize_cases']} collected={totals['collected']}")
    return '\n'.join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Static AST census of collected tests per file (no pytest run).')
    parser.add_argument('paths', nargs='+', metavar='PATH',
                        help='test file(s) or directory (recursive *.py)')
    parser.add_argument('--json', action='store_true', help='emit JSON instead of text')
    args = parser.parse_args(argv)

    try:
        files = _expand_paths(args.paths)
        results = [count_file(p) for p in files]
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        print(f'error: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2

    totals = {
        'files': len(results),
        'defs': sum(r['defs'] for r in results),
        'textual_defs': sum(r['textual_defs'] for r in results),
        'parametrize_cases': sum(r['parametrize_cases'] for r in results),
        'collected': sum(r['collected'] for r in results),
        'mismatches': sum(1 for r in results if r['mismatch']),
        'nonliteral_parametrize': sum(1 for r in results if r['nonliteral_parametrize']),
    }
    exit_code = 1 if totals['mismatches'] or totals['nonliteral_parametrize'] else 0

    if args.json:
        print(json.dumps({'exit': exit_code, 'totals': totals, 'files': results},
                         ensure_ascii=True, indent=2, sort_keys=True))
    else:
        print(_render_text(results, totals))
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
