#!/usr/bin/env python3
"""BUG_0591 — auto-approve safe read-only `powershell -Command` pipelines.

Tests the real decision path: the public predicate
``OperationManager._is_safe_readonly_shell_command`` (which delegates through
``_classify_shell_command`` -> ``_is_structurally_safe_shell_command``). The
private ``ShellMixin._classify_powershell_command`` is exercised directly only to
prove each of the three gate rules rejects on its own, not via a global guard.
"""

from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager.shell import ShellMixin


def test_powershell_auto_approved():
    """Single read-only `powershell/pwsh -Command` pipelines must be auto-approved."""
    safe = [
        # The user's exact example from the ticket.
        "powershell -Command \"Get-ChildItem 'N:\\x' -Recurse | Select-Object Name,Length\"",
        # pwsh alias works.
        'pwsh -Command "Get-Content C:\\x"',
        # Extended read-only cmdlets (filters, transforms, info, paths, networking).
        "powershell -Command \"Get-Process | Where-Object ProcessName -eq 'explorer' | Select-Object Name,Id\"",
        "powershell -Command \"Get-ChildItem C:/Windows -Filter win.ini | Get-FileHash -Algorithm SHA256 | Select-Object Hash\"",
        "powershell -Command \"Get-ChildItem C:/Windows -Filter win.ini | Get-Acl | Select-Object Owner\"",
        "powershell -Command \"Get-ChildItem C:/Windows -Filter win.ini | Select-Object Name,Length | ConvertTo-Json\"",
        "powershell -Command \"Get-ChildItem C:/Windows -Filter win.ini | Select-Object Name | ConvertTo-Csv -NoTypeInformation\"",
        "powershell -Command \"Get-ChildItem C:/Windows -Filter win.ini | Select-Object Name | Out-String\"",
        "powershell -Command \"Get-Date -Format yyyy-MM-dd\"",
        "powershell -NoProfile -Command \"Get-NetTCPConnection -State Listen | Select-Object LocalPort\"",
        "powershell -Command \"Get-NetAdapter | Select-Object Name,Status\"",
        "powershell -Command \"Get-Process | Group-Object ProcessName | Sort-Object Count -Descending | Select-Object -First 5 Name,Count\"",
        "powershell -Command \"Get-Process | Measure-Object WorkingSet64 -Sum\"",
        "powershell -Command \"Get-ChildItem C:/Windows | Get-Unique | Select-Object -First 1 Name\"",
        "powershell -Command \"Join-Path C:/Windows win.ini\"",
        "powershell -Command \"Split-Path C:/Windows/win.ini -Parent\"",
        "powershell -Command \"Resolve-Path C:/Windows/win.ini\"",
        "powershell -Command \"Get-ItemPropertyValue -Path HKCU:/Software -Name Foo\"",
    ]
    print('\n=== BUG_0591: auto-approved (should all be True) ===')
    failed = []
    for cmd in safe:
        result = OperationManager._is_safe_readonly_shell_command(cmd)
        status = '✓' if result else '✗ FAILED (should have been auto-approved)'
        print(f'  {status} | {cmd}')
        if not result:
            failed.append(cmd)
    assert not failed, f'{len(failed)} read-only PowerShell pipelines were rejected: {failed}'


def test_powershell_rejected():
    """Anything that is not a provably read-only pipeline must require approval."""
    unsafe = [
        # Rule 3 — a write cmdlet in the pipeline (not in the allow-list).
        "powershell -Command \"Get-ChildItem 'N:\\x' | Remove-Item\"",
        # Rule 1 — statement chaining via ';'.
        'powershell -Command "Get-ChildItem; Remove-Item x"',
        # Rule 2 — script block ('&' call operator + braces).
        'powershell -Command "& { Remove-Item x }"',
        # Rule 2 — subexpression.
        'powershell -Command "$(Get-Date)"',
        # Rule 3 bypass-pin — iex not in allow-list (no denied chars at all).
        "powershell -Command \"iex 'malicious'\"",
        # Rule 3 bypass-pin — destructive aliases `del` / `ni` (not in allow-list).
        'powershell -Command "del C:\\x"',
        'powershell -Command "ni C:\\x"',
        # Rule 2 bypass-pin — type accelerator + method call ([ ] ( )).
        "powershell -Command \"[System.IO.File]::WriteAllText('c:\\x','y')\"",
        # Rule 2 — script block with a pipeline variable (no '&' call operator, so
        # this reaches classify and is rejected purely on '$'/'{'/'}').
        "powershell -Command \"Get-Process | Where-Object { $_.Name -eq 'x' }\"",
        # cmd wrapper still rejected (not powershell).
        'cmd /c dir',
        # bare `powershell` (no -Command) is not a classified pipeline.
        'powershell',
        # Trailing content AFTER the closing quote must break the wrapper match.
        'powershell -Command "Get-ChildItem C:\\x" ; Remove-Item C:\\y',
        # Review Finding 1 — shell metacharacter hiding in a "flag" token parses
        # in cmd.exe as `powershell -No | del …` (destructive pipe stage).
        'powershell -No|del -Command "Get-ChildItem C:\\x"',
        # Review Finding 2 — file-write redirection inside the quoted program.
        'powershell -Command "Get-ChildItem C:\\x > out.txt"',
        # Review follow-up — embedded double quote or a single-quoted wrapper: cmd.exe
        # re-parses the `|` as a REAL cmd pipe, so a later same-named cwd/PATH
        # executable (e.g. get-content.bat) would run without approval.
        'powershell -Command "Get-ChildItem C:/x " | get-content "',
        "powershell -Command 'Get-ChildItem C:/x | get-content '",
        # Review follow-up — control chars / line breaks: Python's split() treats CR/VT
        # as whitespace, so a denied cmdlet could hide after one.
        'powershell -Command "Get-ChildItem C:/x' + chr(13) + 'Remove-Item C:/y"',
        'powershell -NoProfile' + chr(10) + '-Command "Get-ChildItem"',
        'powershell -Command "Get-ChildItem' + chr(11) + 'Remove-Item C:/x"',
        'powershell -Command "Get-ChildItem' + chr(0x85) + 'Remove-Item C:/x"',
        # Review follow-up — cmd.exe expansion/escape characters inside the program.
        'powershell -Command "Get-ChildItem %PATH%"',
        'powershell -Command "Get-ChildItem ^x"',
        'powershell -Command "Get-ChildItem !x"',
        # Review follow-up — empty program / empty pipeline stages (`|`, `||`).
        'powershell -Command ""',
        'powershell -Command "Get-ChildItem |"',
        'powershell -Command "| Get-ChildItem"',
        'powershell -Command "Get-ChildItem || Get-Process"',
        'powershell -Command "Get-ChildItem | | Get-Process"',
    ]
    print('\n=== BUG_0591: rejected (should all be False) ===')
    failed = []
    for cmd in unsafe:
        result = OperationManager._is_safe_readonly_shell_command(cmd)
        status = '✓' if not result else '✗ FAILED (should have been rejected)'
        print(f'  {status} | {cmd}')
        if result:
            failed.append(cmd)
    assert not failed, f'{len(failed)} unsafe PowerShell commands were auto-approved: {failed}'


