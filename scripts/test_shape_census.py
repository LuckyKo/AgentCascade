#!/usr/bin/env python3
"""Mechanical white-box shape census over the test suite (stdlib only).

Detects, per test function and per top-level tests/ directory:
  priv_attr_assert, patch_sut, patch_private, long_str_pin, call_count,
  call_order, raises_match, msg_pin, hand_set_marker, expected_const,
  prod_text_duplication, source_introspection, private_helper_import.

Functions decorated with @pytest.mark.blackbox_exempt(...) are reported
separately (exempt_functions / exempt shape counts) and are not silently
dropped from the totals.  Function keys are qualified by enclosing class
(ClassName::name) when inside a class, bare name at module level, so
same-named methods in different classes do not collide.
Boundary-mock call counts and test-authored
output literals are known false positives of the mechanical detectors;
see the accompanying audit plan for adjudication rules.

Usage:
  python scripts/test_shape_census.py [--root tests/] [--baseline out.json]
  python scripts/test_shape_census.py --files tests/test_x.py 'tests/**/test_y.py'
"""
import argparse
import ast
import collections
import fnmatch
import json
import os
import re
import sys

SHAPES = [
    'priv_attr_assert', 'patch_sut', 'patch_private', 'long_str_pin',
    'call_count', 'call_order', 'raises_match', 'msg_pin',
    'hand_set_marker', 'expected_const', 'prod_text_duplication',
    'source_introspection', 'private_helper_import',
]
CALLCOUNT = ('assert_called_once', 'assert_called_once_with',
             'assert_called_with', 'assert_called', 'assert_not_called',
             'assert_any_call', 'assert_has_calls', 'call_count', 'mock_calls')
REG_RE = re.compile(r'regression|bug_\d+|bug\d+|_t\d+|guard_|catch_|vacuit|smoke', re.I)
SKIP_DIRS = {'__pycache__', '_crash_dumps', 'logs_test_gw2', 'logs'}
PROD_DUPE_MINLEN = 32
IDENT_RE = re.compile(r'^[\w\.\-/: ]+$')
_IMP_FROM = re.compile(r'^\s*from\s+(agent_cascade[\w\.]*)\s+import', re.M)
SRC_VARS = {'src', 'source', 'src_text', 'code', 'text'}


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def rel_to(path, base):
    try:
        return os.path.relpath(path, base).replace('\\', '/')
    except ValueError:
        return os.path.basename(path)


def topdir(path, root):
    rel = rel_to(path, root)
    parts = rel.split('/')
    return parts[0] if len(parts) > 1 else 'tests/(root)'


def is_private_attr_name(name):
    return name.startswith('_') and not name.startswith('__')


def has_long_str(node):
    return any(
        isinstance(n, ast.Constant) and isinstance(n.value, str)
        and ('\n' in n.value.strip() or len(n.value) >= 40)
        for n in ast.walk(node)
    )


def norm_text(s):
    return re.sub(r'\s+', ' ', s.strip())


def prod_sources(root):
    sources = []
    for base, exts in (('agent_cascade', ('.py',)), ('agents', ('.py', '.md'))):
        broot = os.path.join(root, base)
        for dirpath, dirnames, filenames in os.walk(broot):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                if os.path.splitext(name)[1] in exts:
                    path = os.path.join(dirpath, name)
                    try:
                        with open(path, encoding='utf-8', errors='replace') as fh:
                            sources.append((path, norm_text(fh.read())))
                    except OSError:
                        continue
    return sources


def is_exempt_decorator(decorator):
    func = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(func, ast.Name):
        return func.id == 'blackbox_exempt'
    if isinstance(func, ast.Attribute):
        return func.attr == 'blackbox_exempt'
    return False


def exempt_reason(decorator):
    if not isinstance(decorator, ast.Call) or not decorator.args:
        return ''
    arg = decorator.args[0]
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else ''


