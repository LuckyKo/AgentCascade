#!/usr/bin/env python3
"""Review scope triage (BUG_0683).

One call, read-only: given a repo and the brief's claimed file list, classify
each claimed path and flag tracked-modified paths outside the claim.

Per claimed path (repo-relative, POSIX separators):
  tracked-modified      tracked and dirty in `git status --porcelain`
  tracked-unmodified    tracked and clean
  untracked             on disk, not tracked, not ignored
  gitignored-untracked  on disk, not tracked, ignored (ignore_rule = the
                        matching `git check-ignore -v` source:lineno:pattern)
  absent                not on disk and not tracked

Git is queried in batch (one `rev-parse` to root at the work tree, one
`ls-files`, one `status`, one `check-ignore`) with GIT_OPTIONAL_LOCKS=0 so
nothing on disk is refreshed. Read-only by design: the same calls are safe
inside the code_interpreter sandbox.

Usage:
    python scripts/review_scope_triage.py <repo> <path> [<path> ...]
Exit 1 when tracked-modified paths exist outside the claim, else 0.
"""

import os
import subprocess
import sys


def _git(repo, args, input_data=None, ok_rc=(0,)):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    result = subprocess.run(
        ['git', '-C', repo, *args], capture_output=True, text=True,
        encoding='utf-8', errors='replace', env=env, input=input_data)
    if result.returncode not in ok_rc:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: "
                           f"{result.stderr.strip()}")
    return result.stdout


def _tracked_paths(repo):
    return {p for p in _git(repo, ['ls-files', '-z']).split('\0') if p}


def _modified_paths(repo):
    """Paths dirty in `git status --porcelain=v1 -z` (tracked entries only).

    With -z, rename/copy entries emit the NEW path first, then the original;
    consume the extra token so the original is not mistaken for a path.
    """
    modified = set()
    tokens = _git(repo, ['status', '--porcelain=v1', '-z']).split('\0')
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if not entry:
            continue
        xy, path = entry[:2], entry[3:]
        if xy[0] in 'RC':
            i += 1  # skip the original-path token of a rename/copy entry
        if xy != '??' and path:
            modified.add(path)
    return modified


def _ignore_rules(repo, paths):
    """Map path -> 'source:lineno:pattern' via one batched check-ignore -v.

    `check-ignore -v -z` emits four NUL fields per match: source, lineno,
    pattern, path. rc=1 means "no matches" (normal), not an error.
    """
    if not paths:
        return {}
    out = _git(repo, ['check-ignore', '-v', '-z', '--stdin'],
               input_data='\0'.join(paths) + '\0', ok_rc=(0, 1))
    rules = {}
    tokens = out.split('\0')
    for j in range(0, len(tokens) - 3, 4):
        source, lineno, pattern, path = tokens[j:j + 4]
        if path:
            rules[path] = f'{source}:{lineno}:{pattern}'
    return rules


def _normalize(path):
    # Windows separators -> POSIX, and strip only a leading './' prefix.
    # (Never lstrip('./'): that eats dot-prefixed names like '.gitignore'.)
    p = path.replace('\\', '/')
    while p.startswith('./'):
        p = p[2:]
    return p


def triage(repo, claimed):
    """Classify each claimed path; return {'results': {...}, 'outside_claim': [...]}.

    `repo` may be any directory inside the work tree; all queries are rooted
    at `--show-toplevel` so ls-files/status paths are consistently root-relative.
    Claimed paths are repo-root-relative file paths.
    """
    repo = _git(repo, ['rev-parse', '--show-toplevel']).strip()
    tracked = _tracked_paths(repo)
    modified = _modified_paths(repo)
    claimed_norm = [_normalize(p) for p in claimed]

    on_disk_untracked = [
        p for p in claimed_norm
        if p not in tracked and os.path.exists(os.path.join(repo, *p.split('/')))]
    rules = _ignore_rules(repo, on_disk_untracked)

    results = {}
    for path in claimed_norm:
        if path in tracked:
            kind = 'tracked-modified' if path in modified else 'tracked-unmodified'
            results[path] = {'classification': kind, 'ignore_rule': None}
        elif path in rules:
            results[path] = {'classification': 'gitignored-untracked',
                             'ignore_rule': rules[path]}
        elif path in on_disk_untracked:
            results[path] = {'classification': 'untracked', 'ignore_rule': None}
        else:
            results[path] = {'classification': 'absent', 'ignore_rule': None}

    return {
        'repo': repo,
        'results': results,
        'outside_claim': sorted(modified - set(claimed_norm)),
    }


def main(argv):
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        report = triage(argv[1], argv[2:])
    except RuntimeError as exc:
        print(f'review_scope_triage: {exc}', file=sys.stderr)
        return 2
    for path, entry in report['results'].items():
        line = f"{path}: {entry['classification']}"
        if entry['ignore_rule']:
            line += f" (ignore_rule: {entry['ignore_rule']})"
        print(line)
    for path in report['outside_claim']:
        print(f'OUTSIDE_CLAIM: {path} (tracked-modified, not in claimed list)')
    return 1 if report['outside_claim'] else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
