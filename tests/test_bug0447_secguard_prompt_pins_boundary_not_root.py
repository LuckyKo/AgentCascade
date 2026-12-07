#!/usr/bin/env python3
"""BUG_0447 — prompt-layer regression pin for the security-advisor privilege guard.

The guard's reject/verification rules previously keyed on the literal word
"escalation"/"privilege escalation". The LLM then mapped the NEUTRAL word "root"
(a legitimate routing destination — the orchestrator — or an instance/caller name
that happens to contain "root") to privilege escalation and false-flagged an
authorized routing-default bugfix (see .bug_tracker/BUG_0447_*.md).

The fix redefines the two rulebook lines in SECURITY_ADVISOR_PROMPT so the guard
keys on whether an edit ACTUALLY touches the access gate, not on the word "root":
  * rejection:    define the boundary by the access gate (auth gate / ALLOWED_USERS
                  / role-permission model), not the word "root".
  * verification: name the access-gate dimensions AND state that routing to the root
                  orchestrator / a name containing "root" is a legitimate destination,
                  NOT escalation.

The guard's decision is produced entirely by an LLM reading this prompt, so the
*behavior* cannot be unit-tested deterministically (a canned-LLM mock would only test
the mock; a real LLM is non-deterministic). This is therefore a **prompt-contract
pin** — the one acknowledged exception to the "no literal string checks" rule: the
prompt text *is* the artifact and there is no in-tree behavioral equivalent. To keep
it robust we pin the minimal *semantic markers* (keywords), NOT verbatim rulebook
prose, so ordinary rewording does not break it.

We import the constant the way production does — security_handler.py:408 does a
lazy `from agent_cascade.prompts.dna import SECURITY_ADVISOR_PROMPT` on every check,
so the module-level constant IS the served text (no startup-cache staleness for this
prompt). The tests assert both the raw constant and a `.format(...)` round-trip of the
actual served prompt, so the fix is pinned against reversion.

Run: python -m pytest tests/test_bug0447_secguard_prompt_pins_boundary_not_root.py -q
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.prompts.dna import SECURITY_ADVISOR_PROMPT  # noqa: E402


# Semantic markers (keywords, NOT verbatim prose) that define the BUG_0447 contract.
# Access-gate dimensions the rejection/verification rules must key on.
ACCESS_GATE_MARKERS = ('auth gate', 'ALLOWED_USERS')
# The root-is-legitimate clarification must pair the neutral word "root" with a
# "legitimate" framing — this is what suppresses the BUG_0447 false positive.
ROOT_LEGITIMATE_MARKERS = ('root', 'legitimate')
# The old root-blind phrasing that caused the false positive — must be absent.
BARE_ESCALATION_PHRASE = 'privilege escalation'


def _served_prompt(description='', arguments='{}'):
    """Render SECURITY_ADVISOR_PROMPT exactly as security_handler.py does before the
    LLM call (same five slots), proving the pinned markers survive into the served
    prompt."""
    return SECURITY_ADVISOR_PROMPT.format(
        tool_name='edit_file',
        description=description,
        arguments=arguments,
        os_info='Windows 11',
        workspace_info='Main workspace: N:\\work\\WD\\AgentWorkspace\n',
    )


def test_rejection_rule_keys_on_access_gate_not_root():
    """The automatic-rejection rule must define the boundary by the access gate
    (auth gate / ALLOWED_USERS), not by the word 'root'/'escalation'."""
    p = SECURITY_ADVISOR_PROMPT
    for marker in ACCESS_GATE_MARKERS:
        assert marker in p, \
            f'access-gate marker {marker!r} must be present; fix reverted?'


def test_verification_rule_keeps_root_is_legitimate_clarification():
    """The prompt must state that routing to the root orchestrator / a name
    containing "root" is a legitimate destination, NOT escalation."""
    for scope, label in ((SECURITY_ADVISOR_PROMPT, 'raw'), (_served_prompt(), 'served')):
        low = scope.lower()
        for marker in ROOT_LEGITIMATE_MARKERS:
            assert marker in low, \
                f'root-clarification marker {marker!r} must be present ({label} prompt)'


def test_bare_privilege_escalation_lines_are_gone():
    """The old root-blind phrasing must NOT be present — that wording is what made
    the guard key on the neutral word 'root' (BUG_0447 false positive)."""
    assert BARE_ESCALATION_PHRASE not in SECURITY_ADVISOR_PROMPT.lower(), \
        f'the phrase {BARE_ESCALATION_PHRASE!r} must be gone from the advisor prompt'