class CensusVisitor(ast.NodeVisitor):
    def __init__(self, sut_mods):
        self.counts = collections.Counter()
        self.per_func = {}
        self.exempt_funcs = {}
        self.in_test = False
        self.cur_func = None
        self.class_stack = []
        self.sut_mods = sut_mods
        self.expected_consts = set()
        self._expected_module_seen = False

    def qualified_name(self, name):
        return f"{self.class_stack[-1]}::{name}" if self.class_stack else name

    def visit_ClassDef(self, node):
        self.class_stack.append(node.name)
        try:
            self.generic_visit(node)
        finally:
            self.class_stack.pop()

    def bump(self, shape):
        self.counts[shape] += 1
        if self.in_test and self.cur_func:
            self.per_func[self.cur_func][shape] += 1

    def visit_ImportFrom(self, node):
        if node.module and node.module.startswith('agent_cascade'):
            for alias in node.names:
                if is_private_attr_name(alias.name):
                    self.bump('private_helper_import')
        self.generic_visit(node)

    def visit_Assign(self, node):
        if not self.in_test and not self._expected_module_seen:
            for target in node.targets:
                if isinstance(target, ast.Name) and re.match(r'^_?EXPECTED', target.id):
                    self.expected_consts.add(target.id)
        if self.in_test:
            for target in node.targets:
                if (isinstance(target, ast.Attribute)
                        and is_private_attr_name(target.attr)
                        and isinstance(node.value, ast.Constant)
                        and node.value.value in (True, False, None, '', 0, 1)):
                    self.bump('hand_set_marker')
        self.generic_visit(node)

    def visit_Assert(self, node):
        if any(isinstance(n, ast.Attribute) and is_private_attr_name(n.attr)
               for n in ast.walk(node)):
            self.bump('priv_attr_assert')
        for cmp in ast.walk(node):
            if not isinstance(cmp, ast.Compare):
                continue
            operands = [cmp.left] + list(cmp.comparators)
            if any(isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn))
                   and (has_long_str(cmp.left) or has_long_str(right))
                   for op, right in zip(cmp.ops, cmp.comparators)):
                self.bump('long_str_pin')
                break
            for op, right in zip(cmp.ops, cmp.comparators):
                if isinstance(op, ast.In) and any(
                        isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                        and n.func.id in ('str', 'repr')
                        for n in ast.walk(right)):
                    self.bump('msg_pin')
                    break
        text = ast.dump(node)
        if any(token in text for token in CALLCOUNT):
            self.bump('call_count')
        if 'call_args_list' in text:
            self.bump('call_order')
        if any(isinstance(n, ast.Name) and n.id in self.expected_consts
               for n in ast.walk(node)):
            self.bump('expected_const')
        if self.in_test and self.cur_func:
            for cmp in ast.walk(node):
                if isinstance(cmp, ast.Compare) and any(
                        isinstance(op, (ast.In, ast.NotIn)) for op in cmp.ops):
                    names = {n.id for n in ast.walk(cmp) if isinstance(n, ast.Name)}
                    if SRC_VARS & names:
                        self.bump('source_introspection')
                        break
        self.generic_visit(node)

    def visit_Call(self, node):
        func = node.func
        fname = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else '')
        is_patch = (
            (isinstance(func, ast.Name) and func.id == 'patch')
            or (isinstance(func, ast.Attribute) and func.attr == 'patch')
            or (isinstance(func, ast.Attribute) and func.attr == 'object'
                and isinstance(func.value, (ast.Name, ast.Attribute))
                and (func.value.id == 'patch' if isinstance(func.value, ast.Name)
                     else func.value.attr == 'patch')))
        if is_patch:
            hit = False
            if fname == 'patch':
                if node.args and isinstance(node.args[0], ast.Constant) \
                        and isinstance(node.args[0].value, str):
                    target = node.args[0].value
                    hit = any(is_private_attr_name(p) for p in target.split('.'))
                    if any(target == m or target.startswith(m + '.')
                           for m in self.sut_mods):
                        self.bump('patch_sut')
            elif fname == 'object' and len(node.args) >= 2 \
                    and isinstance(node.args[1], ast.Constant):
                hit = isinstance(node.args[1].value, str) \
                    and is_private_attr_name(node.args[1].value)
            if hit:
                self.bump('patch_private')
        if isinstance(func, ast.Attribute) and func.attr == 'raises' \
                and any(kw.arg == 'match' for kw in node.keywords):
            self.bump('raises_match')
        if self.in_test and self.cur_func and fname == 'getsource':
            self.bump('source_introspection')
        self.generic_visit(node)

    def _visit_func(self, node):
        if node.name.startswith('test_'):
            qname = self.qualified_name(node.name)
            for deco in node.decorator_list:
                if is_exempt_decorator(deco):
                    self.exempt_funcs[qname] = exempt_reason(deco)
                    break
            saved, saved_func = self.in_test, self.cur_func
            self.in_test, self.cur_func = True, qname
            self.per_func.setdefault(qname, collections.Counter())
            self.generic_visit(node)
            self.in_test, self.cur_func = saved, saved_func
        else:
            self.generic_visit(node)

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func


