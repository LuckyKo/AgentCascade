#!/usr/bin/env python
"""BUG_0716 — compare prompt constants between two revisions of dna.py.

Read-only, stdlib-only helper that execs two git revisions of
``agent_cascade/prompts/dna.py`` in isolated namespaces and reports:

1. changed / added / removed prompt-string constants (bounded diff),
2. whether the e2e prefix-pin (``_COMP_PREFIX`` first line) survived,
3. module-level symbol add/remove, plus explicit presence/absence assertions,
4. recomputed PROMPT_HASH vs the module's own native value, the DNA_VERSION
   bump delta, and reconciliation against the registered
   ``(DNA_VERSION, PROMPT_HASH)`` pairs in ``tests/test_dna_version_bump.py``.

Every source is read via ``git show REV:PATH`` — never the mutable working
tree — so results are reproducible from committed blobs (mid-edit trees and
pre-amend drafts are not), with one exception: the exact, case-sensitive
``WORKTREE`` sentinel for REV2 (see below), which reads the on-disk file.
The two test files are AST-parsed, never imported
(``test_dna_version_bump.py`` imports the LIVE dna module).

Exit codes
----------
0  PIN_HASH_INTACT — REV2 pair registered, e2e prefix-pin survived, and all
   ``--symbols`` / ``--expect-absent`` expectations hold (nothing owed).
1  BUMP_REQUIRED / drift — REV2 pair not registered, hash changed while
   DNA_VERSION did not, prefix-pin broken, or a named-symbol expectation
   violated.
2  usage / runtime error — unknown revision, ``git show`` failure, exec
   failure, registry/pin not parseable, or recompute != native PROMPT_HASH
   (hash-expression drift between the helper and dna.py).

Usage
-----
    python scripts/compare_prompt_constants.py REV1 REV2 [options]
    python scripts/compare_prompt_constants.py HEAD WORKTREE [options]

``REV2`` may be the exact, case-sensitive sentinel ``WORKTREE``: REV2 is
then the on-disk ``agent_cascade/prompts/dna.py`` under the repo root
(uncommitted / dirty state included), not a git blob — the only way to ask
"does my pending edit change PROMPT_HASH?" before committing. REV1 must
still be a git revision; ``REV1=WORKTREE`` is an error (exit 2). The
hash recompute vs native check and all other verdict rules apply to the
worktree source exactly as to a committed revision. A missing/unreadable
worktree file is an error (exit 2).

On Windows cmd.exe note ``^`` is the escape char, so write ``REV~1`` (not
``REV^:``) for a parent revision; the helper itself passes argv lists to
subprocess (no shell) and is unaffected.

Trust assumption: the exec'd blob comes from the repository's own history
(``git show``), i.e. trusted repo content, not arbitrary input. The
``WORKTREE`` exception is local, uncommitted content from the user's own
working tree — trusted only in that sense, and never reproducible from
committed history.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import json
import os
import subprocess
import sys

# Defaults (all overridable so hermetic fixtures can point elsewhere).
DEFAULT_DNA_PATH = 'agent_cascade/prompts/dna.py'
DEFAULT_REGISTRY_FILE = 'tests/test_dna_version_bump.py'
DEFAULT_REGISTRY_SYMBOL = '_KNOWN_DNA_PAIRS'
DEFAULT_E2E_FILE = 'tests/test_streaming_fullstack_e2e.py'
DEFAULT_PIN_SYMBOL = '_COMP_PREFIX'
DEFAULT_PIN_CONSTANT = 'COMPRESSION_PROMPT'

EXIT_OK = 0
EXIT_DRIFT = 1
EXIT_ERROR = 2

MAX_DIFF_LINES = 40  # cap per changed constant, keeps reports bounded


class HelperError(Exception):
    """Any unrecoverable runtime problem -> exit code 2."""


# ── source retrieval (read-only, committed blobs only) ────────────────────

def run_git(argv, repo):
    """Run git with an argv list (no shell). Returns stdout as str."""
    try:
        proc = subprocess.run(
            argv, cwd=repo, capture_output=True, check=True
        )
    except subprocess.CalledProcessError as exc:
        err = exc.stderr.decode('utf-8', errors='replace').strip()
        raise HelperError(f"git {' '.join(argv[1:])} failed: {err}")
    except FileNotFoundError:
        raise HelperError('git executable not found on PATH')
    return proc.stdout.decode('utf-8', errors='replace')


def repo_root(start=None):
    return run_git(['git', 'rev-parse', '--show-toplevel'], start or os.getcwd()).strip()


WORKTREE_SENTINEL = 'WORKTREE'  # exact, case-sensitive; REV2 only


def git_show(rev, path, repo):
    """Committed blob for ``rev:path`` — never the working tree."""
    return run_git(['git', 'show', f"{rev}:{path}"], repo)


def worktree_source(path, repo):
    """On-disk (uncommitted) file for the WORKTREE sentinel — REV2 only."""
    full = os.path.join(repo, *path.split('/'))
    try:
        with open(full, encoding='utf-8') as fh:
            return fh.read()
    except OSError as exc:
        raise HelperError(
            f"worktree source {path} missing/unreadable in {repo}: {exc}"
        ) from exc


def load_namespace(src, rev, label):
    """Exec a whole revision module in a FRESH isolated namespace.

    Whole-module exec in order resolves forward references between constants.
    A fresh dict per revision guarantees zero cross-revision pollution.
    """
    ns = {'__name__': f"dna_{label}", '__file__': f"<rev:{rev}>"}
    try:
        exec(compile(src, f"<rev:{rev}>", 'exec'), ns)
    except Exception as exc:  # noqa: BLE001 — any exec failure is exit 2
        raise HelperError(f"exec of revision {rev} failed: {exc}")
    return ns


# ── hash recompute: must mirror dna.py:_compute_prompt_hash exactly ───────

def recompute_prompt_hash(ns):
    """Replicate _compute_prompt_hash (dna.py:1591-1600) against ``ns``.

    Three inputs, in order:
      1. every UPPERCASE str entry of the module namespace (the module's
         ``globals()``) excluding DNA_VERSION and PROMPT_HASH,
      2. the explicit ``AVAILABLE_TOOLS`` list fold,
      3. the explicit ``DEFERRED_TOOLS`` list fold,
    then sha256 of the sorted '\\n'-join, first 16 hex chars.

    The two list folds are NOT captured by the str-globals scan — they must
    be reproduced explicitly or the recompute silently diverges.
    """
    parts = [
        f"{name}={ns[name]}"
        for name in ns
        if name.isupper()
        and isinstance(ns[name], str)
        and name != 'DNA_VERSION'
        and name != 'PROMPT_HASH'
    ]
    try:
        parts.append('AVAILABLE_TOOLS=' + ','.join(ns['AVAILABLE_TOOLS']))
        parts.append('DEFERRED_TOOLS=' + ','.join(ns['DEFERRED_TOOLS']))
    except (KeyError, TypeError) as exc:
        raise HelperError(f"hash fold (AVAILABLE_TOOLS/DEFERRED_TOOLS) failed: {exc}")
    return hashlib.sha256('\n'.join(sorted(parts)).encode('utf-8')).hexdigest()[:16]


# ── AST literal extraction (walks the FULL tree, never top-level only) ────

def extract_literal(tree, symbol, source_name):
    """First Assign to ``symbol`` anywhere in the tree, literal_eval'd.

    MUST use ast.walk: the real ``_COMP_PREFIX`` assignment in
    test_streaming_fullstack_e2e.py is FUNCTION-LOCAL (inside the mock-server
    handler), so a top-level tree.body scan finds nothing and would produce a
    spurious "not parseable" error on a healthy tree.
    """
    hits = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == symbol for t in node.targets)
    ]
    if not hits:
        raise HelperError(
            f"'{symbol}' assignment not found in {source_name} "
            f"(full-tree AST scan)"
        )
    node = hits[0]
    try:
        return ast.literal_eval(node.value), node.lineno
    except Exception as exc:  # ValueError/TypeError/SyntaxError on non-literals
        raise HelperError(
            f"'{symbol}' value in {source_name} is not a literal "
            f"(literal_eval failed: {exc})"
        )


# ── Check 1: changed prompt constants ─────────────────────────────────────

def str_constants(ns):
    """Public module-level str-valued names (dunder names excluded)."""
    return {
        name: value
        for name, value in ns.items()
        if not name.startswith('__') and isinstance(value, str)
    }


def diff_constant(old, new, max_lines=MAX_DIFF_LINES):
    """Bounded unified diff between two constant values."""
    lines = list(
        difflib.unified_diff(
            old.splitlines(), new.splitlines(), n=3, lineterm=''
        )
    )
    if len(lines) > max_lines:
        lines = lines[:max_lines] + ['... [diff truncated]']
    return lines


def compare_constants(ns1, ns2):
    """changed/added/removed over the union of str module globals.

    Each entry is tagged hash-visible (UPPERCASE, hashed by dna.py) or
    hash-invisible (lowercase fragments / dicts are not — wording changes
    there do NOT move PROMPT_HASH).
    """
    c1, c2 = str_constants(ns1), str_constants(ns2)
    changed = []
    for name in sorted(set(c1) & set(c2)):
        if c1[name] != c2[name]:
            changed.append({
                'name': name,
                'hash_visible': name.isupper(),
                'len_before': len(c1[name]),
                'len_after': len(c2[name]),
                'first_line_before': c1[name].splitlines()[0] if c1[name] else '',
                'first_line_after': c2[name].splitlines()[0] if c2[name] else '',
                'diff': diff_constant(c1[name], c2[name]),
            })
    def tag(names):
        return [{'name': n, 'hash_visible': n.isupper()} for n in sorted(names)]
    return {
        'changed': changed,
        'added': tag(set(c2) - set(c1)),
        'removed': tag(set(c1) - set(c2)),
    }


# ── Check 2: e2e prefix-pin survival ──────────────────────────────────────

def check_prefix_pin(pin_literal, const_name, ns1, ns2):
    """First line of ``const_name`` must survive and still match the pin.

    The e2e consumer does a substring match (``_COMP_PREFIX in msg``), so the
    match test is ``pin_literal in constant`` on REV2; separately the first
    line must not have drifted between revisions.
    """
    if const_name not in ns2:
        raise HelperError(
            f"pinned constant '{const_name}' not present in REV2 namespace"
        )
    first1 = ns1[const_name].splitlines()[0] if const_name in ns1 and ns1[const_name] else ''
    first2 = ns2[const_name].splitlines()[0] if ns2[const_name] else ''
    survived = first1 == first2
    # Substring test against the constant: that is the real e2e consumer's
    # condition (`_COMP_PREFIX in msg`); a pin in the first line is implied.
    matches_pin = pin_literal in ns2[const_name]
    result = {
        'pin_symbol': None,  # filled by caller
        'pin_literal': pin_literal,
        'first_line_rev1': first1,
        'first_line_rev2': first2,
        'survived': survived,
        'rev2_matches_pin': matches_pin,
        'broken': not (survived and matches_pin),
    }
    if result['broken']:
        if not survived:
            result['drift'] = (
                f"first line changed: {first1!r} -> {first2!r}"
            )
        else:
            result['drift'] = (
                f"pin literal {pin_literal!r} no longer matches REV2 "
                f"'{const_name}'"
            )
    return result


# ── Check 3: symbol presence / absence ────────────────────────────────────

def public_symbols(ns):
    """All public module-level symbol names of any type (dunders excluded)."""
    return {name for name in ns if not name.startswith('__')}


def check_symbols(ns1, ns2, expect_present, expect_absent):
    added = sorted(public_symbols(ns2) - public_symbols(ns1))
    removed = sorted(public_symbols(ns1) - public_symbols(ns2))

    def audit(names, want_present):
        rows = []
        for sym in names:
            p1, p2 = sym in ns1, sym in ns2
            violated = (p2 if not want_present else not p2)
            rows.append({
                'symbol': sym,
                'rev1': p1,
                'rev2': p2,
                'violated': violated,
            })
        return rows

    present_rows = audit(expect_present, want_present=True)
    absent_rows = audit(expect_absent, want_present=False)
    violations = [
        row for row in present_rows + absent_rows if row['violated']
    ]
    return {
        'added': added,
        'removed': removed,
        'expect_present': present_rows,
        'expect_absent': absent_rows,
        'violations': [f"{v['symbol']}" for v in violations],
    }


# ── Check 4: hash / bump / registry reconciliation ────────────────────────

def reconcile(version1, version2, hash1, hash2, registry,
              registry_symbol=DEFAULT_REGISTRY_SYMBOL):
    """Bump-kind reconciliation + registry membership per the plan matrix.

    | hash delta | version delta | verdict                         |
    | unchanged  | unchanged     | no bump needed                    |
    | unchanged  | bumped        | pure re-label; pair must register |
    | changed    | unchanged     | BUMP REQUIRED                     |
    | changed    | bumped        | correct IFF pair registered       |
    """
    hash_delta = hash1 != hash2
    version_delta = version1 != version2
    pair1 = (version1, hash1)
    pair2 = (version2, hash2)
    rev2_registered = pair2 in registry
    rev1_registered = pair1 in registry  # informational only (chain health)

    problems = []
    if not rev2_registered:
        problems.append(
            f"REGISTRATION REQUIRED: REV2 pair {list(pair2)} "
            f"not in {registry_symbol}"
        )
    if hash_delta and not version_delta:
        problems.append(
            'BUMP REQUIRED: PROMPT_HASH changed but DNA_VERSION did not'
        )
    if not hash_delta and version_delta:
        # pure re-label: needs a new pair for the new version — covered by
        # the rev2_registered check above; nothing else owed.
        note = 'version re-label only (hash unchanged)'
    elif hash_delta and version_delta:
        note = 'content + version bump'
    elif hash_delta:
        note = 'hash changed'
    else:
        note = 'no bump needed'

    # Advisory bump-kind suggestion (not authoritative — convention lives
    # in the dna.py header).
    if hash_delta and version_delta:
        suggested = 'PATCH (wording) / MINOR (new rules or registry entries)'
    else:
        suggested = '-'

    return {
        'hash_delta': hash_delta,
        'version_delta': version_delta,
        'note': note,
        'rev1_pair': list(pair1),
        'rev2_pair': list(pair2),
        'rev1_registered': rev1_registered,
        'rev2_registered': rev2_registered,
        'suggested_bump_kind': suggested,
        'problems': problems,
    }


# ── report rendering ──────────────────────────────────────────────────────

def render_text(res):
    out = []
    out.append('BUG_0716 compare_prompt_constants')
    out.append(f"repo : {res['repo']}")
    for label in ('rev1', 'rev2'):
        r = res[label]
        ok = 'OK' if r['recomputed_hash'] == r['native_hash'] else 'MISMATCH'
        out.append(
            f"{label.upper()} : {r['rev']}  DNA_VERSION={r['dna_version']}  "
            f"recomputed={r['recomputed_hash']} native={r['native_hash']} [{ok}]"
        )

    out.append('--- 1. prompt constants ---')
    consts = res['constants']
    if not (consts['changed'] or consts['added'] or consts['removed']):
        out.append('(no prompt-constant changes)')
    for entry in consts['changed']:
        vis = 'hash-visible' if entry['hash_visible'] else 'hash-invisible'
        out.append(
            f"changed : {entry['name']} ({vis}) "
            f"len {entry['len_before']} -> {entry['len_after']}"
        )
        out.append(f"  first line before: {entry['first_line_before']!r}")
        out.append(f"  first line after : {entry['first_line_after']!r}")
        out.extend('  | ' + line for line in entry['diff'])
    for entry in consts['added']:
        vis = 'hash-visible' if entry['hash_visible'] else 'hash-invisible'
        out.append(f"added   : {entry['name']} ({vis})")
    for entry in consts['removed']:
        vis = 'hash-visible' if entry['hash_visible'] else 'hash-invisible'
        out.append(f"removed : {entry['name']} ({vis})")

    out.append('--- 2. e2e prefix pin ---')
    pin = res['pin']
    out.append(
        f"pin     : {pin['pin_symbol']} = {pin['pin_literal']!r} "
        f"({res['pin']['e2e_file']}:{pin['pin_lineno']})"
    )
    out.append(f"first-line survived REV1==REV2 : {'yes' if pin['survived'] else 'NO'}")
    out.append(f"REV2 still matches pin literal : {'yes' if pin['rev2_matches_pin'] else 'NO'}")
    if pin.get('drift'):
        out.append(f"drift   : {pin['drift']}")

    out.append('--- 3. symbols ---')
    sym = res['symbols']
    out.append('added   : ' + (', '.join(sym['added']) or '(none)'))
    out.append('removed : ' + (', '.join(sym['removed']) or '(none)'))
    for title, rows in (('expect-present', sym['expect_present']),
                        ('expect-absent', sym['expect_absent'])):
        for row in rows:
            flag = 'VIOLATED' if row['violated'] else 'ok'
            out.append(
                f"{title:<14}: {row['symbol']} REV1={'+' if row['rev1'] else '-'} "
                f"REV2={'+' if row['rev2'] else '-'} [{flag}]"
            )

    out.append('--- 4. hash / version / registry ---')
    rec = res['reconciliation']
    out.append(f"hash delta     : {'changed' if rec['hash_delta'] else 'unchanged'} ({rec['note']})")
    out.append(f"DNA_VERSION    : {res['rev1']['dna_version']} -> {res['rev2']['dna_version']}")
    out.append(
        f"REV2 pair {rec['rev2_pair']} registered : "
        f"{'yes' if rec['rev2_registered'] else 'NO'}"
    )
    out.append(
        f"REV1 pair {rec['rev1_pair']} registered : "
        f"{'yes' if rec['rev1_registered'] else 'NO'} (informational)"
    )
    out.append(f"suggested bump : {rec['suggested_bump_kind']} (advisory)")
    for problem in res['problems']:
        out.append(f"problem : {problem}")

    out.append('--- verdict ---')
    out.append(f"VERDICT: {res['verdict']}")
    out.append(f"exit: {res['exit']}")
    return '\n'.join(out)


# ── orchestration ─────────────────────────────────────────────────────────

def compare(args):
    """Run all four checks; returns the full result dict (never exits)."""
    repo = args.repo or repo_root()
    rev1 = args.rev1.strip()
    rev2 = args.rev2.strip()

    if rev1 == WORKTREE_SENTINEL:
        raise HelperError(
            "rev1='WORKTREE' is not a git revision; "
            'WORKTREE is only valid as rev2'
        )
    src1 = git_show(rev1, args.dna_path, repo)
    src2 = (
        worktree_source(args.dna_path, repo)
        if rev2 == WORKTREE_SENTINEL
        else git_show(rev2, args.dna_path, repo)
    )
    ns1 = load_namespace(src1, rev1, 'rev1')
    ns2 = load_namespace(src2, rev2, 'rev2')

    def rev_info(rev, ns):
        native = ns.get('PROMPT_HASH')
        recomputed = recompute_prompt_hash(ns)
        if native is not None and native != recomputed:
            raise HelperError(
                f"recompute ({recomputed}) != native PROMPT_HASH "
                f"({native}) for {rev} — hash expression drift; "
                f"helper and dna.py disagree"
            )
        return {
            'rev': rev,
            'dna_version': ns.get('DNA_VERSION'),
            'native_hash': native,
            'recomputed_hash': recomputed,
        }

    info1 = rev_info(rev1, ns1)
    info2 = rev_info(rev2, ns2)

    # Registry (AST literal; NEVER import the test module — it imports live dna).
    reg_src = git_show(args.test_rev, args.registry_file, repo)
    registry, _ = extract_literal(ast.parse(reg_src), args.registry_symbol, args.registry_file)
    if not isinstance(registry, dict):
        raise HelperError(
            f"'{args.registry_symbol}' in {args.registry_file} is a "
            f"{type(registry).__name__}, expected dict"
        )

    # Prefix pin (AST literal via full-tree walk — function-local!).
    e2e_src = git_show(args.test_rev, args.e2e_file, repo)
    pin_literal, pin_lineno = extract_literal(ast.parse(e2e_src), args.pin_symbol, args.e2e_file)
    pin = check_prefix_pin(pin_literal, args.pin_constant, ns1, ns2)
    pin['pin_symbol'] = args.pin_symbol
    pin['pin_lineno'] = pin_lineno
    pin['e2e_file'] = args.e2e_file

    constants = compare_constants(ns1, ns2)
    symbols = check_symbols(
        ns1, ns2,
        expect_present=_split_list(args.symbols),
        expect_absent=_split_list(args.expect_absent),
    )
    reconciliation = reconcile(
        info1['dna_version'], info2['dna_version'],
        info1['recomputed_hash'], info2['recomputed_hash'],
        registry, registry_symbol=args.registry_symbol,
    )

    problems = list(reconciliation['problems'])
    if pin['broken']:
        problems.append('PREFIX_PIN_BROKEN: ' + pin.get('drift', 'first line / pin mismatch'))
    if symbols['violations']:
        problems.append(
            'SYMBOL_EXPECTATION_VIOLATED: ' + ', '.join(symbols['violations'])
        )

    verdict = 'PIN_HASH_INTACT' if not problems else 'BUMP_REQUIRED'
    exit_code = EXIT_OK if not problems else EXIT_DRIFT
    return {
        'repo': repo,
        'rev1': info1,
        'rev2': info2,
        'registry_file': args.registry_file,
        'registry_symbol': args.registry_symbol,
        'pin': pin,
        'constants': constants,
        'symbols': symbols,
        'reconciliation': reconciliation,
        'problems': problems,
        'verdict': verdict,
        'exit': exit_code,
    }


def _split_list(value):
    """Comma-separated CLI value -> clean list (empty string -> empty list)."""
    if not value:
        return []
    return [item.strip() for item in value.split(',') if item.strip()]


def build_parser():
    parser = argparse.ArgumentParser(
        prog='compare_prompt_constants.py',
        description='Compare prompt constants between two revisions of dna.py '
                    "(read-only; sources via 'git show REV:PATH', except rev2=WORKTREE "
                    'reads the on-disk file). '
                    'Windows cmd.exe users: use REV~1 notation (caret is the shell escape).',
    )
    parser.add_argument('rev1', help='base revision (sha/tag; WORKTREE not allowed)')
    parser.add_argument('rev2', help="target revision (sha/tag) or the exact sentinel 'WORKTREE' for the on-disk file")
    parser.add_argument('--repo', default=None,
                        help='repo root (default: git rev-parse --show-toplevel of cwd)')
    parser.add_argument('--dna-path', default=DEFAULT_DNA_PATH,
                        help=f"prompts module path (default: {DEFAULT_DNA_PATH})")
    parser.add_argument('--test-rev', default='HEAD',
                        help='revision the registry + e2e files are read from '
                             '(default: HEAD — the pinned truth for the bump check)')
    parser.add_argument('--registry-file', default=DEFAULT_REGISTRY_FILE)
    parser.add_argument('--registry-symbol', default=DEFAULT_REGISTRY_SYMBOL)
    parser.add_argument('--e2e-file', default=DEFAULT_E2E_FILE)
    parser.add_argument('--pin-symbol', default=DEFAULT_PIN_SYMBOL)
    parser.add_argument('--pin-constant', default=DEFAULT_PIN_CONSTANT,
                        help=f"constant whose first line is pinned (default: {DEFAULT_PIN_CONSTANT})")
    parser.add_argument('--symbols', default='',
                        help='comma-separated symbols expected PRESENT in REV2 (violation -> exit 1)')
    parser.add_argument('--expect-absent', default='',
                        help='comma-separated symbols expected ABSENT from REV2 (violation -> exit 1)')
    parser.add_argument('--json', action='store_true',
                        help='machine-readable JSON output instead of text')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        res = compare(args)
    except HelperError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 — any crash (e.g. SyntaxError
        # ast.parse on a corrupt committed blob) must exit 2, never 1.
        print(f"ERROR: unexpected failure: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print(json.dumps(res, ensure_ascii=True, indent=2, sort_keys=True))
    else:
        print(render_text(res))
    return res['exit']


if __name__ == '__main__':
    sys.exit(main())