def test_classify_powershell_rules_are_independent():
    """Prove each gate rule rejects on its own, via the private classifier.

    The public predicate reaches some rejections through the global '$('/backtick/'&'
    guards in _is_structurally_safe_shell_command before the PowerShell classifier
    runs. These direct calls lock each of the three rules independently so a future
    change to a global guard cannot silently weaken the PowerShell gate.
    """
    cases = [
        # Rule 1 only: ';' chaining, no denied characters, read-only-looking head.
        ('powershell -Command "Get-ChildItem; Get-Process"', 'rule1-semicolon'),
        ('powershell -Command "Get-ChildItem & Get-Process"', 'rule1-ampersand'),
        # Rule 2 only: characters, both stage heads are read-only cmdlets.
        ('powershell -Command "Get-Process | Where-Object { $_.Name }"', 'rule2-chars'),
        ('powershell -Command "Get-ChildItem [System.IO.File]"', 'rule2-brackets'),
        # Review Finding 2 — '>' denied at the classifier layer. (The public strict
        # bool already rejects it via the redirect-target check, so this pins the fix
        # at the layer where the write actually slipped through.)
        ('powershell -Command "Get-ChildItem x > out.txt"', 'rule2-redirect'),
        # Review Finding 1 — metacharacter inside a flag token breaks the wrapper
        # match (tightened flags group), so the destructive `| del` is never parsed.
        ('powershell -No|del -Command "Get-ChildItem"', 'flags-region-pipe'),
        # Rule 3 only: write cmdlet / alias, no ';'/'&' and no denied characters.
        ('powershell -Command "Get-ChildItem | Remove-Item"', 'rule3-write-cmdlet'),
        ('powershell -Command "del C:\\x"', 'rule3-alias'),
        ('pwsh -c "iex x"', 'rule3-alias-pwsh-c'),
        # Wrapper shape must match: unquoted program, bare primary, trailing text.
        ('powershell -Command Get-ChildItem', 'shape-unquoted'),
        ('powershell', 'shape-bare'),
        ('powershell -Command "Get-ChildItem" ; rm x', 'shape-trailing'),
        ('cmd /c dir', 'shape-cmd'),
        # Review follow-up — cmd.exe quote/expansion/control-char hardenings.
        ('powershell -Command "Get-ChildItem C:/x " | get-content "', 'shape-embedded-quote'),
        ("powershell -Command 'Get-ChildItem C:/x | get-content '", 'shape-single-quote'),
        ('powershell -Command "Get-ChildItem C:/x' + chr(13) + 'Remove-Item C:/y"', 'shape-control-char'),
        ('powershell -Command "Get-ChildItem %PATH%"', 'shape-percent'),
        ('powershell -Command "Get-ChildItem | | Get-Process"', 'shape-empty-stage'),
    ]
    print('\n=== BUG_0591: classifier rules independent (should all be False) ===')
    failed = []
    for cmd, reason in cases:
        result = ShellMixin._classify_powershell_command(cmd)
        status = '✓' if not result else '✗ FAILED'
        print(f'  {status} [{reason}] | {cmd}')
        if result:
            failed.append((reason, cmd))
    assert not failed, f'{len(failed)} classifier cases wrongly passed: {failed}'

    # Positive controls for the classifier: the read-only pipeline shape is True.
    positive = [
        'powershell -Command "Get-Process"',
        "pwsh -NoProfile -Command \"Get-Service | Format-Table\"",
        "powershell -Command \"Get-Process | Where-Object ProcessName -eq 'explorer'\"",
    ]
    wrong = [c for c in positive if not ShellMixin._classify_powershell_command(c)]
    assert not wrong, f'classifier wrongly rejected read-only pipelines: {wrong}'


def test_help_lists_powershell_cmdlets():
    """__help must document every auto-approved PowerShell cmdlet."""
    help_text = ShellMixin._format_help()
    missing = [c for c in sorted(ShellMixin._SAFE_POWERSHELL_CMDLETS) if c not in help_text]
    assert not missing, f'PowerShell cmdlets missing from __help: {missing}'
    assert 'double quotes only' in help_text