def count_prod_dups(path, tree, root, prod_texts):
    """Return (hits, {func: hits}) for literals duplicating production text."""
    hits = 0
    per_func = collections.Counter()
    func_nodes = []

    def collect(node, class_stack):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                collect(child, class_stack + [child.name])
            else:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and child.name.startswith('test_'):
                    qname = f"{class_stack[-1]}::{child.name}" if class_stack \
                        else child.name
                    func_nodes.append((child.lineno,
                                       getattr(child, 'end_lineno', child.lineno), qname))
                collect(child, class_stack)

    collect(tree, [])

    def enclosing_func(lineno):
        for start, end, name in func_nodes:
            if start <= lineno <= end:
                return name
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        value = node.value
        if len(value) < PROD_DUPE_MINLEN:
            continue
        if IDENT_RE.match(value) and '\n' not in value:
            continue
        if sum(1 for ch in value if ch.isalnum()) < 0.5 * len(value):
            continue
        if len(value.split()) < 5 and '\n' not in value:
            continue
        normalized = norm_text(value)
        if len(normalized) < PROD_DUPE_MINLEN:
            continue
        if any(normalized in text for _, text in prod_texts):
            hits += 1
            name = enclosing_func(node.lineno)
            if name:
                per_func[name] += 1
    return hits, per_func


def census_file(path, root, prod_texts):
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            src = fh.read()
        tree = ast.parse(src, filename=path)
    except (SyntaxError, OSError):
        return None
    sut_mods = set(_IMP_FROM.findall(src))
    visitor = CensusVisitor(sut_mods)
    visitor.visit(tree)
    dupe_hits, dupe_per_func = count_prod_dups(path, tree, root, prod_texts)
    if dupe_hits:
        visitor.counts['prod_text_duplication'] += dupe_hits
        for name, count in dupe_per_func.items():
            visitor.per_func.setdefault(name, collections.Counter())
            visitor.per_func[name]['prod_text_duplication'] += count
    return visitor


def collect_files(root, patterns):
    if patterns:
        found = []
        matched = set()
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                if not name.endswith('.py'):
                    continue
                path = os.path.join(dirpath, name)
                rel = rel_to(path, root)
                rel_repo = rel_to(path, repo_root())
                hit = False
                for pat in patterns:
                    if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel_repo, pat) \
                            or fnmatch.fnmatch(name, pat):
                        matched.add(pat)
                        hit = True
                if hit:
                    found.append(path)
        unmatched = [pat for pat in patterns if pat not in matched]
        if unmatched:
            print(f"warn: {len(unmatched)} patterns matched 0 files: "
                  f"{', '.join(unmatched)}")
        return sorted(found)
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        found.extend(os.path.join(dirpath, name) for name in filenames
                     if name.endswith('.py'))
    return sorted(found)


