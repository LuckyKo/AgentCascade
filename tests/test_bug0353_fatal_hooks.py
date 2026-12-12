"""BUG_0353 — fatal-exception hardening: unhandled exceptions become diagnosable.

Light smoke tests for the observability hooks added to ``start_api_server.py``:

  (a) the ``sys.excepthook`` wrapper (``_install_fatal_excepthook``) records an
      unhandled main-thread exception to the AC logger at CRITICAL with a
      ``[FATAL] unhandled exception`` marker, THEN delegates to the original hook;
  (b) the asyncio exception handler (``_ac_asyncio_exception_handler``, armed by
      ``_ac_serve_with_handler``) records an unhandled *task* exception (raised in a
      task and never awaited — the silent-death signature) at CRITICAL with a
      ``[FATAL] unhandled asyncio exception`` marker;
  (c) the stderr tee (``_install_stderr_tee``) copies stderr to
      ``logs/server_stderr.log`` so a crash on a non-``start.bat`` launch path is
      diagnosable, while leaving an already-redirected stderr (the ``start.bat``
      path) untouched to avoid double writes.

Hooks (a)/(b) resolve the LIVE ``agent_cascade.log.logger`` at call time, so the
test monkeypatches that module global to a temp capturing logger — no
``init_logging()``, no real handlers, no production log files touched. Hooks (c)
write to a real file under a ``tmp_path``, never the production ``logs/``.
"""
import asyncio
import builtins
import gc
import io
import logging
import os
import sys

import pytest

import agent_cascade.log as ac_log
import start_api_server as sas


class _CaptureHandler(logging.Handler):
    """A logging handler that just appends every record to ``records``."""

    def __init__(self):
        super().__init__(level=logging.CRITICAL)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def capture_logger(monkeypatch):
    """A temp logger standing in for the live AC logger, with a capturing handler.

    The BUG_0353 hooks do ``from agent_cascade.log import logger`` at call time, so
    rebinding that module global routes their CRITICAL records here.
    """
    tmp = logging.getLogger('bug0353_test_logger')
    tmp.setLevel(logging.CRITICAL)
    tmp.propagate = False
    handler = _CaptureHandler()
    tmp.addHandler(handler)
    monkeypatch.setattr(ac_log, 'logger', tmp)
    return handler


def test_excepthook_wrapper_logs_fatal_and_delegates(capture_logger, monkeypatch):
    """(a) An unhandled main-thread exception is logged at CRITICAL with the [FATAL]
    marker, and the ORIGINAL hook is still invoked (delegation preserved)."""
    called = []

    def fake_original(exc_type, exc_value, exc_tb):
        called.append(exc_value)

    # Install the wrapper over a known original hook.
    monkeypatch.setattr(sys, 'excepthook', fake_original)
    monkeypatch.setattr(sas, '_FATAL_EXCEPTHOOK_INSTALLED', False)  # reset idempotency guard
    sas._install_fatal_excepthook()

    # Simulate an unhandled main-thread exception by invoking the installed hook.
    exc_ref = []
    try:
        raise RuntimeError('boom')
    except RuntimeError as e:
        exc_ref.append(e)  # 'as e' is deleted after the block; keep a reference
        exc_type, exc_value, exc_tb = sys.exc_info()
        sys.excepthook(exc_type, exc_value, exc_tb)

    fatal = [r for r in capture_logger.records if '[FATAL] unhandled exception' in r.getMessage()]
    assert fatal, 'expected a [FATAL] unhandled exception CRITICAL record'
    assert fatal[0].levelno == logging.CRITICAL
    assert len(called) == 1 and called[0] is exc_ref[0], 'the original excepthook must still be delegated to'


def test_asyncio_handler_logs_unhandled_task_exception(capture_logger):
    """(b) An unhandled task exception (raised in a task, never awaited) is routed to
    the loop's exception handler and logged at CRITICAL with the [FATAL] marker."""

    async def _boom():
        raise RuntimeError('task boom')

    async def _serve():
        # Mirror _ac_serve_with_handler: arm the handler on the running loop, then
        # spawn a task that raises and is NEVER awaited (the unhandled-task path).
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(sas._ac_asyncio_exception_handler)
        task = loop.create_task(_boom())
        await asyncio.sleep(0)  # let the task run to failure (exception stored)
        del task               # drop the only reference
        gc.collect()           # Task.__del__ -> loop.call_exception_handler(...)
        return None

    asyncio.run(_serve())

    fatal = [r for r in capture_logger.records
             if '[FATAL] unhandled asyncio exception' in r.getMessage()]
    assert fatal, 'expected a [FATAL] unhandled asyncio exception CRITICAL record'
    assert all(r.levelno == logging.CRITICAL for r in fatal)


