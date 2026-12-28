#!/usr/bin/env python3
"""Symbol -> test files that reference / stub / mock it (WISH_0018, BUG_0749).

Given symbol names, scan ``<repo>/tests/**/*.py`` (read-only: AST parse /
text fallback only, never import test files) and report, per symbol, the
test files that touch it, with match kind and line numbers::

    reference    bare use: ``ast.Name`` / ``ast.Attribute`` / ``from ... import symbol``
    patch        ``patch('...symbol')`` / ``patch.object(obj, 'symbol')`` (any ``.patch``)
    monkeypatch  ``monkeypatch.setattr(..., 'symbol')`` / ``monkeypatch.setattr('...symbol')``
    fake-def     ``def fake_<symbol>(...)``

Precision: AST name/attribute equality only -- ``foo`` never matches
``foobar`` (no substring matching; in AST mode comments and string
literals are not bare references).  Unparsable files fall back to a
word-boundary text scan (``\\b``) with the same kind classification,
but that fallback cannot exclude string literals / comments
(conservative over-match, fallback-only).

Stdlib only.  Exit codes: 0 every symbol matched, 1 some symbol matched
no test file (reviewer signal: no evidence to run for it), 2 usage /
runtime error (no symbols, invalid symbol, bad ``--repo``, missing
``tests/``).  ``--json`` mirrors ``scripts/collected_test_count.py``
(BUG_0744): ``{"exit": ..., "totals": ..., "symbols": [...]}``.
"""

import argparse
import ast
import json
import re
import sys
from pathlib import Path

_SYMBOL_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def _last_component(value):
    """Last dotted component of a string, or None if not a non-empty str."""
    if isinstance(value, str) and value:
        return value.split('.')[-1]
    return None


def _call_kind(call, symbol):
    """Kind of a Call node touching *symbol*, or None."""
    func = call.func
    # monkeypatch.setattr(...)
    if isinstance(func, ast.Attribute) and func.attr == 'setattr':
        chain = func
        while isinstance(chain, ast.Attribute):
            chain = chain.value
        if isinstance(chain, ast.Name) and chain.id == 'monkeypatch':
            for arg in call.args:
                if _last_component(arg.value if isinstance(arg, ast.Constant) else None) == symbol:
                    return 'monkeypatch'
            # monkeypatch.setattr(obj, 'symbol', value): name may be a plain Constant arg
            for arg in call.args:
                if isinstance(arg, ast.Constant) and arg.value == symbol:
                    return 'monkeypatch'
            return None
    # patch('...symbol') / mock.patch(...) / patch.object(obj, 'symbol')
    def _patch_name(node):
        return (isinstance(node, ast.Name) and node.id == 'patch') or \
               (isinstance(node, ast.Attribute) and node.attr == 'patch')
    if isinstance(func, ast.Attribute) and func.attr == 'object' and _patch_name(func.value):
        if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and call.args[1].value == symbol:
            return 'patch'
        return None
    if _patch_name(func):
        if call.args and isinstance(call.args[0], ast.Constant) and _last_component(call.args[0].value) == symbol:
            return 'patch'
    return None


def _scan_ast(tree, symbol):
    """Return [(lineno, kind), ...] from an AST (sorted, deduped)."""
    matches = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == f'fake_{symbol}':
            matches.add((node.lineno, 'fake-def'))
        elif isinstance(node, ast.Call):
            kind = _call_kind(node, symbol)
            if kind:
                matches.add((node.lineno, kind))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == symbol:
                    matches.add((node.lineno, 'reference'))
        elif isinstance(node, ast.Name) and node.id == symbol:
            matches.add((node.lineno, 'reference'))
        elif isinstance(node, ast.Attribute) and node.attr == symbol:
            matches.add((node.lineno, 'reference'))
    return sorted(matches)