def run(root, patterns):
    files = collect_files(root, patterns)
    prod_texts = prod_sources(repo_root())
    per_shape_hits = collections.Counter()
    per_shape_funcs = collections.Counter()
    per_shape_files = collections.Counter()
    per_dir = collections.defaultdict(collections.Counter)
    exempt_funcs = []
    exempt_hits = collections.Counter()
    exempt_shape_funcs = collections.Counter()
    any_shape_funcs = set()
    non_exempt_any = set()
    attributed_hits = collections.Counter()
    file_rows = []
    for path in files:
        visitor = census_file(path, root, prod_texts)
        if visitor is None:
            continue
        rel = rel_to(path, repo_root())
        td = topdir(path, root)
        per_dir[td].update(visitor.counts)
        for shape in SHAPES:
            if visitor.counts[shape]:
                per_shape_hits[shape] += visitor.counts[shape]
                per_shape_files[shape] += 1
        funcs_with = set()
        for name, counts in visitor.per_func.items():
            attributed_hits.update(counts)
            if any(counts[s] for s in SHAPES):
                funcs_with.add(name)
                for shape in SHAPES:
                    if counts[shape]:
                        per_shape_funcs[shape] += 1
        for name, reason in visitor.exempt_funcs.items():
            entry = {'file': rel, 'function': name, 'reason': reason}
            exempt_funcs.append(entry)
            counts = visitor.per_func.get(name, collections.Counter())
            for shape in SHAPES:
                if counts[shape]:
                    exempt_hits[shape] += counts[shape]
                    exempt_shape_funcs[shape] += 1
            if any(counts[s] for s in SHAPES):
                any_shape_funcs.add(f"{rel}::{name}")
        non_exempt = funcs_with - set(visitor.exempt_funcs)
        any_shape_funcs.update(f"{rel}::{name}" for name in non_exempt)
        non_exempt_any.update(f"{rel}::{name}" for name in non_exempt)
        file_rows.append({'file': rel, 'dir': td,
                          'hits': dict(visitor.counts),
                          'exempt_functions': sorted(visitor.exempt_funcs)})
    try:
        root_rel = os.path.relpath(root, repo_root()).replace('\\', '/') \
            if os.path.commonpath([root, repo_root()]) == repo_root() else root
    except ValueError:
        root_rel = root
    unattributed_hits = {s: per_shape_hits[s] - attributed_hits[s]
                         for s in SHAPES if per_shape_hits[s] > attributed_hits[s]}
    return {
        'root': root_rel,
        'unattributed_hits': unattributed_hits,
        'files_scanned': len(file_rows),
        'shapes': {s: {'assert_hits': per_shape_hits[s],
                       'distinct_funcs': per_shape_funcs[s],
                       'distinct_files': per_shape_files[s]}
                   for s in SHAPES},
        'any_shape': {'distinct_funcs': len(any_shape_funcs)},
        'any_shape_non_exempt': {'distinct_funcs': len(non_exempt_any)},
        'per_dir': {td: {s: per_dir[td][s] for s in SHAPES}
                    for td in sorted(per_dir)},
        'exempt': {
            'functions': sorted(exempt_funcs, key=lambda e: (e['file'], e['function'])),
            'shape_hits': {s: exempt_hits[s] for s in SHAPES},
            'shape_distinct_funcs': {s: exempt_shape_funcs[s] for s in SHAPES},
        },
        'files': sorted(file_rows, key=lambda r: r['file']),
    }


def print_table(result):
    print(f"files scanned: {result['files_scanned']}")
    print(f"{'shape':26s} {'hits':>6s} {'funcs':>6s} {'files':>6s}")
    for shape, data in result['shapes'].items():
        print(f"{shape:26s} {data['assert_hits']:6d} {data['distinct_funcs']:6d} "
              f"{data['distinct_files']:6d}")
    print(f"{'ANY_SHAPE':26s} {'':>6s} {result['any_shape']['distinct_funcs']:6d}")
    print(f"{'ANY_SHAPE_NON_EXEMPT':26s} {'':>6s} "
          f"{result['any_shape_non_exempt']['distinct_funcs']:6d}")
    unattributed = result.get('unattributed_hits', {})
    print(f"unattributed hits: {sum(unattributed.values())} "
          f"({', '.join(f'{k}:{v}' for k, v in sorted(unattributed.items())) or 'none'})")
    print(f"exempt functions: {len(result['exempt']['functions'])}")
    for entry in result['exempt']['functions']:
        print(f"  EXEMPT {entry['file']}::{entry['function']}  {entry['reason']}")
    print()
    print('per-dir (assert hits):')
    print('\t'.join(['dir'] + SHAPES))
    for td, counts in result['per_dir'].items():
        print('\t'.join([td] + [str(counts[s]) for s in SHAPES]))
    print()
    print('files with hits:')
    for row in sorted(result['files'], key=lambda r: -sum(r['hits'].values())):
        total = sum(row['hits'].values())
        if total:
            ranked = sorted(row['hits'].items(), key=lambda kv: -kv[1])
            print(f"{total:5d} {row['file']}  " +
                  ', '.join(f"{k}:{v}" for k, v in ranked))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default='tests/', help='test root (default: tests/)')
    parser.add_argument('--baseline', metavar='OUT.json',
                        help='write full JSON results to this file')
    parser.add_argument('--files', nargs='*', default=[],
                        help='glob(s) scoping the census to matching files')
    args = parser.parse_args(argv)
    root = args.root if os.path.isabs(args.root) else os.path.join(repo_root(), args.root)
    result = run(os.path.normpath(root), args.files)
    if args.baseline:
        with open(args.baseline, 'w', encoding='utf-8') as fh:
            json.dump(result, fh, indent=2, sort_keys=True)
            fh.write('\n')
    print_table(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
