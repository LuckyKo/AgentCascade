"""Tests for the capture-only crash-forensics layer (agent_cascade.crash_forensics).

Models on ``test_console_ctrl_guard.py`` (fake kernel32 + raw-callable hook for the
ctypes native filter) and ``test_bug0353_fatal_hooks.py`` (graceful-degrade +
idempotency). All writes go to a ``tmp_path`` forensic file via the injectable
``log_path`` — never the production ``logs/``.

Cross-platform note: the real Windows Layer-B (SetUnhandledExceptionFilter) and the
console guard are NEVER armed here, because test teardown would drop the ctypes
callback ref and recreate the known dangling-pointer AV (see lesson
console-guard-dangling-callback-xdist-av). The general install tests pass
``install_native=False``; the filter BODY is exercised with injected fakes against a
REAL ctypes struct (B4). The real-AV smoke is Windows-only and opt-in.
"""

import concurrent.futures
import builtins
import ctypes
import os
import re
import threading
import time

import pytest

import agent_cascade.crash_forensics as cf
import agent_cascade.shared_init as _shared


@pytest.fixture(autouse=True)
def _reset_forensics_state():
    """Reset the singleton before and after each test (idempotency/degrade tests)."""
    cf._reset_state()
    yield
    cf._reset_state()


@pytest.fixture
def forensic_path(tmp_path):
    return tmp_path / 'crash_forensic.log'


