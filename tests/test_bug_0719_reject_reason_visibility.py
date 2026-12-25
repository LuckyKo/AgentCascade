"""BUG_0719 — security-guard rejection reasons must reach the caller in full.

Root cause (build time, NOT serialization/display): ``_parse_verdict`` reads only the
marker line, so a model-authored multi-issue reason like

    '[NO] Two issues:\\n1. nested quoting in cmd.exe\\n2. writes outside workspace [END]'

truncates the caller-visible reason to the bare header ``'Two issues:'``.

The fix does NOT touch ``_parse_verdict`` (its 7 exact-equality pins in
``test_security_parse_verdict.py`` must stay byte-identical). Instead a module-level
``_reason_body`` helper widens the *reject-message producer* (``_handle_verdict``) and
the NO-only approval-cache writer, so repeats stay widened. The gate decision
(``is_yes``/``is_no``) is untouched by design.

Test split (see the plan §6):
- T-1 / T-2 / T-3 / bare-marker / replay-idempotence: the ``_reason_body`` contract.
  These import ``_reason_body`` lazily so a missing helper only errors THESE tests and
  never blocks collection of the real-path tests below.
- T-4 / T-5: the caller-visible boundary via the REAL ``_execute_check`` (fake pool +
  fake engine). These are the pre-fix red/green evidence: they fail against HEAD for the
  documented truncation, not for an import error.
"""

import types

import pytest

# Reuse the real _execute_check harness (fake pool + fake engine) instead of rebuilding.
# The decorated fixtures (_fresh_cache autouse, guard) are imported too: pytest collects
# module-level fixture objects by name, so they apply within this module as well.
from tests.test_security_approval_cache import (
    _FakePool,
    _make_ap,
    _make_handler,
    _run,
    guard,  # noqa: F401  (pytest fixture, re-used below)
    _fresh_cache,  # noqa: F401  (autouse pytest fixture: empty cache per test)
)


# The exact ticket input: a model-authored multi-issue reason with a trailing [END].
NO_VERDICT = ('[NO] Two issues:\n'
              '1. nested quoting in cmd.exe\n'
              '2. writes outside workspace [END]')
REASON_LINES = [
    'Two issues:',
    '1. nested quoting in cmd.exe',
    '2. writes outside workspace',
]


def _rb():
    """Resolve ``_reason_body`` lazily so its absence errors only the contract tests
    and never blocks collection of the real-path tests (T-4 / T-5)."""
    from agent_cascade.security_handler import _reason_body
    return _reason_body


# ── Contract tests for the widening helper ──────────────────────────────────


@pytest.mark.parametrize('text, justification', [
    # Every pinned single-line verdict from test_security_parse_verdict.py.
    ('This operation modifies system files in-place.\n'
     '[NO] This operation modifies system files in-place\n'
     'Please confirm before proceeding.',
     'This operation modifies system files in-place'),
    ('Looks safe to proceed.\n[YES] Looks safe to proceed\nNo further concerns.',
     'Looks safe to proceed'),
    ('I reviewed the command.\n[NO] Deletes critical files',
     'Deletes critical files'),
    ('some preamble\n[no] some reason\ntrailing note here', 'some reason'),
    ('pre line\n[NO] Reason: unsafe rm -rf\ntrailing note', 'unsafe rm -rf'),
    ('[YES] Reason: Safe operation. [END]', 'Safe operation.'),
    ('[no] reason: risky. [end]', 'risky.'),
])
def test_T1_reason_body_inert_on_pinned_single_line_verdicts(text, justification):
    """Inertness (plan §3): for any single-line verdict the widened body equals the
    pre-fix justification byte-for-byte, so every existing reason pin stays green.

    The trailing 'Please confirm before proceeding.' line must stay OUT: the widening
    trigger is header-based (marker line ends with ':'), and none of these justifications
    is a header, so nothing follows it into the caller-visible reason.
    """
    assert _rb()(text, justification) == justification


