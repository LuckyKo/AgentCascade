#!/usr/bin/env python3
"""Head-swap red/green runner (BUG_0692).

Prove a new test is genuinely RED against HEAD without touching the working
tree: materialize `git show HEAD:<file>` copies to a temp dir, seed them under
their live module names in a fresh subprocess (parent-chain-first, so eager
`from <pkg>.<leaf> import Name` cycles bind against an initialized parent),
run pytest serially, and map the rc:

    pytest rc 1  (a test FAILED)      -> exit 0  (genuine RED confirmed)
    pytest rc 0  (passes on HEAD)     -> exit 2  (vacuous: pins nothing)
    any other rc (collection/usage)   -> exit 2  (weak evidence)

The working tree is never modified. See the
`head-module-swap-red-green-discriminator` skill for the manual procedure
this automates (direct-drive alternative when the test's double is cheap).

Usage:
    python scripts/head_swap_red_green.py --file agent_cascade/foo.py \
        [--file ...] [--expect-absent agent_cascade.foo:NEW_SYMBOL] \
        [--repo PATH] -- <pytest args...>

`--expect-absent module:attr` asserts the HEAD module lacks `attr` before
pytest runs (a symbol already present on HEAD cannot be the RED cause).
Exit 2 when a sanity assert fails. Driver mode spawns one seed subprocess;
the seed sets AGENT_CASCADE_RAM_GUARD_MB before importing pytest so a
conftest RAM guard cannot hard-exit mid-run.
"""

import argparse
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile

RAM_GUARD_DEFAULT = '2048'


def module_name_for(rel_path):
    """Repo-relative POSIX path -> dotted module name (package-aware)."""
    parts = rel_path.replace('\\', '/').split('/')
    if parts[-1] == '__init__.py':
        parts = parts[:-1]
    elif parts[-1].endswith('.py'):
        parts[-1] = parts[-1][:-3]
    else:
        raise ValueError(f'not a .py module path: {rel_path}')
    if not parts or any(not p.isidentifier() for p in parts):
        raise ValueError(f'not an importable module path: {rel_path}')
    return '.'.join(parts)


def map_rc(pytest_rc):
    """pytest rc -> runner exit code: only rc 1 (genuine RED) is success."""
    return 0 if pytest_rc == 1 else 2


def _seed_and_run(manifest_path, pytest_args):
    """Seed-mode entry: seed HEAD copies, sanity-assert, run pytest."""
    os.environ.setdefault('AGENT_CASCADE_RAM_GUARD_MB', RAM_GUARD_DEFAULT)
    with open(manifest_path, encoding='utf-8') as fh:
        manifest = json.load(fh)
    sys.path.insert(0, manifest['repo'])
    # Shallowest first: parents seeded (and imported live) before leaves.
    entries = sorted(manifest['entries'],
                     key=lambda e: (e['module'].count('.'), e['module']))
    seeded = {}
    for entry in entries:
        module = entry['module']
        parents = module.rsplit('.', 1)[0] if '.' in module else None
        if parents:
            # Import the LIVE parent chain first: a leaf whose exec ends in
            # `from <pkg>.<leaf> import Name` then binds against an
            # initialized parent instead of a half-initialized stub.
            importlib.import_module(parents)
        spec = importlib.util.spec_from_file_location(module, entry['head_path'])
        mod = importlib.util.module_from_spec(spec)
        sys.modules[module] = mod  # pre-register before exec
        spec.loader.exec_module(mod)
        seeded[module] = mod
    for want in manifest.get('expect_absent', []):
        module, _, attr = want.partition(':')
        if not attr or module not in seeded:
            print(f'HEAD-SWAP sanity: bad --expect-absent {want!r}', file=sys.stderr)
            return 2
        if hasattr(seeded[module], attr):
            print(f'HEAD-SWAP sanity: {module} already has {attr!r} on HEAD '
                  f'-- RED cannot be caused by its absence', file=sys.stderr)
            return 2
    import pytest
    return map_rc(pytest.main(['-n', '0', '-p', 'no:cacheprovider', *pytest_args]))


def run(repo, files, pytest_args, expect_absent=()):
    """Driver: materialize HEAD copies and run one seed subprocess."""
    entries = []
    for rel in files:
        rel = rel.replace('\\', '/')
        entries.append({'module': module_name_for(rel),
                        'head_path': None, '_rel': rel})
    tmp = tempfile.mkdtemp(prefix='head_swap_')
    try:
        for entry in entries:
            head_path = os.path.join(tmp, entry['module'].replace('.', '_') + '.py')
            env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
            shown = subprocess.run(['git', '-C', repo, 'show', f"HEAD:{entry['_rel']}"],
                                   capture_output=True, env=env)
            if shown.returncode != 0:
                raise RuntimeError(f"git show HEAD:{entry['_rel']} failed: "
                                   f"{shown.stderr.decode('utf-8', 'replace').strip()}")
            with open(head_path, 'wb') as fh:
                fh.write(shown.stdout)
            entry['head_path'] = head_path
            del entry['_rel']
        manifest_path = os.path.join(tmp, 'manifest.json')
        with open(manifest_path, 'w', encoding='utf-8') as fh:
            json.dump({'repo': os.path.abspath(repo), 'entries': entries,
                       'expect_absent': list(expect_absent)}, fh)
        result = subprocess.run([sys.executable, os.path.abspath(__file__),
                                 '--seed', manifest_path, '--', *pytest_args],
                                cwd=repo)
        return result.returncode
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--seed', metavar='MANIFEST', help=argparse.SUPPRESS)
    parser.add_argument('--file', action='append', default=[], metavar='RELPATH')
    parser.add_argument('--expect-absent', action='append', default=[],
                        metavar='module:attr')
    parser.add_argument('--repo', default='.', help='repo root (default: cwd)')
    parser.add_argument('pytest_args', nargs=argparse.REMAINDER,
                        help='pytest args after --')
    args = parser.parse_args(argv)
    if args.seed:
        pytest_args = args.pytest_args[1:] if args.pytest_args[:1] == ['--'] else args.pytest_args
        return _seed_and_run(args.seed, pytest_args)
    pytest_args = args.pytest_args[1:] if args.pytest_args[:1] == ['--'] else args.pytest_args
    if not args.file or not pytest_args:
        parser.error('--file and pytest args (after --) are required')
    return run(args.repo, args.file, pytest_args, args.expect_absent)


if __name__ == '__main__':
    sys.exit(main())
