#!/usr/bin/env python3
"""BUG_0667 — mutating git allow-list + negated-justification hard-fail.

Two independent root causes were fixed:

1. **Allow-list hole (primary)** — mutating-by-default git verbs were treated as
   read-only and auto-approved. `git stash` (== `git stash push`, which deletes
   worktree content) rode along because the only guard was a first-arg sub-action
   deny-list. The fix removes `prune/pack-refs/replace/rerere/notes` from
   `_SAFE_GIT_SUBCOMMANDS` and gates `stash` to its read-only sub-actions
   (list/show) via `_SAFE_GIT_SUBCOMMAND_READONLY_SUBACTIONS`.

2. **No justification parser (defense-in-depth)** — the auto-approve classifier is a
   pure command-string check and discards the caller's justification, so a
   structurally-safe command whose justification says *not to run it*
   ("No — cancel; do not stash.") was silently auto-approved. `_justification_negates_action`
   demotes such commands to manual review at BOTH the sync and async gates, and
   BEFORE the restricted-agent gate so system-invoked agents fail closed.

This file locks the demotion-only contract at the decision layer:
- a negated justification on an otherwise-safe command reaches manual review
  (request_user_approval fires, the result is not AUTO-APPROVED);
- a benign justification still auto-approves (no over-demotion);
- a restricted/system agent with a negated justification fails CLOSED
  (RESTRICTED_OUTSIDE_MSG, request_user_approval never called — no deadlock);
- the async path mirrors all of the above.

Classifier battery cases live in test_safe_shell_cmd.py; this file targets the
approval decision (mock request_user_approval, patch subprocess.Popen). No LLM,
no network, no real process spawn.
"""

import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager.shell import RESTRICTED_OUTSIDE_MSG, ShellMixin


# ─────────────────────────────────────────────────────────────────────────────
# Helpers (mirror test_shell_redirect_writable_newfile.py's real-OperationManager pattern)
# ─────────────────────────────────────────────────────────────────────────────

class _FakePool:
    """Minimal pool exposing operation_manager + instances (avoids MagicMock auto-attr footguns)."""

    def __init__(self, operation_manager=None, instances=None):
        self.operation_manager = operation_manager
        self.instances = dict(instances or {})


def _make_om(base, restricted=False):
    """A real OperationManager rooted at a temp dir so cwd resolves inside a writable root."""
    om = OperationManager(base_dir=base, agent_pool=None)
    pool = _FakePool(operation_manager=om,
                     instances=({'agent': _make_instance(restricted)} if restricted else {}))
    om.agent_pool = pool
    return om

def _make_instance(restricted):
    inst = MagicMock()
    inst.restricted_shell = restricted
    return inst


def _patch_popen():
    """Patch subprocess.Popen with a no-op fake so the sync path never spawns a real process.

    stdout/stderr expose read() -> '' so the pipe drain sees a clean EOF (mirrors the
    redirect test's _FakePipe); a bare iterator would leave the executor's PID-logging
    branch unresolved.
    """
    class _FakeProc:
        returncode = 0
        pid = 12345

        def wait(self, timeout=None):
            return 0

    class _FakePipe:
        def read(self, n=-1):
            return ''

    def _fake_popen(*a, **k):
        p = _FakeProc()
        p.stdout = _FakePipe()
        p.stderr = _FakePipe()
        return p

    patcher = patch('subprocess.Popen', side_effect=_fake_popen)
    return patcher


# ─────────────────────────────────────────────────────────────────────────────
# Fix 2 unit test — _justification_negates_action (pure, no side effects)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('justification', [
    # The exact ticket repro string.
    'No — cancel; do not stash. Just use git diff HEAD instead.',
    'do not run',
    "don't execute this",
    'should not do that',
    'never run this',
    'please cancel that',
    'abort the operation',
    'run git status instead of stash',
])
def test_negation_true_on_refusals(justification):
    # Negation is observable through the public approval decision: a safe
    # command with a refusal justification reaches manual review.
    base = tempfile.mkdtemp()
    om = _make_om(base)
    om.request_user_approval = MagicMock(return_value=(True, 'ok'))
    with _patch_popen():
        result = om.execute_shell_command(command='git status', justification=justification, agent_name='agent')
    om.request_user_approval.assert_called_once()
    assert not result.startswith('AUTO-APPROVED'), result


@pytest.mark.parametrize('justification', [
    'list stash entries to inspect',
    'read-only inspection of the diff',
    'check working tree',
    'run diff so we avoid staging',
    'run the no-op test suite',   # hyphenated "no-op" must NOT be a refusal
    '',
    None,
])
def test_negation_false_on_benign(justification):
    # Benign justification: public decision auto-approves, no prompt.
    base = tempfile.mkdtemp()
    om = _make_om(base)
    om.request_user_approval = MagicMock(side_effect=AssertionError('must not prompt for a safe command'))
    with _patch_popen():
        result = om.execute_shell_command(command='git status', justification=justification, agent_name='agent')
    assert result.startswith('AUTO-APPROVED'), result


