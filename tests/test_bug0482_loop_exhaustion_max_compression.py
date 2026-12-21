"""Terminal inner-loop exhaustion is *recovered*, not terminated.

When the inner-loop retry budget is spent, a max-fraction forced compression is a
last-resort recovery:
  * if a real compression runs, the LLM working set is refreshed, the retry budget is
    reset, and the attempt RESUMES (a [RETRYING] line, no terminal [SYSTEM ERROR]);
  * if the cooldown / overfeeding guards suppress it, or the per-call resume bound is
    spent, the terminal message is emitted exactly as before.

Harness: ``tests/phase8_stream_helpers.make_stream_engine`` (real ExecutionEngine
+ MagicMock pool/instance). The seam is spied at
``compression_handler.execute_force_compression`` so the real ``_force_compression``
guard chain runs; instance guard state is pinned to plain values because MagicMock
auto-attributes make the cooldown arithmetic truthy and skip for the wrong reason.
The terminal branch is driven directly — the stream helper's fake gen cannot reach it
(loop exceptions pre-increment and the outer ``while`` guard stops first).
"""

import time
from unittest.mock import MagicMock, patch

from agent_cascade.exceptions import CharacterRunDetected
from agent_cascade.engine.llm_call import (
    _LOOP_RECOVERY_COMPRESSION_FRACTION,
    _LOOP_RECOVERY_FALLBACK_NOTE,
    _LOOP_RECOVERY_MAX_RESUMES,
    _LLMCallState,
)
from tests.phase8_stream_helpers import extract_system_errors, make_stream_engine

TERMINAL = 'LLM generation loop detected (exceeded 5 max attempts)'
RETRY_PREFIX = '[RETRYING]'
STALE = 'STALE'  # sentinel to tell whether the recovery path cleared+rebuilt llm_messages


def _make_engine():
    engine, instance = make_stream_engine(MagicMock())
    # Pin every guard input the real cooldown/overfeeding checks read.
    instance._last_force_compress_time = time.monotonic() - 10.0
    instance._force_compress_count = 0
    instance._force_compress_fail_streak = 0
    # BUG_0666: the recovery gate reads `not getattr(instance, '_summary_sub_turn', False)`.
    # A bare MagicMock auto-creates this truthy, short-circuiting the gate — pin it False.
    instance._summary_sub_turn = False
    engine.pool.settings.compression_force_cooldown = 2.0
    engine.pool.settings.compression_max_attempts = 100
    return engine, instance


def _drive_terminal_loop_failure(engine, instance, state=None, events=None):
    """Drive _handle_llm_retry_failure into the terminal inner-loop branch.

    Returns ``(yielded_messages, state, llm_messages)``. ``llm_messages`` is seeded
    with a sentinel so a test can tell whether the recovery path cleared+rebuilt it.
    """
    if state is None:
        state = _LLMCallState(retry_count=5)
    error = CharacterRunDetected(
        'inner_loop_exhausted: retry budget spent after 5 attempts', detection_reason='char_run')
    llm_messages = [STALE]
    gen = engine._handle_llm_retry_failure(
        instance, instance.instance_name, error, state,
        max_attempts=5, retry_policy=MagicMock(), deadline=time.time() + 60.0,
        llm_messages=llm_messages,
    )
    messages = []
    for msg in gen:
        if events is not None:
            events.append(('yield', msg.content))
        messages.append(msg)
    return messages, state, llm_messages


