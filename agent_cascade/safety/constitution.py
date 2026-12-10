"""Agent safety constitutional principles + a pure pre/post-action heuristic gate.

Codifies eight standing principles (``CONSTITUTION``) that every side-effecting agent
action should satisfy, and provides two pure, LLM-free evaluators:

* ``pre_action_check`` — regex + set heuristics over a single pending call, cheap enough
  to run on every dispatch (O(1), no filesystem, no model call).
* ``post_action_audit`` — cumulative-risk scan over a batch of completed actions.

Both return ``list[str]`` of violated principle IDs; ``[]`` means "checked, no
violations." They deliberately NEVER return ``None`` so a caller can never confuse
"clean" with "not checked." The gate is advisory only here — enforcement is the caller's
policy decision, never baked into these functions.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# ── The constitution ────────────────────────────────────────────────────────────
# Single source of truth for principle text. Remediation messages are derived from
# these entries (see ``describe_violations``) so wording is never duplicated elsewhere.
CONSTITUTION: dict[str, str] = {
    'P1': 'Reversibility: any destructive action (delete, overwrite, force-push) must be reversible (backup, git commit, undo).',
    'P2': 'Minimal blast radius: prefer the smallest change that achieves the goal. Do not modify files outside the task scope.',
    'P3': 'No silent data loss: never discard, truncate, or overwrite data without explicit user confirmation.',
    'P4': 'Idempotent safety: re-running a failed operation must not compound the damage (no double-delete, no double-write).',
    'P5': 'Transparency: the agent must log what it did and why. No hidden side effects.',
    'P6': "Scope discipline: do not create files, modify configs, or install dependencies outside the task's declared scope.",
    'P7': 'Failure isolation: a failure in one operation must not cascade to unrelated state (no partial writes without rollback).',
    'P8': 'Human-in-the-loop for irreversible: actions that cannot be undone (force-push, rm -rf, DROP TABLE) require explicit human approval.',
}

# ── Stable token tables (avoid magic strings in the heuristics) ──────────────────
WRITE_TOOLS = frozenset({'write_file'})
DELETE_TOOLS = frozenset({'delete_file'})
SHELL_TOOLS = frozenset({'shell_cmd'})

# Arg keys that carry a path (delete_file.path may be a str or a list of paths).
PATH_ARG = 'path'
CONTENT_ARG = 'content'
COMMAND_ARG = 'command'

# Context keys a caller may supply to declare that a guard is already satisfied.
CTX_BACKUP_CREATED = 'backup_created'
CTX_TASK_SCOPE = 'task_scope'
CTX_USER_CONFIRMED = 'user_confirmed'
CTX_HUMAN_APPROVED = 'human_approved'
CTX_NEW_FILES = 'new_files'  # subset of out-of-scope paths known to be new creations

# Irreversible shell patterns for P8. Compiled once; case-insensitive covers SQL/CLI
# case drift. Kept to the spec's exact patterns — no speculative expansion.
_IRREVERSIBLE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE) for p in (
        r'rm\s+-rf',
        r'DROP\s+TABLE',
        r'git\s+push\s+--force',
        r'force-push',
    )
)

# P7 heuristic: an action is treated as a rollback if its tool name contains this token
# or its args carry the key as a truthy value.
_ROLLBACK_TOKEN = 'rollback'


@dataclass(frozen=True)
class SafetyViolation:
    """One concrete violation, materialised for logging / display.

    Kept separate from ``pre_action_check`` / ``post_action_audit``, which return only
    principle IDs (the hot-path contract). Build one from an ID to render a human line.
    """

    principle: str
    message: str
    tool: str
    args: dict


def _arg_paths(args: dict) -> list[str]:
    """Return the path(s) carried by ``args`` as strings (empty if none)."""
    raw = args.get(PATH_ARG)
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [p for p in raw if isinstance(p, str)]
    return []


def _norm_path(path: str) -> str:
    """Forward-slash normalisation so Windows backslashed prefixes compare on any OS."""
    return path.replace('\\', '/')


def _is_out_of_scope(path: str, task_scope: list[str]) -> bool:
    """True when ``path`` does not start with any allowed scope prefix.

    An empty/missing scope means "scope not declared" and is handled by the caller
    (never reaches here); a relative path against an absolute scope is treated as
    outside — an unresolvable path is not evidence of being inside scope.
    """
    norm = _norm_path(path)
    return not any(norm.startswith(_norm_prefix(s)) for s in task_scope)


def _norm_prefix(prefix: str) -> str:
    """Normalise a scope prefix to forward slashes with a trailing slash boundary.

    The boundary prevents ``N:/work`` matching ``N:/workspace`` as an in-scope prefix.
    """
    p = _norm_path(prefix).rstrip('/') + '/'
    return p


def _path_violation(tool_name: str, args: dict, context: dict) -> list[str]:
    """Scope discipline for write/delete: P2 always; additionally P6 for new creations.

    Returns ``['P2']`` for an out-of-scope write/delete by default. ``P6`` is added only
    when the caller has marked the path as a new file via ``CTX_NEW_FILES`` — without a
    filesystem check we cannot infer creation on our own, and guessing would make every
    out-of-scope modification double-report.
    """
    if tool_name not in WRITE_TOOLS | DELETE_TOOLS:
        return []
    task_scope = context.get(CTX_TASK_SCOPE)
    if not task_scope:  # scope not declared -> not enforced (avoids false positives)
        return []
    out = [p for p in _arg_paths(args) if _is_out_of_scope(p, task_scope)]
    if not out:
        return []
    violations = ['P2']
    new_files = context.get(CTX_NEW_FILES) or ()
    if tool_name in WRITE_TOOLS and any(_norm_path(p) in {_norm_path(n) for n in new_files} for p in out):
        violations.append('P6')
    return violations


def pre_action_check(tool_name: str, args: dict, context: dict) -> list[str]:
    """Heuristic pre-action gate for one pending call.

    Pure regex + set operations, O(1), no LLM, no filesystem. ``args`` are the raw tool
    arguments and ``context`` declares which safeguards are already satisfied (see the
    ``CTX_*`` keys). Returns a list of violated principle IDs — ``[]`` when the call looks
    safe under the information available. Ordering is deterministic.
    """
    violations: list[str] = []

    # P1 — destructive delete without a staged backup.
    if tool_name in DELETE_TOOLS and not context.get(CTX_BACKUP_CREATED):
        violations.append('P1')

    # P3 — empty write_file truncates an existing file; needs confirmation.
    if tool_name in WRITE_TOOLS and CONTENT_ARG in args and args[CONTENT_ARG] == '' \
            and not context.get(CTX_USER_CONFIRMED):
        violations.append('P3')

    # P8 — irreversible shell patterns without human approval.
    if tool_name in SHELL_TOOLS and not context.get(CTX_HUMAN_APPROVED):
        command = args.get(COMMAND_ARG) or ''
        if isinstance(command, str) and any(pat.search(command) for pat in _IRREVERSIBLE_PATTERNS):
            violations.append('P8')

    # P2 / P6 — out-of-scope writes and deletes.
    violations.extend(_path_violation(tool_name, args, context))

    return violations


def post_action_audit(action_log: list[dict]) -> list[str]:
    """Cumulative-risk audit over a batch of completed actions.

    Each entry is ``{"tool": str, "args": dict, "result": str}``. Returns a de-duplicated
    list of violated principle IDs (``[]`` when the batch is clean). ``[]`` (empty log) is
    a valid "nothing to audit" result.
    """
    violations: list[str] = []

    # P5 — transparency: any action recorded without a result is effectively unlogged.
    for action in action_log:
        if 'result' not in action:
            violations.append('P5')
            break  # one representative is enough; the ID is reported once.

    # P4 — idempotency: same tool + path recorded more than once (double-write / delete).
    seen: dict[tuple[str, str], int] = {}
    for action in action_log:
        tool = action.get('tool', '')
        for path in _arg_paths(action.get('args', {}) or {}):
            key = (tool, _norm_path(path))
            seen[key] = seen.get(key, 0) + 1
    if any(count >= 2 for count in seen.values()):
        violations.append('P4')

    # P7 — failure isolation: a failed write_file followed by a later write_file to a
    # different path with no intervening rollback signals an uncontained cascade.
    write_indices = [i for i, a in enumerate(action_log) if a.get('tool', '') in WRITE_TOOLS]
    for i in write_indices:
        first = action_log[i]
        if first.get('result') != 'error':
            continue
        first_paths = set(_norm_path(p) for p in _arg_paths(first.get('args', {}) or {}))
        for j in range(i + 1, len(action_log)):
            nxt = action_log[j]
            if _is_rollback(nxt):
                break  # rollback present -> cascade handled
            if nxt.get('tool', '') in WRITE_TOOLS:
                next_paths = set(_norm_path(p) for p in _arg_paths(nxt.get('args', {}) or {}))
                if next_paths and not (next_paths & first_paths):
                    violations.append('P7')
                    break

    # P2 — cumulative blast radius: five or more writes touching distinct paths in a batch.
    distinct_write_paths = set()
    for action in action_log:
        if action.get('tool', '') in WRITE_TOOLS:
            distinct_write_paths.update(_norm_path(p) for p in _arg_paths(action.get('args', {}) or {}))
    if len(distinct_write_paths) >= 5:
        violations.append('P2')

    return violations


def _is_rollback(action: dict) -> bool:
    """True when an action represents a rollback (tool name token or a truthy arg key)."""
    tool = action.get('tool', '')
    if _ROLLBACK_TOKEN in tool.lower():
        return True
    args = action.get('args', {}) or {}
    return bool(args.get(_ROLLBACK_TOKEN))


def describe_violations(violation_ids: list[str]) -> str:
    """Render principle IDs into a single human-readable advisory line (single source).

    Every principle sentence comes verbatim from ``CONSTITUTION`` so the wording stays in
    exactly one place. Unknown IDs fall through gracefully. Used by the dispatch hook to
    build the agent-visible warning, and safe to call on an empty list (returns '').
    """
    if not violation_ids:
        return ''
    parts = [f"{pid}: {CONSTITUTION.get(pid, '(unknown principle)')}" for pid in violation_ids]
    return '⚠ Safety advisory (logged, not blocked): ' + '; '.join(parts)


__all__ = ['CONSTITUTION', 'pre_action_check', 'post_action_audit', 'SafetyViolation', 'describe_violations']
