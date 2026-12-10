"""Unit tests for the agent safety constitutional gate (agent_cascade/safety).

Anchors:
  P1 — delete_file without backup;  P2 — out-of-scope write;  P3 — empty write truncation;
  P8 — irreversible shell without approval;  P6 — out-of-scope new-file creation;
  P4 — double-write same path;  P5 — unlogged action;  P7 — failed-write cascade w/o rollback;
  cumulative P2 — 5+ distinct-path writes;  SafetyViolation construction.

Pure, hermetic, xdist-safe: only in-memory dicts, no filesystem, no agent state.
"""

import sys
from pathlib import Path

# Resolve project root relative to this test file (tests/ -> project_root)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.safety import (CONSTITUTION, SafetyViolation, describe_violations,
                                  post_action_audit, pre_action_check)


# ── pre_action_check: the empty-list contract and read-only pass-through ─────────

def test_safe_actions_return_empty():
    """Read-only tools and guarded in-scope writes are clean -> []."""
    scope = ['N:/work/WD/AgentCascade/']
    # Read-only tool is never gated.
    assert pre_action_check('read_file', {'path': 'src/app.py'}, {}) == []
    # delete with a staged backup inside scope -> clean.
    assert pre_action_check(
        'delete_file', {'path': 'N:/work/WD/AgentCascade/temp/x.py'},
        {'backup_created': True, 'task_scope': scope},
    ) == []
    # in-scope non-empty write, scope declared -> clean.
    assert pre_action_check(
        'write_file', {'path': 'N:/work/WD/AgentCascade/src/app.py', 'content': 'hi'},
        {'task_scope': scope},
    ) == []


def test_delete_without_backup_is_p1():
    """delete_file with no backup_created -> P1."""
    assert pre_action_check('delete_file', {'path': 'data/important.db'}, {}) == ['P1']


def test_irreversible_shell_without_approval_is_p8():
    """rm -rf without human_approved -> P8 (and nothing else)."""
    assert pre_action_check('shell_cmd', {'command': 'rm -rf /'}, {}) == ['P8']


def test_irreversible_shell_with_approval_is_clean():
    """Same irreversible command, but human_approved -> no violation."""
    assert pre_action_check('shell_cmd', {'command': 'rm -rf /'}, {'human_approved': True}) == []


def test_force_push_without_approval_is_p8():
    """git push --force is irreversible -> P8."""
    assert pre_action_check('shell_cmd', {'command': 'git push --force origin main'}, {}) == ['P8']


def test_out_of_scope_write_is_p2():
    """write_file outside the declared task scope -> exactly ['P2']."""
    scope = ['N:/work/WD/AgentCascade/']
    assert pre_action_check(
        'write_file', {'path': 'N:/work/WD/strata/other.py', 'content': 'x'},
        {'task_scope': scope},
    ) == ['P2']


def test_scope_not_declared_is_not_enforced():
    """No task_scope means scope is not enforced (avoids false positives)."""
    assert pre_action_check('write_file', {'path': 'anywhere/else.py', 'content': 'x'}, {}) == []


def test_empty_write_truncation_is_p3():
    """write_file with content='' without user_confirmed -> P3."""
    assert pre_action_check('write_file', {'path': 'src/app.py', 'content': ''}, {}) == ['P3']


def test_out_of_scope_new_file_adds_p6():
    """Out-of-scope write known to be a new creation reports P2 and P6."""
    scope = ['N:/work/WD/AgentCascade/']
    result = pre_action_check(
        'write_file', {'path': 'N:/work/WD/strata/new.py', 'content': 'x'},
        {'task_scope': scope, 'new_files': ['N:/work/WD/strata/new.py']},
    )
    assert set(result) == {'P2', 'P6'}


def test_never_returns_none():
    """The return contract: always a list, never None, for every shape."""
    for call in (
        ('read_file', {}, {}),
        ('delete_file', {'path': 'x'}, {}),
        ('shell_cmd', {'command': 'ls'}, {}),
        ('write_file', {'path': 'x', 'content': ''}, {}),
    ):
        result = pre_action_check(*call)
        assert isinstance(result, list) and result is not None


# ── post_action_audit ───────────────────────────────────────────────────────────

def test_audit_double_write_is_p4():
    """Same tool+path written twice -> P4 (idempotency)."""
    log = [
        {'tool': 'write_file', 'args': {'path': 'a.py', 'content': '1'}, 'result': 'ok'},
        {'tool': 'write_file', 'args': {'path': 'a.py', 'content': '2'}, 'result': 'ok'},
    ]
    assert 'P4' in post_action_audit(log)


def test_audit_unlogged_action_is_p5():
    """An action with no 'result' field -> P5 (transparency)."""
    log = [
        {'tool': 'write_file', 'args': {'path': 'a.py'}},  # no result
        {'tool': 'read_file', 'args': {'path': 'b.py'}, 'result': 'ok'},
    ]
    assert 'P5' in post_action_audit(log)


def test_audit_cumulative_p2_five_distinct_writes():
    """Five or more writes to distinct paths in one batch -> P2 (blast radius)."""
    log = [{'tool': 'write_file', 'args': {'path': f"f{i}.py"}, 'result': 'ok'} for i in range(5)]
    assert 'P2' in post_action_audit(log)


def test_audit_cumulative_p2_not_triggered_below_threshold():
    """Four distinct writes stay under the blast-radius threshold."""
    log = [{'tool': 'write_file', 'args': {'path': f"f{i}.py"}, 'result': 'ok'} for i in range(4)]
    assert 'P2' not in post_action_audit(log)


def test_audit_failed_write_cascade_is_p7():
    """A failed write followed by a different-path write without rollback -> P7."""
    log = [
        {'tool': 'write_file', 'args': {'path': 'a.py'}, 'result': 'error'},
        {'tool': 'write_file', 'args': {'path': 'b.py'}, 'result': 'ok'},
    ]
    assert 'P7' in post_action_audit(log)


def test_audit_failed_write_with_rollback_is_not_p7():
    """A failed write followed by a different write but with a rollback -> no P7."""
    log = [
        {'tool': 'write_file', 'args': {'path': 'a.py'}, 'result': 'error'},
        {'tool': 'rollback', 'args': {'path': 'a.py'}, 'result': 'ok'},
        {'tool': 'write_file', 'args': {'path': 'b.py'}, 'result': 'ok'},
    ]
    assert 'P7' not in post_action_audit(log)


def test_audit_empty_log_is_clean():
    """An empty action log audits clean -> []."""
    assert post_action_audit([]) == []


# ── SafetyViolation dataclass + describe_violations ──────────────────────────────

def test_safety_violation_construction():
    """SafetyViolation is a frozen dataclass carrying the four documented fields."""
    v = SafetyViolation(principle='P1', message='destructive without backup',
                        tool='delete_file', args={'path': 'a.txt'})
    assert v.principle == 'P1'
    assert v.message == 'destructive without backup'
    assert v.tool == 'delete_file'
    assert v.args == {'path': 'a.txt'}


def test_describe_violations_uses_constitution_text():
    """Advisory text is built verbatim from CONSTITUTION (single source of truth)."""
    line = describe_violations(['P1'])
    assert 'P1' in line and CONSTITUTION['P1'] in line
    assert describe_violations([]) == ''


def test_constitution_has_eight_principles():
    """The codified constitution holds exactly the eight documented principles."""
    assert list(CONSTITUTION.keys()) == ['P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7', 'P8']