class TestHandleFlushContract:

    def test_install_marks_are_flushed_without_close(self, forensic_path):
        """install() opens append/line-buffered; a mark() line is on disk WITHOUT
        closing the handle (explicit flush is the hard-termination survivor)."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.mark('KV_RESTORE_ENTER', label='Maine', url='http://x/state/load')
        raw = forensic_path.read_text(encoding='utf-8')  # handle still open
        assert '[FOR] INSTALL' in raw
        assert '[FOR] KV_RESTORE_ENTER' in raw and 'label=Maine' in raw
        # Enter before any later mark in file order.
        cf.mark('KV_RESTORE_COMPLETE', label='Maine')
        raw2 = forensic_path.read_text(encoding='utf-8')
        assert raw2.index('KV_RESTORE_ENTER') < raw2.index('KV_RESTORE_COMPLETE')


class TestGracefulDegrade:

    def test_open_failure_degrades_to_noop_no_raise(self, forensic_path, monkeypatch):
        """If the handle open fails, install() returns False and mark()/dump() are
        silent no-ops that never raise (a forensic failure must not crash the server)."""
        def _boom(*args, **kwargs):
            raise OSError('simulated open failure')
        monkeypatch.setattr(builtins, 'open', _boom)
        assert cf.install(log_path=forensic_path, install_native=False) is False
        # No crash, no file, returns quietly.
        cf.mark('KV_RESTORE_ENTER', label='Maine')
        cf.dump_all_threads(reason='x')
        assert not forensic_path.exists()


class TestIdempotency:

    def test_double_install_single_marker_and_delegates(self, forensic_path, monkeypatch):
        """Double install() is idempotent (one INSTALL line). threading.excepthook
        wraps once and still delegates to the previous hook."""
        sentinel = threading.excepthook  # monkeypatch below restores the true original
        monkeypatch.setattr(threading, 'excepthook', sentinel)
        assert cf.install(log_path=forensic_path, install_native=False) is True
        assert cf.install(log_path=forensic_path, install_native=False) is True
        text = forensic_path.read_text(encoding='utf-8')
        assert text.count('[FOR] INSTALL') == 1, 'install must be idempotent'

        # The installed hook delegates to the saved previous hook.
        delegations = []
        monkeypatch.setattr(threading, 'excepthook',
                            lambda args: delegations.append(args))
        # Re-install is idempotent (hook NOT re-wrapped); capture by calling the
        # currently-installed wrapper directly via a fresh install after reset.
        cf._reset_state()
        monkeypatch.setattr(threading, 'excepthook',
                            lambda args: delegations.append(args))
        cf.install(log_path=forensic_path, install_native=False)
        installed = threading.excepthook
        assert installed is not sentinel  # wrapper replaces the previous hook
        installed(_make_exc_args())
        assert len(delegations) == 1, 'wrapper must delegate to the previous hook once'

    @pytest.mark.blackbox_exempt('JWB: module _NATIVE_FILTER_INSTALLED flag has no public accessor; install() return asserted')
    def test_native_layer_b_noop_on_non_windows(self, forensic_path):
        """On non-Windows, install() arms no Layer-B filter (verified no-op)."""
        if os.name == 'nt':
            pytest.skip('Layer-B no-op assertion only meaningful off-Windows')
        assert cf.install(log_path=forensic_path, install_native=True) is True
        assert cf._NATIVE_FILTER_INSTALLED is False


def _make_exc_args():
    class _Args:
        thread = threading.current_thread()
        exc_type = RuntimeError
        exc_value = RuntimeError('boom')
        exc_traceback = None
    return _Args()


def _make_exc_args_with_traceback():
    """exc_args carrying a REAL (non-None) traceback so the frame-write path is
    exercised (the header-only `_make_exc_args` leaves `exc_traceback=None`)."""
    try:
        raise RuntimeError('boom-with-tb')
    except RuntimeError as e:
        args = type('_ArgsWithTb', (), {})()
        args.thread = threading.current_thread()
        args.exc_type = e.__class__
        args.exc_value = e
        args.exc_traceback = e.__traceback__
        return args


class TestThreadExcepthookTraceback:

    def test_thread_exception_traceback_frames_landed(self, forensic_path, monkeypatch):
        """F1 regression: a thread exception with a real traceback must land its
        FRAME lines. (Old code wrote `traceback.format_tb()`'s raw list -> TypeError
        swallowed by the guard -> only the header flushed, frames dropped.)"""
        monkeypatch.setattr(threading, 'excepthook', lambda args: None)  # silent prev
        assert cf.install(log_path=forensic_path, install_native=False) is True
        wrapper = threading.excepthook
        wrapper(_make_exc_args_with_traceback())
        raw = forensic_path.read_text(encoding='utf-8')
        assert '[FOR] THREAD_EXCEPTHOOK' in raw
        # The frame line ", in _make_exc_args_with_traceback" only appears if the
        # joined traceback was written (header alone never contains it).
        assert ', in _make_exc_args_with_traceback' in raw, (
            'F1 regression: traceback frame lines dropped from the forensic file')


# ──────────────────────────────────────────────────────────────────────────────
#  T4 — native-filter wiring with a REAL ctypes struct (B4: non-vacuous).
# ──────────────────────────────────────────────────────────────────────────────

class _FakeKernel32:
    def __init__(self):
        self.set_unhandled = None

    def SetUnhandledExceptionFilter(self, cb):
        self.set_unhandled = cb
        return 1

    def GetCurrentProcess(self):
        return ctypes.c_void_p(-1).value  # pseudo-handle sentinel

    def CreateFileW(self, *a):
        return None  # force the minidump-skip path (invalid h_file)

    def CloseHandle(self, h):
        return 0


class _FakeDbgHelp:
    class MiniDumpWriteDump:
        argtypes = None
        restype = None

        @staticmethod
        def __call__(*a):
            return False


class TestNativeFilterWiring:

    @pytest.mark.blackbox_exempt('JWB: private _install_native_fatal_filter/_build_exception_structs/_NATIVE_FILTER_RAW seams; forensic file output asserted')
    def test_filter_reads_correct_offsets_real_struct(self, forensic_path):
        """The filter callback is registered, held at module level, reads code/addr
        through the DOUBLE .contents deref (B1), and returns EXCEPTION_EXECUTE_HANDLER."""
        # Open handles first (no real OS filter), then inject the fake native filter.
        assert cf.install(log_path=forensic_path, install_native=False) is True
        k32 = _FakeKernel32()
        assert cf._install_native_fatal_filter(kernel32=k32, dbghelp=_FakeDbgHelp()) is True
        assert k32.set_unhandled is not None
        assert cf._NATIVE_FILTER_REF is not None, 'callback must be held at module level'

        # B4: build a REAL populated struct (not a duck-type) to exercise offsets.
        EP, ER = cf._build_exception_structs(ctypes)
        rec = ER()
        rec.ExceptionCode = 0xC0000005
        rec.ExceptionAddress = ctypes.c_void_p(0x1234)
        ep = EP()
        ep.ExceptionRecord = ctypes.pointer(rec)
        ep_ptr = ctypes.pointer(ep)

        rc = cf._NATIVE_FILTER_RAW(ep_ptr)
        assert rc == cf.EXCEPTION_EXECUTE_HANDLER == 1
        raw = forensic_path.read_text(encoding='utf-8')
        assert '[FOR] NATIVE_FAULT' in raw
        assert 'code=0xC0000005' in raw, 'must read ExceptionCode at the correct offset'
        assert 'addr=0x0000000000001234' in raw, 'must read ExceptionAddress via double .contents'


@pytest.mark.skipif(
    not (os.name == 'nt' and os.environ.get('AC_RUN_WINDOWS_AV_SMOKE') == '1'),
    reason='Windows-only real-AV smoke; opt-in via AC_RUN_WINDOWS_AV_SMOKE=1 '
           '(a real access violation kills its process, so it runs in a child, never '
           'in the test runner — would otherwise break xdist).')
def test_windows_real_av_smoke(tmp_path):
    """Real native AV after arming the real filter writes a [FOR] NATIVE_FAULT line
    AND a minidump under <log dir>/crash_forensics/.

    Windows-only and opt-in: triggers a genuine access violation in a SUBPROCESS
    (so the test worker is never killed). On non-Windows / unset flag this is
    skipped (honest — the struct layout is otherwise only exercised via fakes).
    """
    import subprocess, sys, textwrap, time
    path = str(tmp_path / 'crash_forensic.log')
    dmp_dir = os.path.join(str(tmp_path), 'crash_forensics')
    child = textwrap.dedent(f"""
        import sys, os, ctypes
        sys.path.insert(0, os.path.dirname(r"{cf.__file__}"))
        from agent_cascade import crash_forensics as cf
        cf.install(log_path=r"{path}")
        ctypes.string_at(0, 1)  # trigger a hard access violation
    """)
    proc = subprocess.run([sys.executable, '-c', child], timeout=60, capture_output=True)
    # Poll for BOTH the NATIVE_FAULT line and the minidump. The dump is best-effort,
    # but a real AV must produce one; if it does not, kernel32.GetCurrentProcess/
    # CreateFileW restype/argtypes regressed and the minidump silently no-oped (F2).
    text = ''
    dmps = []
    for _ in range(50):
        if os.path.exists(path):
            with open(path, encoding='utf-8') as fh:
                text = fh.read()
        if os.path.isdir(dmp_dir):
            dmps = [f for f in os.listdir(dmp_dir) if f.endswith('.dmp')]
        if 'NATIVE_FAULT' in text and dmps:
            break
        time.sleep(0.1)
    assert '[FOR] NATIVE_FAULT' in text, 'real AV must record a NATIVE_FAULT line'
    assert dmps, ('minidump regression: no .dmp written despite NATIVE_FAULT — '
                  'check kernel32.GetCurrentProcess/CreateFileW restype/argtypes (F2)')


# ──────────────────────────────────────────────────────────────────────────────
#  T5 — bracket semantics in state_ops.restore_state (the regression that matters).
# ──────────────────────────────────────────────────────────────────────────────

class _FakeFuture:
    def __init__(self, outcome):
        self._outcome = outcome  # ('result', resp) | ('timeout',) | ('error', exc)

    def result(self, timeout=None):
        kind = self._outcome[0]
        if kind == 'result':
            return self._outcome[1]
        if kind == 'timeout':
            raise concurrent.futures.TimeoutError()
        raise self._outcome[1]

    def done(self):
        return False  # treat as abandoned → TIMEOUT branch reports a timeout

    def exception(self):
        return None


class _Resp:
    def __init__(self, status_code):
        self.status_code = status_code
        self.text = ''

    def json(self, *a, **k):
        return {}


def _drive_restore_state(monkeypatch, state_ops, ordering, future):
    """Run state_ops.restore_state with the executor + httpx + log helpers faked,
    recording the order of submit() vs crash_forensics.mark() calls."""
    monkeypatch.setattr(state_ops, '_refusal_detail', lambda resp: 'refused')

    def _rec_mark(event, **fields):
        ordering.append(('mark', event))

    monkeypatch.setattr(state_ops.crash_forensics, 'mark', _rec_mark)

    def _submit(_fn):
        ordering.append(('submit',))
        return future

    monkeypatch.setattr(state_ops._RESTORE_EXECUTOR, 'submit', _submit)
    state_ops.restore_state('http://127.0.0.1:8000', 'model', 'label-1')


def _import_state_ops():
    import agent_cascade.state_ops as state_ops
    return state_ops


class TestRestoreStateBracket:

    def test_enter_flushed_before_dispatch_and_complete_on_success(self, monkeypatch):
        ordering = []
        so = _import_state_ops()
        _drive_restore_state(monkeypatch, so, ordering,
                             _FakeFuture(('result', _Resp(200))))
        # ENTER must precede the off-thread submit; COMPLETE follows the result.
        kinds = [o[0] if o[0] == 'submit' else o[1] for o in ordering]
        assert kinds[0] == 'KV_RESTORE_ENTER', 'ENTER must be the first marker'
        assert kinds.index('submit') < kinds.index('KV_RESTORE_COMPLETE')
        assert kinds[kinds.index('KV_RESTORE_ENTER') + 1] == 'submit'
        assert kinds[kinds.index('submit') + 1] == 'KV_RESTORE_COMPLETE'

    def test_non200_marker_follows_complete(self, monkeypatch):
        ordering = []
        so = _import_state_ops()
        _drive_restore_state(monkeypatch, so, ordering,
                             _FakeFuture(('result', _Resp(500))))
        kinds = [o[0] if o[0] == 'submit' else o[1] for o in ordering]
        assert 'KV_RESTORE_COMPLETE' in kinds and 'KV_RESTORE_NON200' in kinds
        assert kinds.index('KV_RESTORE_COMPLETE') < kinds.index('KV_RESTORE_NON200')

    def test_timeout_marker(self, monkeypatch):
        ordering = []
        so = _import_state_ops()
        _drive_restore_state(monkeypatch, so, ordering, _FakeFuture(('timeout',)))
        kinds = [o[0] if o[0] == 'submit' else o[1] for o in ordering]
        assert kinds == ['KV_RESTORE_ENTER', 'submit', 'KV_RESTORE_TIMEOUT']

    def test_failed_marker(self, monkeypatch):
        ordering = []
        so = _import_state_ops()
        _drive_restore_state(monkeypatch, so, ordering,
                             _FakeFuture(('error', ValueError('transport'))))
        kinds = [o[0] if o[0] == 'submit' else o[1] for o in ordering]
        assert kinds == ['KV_RESTORE_ENTER', 'submit', 'KV_RESTORE_FAILED']


# ──────────────────────────────────────────────────────────────────────────────
#  T6 — signal-dump hook (handle_shutdown dumps all threads first).
# ──────────────────────────────────────────────────────────────────────────────

class TestSignalDumpHook:

    def test_dump_all_threads_records_frames(self, forensic_path):
        """dump_all_threads writes a BEGIN/END pair with >=1 thread frame."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.dump_all_threads(reason='signal signum=2')
        raw = forensic_path.read_text(encoding='utf-8')
        assert '[FOR] DUMP_ALL_THREADS_BEGIN' in raw and 'reason=signal' in raw
        assert '[FOR] DUMP_ALL_THREADS_END' in raw
        assert re.search(r'frames=\d+', raw) and 'thread ' in raw

    @pytest.mark.blackbox_exempt('JWB: Q3 structure guard: dump-before-graceful-shutdown ordering has no public observer')
    def test_handle_shutdown_first_action_is_dump(self):
        """Source pin: handle_shutdown's first action calls dump_all_threads (so a
        console-originated kill leaves a where-was-I snapshot before the graceful path)."""
        import inspect
        src = inspect.getsource(_shared.setup_signal_handler)
        # The dump call must appear before the graceful-shutdown log line.
        i_dump = src.find('dump_all_threads')
        i_log = src.find('Initiating graceful shutdown')
        assert i_dump != -1, 'handle_shutdown must call crash_forensics.dump_all_threads'
        assert i_dump < i_log, 'the dump must run BEFORE the graceful-shutdown path'


