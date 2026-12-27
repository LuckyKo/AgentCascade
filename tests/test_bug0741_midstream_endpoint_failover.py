"""BUG_0741 — mid-stream provider error must fail over to the next endpoint.

Pre-fix, ``_handle_llm_retry_failure`` never advanced the per-instance endpoint
cursor for errors raised out of the already-started stream, so the engine-level
retry re-entered ``call_with_fallback`` at cursor 0 and hit the same failing
head endpoint until the retry budget burned out. The fix tags such errors with
``_LLMCallState.midstream_error`` (set only when >=1 chunk was pulled) and
advances ``api_router.advance_instance_endpoint`` in the will-retry tail.

Drives the real retry loop via ``tests.phase8_stream_helpers``; the pool is a
MagicMock, so ``advance_instance_endpoint`` is asserted on the mock router.
"""

from unittest.mock import call

from agent_cascade.exceptions import CharacterRunDetected, MaxTokenExceeded, ServerBusyError
from agent_cascade.llm.base import ModelServiceError
from agent_cascade.telemetry import TelemetryCollector
from tests.phase8_stream_helpers import (
    FakeClock,
    chunk_gen,
    drive_stream,
    extract_system_errors,
    make_stream_engine,
    raise_after_gen,
)


def _midstream_500():
    return ModelServiceError(code='500', message='server_error: The model produced output that does not match the expected peg-native format')


def _raise_first_pull(exc):
    """Generator factory that raises on the first pull (0 chunks)."""
    def gen(*args, **kwargs):
        raise exc
        yield  # pragma: no cover — keeps this a generator
    return gen


def _raise_on_call(exc):
    """Factory that raises when _execute_llm_call itself is called (gen
    construction, outside the stream-loop try:) — models router pre-chunk
    exhaustion, which pulls the first chunk eagerly inside call_with_fallback."""
    def f(*args, **kwargs):
        raise exc
    return f


def _sequence(*factories):
    """Dispatcher: MagicMock list side_effect returns items uncalled, so pop
    and invoke the next factory per attempt."""
    remaining = list(factories)
    def dispatch(*args, **kwargs):
        return remaining.pop(0)(*args, **kwargs)
    return dispatch


def _drive(tmp_path, gen_factory, *, max_attempts=3):
    collector = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
    engine, instance = make_stream_engine(collector)
    engine.pool.settings.retry_max_attempts = max_attempts
    clock = FakeClock(start=1000.0)
    results, execute = drive_stream(
        engine, instance, gen_factory, terminal_stop=False, clock=clock,
        deadline_seconds=10000)
    return engine, results, execute


def _advance(engine):
    return engine.pool.api_router.advance_instance_endpoint


def test_midstream_500_advances_cursor_then_succeeds(tmp_path):
    engine, results, execute = _drive(
        tmp_path, _sequence(raise_after_gen(['a', 'b', 'c'], _midstream_500()), chunk_gen('ok')))

    assert execute.call_count == 2
    assert _advance(engine).call_count == 1
    assert _advance(engine).call_args == call('test-agent')
    assert extract_system_errors(results) == []


def test_single_endpoint_chain_terminal_after_attempts(tmp_path):
    engine, results, execute = _drive(
        tmp_path, raise_after_gen(['x'], _midstream_500()))

    assert execute.call_count == 3
    # Advanced after attempts 1 and 2; attempt 3 hits the terminal branch first.
    assert _advance(engine).call_count == 2
    assert len(extract_system_errors(results)) == 1


def test_pre_chunk_exhaustion_does_not_advance(tmp_path):
    err = RuntimeError('All API endpoints exhausted for agent type coder')
    err.endpoint_failures = ['ep1: HTTP 500']

    engine, results, execute = _drive(tmp_path, _raise_first_pull(err))

    assert execute.call_count == 3
    assert _advance(engine).call_count == 0
    assert len(extract_system_errors(results)) == 1