# ─────────────────────────────────────────────────────────────────────────────
# Fix 2 sync integration — OperationManager.execute_shell_command
# ─────────────────────────────────────────────────────────────────────────────

def test_sync_negated_justification_reaches_manual_review():
    """git status (structurally safe) + a refusal justification → request_user_approval fires.

    The command itself is read-only; ONLY the negated justification pulls it out of
    auto-approval. The result must NOT be AUTO-APPROVED.
    """
    base = tempfile.mkdtemp()
    om = _make_om(base)
    om.request_user_approval = MagicMock(return_value=(True, 'ok'))

    with _patch_popen():
        result = om.execute_shell_command(
            command='git status',
            justification='No — do not run this',
            agent_name='agent')

    om.request_user_approval.assert_called_once()
    assert not result.startswith('AUTO-APPROVED'), f"expected manual path, got: {result!r}"
    # The demotion reason is surfaced so the caller can tell why a read-only command prompted.
    approval_call = om.request_user_approval.call_args
    desc = approval_call.kwargs.get('description', '') or (approval_call.args[4] if len(approval_call.args) > 4 else '')
    assert 'Denied auto-approval' in desc, f"demotion reason missing from prompt: {desc!r}"


def test_sync_benign_justification_still_auto_approves():
    """Regression: a benign justification on a safe command auto-approves, no prompt."""
    base = tempfile.mkdtemp()
    om = _make_om(base)
    # A call here would mean over-demotion → make it loud.
    om.request_user_approval = MagicMock(side_effect=AssertionError('must not prompt for a safe command'))

    with _patch_popen():
        result = om.execute_shell_command(
            command='git status',
            justification='check working tree',
            agent_name='agent')

    assert result.startswith('AUTO-APPROVED'), f"expected AUTO-APPROVED, got: {result!r}"


def test_sync_mutating_stash_never_auto_approves():
    """The primary fix: bare mutating stash is structurally unsafe → manual review even with a benign justification."""
    base = tempfile.mkdtemp()
    om = _make_om(base)
    om.request_user_approval = MagicMock(return_value=(False, 'no'))

    result = om.execute_shell_command(
        command='git stash',
        justification='save my work',
        agent_name='agent')

    om.request_user_approval.assert_called_once()
    assert result.startswith('REJECTED'), f"expected manual reject, got: {result!r}"


# ─────────────────────────────────────────────────────────────────────────────
# BUG_0667 — verbatim ticket repro (cmd.exe single-& chain) reaches manual review
# ─────────────────────────────────────────────────────────────────────────────

# The exact command reported on the ticket. `cd /d`, the `2>nul` null-device redirect,
# and the standalone `&` sequential separator are cmd.exe-only syntax, and the Windows
# single-ampersand chain split (shell._windows_single_ampersand_positions) only runs
# when ON_WINDOWS is genuinely True — so this test is gated on win32 rather than
# monkeypatched, mirroring the plan §9 mandate.
_TICKET_REPRO_CMD = (
    r'cd /d N:\work\WD\AgentCascade && git stash --keep-index -u 2>nul '
    r'& echo (done) & git stash list'
)
_TICKET_REFUSAL = 'No — cancel; do not stash. Just use git diff HEAD instead.'


@pytest.mark.skipif(sys.platform != 'win32', reason='cmd.exe syntax: cd /d, 2>nul, standalone &')
def test_windows_ticket_repro_full_command_reaches_manual_review():
    """The verbatim ticket command + its refusal justification must NOT auto-approve.

    Locks the exact reported shape end-to-end — not just a classifier-level False.
    The cmd.exe chain contains a mutating `git stash --keep-index -u` segment, so the
    structural classifier is already False (the single-& split exposes that segment);
    the negated justification is a second independent guard. Either way the command
    must reach manual review: request_user_approval fires and the result is never
    AUTO-APPROVED. A future refactor of the Windows chain split that made this string
    auto-approvable busts this test.
    """
    base = tempfile.mkdtemp()
    om = _make_om(base)
    om.request_user_approval = MagicMock(return_value=(True, 'ok'))

    with _patch_popen():
        result = om.execute_shell_command(
            command=_TICKET_REPRO_CMD,
            justification=_TICKET_REFUSAL,
            agent_name='agent')

    om.request_user_approval.assert_called_once()
    assert not result.startswith('AUTO-APPROVED'), f"expected manual path, got: {result!r}"
    # Demotion reason must surface so the caller sees why the read-only-looking tail prompted.
    approval_call = om.request_user_approval.call_args
    desc = approval_call.kwargs.get('description', '') or (
        approval_call.args[4] if len(approval_call.args) > 4 else '')
    assert 'Denied auto-approval' in desc, f"demotion reason missing from prompt: {desc!r}"