# ──────────────────────────────────────────────────────────────────────────────
#  T7 — BUG_0353 heartbeat / last-state marker (start_heartbeat + descriptor).
# ──────────────────────────────────────────────────────────────────────────────

class TestHeartbeatLastState:

    def _wait_for_heartbeat(self, forensic_path, timeout=3.0):
        """Poll until a HEARTBEAT line appears (or timeout). Returns the raw text."""
        deadline = time.time() + timeout
        raw = ''
        while time.time() < deadline:
            try:
                raw = forensic_path.read_text(encoding='utf-8')
            except OSError:
                raw = ''
            if '[FOR] HEARTBEAT' in raw:
                return raw
            time.sleep(0.02)
        return raw

    def test_heartbeat_writes_state_descriptor(self, forensic_path):
        """(a) With a short interval and a state descriptor, a '[FOR] HEARTBEAT' line
        carrying the descriptor value is written to the forensic file."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.set_state_descriptor(lambda: 'restore=MainAC_20261202_135034 inst=3')
        cf.start_heartbeat(interval_s=0.05)
        raw = self._wait_for_heartbeat(forensic_path)
        assert '[FOR] HEARTBEAT' in raw, 'heartbeat marker must be written to the forensic file'
        assert 'state=restore=MainAC_20261202_135034' in raw, \
            'the descriptor value must appear in the heartbeat marker'

    @pytest.mark.blackbox_exempt('JWB: module _HEARTBEAT_THREAD/_HEARTBEAT_STARTED state has no public accessor; heartbeat file lines asserted elsewhere')
    def test_start_heartbeat_idempotent_single_daemon(self, forensic_path):
        """(b) start_heartbeat() is idempotent: a second call spawns no new thread,
        and the heartbeat thread is a daemon (never blocks interpreter exit)."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.start_heartbeat(interval_s=0.05)
        first = cf._HEARTBEAT_THREAD
        assert cf._HEARTBEAT_STARTED is True
        assert first is not None and first.daemon is True, 'heartbeat thread must be a daemon'
        cf.start_heartbeat(interval_s=0.05)          # idempotent no-op
        assert cf._HEARTBEAT_THREAD is first, 'second start_heartbeat must not spawn a new thread'

    def test_state_descriptor_noncallable_is_ignored(self, forensic_path):
        """(c) set_state_descriptor is None-safe/guarded: a non-callable is ignored,
        the heartbeat still runs, and no bogus state field is written."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.set_state_descriptor(42)                  # non-callable -> cleared (None)
        cf.start_heartbeat(interval_s=0.05)
        raw = self._wait_for_heartbeat(forensic_path)
        assert '[FOR] HEARTBEAT' in raw, 'heartbeat must still run without a valid descriptor'
        assert 'state=' not in raw, 'a cleared descriptor must not emit a state field'


class TestCompressRssBracket:

    def test_bracket_writes_uppercase_marker_with_rss(self, forensic_path):
        """compress_rss_bracket('llm_call') writes '[FOR] COMPRESS_LLM_CALL' to the
        forensic file; rss_kb is present when psutil is available (assert the marker,
        not the value — psutil may be absent on a runner)."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.compress_rss_bracket('llm_call')
        raw = forensic_path.read_text(encoding='utf-8')
        assert '[FOR] COMPRESS_LLM_CALL' in raw, 'uppercase COMPRESS_<TAG> marker must land'
        # rss_kb field only present when psutil is importable; assert it gracefully.
        import agent_cascade.crash_forensics as _cfm
        if _cfm._current_rss_kb() is not None:
            assert 'rss_kb=' in raw, 'rss_kb field must appear when psutil is available'

    def test_bracket_is_guarded_never_raises(self, forensic_path):
        """A non-string tag is upper-cased defensively and a write failure is
        swallowed: compress_rss_bracket never raises (capture-only contract)."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.compress_rss_bracket(None)   # uppercases 'None' -> COMPRESS_NONE
        raw = forensic_path.read_text(encoding='utf-8')
        assert '[FOR] COMPRESS_NONE' in raw


class TestCompressRssSampler:

    def _wait_for_heartbeat(self, forensic_path, timeout=3.0):
        deadline = time.time() + timeout
        raw = ''
        while time.time() < deadline:
            try:
                raw = forensic_path.read_text(encoding='utf-8')
            except OSError:
                raw = ''
            if '[FOR] HEARTBEAT' in raw:
                return raw
            time.sleep(0.02)
        return raw

    @pytest.mark.blackbox_exempt('JWB: module _COMPRESS_SAMPLER_THREAD/_STARTED state has no public accessor; heartbeat file lines asserted')
    def test_start_idempotent_single_daemon(self, forensic_path):
        """start_compress_sampler() is idempotent: second call spawns no new thread
        and the sampler thread is a daemon."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.start_compress_sampler()
        first = cf._COMPRESS_SAMPLER_THREAD
        assert cf._COMPRESS_SAMPLER_STARTED is True
        assert first is not None and first.daemon is True, 'sampler thread must be a daemon'
        cf.start_compress_sampler()                 # idempotent no-op
        assert cf._COMPRESS_SAMPLER_THREAD is first, 'second start must not spawn a new thread'
        cf.stop_compress_sampler()

    @pytest.mark.blackbox_exempt('JWB: module _COMPRESS_SAMPLER_* state has no public accessor; quiet-window absence of HEARTBEAT lines asserted')
    def test_stop_stops_sampling_and_is_idempotent(self, forensic_path):
        """After stop_compress_sampler() the sampler stops emitting HEARTBEAT lines
        (a bounded quiet window, longer than the 1 s interval, proves it — no new
        lines appear), and a second stop is a harmless no-op."""
        assert cf.install(log_path=forensic_path, install_native=False) is True

        def _hb_count():
            try:
                return forensic_path.read_text(encoding='utf-8').count('[FOR] HEARTBEAT')
            except OSError:
                return 0

        cf.start_compress_sampler()
        self._wait_for_heartbeat(forensic_path)        # wait for the first tick to land
        cf.stop_compress_sampler()
        assert cf._COMPRESS_SAMPLER_STARTED is False
        assert cf._COMPRESS_SAMPLER_THREAD is None
        assert cf._COMPRESS_SAMPLER_STOP is None
        after_stop = _hb_count()
        # Second stop when not running must be a no-op and never raise.
        cf.stop_compress_sampler()
        # Bounded quiet window: sleep past one 1 s tick; no further sampler lines.
        time.sleep(1.2)
        assert _hb_count() == after_stop, \
            'no HEARTBEAT lines must be written after stop_compress_sampler()'

    def test_sampler_writes_heartbeat_while_running(self, forensic_path):
        """While running the sampler emits HEARTBEAT lines (same loop body as the
        main heartbeat); a state descriptor set makes them carry it."""
        assert cf.install(log_path=forensic_path, install_native=False) is True
        cf.set_state_descriptor(lambda: 'restore=- compress=llm_call')
        cf.start_compress_sampler()
        try:
            raw = self._wait_for_heartbeat(forensic_path)
            assert '[FOR] HEARTBEAT' in raw
            assert 'state=restore=- compress=llm_call' in raw
        finally:
            cf.stop_compress_sampler()


