"""BUG_0719 — security-guard rejection reasons must reach the caller in full.

JSON-only (BUG_0739): ``_parse_verdict`` reads the ``justification`` field of the
advisor's single JSON block verbatim, and both reject producers (live
``_handle_verdict`` and the approval-cache writer) pass it through directly.
A multi-issue reason authored as one multi-line ``justification`` therefore
reaches the caller complete — no widening helper is needed.

- T-2: ``_parse_verdict`` returns the full justification verbatim.
- T-4 / T-5: the caller-visible boundary via the REAL ``_execute_check``
  (fake pool + fake engine) — live delivery and approval-cache replay.
"""

import pytest

# Reuse the real _execute_check harness (fake pool + fake engine) instead of rebuilding.
# The decorated fixtures (_fresh_cache autouse, guard) are imported too: pytest collects
# module-level fixture objects by name, so they apply within this module as well.
from tests.test_security_approval_cache import (
    _FakePool,
    _make_ap,
    _run,
    guard,  # noqa: F401  (pytest fixture, re-used below)
    _fresh_cache,  # noqa: F401  (autouse pytest fixture: empty cache per test)
)

# The ticket input: a multi-issue deny whose justification carries every reason line.
NO_VERDICT = (
    '{"verdict": "deny", "justification": "Two issues:\\n'
    '1. nested quoting in cmd.exe\\n'
    '2. writes outside workspace"}'
)
REASON_LINES = [
    'Two issues:',
    '1. nested quoting in cmd.exe',
    '2. writes outside workspace',
]


def test_T2_json_justification_verbatim_and_gate_unchanged():
    """The deny gate stays True and the full multi-line justification is returned
    verbatim — no truncation to the first line."""
    from agent_cascade.security_handler import SecurityAdvisorHandler
    h = SecurityAdvisorHandler.__new__(SecurityAdvisorHandler)
    is_yes, is_no, justification = h._parse_verdict(NO_VERDICT)
    assert is_no is True
    assert is_yes is False
    assert justification == '\n'.join(REASON_LINES)


@pytest.fixture
def no_verdict_guard(monkeypatch, guard):
    """Point the fake engine + extraction at the multi-issue deny JSON.

    Mirrors ``test_denied_verdict_is_cached``: the engine generator yields the deny
    JSON and ``extract_instance_output`` returns it verbatim. The autouse
    ``_fresh_cache`` (imported) guarantees each test starts from an empty verdict cache.
    """
    class _DenyEngine:
        def __init__(self, pool):
            guard['engine_constructed'] += 1

        def run(self, instance):
            guard['run'] += 1

            def _gen():
                yield ({'role': 'assistant', 'content': NO_VERDICT}, False)
            return _gen()

        def _telemetry(self):
            return None

        def save_before_slot_yield(self, *args, **kwargs):
            pass

        @staticmethod
        def _discard_stale_permit(*args, **kwargs):
            pass

    monkeypatch.setattr('agent_cascade.execution_engine.ExecutionEngine', _DenyEngine)
    monkeypatch.setattr('agent_cascade.compression.helpers.extract_instance_output',
                        lambda conv, key: NO_VERDICT)
    return guard


def test_T4_guard_delivers_full_reason_to_gate(no_verdict_guard):
    """T-4 (integration): a multi-issue deny run through the REAL _execute_check must
    hand the gate a reason containing EVERY issue line, not just the header."""
    pool = _FakePool()
    ap = _make_ap('op_0719_t4', 'rm -rf /var/data')
    _run(pool, no_verdict_guard, 'op_0719_t4', ap)

    assert len(pool.operation_manager.rejections) == 1
    rid, msg = pool.operation_manager.rejections[0]
    assert rid == 'op_0719_t4'
    assert all(line in msg for line in REASON_LINES)
    assert msg.startswith('Two issues:')


def test_T5_cache_replay_keeps_reject_full(no_verdict_guard):
    """T-5 (cache replay): the second identical call is served from the approval cache
    (no second guard turn) and must be EQUALLY complete."""
    pool = _FakePool()
    ap = _make_ap('op_0719_t5', 'rm -rf /var/data')

    _run(pool, no_verdict_guard, 'op_0719_t5', ap)          # first: fresh review
    _run(pool, no_verdict_guard, 'op_0719_t5_b', ap)        # second: cache hit (same sig)

    # Proof the second leg is a genuine replay, not an independently re-parsed review.
    assert no_verdict_guard['run'] == 1

    assert [r for r, _ in pool.operation_manager.rejections] == ['op_0719_t5', 'op_0719_t5_b']
    for _, msg in pool.operation_manager.rejections:
        assert all(line in msg for line in REASON_LINES)