def _fabricate_proactor_reset(tmp_path):
    """Build a ConnectionResetError whose traceback points at a frame named
    ``_call_connection_lost`` in a file ending ``proactor_events.py`` — the exact
    signature ``is_benign_proactor_teardown`` looks for (mirrors asyncio's real
    proactor teardown without importing the stdlib module)."""
    import importlib.util
    p = tmp_path / 'proactor_events.py'
    p.write_text(
        'def _call_connection_lost():\n'
        '    raise ConnectionResetError(10054, "An existing connection was forcibly closed")\n',
        encoding='utf-8')
    spec = importlib.util.spec_from_file_location('proactor_events', str(p))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    try:
        mod._call_connection_lost()
    except ConnectionResetError as e:
        return e


def _debug_capturing_logger(monkeypatch, name):
    """A temp AC-logger stand-in that captures ALL levels (DEBUG+), for the BUG_0556
    downgrade tests (the ``capture_logger`` fixture only captures CRITICAL)."""
    cap = logging.getLogger(name)
    cap.setLevel(logging.DEBUG)
    cap.propagate = False
    handler = _CaptureHandler()
    handler.setLevel(logging.DEBUG)
    cap.addHandler(handler)
    monkeypatch.setattr(ac_log, 'logger', cap)
    return handler


def test_asyncio_handler_downgrades_benign_proactor_teardown(tmp_path, monkeypatch):
    """BUG_0556: a benign proactor connection-lost (WinError 10054) routed to the
    fatal hook is downgraded to a single DEBUG line, NOT a CRITICAL [FATAL]."""
    handler = _debug_capturing_logger(monkeypatch, 'bug0556_debug_capture')
    exc = _fabricate_proactor_reset(tmp_path)
    assert ac_log.is_benign_proactor_teardown(exc), 'sanity: the fabricated exc must match the helper'

    sas._ac_asyncio_exception_handler(
        None, {'exception': exc, 'message': 'exception calling an asyncio callback'})

    debug = [r for r in handler.records if r.levelno == logging.DEBUG]
    critical = [r for r in handler.records if r.levelno == logging.CRITICAL]
    assert debug, 'expected a DEBUG downgrade record for the benign proactor teardown'
    assert not critical, 'the benign teardown must NOT be logged at CRITICAL [FATAL]'


def test_asyncio_handler_stays_critical_for_real_exceptions(monkeypatch):
    """BUG_0556: a genuine unhandled asyncio exception (NOT the proactor teardown) is
    STILL logged at CRITICAL — the downgrade is scoped to the benign reset only."""
    handler = _debug_capturing_logger(monkeypatch, 'bug0556_critical_capture')
    sas._ac_asyncio_exception_handler(
        None, {'exception': RuntimeError('real boom'), 'message': 'x'})
    critical = [r for r in handler.records if r.levelno == logging.CRITICAL]
    assert critical, 'a genuine unhandled asyncio exception must still be CRITICAL [FATAL]'
    assert any('[FATAL] unhandled asyncio exception' in r.getMessage() for r in critical)


def test_is_benign_proactor_teardown_rejects_non_proactor_reset():
    """A ConnectionResetError NOT raised from the proactor teardown (and any
    non-connection exception) is NOT classified benign — so a real reset is never masked."""
    try:
        raise ConnectionResetError(104, 'reset')
    except ConnectionResetError as e:
        assert not ac_log.is_benign_proactor_teardown(e), 'a non-proactor reset must not be downgraded'
    assert not ac_log.is_benign_proactor_teardown(ValueError('x'))
    assert not ac_log.is_benign_proactor_teardown(None)