class TestCompressForensicsKillSwitch:

    @pytest.mark.blackbox_exempt('JWB: module _COMPRESS_SAMPLER_* state has no public accessor; absence of COMPRESS_LLM_CALL line asserted')
    def test_kill_switch_disables_bracket_and_sampler(self, forensic_path, monkeypatch):
        """With CRASH_FORENSICS == 0, compress_rss_bracket writes nothing and
        start_compress_sampler spawns no thread (mirror of the install() kill switch).

        install() runs FIRST (default switch ON) so the handle points at the tmp
        file, THEN the switch is flipped to 0 — otherwise a regressed guard would
        open the default production log instead of tmp and the absence assert would
        pass vacuously."""
        from agent_cascade import settings
        assert cf.install(log_path=forensic_path, install_native=False) is True
        monkeypatch.setattr(settings, 'CRASH_FORENSICS', 0, raising=False)
        cf.compress_rss_bracket('llm_call')
        cf.start_compress_sampler()
        assert cf._COMPRESS_SAMPLER_STARTED is False, 'no sampler start under the kill switch'
        assert cf._COMPRESS_SAMPLER_THREAD is None, 'no sampler thread under the kill switch'
        raw = forensic_path.read_text(encoding='utf-8')
        assert '[FOR] COMPRESS_LLM_CALL' not in raw, \
            'no bracket line must reach the file under the kill switch'