def test_pre_chunk_server_busy_does_not_advance(tmp_path):
    engine, results, execute = _drive(
        tmp_path, _raise_first_pull(ServerBusyError('every endpoint breaker-open')))

    assert execute.call_count == 3
    assert _advance(engine).call_count == 0
    assert len(extract_system_errors(results)) == 1


def test_pre_chunk_chain_value_error_does_not_advance(tmp_path):
    engine, _results, execute = _drive(
        tmp_path, _raise_first_pull(ValueError('No usable LLM endpoint configured for agent type')))

    assert execute.call_count == 3
    assert _advance(engine).call_count == 0


def test_pre_chunk_termination_does_not_advance(tmp_path):
    engine, results, execute = _drive(
        tmp_path, _raise_first_pull(RuntimeError('instance has been terminated')))

    assert execute.call_count == 1
    assert _advance(engine).call_count == 0
    assert extract_system_errors(results) == []


def test_no_double_advance_for_character_run(tmp_path):
    """Attempt 1 mid-stream 500 advances once; attempt 2 CharacterRun is
    advanced only by _handle_inner_loop_detection, not again by BUG_0741."""
    engine, _results, execute = _drive(
        tmp_path,
        _sequence(raise_after_gen(['a'], _midstream_500()),
         raise_after_gen(['x'], CharacterRunDetected(
             'boom', detection_reason="character run ' ' (142)")),
         chunk_gen('ok')))

    assert execute.call_count == 3
    assert _advance(engine).call_count == 2  # 1 mid-stream + 1 inner-loop, no double


def test_no_double_advance_for_max_token(tmp_path):
    engine, _results, execute = _drive(
        tmp_path,
        _sequence(raise_after_gen(['a'], _midstream_500()),
         raise_after_gen(['x'], MaxTokenExceeded('max_tokens: ~99999 tokens')),
         chunk_gen('ok')))

    assert execute.call_count == 3
    assert _advance(engine).call_count == 2  # 1 mid-stream + 1 inner-loop, no double


def test_flag_reset_pre_chunk_error_after_midstream_does_not_advance(tmp_path):
    """R2: attempt 1 mid-stream sets the flag; attempt 2 is a 0-chunk error and
    must not inherit it (reset at _stream_llm_attempt top)."""
    err = RuntimeError('All API endpoints exhausted for agent type coder')
    err.endpoint_failures = ['ep2: HTTP 500']

    engine, _results, execute = _drive(
        tmp_path,
        _sequence(raise_after_gen(['a'], _midstream_500()),
         _raise_first_pull(err),
         chunk_gen('ok')))

    assert execute.call_count == 3
    assert _advance(engine).call_count == 1  # only attempt 1


def test_flag_reset_construction_raise_after_midstream_does_not_advance(tmp_path):
    """Discriminating R2 test: attempt 2 raises at gen construction (outside
    the try:), so only the top-of-method reset clears attempt 1's flag."""
    err = RuntimeError('All API endpoints exhausted for agent type coder')
    err.endpoint_failures = ['ep2: HTTP 500']

    engine, _results, execute = _drive(
        tmp_path,
        _sequence(raise_after_gen(['a'], _midstream_500()),
         _raise_on_call(err),
         chunk_gen('ok')))

    assert execute.call_count == 3
    assert _advance(engine).call_count == 1  # only attempt 1


def test_router_less_path_is_noop(tmp_path):
    collector = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
    engine, instance = make_stream_engine(collector)
    engine.pool.api_router = None  # router-less llm.chat path (test-only)
    engine.pool.settings.retry_max_attempts = 3
    clock = FakeClock(start=1000.0)
    results, execute = drive_stream(
        engine, instance,
        _sequence(raise_after_gen(['a'], _midstream_500()), chunk_gen('ok')),
        terminal_stop=False, clock=clock, deadline_seconds=10000)

    assert execute.call_count == 2
    assert extract_system_errors(results) == []