def test_stderr_tee_writes_to_log_and_keeps_console(tmp_path, monkeypatch):
    """(c) After _install_stderr_tee(), a write to sys.stderr lands in BOTH the
    original stream AND logs/server_stderr.log — the capture tees, never replaces."""
    (tmp_path / 'logs').mkdir()
    # Target file becomes <tmp_path>/logs/server_stderr.log (PROJECT_ROOT-relative).
    monkeypatch.setattr(sas, 'PROJECT_ROOT', str(tmp_path))
    sink = io.StringIO()                 # stand-in console stderr (NOT the capture file)
    monkeypatch.setattr(sys, 'stderr', sink)

    sas._install_stderr_tee()
    assert sys.stderr is not sink, 'stderr must be wrapped, not left untouched'

    print('BUG0353_TEE_MARKER', file=sys.stderr)
    sys.stderr.flush()

    captured = (tmp_path / 'logs' / 'server_stderr.log').read_text(encoding='utf-8')
    assert 'BUG0353_TEE_MARKER' in captured, 'marker must land in the capture file'
    assert 'BUG0353_TEE_MARKER' in sink.getvalue(), \
        'the original stream must still receive it (tee, not replace)'

    sys.stderr._file.close()             # release the tmp handle before teardown


def test_stderr_tee_noop_when_stderr_already_redirected(tmp_path, monkeypatch):
    """(d) When sys.stderr is already the capture file (the start.bat path, where
    fd 2 -> logs/server_stderr.log), the tee is a NO-OP: stderr is left untouched
    and each write reaches the file exactly once (no double write)."""
    log_path = tmp_path / 'logs' / 'server_stderr.log'
    log_path.parent.mkdir()
    # Make the target path == the open file so samefile detection trips.
    monkeypatch.setattr(sas, 'PROJECT_ROOT', str(tmp_path))

    fh = open(log_path, 'a', encoding='utf-8')
    monkeypatch.setattr(sys, 'stderr', fh)
    before = sys.stderr

    sas._install_stderr_tee()
    assert sys.stderr is before, 'already-redirected stderr must be left untouched'

    print('BUG0353_NOOP_MARKER', file=sys.stderr)
    fh.flush()
    text = log_path.read_text(encoding='utf-8')
    assert text.count('BUG0353_NOOP_MARKER') == 1, \
        'the write must reach the file exactly once (no tee double-write)'
    fh.close()


def test_stderr_tee_falls_back_to_per_pid_when_shared_locked(tmp_path, monkeypatch):
    """(e) If the shared logs/server_stderr.log open fails (a PermissionError from a
    second process holding the lock — the BUG_0353 recurrence), the tee falls back to
    a per-PID logs/server_stderr_<pid>.log and STILL wraps stderr (graceful degrade)."""
    (tmp_path / 'logs').mkdir()
    monkeypatch.setattr(sas, 'PROJECT_ROOT', str(tmp_path))
    sink = io.StringIO()                 # stand-in console stderr (NOT the capture file)
    monkeypatch.setattr(sys, 'stderr', sink)

    real_open = builtins.open

    def locked_open(file, *args, **kwargs):
        # Simulate the shared capture file being held exclusively by another process;
        # the per-PID file (different basename) opens fine.
        if os.path.basename(str(file)) == 'server_stderr.log':
            raise PermissionError(13, 'another process holds the lock', str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', locked_open)

    sas._install_stderr_tee()
    assert isinstance(sys.stderr, sas._StderrTee), 'per-PID fallback must still tee stderr'

    pid_name = 'server_stderr_%d.log' % os.getpid()
    pid_path = tmp_path / 'logs' / pid_name
    assert pid_path.exists(), 'per-PID fallback file must be created'

    handle = sys.stderr._file
    assert os.path.basename(str(handle.name)) == pid_name, \
        'the active tee handle must be the per-PID file, not the locked shared one'

    print('BUG0353_PERPID_MARKER', file=sys.stderr)
    sys.stderr.flush()
    handle.close()                       # release the tmp handle before reading back
    assert 'BUG0353_PERPID_MARKER' in pid_path.read_text(encoding='utf-8'), \
        'marker must land in the per-PID file'
    assert 'BUG0353_PERPID_MARKER' in sink.getvalue(), \
        'the original stream must still receive it (tee, not replace)'
