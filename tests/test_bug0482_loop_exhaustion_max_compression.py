"""Terminal inner-loop exhaustion fires a max-fraction forced compression as a
last-resort fallback before the terminal message is yielded — and stays silent
when the cooldown / overfeeding guards suppress the compression.

Harness: ``tests/phase8_stream_helpers.make_stream_engine`` (real ExecutionEngine
+ MagicMock pool/instance). The seam is spied at
``compression_handler.execute_force_compression`` so the real ``_force_compression``
guard chain runs; instance guard state is pinned to plain values because MagicMock
auto-attributes make the cooldown arithmetic truthy and skip for the wrong reason.
"""

import time
from unittest.mock import MagicMock, patch

from agent_cascade.exceptions import CharacterRunDetected
from agent_cascade.engine.llm_call import _LLMCallState
from tests.phase8_stream_helpers import extract_system_errors, make_stream_engine

NOTE = 'max compression fired as loop-recovery fallback'
TERMINAL = 'LLM generation loop detected (exceeded 5 max attempts)'


def _make_engine():
    engine, instance = make_stream_engine(MagicMock())
    # Pin every guard input the real cooldown/overfeeding checks read.
    instance._last_force_compress_time = time.monotonic() - 10.0
    instance._force_compress_count = 0
    instance._force_compress_fail_streak = 0
    engine.pool.settings.compression_force_cooldown = 2.0
    engine.pool.settings.compression_max_attempts = 100
    return engine, instance


def _drive_terminal_loop_failure(engine, instance, events=None):
    """Drive _handle_llm_retry_failure into the terminal inner-loop branch."""
    error = CharacterRunDetected('inner_loop_exhausted: retry budget spent after 5 attempts',
                                 detection_reason='char_run')
    state = _LLMCallState(retry_count=5)
    gen = engine._handle_llm_retry_failure(
        instance, instance.instance_name, error, state,
        max_attempts=5, retry_policy=MagicMock(), deadline=time.time() + 60.0,
    )
    messages = []
    for msg in gen:
        if events is not None:
            events.append(('yield', msg.content))
        messages.append(msg)
    return messages


def test_fired_path_annotates_terminal_message_and_runs_first():
    engine, instance = _make_engine()
    events = []

    def seam(*args, **kwargs):
        events.append(('compress', None))
        return True

    with patch.object(engine, '_is_terminal_stop', return_value=False), \
            patch.object(engine, '_rebuild_working_set'), \
            patch.object(engine.compression_handler, 'execute_force_compression',
                         side_effect=seam) as exec_spy:
        messages = _drive_terminal_loop_failure(engine, instance, events=events)

    # (a) the handler seam ran exactly once with the max fraction and full usage,
    # and the real cooldown gate advanced the forced-compression counter.
    exec_spy.assert_called_once()
    assert exec_spy.call_args.kwargs['fraction'] == 0.99
    assert exec_spy.call_args.args[3] == 100.0
    assert instance._force_compress_count == 1

    # (b) the terminal message carries both the loop text and the fired note.
    errors = extract_system_errors(messages)
    assert len(errors) == 1
    assert TERMINAL in errors[0]
    assert NOTE in errors[0]

    # (c) ordering: compression ran before the terminal message was yielded.
    assert [kind for kind, _ in events] == ['compress', 'yield']


def test_cooldown_guard_suppresses_compression_and_note():
    engine, instance = _make_engine()
    with patch.object(engine, '_is_terminal_stop', return_value=False), \
            patch.object(engine, '_rebuild_working_set'), \
            patch.object(engine.compression_handler, 'check_cooldown', return_value=True), \
            patch.object(engine.compression_handler, 'execute_force_compression',
                         return_value=True) as exec_spy:
        messages = _drive_terminal_loop_failure(engine, instance)

    # Bypassing the cooldown gate would reach the handler seam — pin that it did not.
    exec_spy.assert_not_called()
    errors = extract_system_errors(messages)
    assert len(errors) == 1
    assert TERMINAL in errors[0]
    assert NOTE not in errors[0]


def test_overfeeding_cap_suppresses_compression_and_note():
    engine, instance = _make_engine()
    # At-cap counter: the production precondition for the overfeeding guard.
    instance._force_compress_count = 100
    with patch.object(engine, '_is_terminal_stop', return_value=False), \
            patch.object(engine, '_rebuild_working_set'), \
            patch.object(engine.compression_handler, 'check_overfeeding', return_value=True), \
            patch.object(engine.compression_handler, 'execute_force_compression',
                         return_value=True) as exec_spy:
        messages = _drive_terminal_loop_failure(engine, instance)

    exec_spy.assert_not_called()
    errors = extract_system_errors(messages)
    assert len(errors) == 1
    assert TERMINAL in errors[0]
    assert NOTE not in errors[0]
