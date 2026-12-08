"""BUG_0525: security-relevant signals must survive /compress.

Two layers:
1. Unit-test ``extract_security_notes`` (deterministic, no LLM).
2. Prompt-contract test: ``COMPRESSION_PROMPT`` contains the security rule
   (rule 5) and the first line is unchanged (pinned by e2e tests).
"""
from agent_cascade.compression.helpers import extract_security_notes
from agent_cascade.llm.schema import Message, USER, FUNCTION, ASSISTANT
from agent_cascade.prompts.dna import COMPRESSION_PROMPT


# ── extract_security_notes ────────────────────────────────────────────────


def test_security_notes_extracts_rejected():
    msgs = [
        Message(role=ASSISTANT, content='I will propose a skill.'),
        Message(role=FUNCTION, content='REJECTED: skill name already exists'),
        Message(role=USER, content='ok'),
    ]
    out = extract_security_notes(msgs)
    assert 'REJECTED' in out
    assert 'SECURITY NOTES' in out


def test_security_notes_extracts_system_warning():
    msgs = [
        Message(role=USER, content='[SYSTEM WARNING] Context window at 93.1% capacity.'),
    ]
    out = extract_security_notes(msgs)
    assert '[SYSTEM WARNING]' in out
    assert '93.1%' in out


def test_security_notes_empty_when_no_markers():
    msgs = [
        Message(role=ASSISTANT, content='All good, no issues.'),
        Message(role=USER, content='Thanks.'),
    ]
    out = extract_security_notes(msgs)
    assert out == ''


def test_security_notes_multiple_markers():
    msgs = [
        Message(role=FUNCTION, content='DENIED: insufficient permissions'),
        Message(role=USER, content='[SYSTEM NOTIFICATIONS]\n[SYSTEM WARNING] disk low'),
    ]
    out = extract_security_notes(msgs)
    assert 'DENIED' in out
    assert '[SYSTEM WARNING]' in out


def test_security_notes_case_insensitive():
    """Markers are matched case-insensitively (upper-cased comparison)."""
    msgs = [
        Message(role=FUNCTION, content='rejected: bad input'),
    ]
    out = extract_security_notes(msgs)
    assert 'rejected' in out.lower()


# ── COMPRESSION_PROMPT contract ───────────────────────────────────────────


def test_compression_prompt_first_line_unchanged():
    """The first line is substring-pinned by test_streaming_fullstack_e2e.py.
    If it changes, the e2e mock routing breaks."""
    assert COMPRESSION_PROMPT.startswith(
        'Summarize the following conversation history.'
    )


def test_compression_prompt_contains_security_rule():
    """BUG_0525: rule 5 must be present in the prompt."""
    assert 'Security-relevant signals MUST be carried verbatim' in COMPRESSION_PROMPT
    assert 'REJECTED' in COMPRESSION_PROMPT
    assert '[SYSTEM WARNING]' in COMPRESSION_PROMPT
    assert 'SECURITY NOTES' in COMPRESSION_PROMPT


def test_compression_prompt_rules_numbered_1_to_5():
    for n in range(1, 6):
        assert f'{n}. ' in COMPRESSION_PROMPT, f'Rule {n} missing'