# ─────────────────────────────────────────────────────────────────────────────
# Fix 2 restricted/system-agent fail-closed (no deadlock)
# ─────────────────────────────────────────────────────────────────────────────

def test_sync_restricted_agent_negated_fails_closed():
    """A system-invoked agent + a negated justification must fail CLOSED, never prompt.

    The negation demotion sits BEFORE the restricted gate: is_safe drops to False, the
    agent's own `not is_safe` reject fires → RESTRICTED_OUTSIDE_MSG, request_user_approval
    is never consulted (which would deadlock the system agent).
    """
    base = tempfile.mkdtemp()
    om = _make_om(base, restricted=True)
    om.request_user_approval = MagicMock(
        side_effect=AssertionError('request_user_approval must NOT be called for restricted agents'))

    # git status is strict-safe, so it reaches the is_safe demotion + restricted reject.
    result = om.execute_shell_command(
        command='git status',
        justification='No — do not run this',
        agent_name='agent')

    assert result == RESTRICTED_OUTSIDE_MSG, f"expected fail-closed, got: {result!r}"


# ─────────────────────────────────────────────────────────────────────────────
# Fix 2 async integration — ShellCmd._launch_async
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def shell_cmd_tool():
    from agent_cascade.tools.custom.shell_cmd import ShellCmd
    return ShellCmd()


def _async_pool(request_user_approval_return):
    """A MagicMock pool wired for the async path (operation_manager falls back to strict bool)."""
    pool = MagicMock()
    pool.llm_cfg = {}
    tracker = MagicMock()
    tracker.launch.return_value = (1, 99999, None, True, 0)
    pool._async_shell_tracker = tracker
    pool.operation_manager.request_user_approval = MagicMock(return_value=request_user_approval_return)
    return pool


def test_async_negated_justification_reaches_manual_review(shell_cmd_tool):
    """Async mirrors sync: a negated justification on a safe command calls request_user_approval, not launch."""
    pool = _async_pool((False, 'nope'))
    shell_cmd_tool.agent_pool = pool
    shell_cmd_tool.agent_name = 'test_agent'

    result = shell_cmd_tool.call(
        '{"command": "git status", "execution_mode": "async", "justification": "No — do not run this"}')

    pool.operation_manager.request_user_approval.assert_called_once()
    # Reject the approval → never launched, and never AUTO-APPROVED.
    pool._async_shell_tracker.launch.assert_not_called()
    assert 'AUTO-APPROVED' not in result, f"expected manual path, got: {result!r}"


def test_async_benign_justification_still_auto_approves(shell_cmd_tool):
    """Async regression: a benign justification auto-approves (AUTO-APPROVED), no prompt."""
    pool = _async_pool((True, 'ok'))
    shell_cmd_tool.agent_pool = pool
    shell_cmd_tool.agent_name = 'test_agent'

    result = shell_cmd_tool.call(
        '{"command": "git status", "execution_mode": "async", "justification": "check working tree"}')

    assert 'AUTO-APPROVED' in result, f"expected AUTO-APPROVED, got: {result!r}"
    pool.operation_manager.request_user_approval.assert_not_called()


def test_async_restricted_agent_negated_fails_closed(shell_cmd_tool):
    """Async fail-closed: restricted agent + negated justification → RESTRICTED_OUTSIDE_MSG, no prompt."""
    pool = MagicMock()
    pool.llm_cfg = {}
    # instances with real restricted flag so _is_restricted returns True (not the MagicMock-attr trap).
    pool.instances = {'test_agent': _make_instance(True)}
    pool._async_shell_tracker = MagicMock()
    pool.operation_manager.request_user_approval = MagicMock(
        side_effect=AssertionError('request_user_approval must NOT be called for restricted agents'))
    shell_cmd_tool.agent_pool = pool
    shell_cmd_tool.agent_name = 'test_agent'

    result = shell_cmd_tool.call(
        '{"command": "git status", "execution_mode": "async", "justification": "No — do not run this"}')

    assert result == RESTRICTED_OUTSIDE_MSG, f"expected fail-closed, got: {result!r}"


def test_help_reflects_stash_readonly_subaction():
    """Help must not drift: it names the stash read-only-only rule (BUG_0667)."""
    # The help text is the tool's user-facing interface; assert the mapping
    # (stash -> read-only sub-actions only), not its full wording.
    help_text = ShellMixin._format_help()
    assert 'stash' in help_text and 'list/show' in help_text, help_text
