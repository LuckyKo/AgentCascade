"""Regression tests for SecurityAdvisorHandler._parse_verdict (BUG_0739 JSON-only).

The security advisor returns ``{"verdict": "approve"|"deny",
"justification": ...}``. ``_parse_verdict`` maps approve -> (True, False),
deny -> (False, True), and anything else (unknown verdict value, unparseable
output) -> ambiguous (False, False), which callers treat as no-cache /
never auto-applied. The justification is returned verbatim from the JSON
field (original case preserved — no upper-casing, no marker/prefix
stripping).

``_parse_verdict`` uses only a local logger import — no instance state — so
we build a bare instance with ``SecurityAdvisorHandler.__new__``.
"""

from agent_cascade.security_handler import SecurityAdvisorHandler


def _handler() -> SecurityAdvisorHandler:
    """A bare handler exposing only what ``_parse_verdict`` needs (no __init__)."""
    return SecurityAdvisorHandler.__new__(SecurityAdvisorHandler)


def test_deny_justification_case_preserved():
    h = _handler()
    text = '{"verdict": "deny", "justification": "This operation modifies system files in-place"}'
    is_yes, is_no, justification = h._parse_verdict(text)
    assert is_no is True
    assert is_yes is False
    assert justification == 'This operation modifies system files in-place'


def test_approve_justification_case_preserved():
    h = _handler()
    text = '{"verdict": "approve", "justification": "Looks safe to proceed"}'
    is_yes, is_no, justification = h._parse_verdict(text)
    assert is_yes is True
    assert is_no is False
    assert justification == 'Looks safe to proceed'


def test_fenced_json_block_parsed():
    h = _handler()
    text = '```json\n{"verdict": "deny", "justification": "Deletes critical files"}\n```'
    is_yes, is_no, justification = h._parse_verdict(text)
    assert is_no is True
    assert is_yes is False
    assert justification == 'Deletes critical files'


def test_verdict_value_case_insensitive():
    h = _handler()
    text = '{"verdict": "DENY", "justification": "some reason"}'
    is_yes, is_no, justification = h._parse_verdict(text)
    assert is_no is True
    assert is_yes is False
    assert justification == 'some reason'


def test_justification_verbatim_no_prefix_strip():
    # The JSON justification field is authoritative; a literal "Reason:"
    # inside it is part of the reason, not a marker prefix to strip.
    h = _handler()
    text = '{"verdict": "deny", "justification": "Reason: unsafe rm -rf"}'
    is_yes, is_no, justification = h._parse_verdict(text)
    assert is_no is True
    assert justification == 'Reason: unsafe rm -rf'


def test_justification_verbatim_no_end_token_strip():
    h = _handler()
    text = '{"verdict": "approve", "justification": "Safe operation."}'
    is_yes, is_no, justification = h._parse_verdict(text)
    assert is_yes is True
    assert is_no is False
    assert justification == 'Safe operation.'


def test_unknown_verdict_is_ambiguous():
    h = _handler()
    text = '{"verdict": "maybe", "justification": "not sure"}'
    assert h._parse_verdict(text) == (False, False, 'not sure')


def test_marker_output_is_ambiguous():
    # Retired wire format: [YES]/[NO] markers are no longer parsed.
    h = _handler()
    assert h._parse_verdict('[YES] Reason: Safe operation. [END]') == (False, False, '')


def test_unparseable_output_is_ambiguous():
    h = _handler()
    assert h._parse_verdict('prose only, no JSON') == (False, False, '')
    assert h._parse_verdict('') == (False, False, '')


# ── Early-break predicate (collection loop) ─────────────────────────────────

def test_signals_completion_on_json_verdict():
    h = _handler()
    turn_output = [{'role': 'assistant',
                    'content': '{"verdict": "approve", "justification": "Safe operation."}'}]
    assert h._signals_completion(turn_output, False) is True


def test_signals_completion_ignores_streaming_ticks():
    """Streaming yields carry UNCOMMITTED partial text; breaking there would
    lose the verdict (run() commits only in Phase 4)."""
    h = _handler()
    partial = [{'role': 'assistant',
                'content': '{"verdict": "approve", "justification": "Safe."}'}]
    assert h._signals_completion(partial, True) is False


def test_signals_completion_not_tripped_by_tool_payload():
    """A tool-result payload containing a prior JSON verdict must NOT break
    the loop — only assistant-authored text may trip it."""
    h = _handler()
    turn_output = [{'role': 'function',
                    'content': '{"verdict": "approve", "justification": "old check"}'}]
    assert h._signals_completion(turn_output, False) is False


def test_signals_completion_false_without_verdict():
    h = _handler()
    turn_output = [{'role': 'assistant', 'content': 'Still reviewing the command...'}]
    assert h._signals_completion(turn_output, False) is False


def test_signals_completion_verdict_case_insensitive():
    h = _handler()
    turn_output = [{'role': 'assistant',
                    'content': '{"VERDICT": "DENY", "justification": "risky."}'}]
    assert h._signals_completion(turn_output, False) is True


def test_signals_completion_prose_verdict_does_not_fire():
    """The word 'verdict' in reasoning prose (no JSON object) must not break."""
    h = _handler()
    turn_output = [{'role': 'assistant',
                    'content': 'My verdict: probably safe, checking the file first.'}]
    assert h._signals_completion(turn_output, False) is False


def test_signals_completion_ignores_tool_result_log_echo():
    """A FUNCTION payload holding a complete JSON verdict line must NOT break
    the loop (advisor reads the supervisor JSONL log). The assistant verdict
    itself still trips it, in the same payload."""
    h = _handler()
    log_echo = [{'role': 'function',
                 'content': '{"role": "assistant", "content": "{\\"verdict\\": \\"approve\\", \\"justification\\": \\"Safe operation.\\"}"}'}]
    assert h._signals_completion(log_echo, False) is False

    both = [
        {'role': 'function', 'content': '{"verdict": "approve", "justification": "old check"}'},
        {'role': 'assistant', 'content': '{"verdict": "deny", "justification": "deletes a critical file"}'},
    ]
    assert h._signals_completion(both, False) is True


def test_signals_completion_quoted_template_does_not_fire():
    """An intermediate reasoning turn quoting the prompt's JSON template
    (placeholder justification) must NOT break the loop as an approval."""
    h = _handler()
    quoted = [{'role': 'assistant',
               'content': 'The contract asks for:\n```json\n{"verdict": "approve", "justification": "..."}\n```\nChecking the file first.'}]
    assert h._signals_completion(quoted, False) is False


def test_signals_completion_prose_then_final_block_fires():
    """Analysis before the final JSON block is allowed (FINAL-ANSWER contract):
    the last fenced block with a real justification trips the break."""
    h = _handler()
    final = [{'role': 'assistant',
              'content': 'Reasoning: scoped, reversible, in-workspace.\n```json\n'
                         '{"verdict": "approve", "justification": "Scoped edit inside the workspace."}\n```'}]
    assert h._signals_completion(final, False) is True
