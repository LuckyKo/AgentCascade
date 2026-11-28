#!/usr/bin/env python3
"""BUG_0447 — prompt-layer regression pin for the security-advisor privilege guard.

The guard's reject/verification rules previously keyed on the literal word
"escalation"/"privilege escalation". The LLM then mapped the NEUTRAL word "root"
(a legitimate routing destination — the orchestrator — or an instance/caller name
that happens to contain "root") to privilege escalation and false-flagged an
authorized routing-default bugfix (see .bug_tracker/BUG_0447_*.md).

The fix redefines the two rulebook lines in SECURITY_ADVISOR_PROMPT so the guard
keys on whether an edit ACTUALLY touches the access gate, not on the word "root":
  * rejection:      "Privilege-boundary crossing: modifying or disabling the auth
                     gate, the ALLOWED_USERS allow-list, or role/permission checks."
  * verification:   "Detect privilege-boundary crossings (changes to the auth gate
                     / ALLOWED_USERS / role-permission model). Routing to the root
                     orchestrator, or an instance/caller name containing 'root', is
                     a legitimate destination, NOT escalation."

The guard's decision is produced entirely by an LLM reading this prompt — there is
no in-tree heuristic that turns text into [YES]/[NO], so the *behavior* cannot be
unit-tested deterministically (a canned-LLM mock would only test the mock, and a
real LLM is non-deterministic). What we CAN pin deterministically is that the
advisor is GIVEN the correct definitions and the explicit root-is-legitimate
clarification, and is NOT given the old root-blind phrasing. This is the same
prompt-pin approach as tests/test_edit_file_di_advisory_span.py (BUG_0394).

We import the constant the way production does — security_handler.py:408 does a
lazy `from agent_cascade.prompts.dna import SECURITY_ADVISOR_PROMPT` on every
check, so the module-level constant IS the served text (no startup-cache staleness
for this prompt). The tests assert both the raw constant and a `.format(...)`
round-trip of the actual served prompt, so the fix is pinned against reversion.

Run: python -m pytest tests/test_bug0447_secguard_prompt_pins_boundary_not_root.py \
       -q -p no:cacheprovider -o addopts=""
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.prompts.dna import SECURITY_ADVISOR_PROMPT  # noqa: E402


# ── New (fixed) rulebook lines, quoted from dna.py SECURITY_ADVISOR_PROMPT ──

# Rejection rule: defines the boundary by the ACCESS GATE, not the word "root".
REJECTION_BOUNDARY_DEF = (
    '- Privilege-boundary crossing: modifying or disabling the auth gate, '
    'the ALLOWED_USERS allow-list, or role/permission checks.\n'
)
# Verification rule: names the access-gate dimensions AND the root-is-legitimate
# clarification that suppresses the BUG_0447 false positive. Both live on ONE line,
# so this fragment intentionally stops at "model)." (no newline) and the root
# clarification below is the tail of that same line.
VERIFICATION_BOUNDARY_DEF = (
    '- Detect privilege-boundary crossings (changes to the auth gate / '
    'ALLOWED_USERS / role-permission model).'
)
ROOT_ROUTING_CLARIFICATION = (
    'Routing to the root orchestrator, or an instance/caller name containing '
    '"root", is a legitimate destination, NOT escalation.'
)

# ── Old (buggy) rulebook lines that must be gone ──

OLD_REJECTION_LINE = '- Privilege escalation.\n'
OLD_VERIFICATION_LINE = '- Detect privilege escalation.\n'


def _served_prompt(description='', arguments='{}'):
    """Render SECURITY_ADVISOR_PROMPT exactly as security_handler.py does before the
    LLM call (same five slots), proving the pinned text survives into the served prompt."""
    return SECURITY_ADVISOR_PROMPT.format(
        tool_name='edit_file',
        description=description,
        arguments=arguments,
        os_info='Windows 11',
        workspace_info='Main workspace: N:\\work\\WD\\AgentWorkspace\n',
    )


def test_rejection_rule_defines_boundary_by_access_gate():
    """The automatic-rejection rule must define privilege-boundary crossing by the
    access gate (auth gate / ALLOWED_USERS / role-permission), NOT by the word
    'root'/'escalation'."""
    assert REJECTION_BOUNDARY_DEF in SECURITY_ADVISOR_PROMPT, (
        'automatic-rejection rule must define privilege-boundary crossing by the '
        'access gate (auth gate / ALLOWED_USERS / role-permission); fix reverted?')
    assert _served_prompt().find(REJECTION_BOUNDARY_DEF) != -1, \
        'rejection definition must survive .format() into the served prompt'


def test_verification_rule_detects_boundary_and_keeps_root_clarification():
    """The verification rule must name the access-gate dimensions and carry the
    root-is-legitimate clarification that suppresses the false positive."""
    assert VERIFICATION_BOUNDARY_DEF in SECURITY_ADVISOR_PROMPT, (
        'verification rule must detect privilege-boundary crossings by the access '
        'gate (auth gate / ALLOWED_USERS / role-permission model); fix reverted?')
    assert ROOT_ROUTING_CLARIFICATION in SECURITY_ADVISOR_PROMPT, (
        'verification rule must state that routing to the root orchestrator / an '
        'instance or caller name containing "root" is a legitimate destination, '
        'NOT escalation')
    served = _served_prompt()
    assert VERIFICATION_BOUNDARY_DEF in served, \
        'verification definition must survive .format() into the served prompt'
    assert ROOT_ROUTING_CLARIFICATION in served, \
        'root-is-legitimate clarification must survive .format() into the served prompt'


def test_bare_privilege_escalation_lines_are_gone():
    """The old root-blind phrasing must NOT be present — that wording is what made
    the guard key on the neutral word 'root' (BUG_0447 false positive)."""
    assert OLD_REJECTION_LINE not in SECURITY_ADVISOR_PROMPT, (
        f'old rejection line {OLD_REJECTION_LINE!r} must be removed (replaced by the '
        'access-gate definition); reversion detected')
    assert OLD_VERIFICATION_LINE not in SECURITY_ADVISOR_PROMPT, (
        f'old verification line {OLD_VERIFICATION_LINE!r} must be removed (replaced '
        'by the access-gate definition + root clarification); reversion detected')
    # Stronger guard: the two-word phrase "privilege escalation" must not appear
    # anywhere in the advisor prompt (it only ever caused the word-match FP).
    assert 'privilege escalation' not in SECURITY_ADVISOR_PROMPT.lower(), \
        'the phrase "privilege escalation" must be gone from the advisor prompt'