def test_fired_compression_resumes_instead_of_terminating():
    engine, instance = _make_engine()
    events = []

    def seam(*args, **kwargs):
        events.append(('compress', None))
        return True

    with patch.object(engine, '_is_terminal_stop', return_value=False), \
            patch.object(engine, '_rebuild_working_set') as rebuild_spy, \
            patch.object(engine, '_record_telemetry_event') as tel_spy, \
            patch.object(engine.compression_handler, 'execute_force_compression',
                         side_effect=seam) as exec_spy:
        messages, state, llm_messages = _drive_terminal_loop_failure(
            engine, instance, events=events)

    # (a) the seam ran exactly once with the max fraction and full usage, and the
    # real cooldown gate advanced the forced-compression counter.
    exec_spy.assert_called_once()
    assert exec_spy.call_args.kwargs['fraction'] == _LOOP_RECOVERY_COMPRESSION_FRACTION
    assert exec_spy.call_args.args[3] == 100.0
    assert instance._force_compress_count == 1

    # (b) recovery RESUMES: no terminal [SYSTEM ERROR]; the single yielded line is a
    # [RETRYING] message carrying the fired note (no terminal message claims recovery).
    assert extract_system_errors(messages) == []
    assert len(messages) == 1
    assert messages[0].content.startswith(RETRY_PREFIX)
    assert _LOOP_RECOVERY_FALLBACK_NOTE in messages[0].content

    # (c) the caller's loop guard re-enters: budget reset, recovery counted, and no
    # error-already-yielded flag (that flag would suppress finalize).
    assert state.retry_count == 0
    assert state.loop_retry_count == 0
    assert state.loop_recovery_count == 1
    assert state.error_already_yielded is False

    # (d) the compressed working set is pushed back into the caller's list in place,
    # so the next attempt runs against the shortened context (not the stale list).
    # The compression helper rebuilds its own local set first, so assert on identity
    # of a rebuild call rather than a call count.
    assert any(c.args[1] is llm_messages for c in rebuild_spy.call_args_list)
    assert llm_messages == []  # cleared; the spied rebuild is a no-op

    # (e) the resumed path must NOT close the in-flight call: the deferred terminal
    # telemetry 'end' did not fire.
    tel_spy.assert_not_called()

    # (f) ordering: compression ran before the [RETRYING] message was yielded.
    assert [kind for kind, _ in events] == ['compress', 'yield']


def test_cooldown_guard_suppresses_compression_and_terminates():
    engine, instance = _make_engine()
    with patch.object(engine, '_is_terminal_stop', return_value=False), \
            patch.object(engine, '_rebuild_working_set'), \
            patch.object(engine.compression_handler, 'check_cooldown', return_value=True), \
            patch.object(engine.compression_handler, 'execute_force_compression',
                         return_value=True) as exec_spy:
        messages, state, llm_messages = _drive_terminal_loop_failure(engine, instance)

    # Bypassing the cooldown gate would reach the handler seam — pin that it did not.
    exec_spy.assert_not_called()
    # Suppressed → terminal behavior unchanged: terminal message, no note, budget intact.
    errors = extract_system_errors(messages)
    assert len(errors) == 1
    assert TERMINAL in errors[0]
    assert _LOOP_RECOVERY_FALLBACK_NOTE not in errors[0]
    assert state.error_already_yielded is True
    assert state.loop_recovery_count == 0
    # The stale working set must not be cleared on a suppressed (terminal) path.
    assert llm_messages == [STALE]


def test_overfeeding_cap_suppresses_compression_and_terminates():
    engine, instance = _make_engine()
    # At-cap counter: the production precondition for the overfeeding guard.
    instance._force_compress_count = 100
    with patch.object(engine, '_is_terminal_stop', return_value=False), \
            patch.object(engine, '_rebuild_working_set'), \
            patch.object(engine.compression_handler, 'check_overfeeding', return_value=True), \
            patch.object(engine.compression_handler, 'execute_force_compression',
                         return_value=True) as exec_spy:
        messages, state, llm_messages = _drive_terminal_loop_failure(engine, instance)

    exec_spy.assert_not_called()
    errors = extract_system_errors(messages)
    assert len(errors) == 1
    assert TERMINAL in errors[0]
    assert _LOOP_RECOVERY_FALLBACK_NOTE not in errors[0]
    assert state.error_already_yielded is True
    assert state.loop_recovery_count == 0
    assert llm_messages == [STALE]


def test_resume_bound_caps_recoveries_and_terminates():
    """The continue-after-recovery path is bounded: once the per-call resume budget is
    spent, a later inner-loop exhaustion terminates instead of resetting forever."""
    engine, instance = _make_engine()
    # Already recovered to the cap: the bound check short-circuits before firing.
    state = _LLMCallState(retry_count=5, loop_recovery_count=_LOOP_RECOVERY_MAX_RESUMES)
    with patch.object(engine, '_is_terminal_stop', return_value=False), \
            patch.object(engine, '_rebuild_working_set') as rebuild_spy, \
            patch.object(engine.compression_handler, 'execute_force_compression',
                         return_value=True) as exec_spy:
        messages, state, llm_messages = _drive_terminal_loop_failure(engine, instance, state=state)

    # Recovery was not even attempted (bound hit before the compression guard chain).
    exec_spy.assert_not_called()
    errors = extract_system_errors(messages)
    assert len(errors) == 1
    assert TERMINAL in errors[0]
    assert _LOOP_RECOVERY_FALLBACK_NOTE not in errors[0]
    assert state.error_already_yielded is True
    assert state.loop_recovery_count == _LOOP_RECOVERY_MAX_RESUMES
    assert llm_messages == [STALE]
    rebuild_spy.assert_not_called()