def test_T2_ticket_multiline_widened_and_gate_unchanged():
    """The exact ticket case: is_no stays True (gate untouched) and every reason line
    reaches the body. Fails pre-fix (the helper returns just the 'Two issues:' header)."""
    from agent_cascade.security_handler import SecurityAdvisorHandler
    h = SecurityAdvisorHandler.__new__(SecurityAdvisorHandler)
    is_yes, is_no, justification = h._parse_verdict(NO_VERDICT)
    assert is_no is True  # gate decision unchanged
    assert is_yes is False
    assert justification == 'Two issues:'  # _parse_verdict itself is NOT modified
    body = _rb()(NO_VERDICT, justification)
    assert all(line in body for line in REASON_LINES)
    assert body.startswith('Two issues:')
    assert '[NO]' not in body  # marker token must not leak into the caller-visible reason


def test_T3_single_issue_no_phantom_second_line():
    """A single-line NO carries no header colon, so the body is exactly the reason with
    no trailing blank/phantom line."""
    text = '[NO] Reason: writes outside the workspace [END]'
    justification = 'writes outside the workspace'
    assert _rb()(text, justification) == justification


def test_T2b_bare_marker_no_following_returns_empty():
    """A bare marker with no following lines returns '' so the caller's
    ``... or 'The security advisor flagged this operation as unsafe.'`` fallback lands
    on the generic literal (no 'REJECTED: \n' artefact)."""
    assert _rb()('[NO] [END]', '') == ''


def test_T2c_replay_idempotence_no_marker_passes_through():
    """The approval cache re-injects its own widened output as BOTH justification and
    parsing_response. Since the widened body carries no marker, the marker-based trigger
    must pass it through UNCHANGED — otherwise a repeat would double-process it."""
    rb = _rb()
    widened = rb(NO_VERDICT, 'Two issues:')
    # Replay leg: cache hands back exactly the widened body on both args.
    assert rb(widened, widened) == widened


# ── Caller-visible boundary via the REAL _execute_check (T-4 / T-5) ──────────


@pytest.fixture
def no_verdict_guard(monkeypatch, guard):
    """Point the fake engine + extraction at the multi-issue [NO] verdict.

    Mirrors ``test_denied_verdict_is_cached``: the engine generator yields the [NO] text
    and ``extract_instance_output`` returns it verbatim. The autouse ``_fresh_cache``
    (imported) guarantees each test starts from an empty verdict cache.
    """
    class _NoEngine:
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

    monkeypatch.setattr('agent_cascade.execution_engine.ExecutionEngine', _NoEngine)
    monkeypatch.setattr('agent_cascade.compression.helpers.extract_instance_output',
                        lambda conv, key: NO_VERDICT)
    return guard


def test_T4_guard_delivers_full_reason_to_gate(no_verdict_guard):
    """T-4 (integration): a multi-issue [NO] run through the REAL _execute_check must
    hand the gate a reason containing EVERY issue line, not just the header.

    This is the caller-visible-boundary proof at the guard layer and the pre-fix red
    evidence: against HEAD the reject message is the truncated 'Two issues:' header.
    """
    pool = _FakePool()
    ap = _make_ap('op_0719_t4', 'rm -rf /var/data')
    _run(pool, no_verdict_guard, 'op_0719_t4', ap)

    assert len(pool.operation_manager.rejections) == 1
    rid, msg = pool.operation_manager.rejections[0]
    assert rid == 'op_0719_t4'
    assert all(line in msg for line in REASON_LINES)
    assert msg.startswith('Two issues:')
    assert '[NO]' not in msg


def test_T5_cache_replay_keeps_reject_widened(no_verdict_guard):
    """T-5 (cache replay): the second identical call is served from the approval cache
    (no second guard turn) and must be EQUALLY complete.

    Fails pre-fix when only the live producer is widened: the cache writer still stores
    the truncated header, so the replay leg re-truncates the caller-visible reason.
    """
    pool = _FakePool()
    ap = _make_ap('op_0719_t5', 'rm -rf /var/data')

    _run(pool, no_verdict_guard, 'op_0719_t5', ap)          # first: fresh review
    _run(pool, no_verdict_guard, 'op_0719_t5_b', ap)        # second: cache hit (same sig)

    # Proof the second leg is a genuine replay, not an independently-widened fresh review.
    assert no_verdict_guard['run'] == 1

    assert [r for r, _ in pool.operation_manager.rejections] == ['op_0719_t5', 'op_0719_t5_b']
    for _, msg in pool.operation_manager.rejections:
        assert all(line in msg for line in REASON_LINES)
        assert '[NO]' not in msg
