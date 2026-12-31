"""BUG_0658: Windows cmd.exe single-`&` chains must auto-approve when all segments are safe.

Why: ``_is_structurally_safe_shell_command`` rejected ANY standalone ``&`` via a
POSIX-background guard (``(?<![>&])&(?!&)``). On Windows the sync/async shell runs
under cmd.exe, where a lone ``&`` is an unconditional *sequential* command
separator (not backgrounding), exactly like ``;`` is treated on POSIX. A safe
read-only chain such as::

    git stash list | findstr /R "^stash@{0}" & git stash show --name-only stash@{0}

therefore fell through to a manual approval prompt for no security reason.

The fix keeps the POSIX background rejection, and on Windows splits/validates a
lone ``&`` chain segment-by-segment (double-quote-aware per cmd.exe quoting rules,
skipping fd-duplications like ``2>&1`` and the ``&&`` operator). Restricted-agent
network detection and the conditionally-safe (curl/python) guard are updated to
recognize the lone-``&`` separator too, so no chain tail can smuggle a network or
unsafe command past the auto-approval gate.

All tests are pure classifier checks (no process spawned).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from agent_cascade.operation_manager import shell as shell_mod  # noqa: E402
from agent_cascade.operation_manager.shell import ShellMixin  # noqa: E402

REPORTED_CMD = (
    'git stash list | findstr /R "^stash@{0}" & '
    'git stash show --name-only stash@{0}'
)


@pytest.fixture
def windows_host(monkeypatch):
    """Force the Windows cmd.exe dialect for this test."""
    monkeypatch.setattr(shell_mod, 'ON_WINDOWS', True)


@pytest.fixture
def posix_host(monkeypatch):
    """Force the POSIX shell dialect for this test."""
    monkeypatch.setattr(shell_mod, 'ON_WINDOWS', False)


@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_reported_command_auto_approved_on_windows(windows_host):
    """The exact reported read-only git chain is structurally safe with no targets."""
    assert ShellMixin._classify_shell_command(REPORTED_CMD) == (True, [])
    assert ShellMixin._is_safe_readonly_shell_command(REPORTED_CMD) is True


@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_reported_command_evaluates_approved_on_windows(windows_host, tmp_path):
    """The full approval decision auto-approves the reported command (no targets)."""
    from agent_cascade.operation_manager import OperationManager

    om = OperationManager(base_dir=str(tmp_path))
    is_safe, new_files = om.evaluate_shell_command_safety(
        REPORTED_CMD, cwd=str(tmp_path), agent_name='test_agent')
    assert is_safe is True
    assert new_files == []


@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_same_command_rejected_on_posix_background(posix_host):
    """Falsification: on POSIX the same lone & is backgrounding and stays rejected."""
    assert ShellMixin._is_safe_readonly_shell_command(REPORTED_CMD) is False
    assert ShellMixin._is_safe_readonly_shell_command('echo a & echo b') is False


@pytest.mark.parametrize('cmd', [
    'echo a & echo b',
    'ls 2>nul & echo x',
    'git status & git diff --stat',
    'git log --oneline && echo --- & git status',
])
@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_safe_windows_ampersand_chains_approved(windows_host, cmd):
    assert ShellMixin._is_safe_readonly_shell_command(cmd) is True, cmd


@pytest.mark.parametrize('cmd', [
    'git status & rm -rf /',
    'git status & del x',
    'find . & sleep 1000',
    'git stash list & git stash drop',
    "echo 'a & del x'",          # cmd.exe does not quote single quotes: del x runs
    'curl https://example.com & rm -rf /',
    'git status &> status.txt',  # split leaves a redirect-only unsafe segment
])
@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_unsafe_windows_ampersand_chains_rejected(windows_host, cmd):
    assert ShellMixin._is_safe_readonly_shell_command(cmd) is False, cmd


@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_double_quoted_ampersand_is_data_not_separator(windows_host):
    """cmd.exe treats & inside double quotes as literal text (no split)."""
    assert ShellMixin._is_safe_readonly_shell_command('echo "a & del x"') is True
    assert ShellMixin._is_safe_readonly_shell_command('git log --format="%h & %s" -5') is True


@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_fd_dup_ampersand_stays_allowed(windows_host):
    """2>&1 / >&2 are fd-duplications, not chain separators."""
    for cmd in ('dir 2>&1', 'ls >&2', 'git log 2>&1 | head -5'):
        assert ShellMixin._is_safe_readonly_shell_command(cmd) is True, cmd


@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_conditional_guard_sees_single_ampersand_separator(windows_host):
    """curl/python are conditionally safe: a lone-& tail must block the shortcut."""
    assert ShellMixin._has_unquoted_chain_separator('curl x & rm -rf /') is True
    assert ShellMixin._has_unquoted_chain_separator('curl x 2>&1') is False
    assert ShellMixin._is_safe_readonly_shell_command('curl https://example.com & echo hi') is False


@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_restricted_network_detection_sees_single_ampersand_tail(windows_host):
    """SEC-06: a network primary after a Windows lone & must still be flagged."""
    assert ShellMixin._primary_is_network_capable('ls & curl http://evil/x') is True
    assert ShellMixin._primary_is_network_capable('ls & python -c "print(1)"') is True
    assert ShellMixin._primary_is_network_capable('echo "a & curl http://evil/x"') is False


@pytest.mark.blackbox_exempt('JWB: private ShellMixin._is_safe_readonly_shell_command/_classify_shell_command decision; only public consumers are shell approval/safe dispatch')
def test_help_documents_windows_single_ampersand_policy():
    help_text = ShellMixin._format_help()
    assert 'sequential cmd.exe separator' in help_text


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
