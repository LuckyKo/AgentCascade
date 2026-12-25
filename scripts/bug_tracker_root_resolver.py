#!/usr/bin/env python3
"""Bug-tracker root resolver (BUG_0715).

One read-only call: given a ticket ID, report in which `.bug_tracker/` roots it
lives, which lane (OPEN / FIXED / WISH / ...) it sits in, and the root's git
state. Also: with no ID, print per-root lane counts + git state (an inventory).

Three things the resolver establishes, in order of importance:

1. **Which tracker roots exist.** The bug tracker is a *sibling* of the
   ``.agent_lessons/`` vault, so the root set mirrors ``discover_vaults()``
   (``agent_cascade/memory_hint/vault.py``): ``base_dir ∪ extra_work_folders_ro
   ∪ extra_work_folders_rw``, each tested for a **direct child** ``.bug_tracker/``.
   Roots are recovered from settings without importing ``agent_cascade`` (heavy
   deps): the default workspace via the same priority as
   ``_resolve_default_workspace`` (``settings.py``), the RO/RW lists from the
   persisted ``config/pool_settings.json``. We deliberately do NOT glob
   ``N:\\work\\WD\\*``: trackers are grandchildren of that root, so a direct-child
   check yields none for it and a glob would surface impostor trees.

2. **Open vs. closed is by DIRECTORY LOCATION, not the ``Status:`` field.**
   Location is the cheap, non-stale ground truth (see ``[[two-bug-trackers-reconciliation]]``
   — ``Status:`` can lag). The tracker README's terminal-state table is the
   convention: root=OPEN, ``fixed/``=FIXED, ``nicetohave/``=WISH,
   ``deferred/``=DEFERRED, ``wontdo/``=WONTDO; any unknown dir degrades to a
   named ``OTHER/<dir>`` lane (so a typo dir like ``nicotohave/`` is *reported*,
   never silently dropped). FIXED and WONTDO both live under ``fixed/`` — location
   cannot tell them apart, so both report ``FIXED``; that is a feature (location is
   truth), not a bug.

3. **Git state, per root, in at most two git calls.** The five live roots are in
   three distinct git states, so the blanket "trackers are always gitignored"
   assumption is false — git state must be probed. One batched ``ls-files -z``
   gives the tracked set (catches the ignore-after-commit trap: a committed file
   stays tracked even though the dir is gitignored), and one batched
   ``check-ignore -v -z --stdin`` over the tracker's direct children gives the
   per-path ignore rules. We never run one ``check-ignore`` per file (no subprocess
   storm) and never run ``git status`` (slow on huge repos). Git is invoked
   ``GIT_OPTIONAL_LOCKS=0`` (``git -C``, never a cwd change) with ``timeout=`` so a
   lock-up or hang degrades that root's git column to ``unknown`` rather than
   crashing the report. A non-git root reports ``n/a (no git repo)``.

Read-only by design: the same git verbs are safe inside the code_interpreter
sandbox, and nothing here writes to disk or moves a ticket.

IMPORTANT — run this on the host where the trackers live. The default-workspace
Docker branch (``/.dockerenv``) is environment-specific and only points at the
right tree inside a container; the sibling ``AgentWorkspace`` derivation resolves
correctly on the host.

Usage:
    python scripts/bug_tracker_root_resolver.py [ID] [--json] [--roots PATH ...]
        [--include DIR ...]
    ID      : BUG_0710 / bug_0710 / WISH_0011 / bare 0710
    --json  : machine-readable output (stable key order)
    --roots : override the auto-discovered root set with these directories
    --include : extra directory names to treat as named lanes (else -> OTHER/<dir>)

Exit codes: 0 = ID found in >=1 root OR no-ID listing succeeded; 1 = ID given but
absent in every root (greppable "is this number free?" check); 2 = usage/IO error.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

TRACKER_DIR = '.bug_tracker'

# Directory name (relative to the tracker root) -> lane label. The root itself
# ("." sentinel) is OPEN. Unknown dirs degrade to OTHER/<dir> (see docstring §2).
LANE_BY_DIR = {
    '.': 'OPEN',
    'fixed': 'FIXED',
    'deferred': 'DEFERRED',
    'wontdo': 'WONTDO',
    'nicetohave': 'WISH',
}

# Coarse count buckets for the no-ID inventory line. Lanes not in this map
# (DEFERRED, WONTDO, OTHER/*) fold into "other" — the per-file `lane` string is
# authoritative and preserves the exact state; counts are only a summary.
COUNT_BUCKETS = {'OPEN': 'open', 'FIXED': 'fixed', 'WISH': 'wish'}

_TICKET_RE = re.compile(r'(?:BUG|WISH)_\d+')
_BARE_RE = re.compile(r'^(?:BUG|WISH)_(\d+)(?:_|-|$)')


def _norm_digits(digits):
    """Canonicalize a digit run by stripping leading zeros ('0660' -> '660').

    Bare-number IDs are compared as canonical strings rather than ints: '0660',
    '660' and '00660' all compare equal, and avoiding int() sidesteps CPython's
    4300-digit int-str conversion limit, so an absurdly long numeric ID degrades
    to a clean miss (exit 1) instead of raising.
    """
    return digits.lstrip('0') or '0'


# ---------------------------------------------------------------------------
# Root discovery — mirror discover_vaults() / settings.py, stdlib-only.
# ---------------------------------------------------------------------------

def _project_root():
    """Project root for the script (lives at <project_root>/scripts/)."""
    return Path(__file__).resolve().parents[1]


def _resolve_default_workspace(project_root):
    """Pure-stdlib mirror of settings._resolve_default_workspace()."""
    env_val = os.getenv('AGENT_CASCADE_DEFAULT_WORKSPACE')
    if env_val:
        return str(Path(env_val).resolve())
    # Docker deployment only inside a container (matches settings.py:628).
    if os.path.exists('/.dockerenv') and Path('/workspace').exists():
        return str(Path('/workspace').resolve())
    # Prefer sibling AgentWorkspace directory (e.g. N:\work\WD\AgentWorkspace).
    sibling = project_root.parent / 'AgentWorkspace'
    if sibling.exists():
        return str(sibling.resolve())
    local_ws = project_root / 'workspace'
    if local_ws.exists():
        return str(local_ws.resolve())
    return str((project_root / 'workspace').resolve())


def _resolve_config_dir(project_root):
    """Pure-stdlib mirror of settings.resolve_config_dir() (no fallback arg)."""
    env_val = os.getenv('AGENT_CASCADE_CONFIG_DIR')
    if env_val:
        return Path(env_val).expanduser()
    return project_root / 'config'


def _pool_settings_roots(config_dir):
    """RO/RW roots + configured default_workspace from pool_settings.json.

    Returns [] (best-effort) if the file is missing or malformed — discovery then
    falls back to the settings-derived base + the --roots override.
    """
    path = Path(config_dir) / 'pool_settings.json'
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (FileNotFoundError, OSError, ValueError):
        return []
    roots = []
    ws = data.get('default_workspace')
    if ws:
        roots.append(ws)
    for key in ('work_access_folders_ro', 'work_access_folders_rw'):
        for folder in (data.get(key) or []):
            if folder:
                roots.append(folder)
    return roots


def discover_candidate_roots(project_root=None):
    """Candidate roots = base_dir ∪ RO ∪ RW (NOT yet filtered for a tracker).

    Mirrors discover_vaults(): collect, then dedupe case-insensitively. The
    `.bug_tracker/` direct-child filter is applied separately so callers can see
    both the raw candidate set and which roots actually host a tracker.
    """
    if project_root is None:
        project_root = _project_root()
    candidates = [_resolve_default_workspace(project_root)]
    candidates += _pool_settings_roots(_resolve_config_dir(project_root))

    unique = []
    seen = set()
    for root in candidates:
        key = str(root).lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(root)
    return unique


def discover_tracker_roots(project_root=None):
    """Candidate roots that actually host a `.bug_tracker/` direct child."""
    return [
        r for r in discover_candidate_roots(project_root)
        if (Path(r) / TRACKER_DIR).is_dir()
    ]


# ---------------------------------------------------------------------------
# ID normalization + collision-safe matcher.
# ---------------------------------------------------------------------------

def normalize_id(raw):
    """Return (kind, value): ('bare', canonical digit string) or ('named', UPPERCASED string).

    Bare numbers (e.g. '0710') match both BUG_ and WISH_ tickets; named forms
    (BUG_0710 / bug_0710 / WISH_0011) match a single prefix.
    """
    s = raw.strip()
    if re.match(r'^\d+$', s):
        return ('bare', _norm_digits(s))
    return ('named', s.upper())


def matches(stem, nid):
    """Collision-safe: does ticket filename `stem` match normalized `nid`?

    Named: stem == ID, OR stem startswith ID and the next char is a separator
    ('_' or '-'). This rejects BUG_07100 for query BUG_0710 (next char is a digit).
    Bare: stem is (BUG|WISH)_<digits>(sep|end) and the digit run equals value
    (both zero-stripped); the greedy \\d+ also rejects BUG_06600 for bare 660, and
    a stray '0660_muse' (no prefix).
    """
    sid = stem.upper()
    kind, val = nid
    if kind == 'bare':
        m = _BARE_RE.match(sid)
        return bool(m) and _norm_digits(m.group(1)) == val
    if sid == val:
        return True
    if sid.startswith(val) and len(sid) > len(val) and stem[len(val)] in ('_', '-'):
        return True
    return False


# ---------------------------------------------------------------------------
# Status by directory location.
# ---------------------------------------------------------------------------

def _normalize_posix(path):
    # Windows separators -> POSIX. Strip only a leading './' — never lstrip('./')
    # (that would eat dot-names like '.bug_tracker'/'/.gitignore'). Mirrors
    # review_scope_triage._normalize.
    p = path.replace('\\', '/')
    while p.startswith('./'):
        p = p[2:]
    return p


def lane_of_inner_rel(inner_rel, include_dirs=frozenset()):
    """Lane label for a path relative to the tracker root (POSIX separators).

    'x.md' (file at root) -> OPEN; '<dir>/...' -> LANE_BY_DIR[dir] else
    OTHER/<dir> (or the bare dir name when listed in include_dirs).
    """
    parts = _normalize_posix(inner_rel).split('/')
    if len(parts) == 1:
        return LANE_BY_DIR['.']
    d = parts[0]
    if d in include_dirs:
        return d
    return LANE_BY_DIR.get(d, 'OTHER/' + d)


# ---------------------------------------------------------------------------
# Git state — batched, per root, <=2 calls, degrades to 'unknown'.
# ---------------------------------------------------------------------------

def _git(repo, args, input_data=None):
    """Run one read-only git command in `repo`. Returns a CompletedProcess, or
    None on timeout / missing git (caller reports 'unknown'). GIT_OPTIONAL_LOCKS=0
    so nothing on disk is refreshed (safe in the sandbox)."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    try:
        return subprocess.run(
            ['git', '-C', repo, *args],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            env=env, input=input_data, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None


def _parse_ignore_rules(raw):
    """Parse `check-ignore -v -z` NUL output into {path: source:lineno:pattern}.

    Four NUL fields per match: source, lineno, pattern, path. rc=1 = 'no
    matches' (normal), handled by caller. Mirrors review_scope_triage._ignore_rules.
    """
    rules = {}
    tokens = raw.split('\0')
    for j in range(0, len(tokens) - 3, 4):
        source, lineno, pattern, path = tokens[j:j + 4]
        if path:
            rules[path] = f"{source}:{lineno}:{pattern}"
    return rules


def _direct_children(tracker_path):
    """Repo-relative POSIX paths of the tracker dir's direct children (best-effort)."""
    out = []
    try:
        names = sorted(os.listdir(tracker_path))
    except OSError:
        return out
    for name in names:
        if name == '.':
            continue
        out.append(f"{TRACKER_DIR}/{name}")
    return out


def git_state(repo):
    """Per-root git summary in <=2 git calls.

    Returns a dict:
      {'state': 'tracked'|'ignored'|'untracked'|'n/a (no git repo)'|'unknown',
       'tracked': set(repo-relative tracked paths under the tracker),
       'ignore_rules': {repo-relative direct-child path: source:lineno:pattern}}

    Algorithm:
      1. ls-files -z <tracker>  -> tracked set. rc=128 => not a git repo.
      2. check-ignore -v -z --stdin over the tracker's DIRECT children -> rules.
    Aggregate label: any tracked path => 'tracked' (this is the ignore-after-commit
    trap: a dir can be gitignored yet contain a committed file); else any ignore
    rule => 'ignored'; else 'untracked'.
    """
    r = _git(repo, ['ls-files', '-z', TRACKER_DIR])
    if r is None:
        return {'state': 'unknown', 'tracked': set(), 'ignore_rules': {}}
    if r.returncode == 128 or 'not a git repository' in (r.stderr or ''):
        return {'state': 'n/a (no git repo)', 'tracked': set(), 'ignore_rules': {}}
    if r.returncode != 0:
        return {'state': 'unknown', 'tracked': set(), 'ignore_rules': {}}
    tracked = {p for p in r.stdout.split('\0') if p}

    rules = {}
    children = _direct_children(Path(repo) / TRACKER_DIR)
    if children:
        r2 = _git(repo, ['check-ignore', '-v', '-z', '--stdin'],
                  input_data='\0'.join(children) + '\0')
        if r2 is None:
            return {'state': 'unknown', 'tracked': tracked, 'ignore_rules': {}}
        if r2.returncode not in (0, 1):
            return {'state': 'unknown', 'tracked': tracked, 'ignore_rules': {}}
        rules = _parse_ignore_rules(r2.stdout)

    if tracked:
        state = 'tracked'
    elif rules:
        state = 'ignored'
    else:
        state = 'untracked'
    return {'state': state, 'tracked': tracked, 'ignore_rules': rules}


def per_file_git(rel, tracked, ignore_rules):
    """Per-file git state for a repo-relative path under the tracker.

    'tracked' if in ls-files; else 'gitignored' if the path or any ancestor dir
    matched an ignore rule; else 'untracked'. This resolves the ignore-after-commit
    split (a committed README reports 'tracked' while its gitignored siblings
    report 'gitignored') without one check-ignore per file.
    """
    if rel in tracked:
        return 'tracked'
    acc = ''
    for part in _normalize_posix(rel).split('/'):
        acc = part if not acc else acc + '/' + part
        if acc in ignore_rules:
            return 'gitignored'
    return 'untracked'


# ---------------------------------------------------------------------------
# Ticket enumeration.
# ---------------------------------------------------------------------------

def iter_tickets(tracker_root, include_dirs=frozenset()):
    """Yield (repo_relative_path, inner_rel_path, lane) for each ticket file.

    Only files matching the tracker naming (BUG_*/WISH_* with a number) are
    tickets; README.txt and other notes are skipped. Deeper paths are assigned a
    lane by their FIRST directory component. Yields paths with POSIX separators,
    repo-relative (so they align with ls-files / check-ignore output).
    """
    tracker = Path(tracker_root) / TRACKER_DIR
    for dirpath, _dirs, files in os.walk(tracker):
        for name in files:
            stem = name.rsplit('.', 1)[0] if '.' in name else name
            if not _TICKET_RE.match(stem.upper()):
                continue
            full = Path(dirpath) / name
            inner = _normalize_posix(str(full.relative_to(tracker)))
            repo_rel = f"{TRACKER_DIR}/{inner}"
            yield repo_rel, inner, lane_of_inner_rel(inner, include_dirs)


def _increment_counts(counts, lane):
    bucket = COUNT_BUCKETS.get(lane, 'other')
    counts[bucket] += 1


def resolve(query, roots, include_dirs=frozenset()):
    """Core: return {'roots': [...], 'found': bool}.

    Per root: git_state + per-root lane counts over ALL tickets + the subset of
    tickets matching `query` (matches is [] when query is None). found is True
    when a query matched in >=1 root, or when there is no query (listing succeeded).
    """
    nid = normalize_id(query) if query else None
    root_reports = []
    any_match = False
    for root in roots:
        gs = git_state(root)
        tracked = gs['tracked']
        rules = gs['ignore_rules']
        counts = {'open': 0, 'fixed': 0, 'wish': 0, 'other': 0}
        matched = []
        # When the root has no usable git state, per-file classification is
        # meaningless (tracked/ignore data are absent); report the root state so a
        # reader is not misled into seeing 'untracked' under a non-git root.
        root_git_unresolved = gs['state'] in ('n/a (no git repo)', 'unknown')
        for repo_rel, inner, lane in iter_tickets(root, include_dirs):
            _increment_counts(counts, lane)
            if nid is not None and matches(inner.rsplit('/', 1)[-1], nid):
                file_git = gs['state'] if root_git_unresolved else per_file_git(repo_rel, tracked, rules)
                matched.append({
                    'lane': lane,
                    'relpath': repo_rel,
                    'git': file_git,
                })
                any_match = True
        root_reports.append({
            'path': str(root),
            'git_state': gs['state'],
            'counts': counts,
            'matches': matched,
        })
    found = (nid is None) or any_match
    return {'roots': root_reports, 'found': found}


# ---------------------------------------------------------------------------
# Output.
# ---------------------------------------------------------------------------

_HEADER = (
    "Location-only report: a ticket's lane (OPEN/FIXED/...) reflects WHERE it "
    'sits, not the truth of its `Status:` field.'
)


def render_human(query, report):
    lines = ['# ' + _HEADER]
    if query:
        for r in report['roots']:
            if not r['matches']:
                continue
            lines.append(f"ROOT: {r['path']} | git: {r['git_state']}")
            for m in r['matches']:
                lines.append(f"  {m['lane']:<10} {m['relpath']} (git: {m['git']})")
        if not report['found']:
            lines.append(f"ID '{query}': not present in any discovered root.")
    else:
        for r in report['roots']:
            c = r['counts']
            lines.append(
                f"ROOT: {r['path']} | "
                f"open={c['open']} fixed={c['fixed']} wish={c['wish']} "
                f"other={c['other']} | git: {r['git_state']}"
            )
    return '\n'.join(lines)


def render_json(report):
    return json.dumps(report, ensure_ascii=False)


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------

def main(argv):
    args = argv[1:]
    json_out = '--json' in args
    args = [a for a in args if a != '--json']

    roots = None
    include_dirs = frozenset()
    positional = []

    # Minimal manual parse (stdlib argparse would also work but keeps --roots /
    # --include multi-value handling explicit and order-independent).
    i = 0
    while i < len(args):
        a = args[i]
        if a == '--roots':
            i += 1
            roots = []
            while i < len(args) and not args[i].startswith('--'):
                roots.append(args[i])
                i += 1
        elif a == '--include':
            i += 1
            vals = []
            while i < len(args) and not args[i].startswith('--'):
                vals.append(args[i])
                i += 1
            include_dirs = frozenset(vals)
        elif a.startswith('--'):
            print(f"bug_tracker_root_resolver: unknown option {a}", file=sys.stderr)
            return 2
        else:
            positional.append(a)
            i += 1

    if len(positional) > 1:
        print('bug_tracker_root_resolver: at most one ID argument', file=sys.stderr)
        return 2
    query = positional[0] if positional else None

    if roots is None:
        roots = discover_tracker_roots()
    else:
        roots = [str(Path(r)) for r in roots]

    try:
        report = resolve(query, roots, include_dirs)
    except OSError as exc:
        print(f"bug_tracker_root_resolver: {exc}", file=sys.stderr)
        return 2

    if json_out:
        print(render_json(report))
    else:
        print(render_human(query, report))

    # Exit code: 1 only when an ID was given and no root had it.
    if query is not None and not report['found']:
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