def _scan_text(source, symbol):
    """Word-boundary fallback for unparsable files."""
    matches = set()
    word = re.compile(r'\b' + re.escape(symbol) + r'\b')
    fake_re = re.compile(r'^\s*(?:async\s+)?def\s+fake_' + re.escape(symbol) + r'\b')
    for lineno, line in enumerate(source.splitlines(), start=1):
        if fake_re.match(line):
            matches.add((lineno, 'fake-def'))
        elif 'monkeypatch' in line and 'setattr' in line and word.search(line):
            matches.add((lineno, 'monkeypatch'))
        elif re.search(r'\bpatch(?:\.object)?\s*\(', line) and word.search(line):
            matches.add((lineno, 'patch'))
        elif word.search(line):
            matches.add((lineno, 'reference'))
    return sorted(matches)


def find_affected(repo, symbols):
    """Per-symbol results; *repo* must be a directory containing tests/."""
    repo = Path(repo).resolve()
    tests_dir = repo / 'tests'
    if not tests_dir.is_dir():
        raise FileNotFoundError(f'no tests/ directory under: {repo}')
    files = sorted(tests_dir.rglob('*.py'))
    # Parse each file once, scan every symbol against the cached tree.
    parsed = []
    for path in files:
        source = path.read_text(encoding='utf-8')
        try:
            parsed.append((path, ast.parse(source, filename=str(path)), None))
        except SyntaxError:
            parsed.append((path, None, source))
    results = []
    for symbol in symbols:
        per_file = []
        for path, tree, source in parsed:
            matches = _scan_ast(tree, symbol) if tree is not None else _scan_text(source, symbol)
            if matches:
                per_file.append({'path': path.relative_to(repo).as_posix(), 'matches': [
                    {'line': line, 'kind': kind} for line, kind in matches]})
        results.append({'symbol': symbol, 'matched': bool(per_file), 'files': per_file})
    return results


def _render_text(results, totals):
    lines = []
    for r in results:
        if not r['matched']:
            lines.append(f"{r['symbol']}: NO MATCHES")
            continue
        lines.append(f"{r['symbol']}: {len(r['files'])} file(s)")
        for f in r['files']:
            hits = ', '.join(f"line {m['line']} ({m['kind']})" for m in f['matches'])
            lines.append(f"  {f['path']}: {hits}")
    lines.append(
        f"TOTAL: symbols={totals['symbols']} matched={totals['matched']} "
        f"unmatched={totals['unmatched']} files={totals['files']}")
    return '\n'.join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Find test files referencing / stubbing / mocking given symbols.')
    parser.add_argument('symbols', nargs='*', metavar='SYMBOL',
                        help='symbol name(s) to look up')
    parser.add_argument('--symbol', action='append', dest='extra_symbols', default=[],
                        metavar='SYMBOL', help='additional symbol (repeatable)')
    parser.add_argument('--repo', default='.', metavar='DIR',
                        help='repo root containing tests/ (default: current directory)')
    parser.add_argument('--json', action='store_true', help='emit JSON instead of text')
    args = parser.parse_args(argv)

    symbols = args.symbols + args.extra_symbols
    if not symbols:
        parser.error('at least one symbol is required (positional or --symbol)')
    bad = [s for s in symbols if not _SYMBOL_RE.fullmatch(s)]
    if bad:
        print(f'error: invalid symbol name(s): {', '.join(bad)}', file=sys.stderr)
        return 2
    if not Path(args.repo).is_dir():
        print(f'error: no such directory: {args.repo}', file=sys.stderr)
        return 2

    try:
        results = find_affected(args.repo, symbols)
    except (OSError, UnicodeDecodeError) as exc:
        print(f'error: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2

    distinct_files = {f['path'] for r in results for f in r['files']}
    totals = {
        'symbols': len(results),
        'matched': sum(1 for r in results if r['matched']),
        'unmatched': sum(1 for r in results if not r['matched']),
        'files': len(distinct_files),
    }
    exit_code = 1 if totals['unmatched'] else 0

    if args.json:
        print(json.dumps({'exit': exit_code, 'totals': totals, 'symbols': results},
                         ensure_ascii=True, indent=2, sort_keys=True))
    else:
        print(_render_text(results, totals))
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
