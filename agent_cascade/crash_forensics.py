"""Capture-only forensic layer for hard-to-diagnose server deaths (BUG_0353 follow-up).

This module maintains a dedicated append-only, immediately-flushed forensic log
(``logs/crash_forensic.log``) that is deliberately INDEPENDENT of the ``logging``
handler chain (that chain can wedge and swallow the very ``[FATAL]`` record we
rely on, see the BUG_0295 addendum). Because it flushes per line and never routes
through ``logging``, a bracket ``ENTER`` with no matching ``COMPLETE`` pinpoints a
death to a bracketed line range even when every other log is lost.

Six additive, guarded mechanisms (capture only — no supervisor, no service, no
watchdog, no auto-restart):

  1. A line-buffered, flush-per-write forensic file + ``mark()`` checkpoints that
     bracket the call_agent-return -> KV state-restore seam (ENTER without a
     follow-on marker == died inside the blocking state-load).
  2. ``faulthandler`` armed on a dedicated fd (all threads) — catches the
     SIGSEGV/SIGFPE/SIGILL/SIGABRT/SIGBUS class that the server had none of.
  3. A Windows ``SetUnhandledExceptionFilter`` ctypes filter that records the
     access-violation code/address and best-effort writes a minidump — catches the
     native AVs on the state-restore daemon worker that ``sys.excepthook`` and
     the asyncio handler can never see.
  4. A ``threading.excepthook`` wrapper (log first, then delegate) for faults
     escaping any background thread.
  5. ``dump_all_threads()`` stack snapshots, driven by the EXISTING SIGINT path
     (the console guard already funnels Ctrl+C / Ctrl+Break / window-close /
     OS-shutdown into ``handle_shutdown`` -> ``SIGINT``; we add no new signal).
  6. A last-state ``HEARTBEAT``: ``start_heartbeat()`` (daemon, idempotent) writes
     the in-flight state descriptor (e.g. restore label + live instance count) so a
     silent hard kill that leaves only a dangling bracket still has a WHAT-WAS-I
     record on disk (a bracket alone cannot say WHAT the server was doing).

The module is zero-dependency (stdlib-only; ``psutil`` is an optional, guarded
import for the heartbeat RSS field) and import-safe: it can be imported
and called from anywhere with no ordering guarantee. NOTHING in here may raise —
a forensic failure disables diagnostics, never crashes or hangs the server
(mirrors ``_install_stderr_tee`` and ``_emit_critical_to_file_handler``).
"""

from __future__ import annotations

import atexit
import os
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path


# ──────────────────────────────────────────────────────────────────────────────
#  Module state (thread-safe singleton; lazy + idempotent).
# ──────────────────────────────────────────────────────────────────────────────

_LOG_LOCK = threading.RLock()  # reentrant: serializes writes across threads; install()
                               # holds it and calls _write_line, which re-acquires (same thread).
_INSTALLED = False            # install() ran to completion (guards idempotency)
_HANDLE = None                # buffered text handle for mark()/dump() lines
_FAULTHANDLER_HANDLE = None   # separate handle armed for faulthandler (A7 fd isolation)
_LOG_PATH = None              # resolved Path of the forensic file (None until install/open)
_FAULTHANDLER_ARMED = False

# threading.excepthook (item 4) — saved previous hook + installed flag so a single
# install wraps exactly once and still delegates to whatever came before.
_PREV_THREADING_HOOK = None
_THREADING_HOOK_INSTALLED = False

# Native fatal filter (item 3, Windows) — module-level strong references to the
# ctypes callback are REQUIRED: GC of the callback frees the C thunk and the
# OS-registered filter pointer dangles -> use-after-free AV on the next fault.
# Mirrors _console_ctrl_handler in shared_init.py.
_NATIVE_FILTER_REF = None       # ctypes callback object (the only strong ref that matters)
_NATIVE_FILTER_RAW = None       # raw Python callable behind it (test hook / introspection)
_NATIVE_FILTER_INSTALLED = False
_NATIVE_FILTER_IS_REAL = False   # True iff registered via the real ctypes.windll.kernel32

# BUG_0353 heartbeat (item 6): a last-state marker. set_state_descriptor() stores a
# zero-arg callable returning a short state string; start_heartbeat() spawns a DAEMON
# thread that periodically writes '[FOR] HEARTBEAT state=<descriptor> rss_kb=…' via
# _write_line, so the last known state is on disk at the moment of a silent hard kill
# (a dangling bracket alone cannot say WHAT the server was doing right before a clean
# TerminateProcess). All guarded; reset by _reset_state (test teardown).
_STATE_DESCRIPTOR = None         # zero-arg callable -> short state string, or None
_HEARTBEAT_STARTED = False       # idempotency guard for start_heartbeat()
_HEARTBEAT_THREAD = None         # strong ref so the daemon thread is not GC'd mid-life
_HEARTBEAT_STOP = None           # threading.Event gating the current heartbeat loop
# BUG_0353 §6.3 compression-scoped RSS sampler: a second 1 s daemon thread, active
# only while a /compress is in flight, reusing the heartbeat loop body. Managed by
# set_compress_phase (None <-> phase transitions); mirrors the heartbeat globals.
_COMPRESS_SAMPLER_STARTED = False  # idempotency guard for start_compress_sampler()
_COMPRESS_SAMPLER_THREAD = None    # strong ref so the 1 s sampler daemon is not GC'd
_COMPRESS_SAMPLER_STOP = None      # threading.Event gating the current sampler loop


# Default log name + directory resolver (mirrors log.py logs-dir resolver).
_DEFAULT_LOG_NAME = 'crash_forensic.log'
_MINIDUMP_DIRNAME = 'crash_forensics'

# Exception-disposition return codes (winbase.h EXCEPTION_DISPOSITION). Named
# numerically; the filter returns EXCEPTION_EXECUTE_HANDLER so we capture, then
# let the process terminate normally (capture only, NOT survival logic).
EXCEPTION_CONTINUE_SEARCH = 0
EXCEPTION_EXECUTE_HANDLER = 1
EXCEPTION_CONTINUE_EXECUTION = -1


def _resolve_default_path(log_name: str) -> Path:
    """Default forensic file path: ``<repo>/logs/<log_name>``.

    Mirrors the canonical logs-dir resolver in ``log.py`` so the forensic file
    lives beside ``console.log`` / ``server_stderr.log``.
    """
    return Path(__file__).resolve().parent.parent / 'logs' / log_name


def _format_line(event: str, fields: dict) -> str:
    """Render one grep-friendly forensic record (no trailing newline).

    ``<epoch_ms> <local yyyy-mm-dd hh:mm:ss.mmm> [FOR] <EVENT> thread=<name> pid=<pid> <k=v> ...``
    Clock is local server time to align with ``console.log``.
    """
    now = time.time()
    try:
        human = datetime.fromtimestamp(now).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
    except Exception:
        human = ''
    thread_name = getattr(threading.current_thread(), 'name', '?')
    parts = ['%d' % int(now * 1000), human, '[FOR]', event,
             'thread=%s' % thread_name, 'pid=%d' % os.getpid()]
    for key, value in fields.items():
        if value is None:
            continue
        # Keep one record on one line: newlines inside a field would break grep.
        text = str(value).replace('\n', '\\n').replace('\r', '\\r')
        parts.append('%s=%s' % (key, text))
    return ' '.join(parts)


def _open_handles(log_path: Path) -> bool:
    """Open the forensic text handle (line-buffered) and a separate handle for
    faulthandler. Returns True on success. Caller holds ``_LOG_LOCK``.

    Both handles are append-mode and kept open for the process lifetime (B3: no
    on-write rotation — a continuously-open, faulthandler-bound handle cannot be
    safely moved on Windows).
    """
    global _HANDLE, _FAULTHANDLER_HANDLE, _LOG_PATH
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    try:
        _HANDLE = open(log_path, 'a', encoding='utf-8', errors='backslashreplace',
                       buffering=1)  # buffering=1 == line-buffered text (flush per line)
        _LOG_PATH = log_path
    except Exception:
        return False
    # A7: give faulthandler its OWN fd so its C-level raw writes do not collide
    # with the buffered text handle on the same descriptor.
    try:
        _FAULTHANDLER_HANDLE = open(log_path, 'a', encoding='utf-8',
                                    errors='backslashreplace')
    except Exception:
        _FAULTHANDLER_HANDLE = None
    return True


def _ensure_open() -> bool:
    """Lazy-open the handle on first use (used by mark()/dump_all_threads() if a
    bracket fires before install(), e.g. an early import-time write). Caller must
    hold ``_LOG_LOCK``. Never raises."""
    if _HANDLE is not None:
        return True
    try:
        return _open_handles(_LOG_PATH or _resolve_default_path(_DEFAULT_LOG_NAME))
    except Exception:
        return False


def _write_line(line: str) -> None:
    """Write one line to the forensic handle and flush it. Never raises.

    The explicit ``flush()`` is the only thing that survives an immediate hard
    termination; we never rely on close/``__del__``.
    """
    try:
        with _LOG_LOCK:
            if not _ensure_open():
                return
            _HANDLE.write(line + '\n')
            _HANDLE.flush()
    except Exception:
        pass


# ──────────────────────────────────────────────────────────────────────────────
#  Native fatal filter (item 3, Layer B — Windows). ctypes SetUnhandledExceptionFilter.
# ──────────────────────────────────────────────────────────────────────────────

def _build_exception_structs(ctypes):
    """Return (EXCEPTION_POINTERS, EXCEPTION_RECORD) built via the forward-
    declaration pattern (B1).

    A naive inline ``_fields_`` that self-references ``POINTER(EXCEPTION_RECORD)``
    raises at class-build time. Two steps: declare empty Structures, then assign
    ``_fields_`` (self-ref resolves because the class object already exists).
    """
    class EXCEPTION_RECORD(ctypes.Structure):
        pass
    EXCEPTION_RECORD._fields_ = [
        ('ExceptionCode', ctypes.c_ulong),
        ('ExceptionFlags', ctypes.c_ulong),
        ('ExceptionRecord', ctypes.POINTER(EXCEPTION_RECORD)),  # self-ref, post-define
        ('ExceptionAddress', ctypes.c_void_p),
        ('NumberParameters', ctypes.c_ulong),
        ('ExceptionInformation', ctypes.c_ulonglong * 15),
    ]
    class EXCEPTION_POINTERS(ctypes.Structure):
        pass
    EXCEPTION_POINTERS._fields_ = [
        ('ExceptionRecord', ctypes.POINTER(EXCEPTION_RECORD)),
        ('ContextRecord', ctypes.c_void_p),
    ]
    return EXCEPTION_POINTERS, EXCEPTION_RECORD


def _maybe_warn_size_cap(log_path: Path) -> None:
    """B3: the ``AGENT_CASCADE_CRASH_FORENSIC_MAX_BYTES`` knob is INFORMATIONAL-ONLY.

    We never move/rotate the open, faulthandler-bound handle (on Windows that
    raises PermissionError, and both the handle and faulthandler would keep
    writing to the renamed inode). If the knob is set and the file already
    exceeds it, append a one-line note so the operator knows the layer is
    capturing a large/long-running file — but never act on it.
    """
    try:
        from agent_cascade import settings
        cap = int(getattr(settings, 'CRASH_FORENSIC_MAX_BYTES', 0))
    except Exception:
        cap = 0
    if cap <= 0:
        return
    try:
        size = os.stat(str(log_path)).st_size
    except OSError:
        return
    if size > cap:
        _write_line('[FOR] FORENSIC_SIZE_NOTE size_bytes=%d cap=%d '
                    '(informational only, no rotation performed)' % (size, cap))


def _dump_minidump(exc_pointers_ptr, kernel32, dbghelp):
    """Best-effort minidump via MiniDumpWriteDump. Never raises.

    B2: ``hFile`` must be a real Win32 HANDLE (CreateFileW / get_osfhandle),
    not a Python file object or ``fileno()``. ``pExceptionParam`` is the
    ``PEXCEPTION_POINTERS`` we were given.

    Module-level helper: takes the DLL objects as parameters (injected fakes in
    tests, real ctypes DLLs in production) instead of capturing them.
    """
    import ctypes
    try:
        MINIDUMP_TYPE_NORMAL = 0
        GENERIC_WRITE = 0x40000000
        CREATE_ALWAYS = 2
        FILE_ATTRIBUTE_NORMAL = 0x80
        dump_dir = (_LOG_PATH.parent / _MINIDUMP_DIRNAME) if _LOG_PATH else None
        if dump_dir is not None:
            try:
                dump_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        stamp = int(time.time())
        dmp_name = 'native_fault_%d_%d.dmp' % (stamp, os.getpid())
        dmp_path = str(dump_dir / dmp_name) if dump_dir is not None else dmp_name

        # Configure argtypes only on a real ctypes DLL (a fake may reject the
        # attribute set; swallow so wiring still proceeds).
        try:
            dbghelp.MiniDumpWriteDump.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ]
            dbghelp.MiniDumpWriteDump.restype = ctypes.c_bool
        except Exception:
            pass

        # F2 (x64 correctness): kernel32 handle-taking APIs need explicit
        # restype/argtypes. Without them CreateFileW's default c_int restype
        # truncates the 64-bit HANDLE and the bare-str path marshals ANSI (not
        # wide PCWSTR) -> h_file is garbage -> MiniDumpWriteDump silently no-ops.
        if os.name == 'nt':
            try:
                kernel32.GetCurrentProcess.restype = ctypes.c_void_p
                kernel32.CreateFileW.restype = ctypes.c_void_p
                kernel32.CreateFileW.argtypes = [
                    ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p,
                    ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p,
                ]
            except Exception:
                pass

        h_process = kernel32.GetCurrentProcess()
        h_file = kernel32.CreateFileW(
            dmp_path, GENERIC_WRITE, 0, None, CREATE_ALWAYS,
            FILE_ATTRIBUTE_NORMAL, 0)
        # INVALID_HANDLE_VALUE == -1 (as a void_p it is a large unsigned value).
        if h_file in (None, -1, ctypes.c_void_p(-1).value):
            return None
        written = dbghelp.MiniDumpWriteDump(
            h_process, os.getpid(), h_file, MINIDUMP_TYPE_NORMAL,
            exc_pointers_ptr, None, None)
        try:
            kernel32.CloseHandle(h_file)
        except Exception:
            pass
        if written:
            return dmp_path
        return None
    except Exception:
        return None


def _install_native_fatal_filter(kernel32=None, dbghelp=None) -> bool:
    """Testable core for Layer B (injectable kernel32/dbghelp), mirroring
    ``_install_windows_console_guard``. Returns True if a filter was installed.

    The public ``install()`` only invokes this on Windows with the real ctypes
    objects. Tests inject fakes (even on non-Windows) to exercise the filter body
    and verify the ctypes struct layout without a real fault. Idempotent.
    """
    global _NATIVE_FILTER_REF, _NATIVE_FILTER_RAW, _NATIVE_FILTER_INSTALLED, _NATIVE_FILTER_IS_REAL
    import ctypes

    # True iff registered through the real ctypes.windll.kernel32 (defaults
    # resolved) rather than an injected fake; drives the _reset_state guard (F3).
    real_os_filter = (kernel32 is None)

    if _NATIVE_FILTER_INSTALLED:
        return False

    # Real defaults when not injected (only reached on Windows in practice).
    if kernel32 is None or dbghelp is None:
        if os.name != 'nt':
            return False
        try:
            if kernel32 is None:
                kernel32 = ctypes.windll.kernel32
            if dbghelp is None:
                dbghelp = ctypes.WinDLL('dbghelp')
        except Exception:
            return False

    try:
        EXCEPTION_POINTERS, _EXCEPTION_RECORD = _build_exception_structs(ctypes)
    except Exception:
        return False

    # A6: there is no PERHANDLED_EXCEPTION_FILTER type in ctypes; the callback for
    # SetUnhandledExceptionFilter is BOOL CALLBACK(PEXCEPTION_POINTERS) ->
    # LONG CALLBACK returning an EXCEPTION_DISPOSITION. Use WINFUNCTYPE
    # (CFUNCTYPE stand-in off-Windows so the fake-kernel32 path runs cross-platform).
    functype = getattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE)
    filter_proto = functype(ctypes.c_long, ctypes.POINTER(EXCEPTION_POINTERS))

    def _filter(exception_pointers_ptr):
        """Runs on the OS fault thread — minimal + fully guarded. Capture, then
        return EXCEPTION_EXECUTE_HANDLER (let normal terminate proceed)."""
        try:
            record = exception_pointers_ptr.contents.ExceptionRecord.contents
            code = record.ExceptionCode
            addr = record.ExceptionAddress or 0
            thread_id = threading.get_ident()
            dmp = _dump_minidump(exception_pointers_ptr, kernel32, dbghelp)
            _write_line('[FOR] NATIVE_FAULT code=0x%08X addr=0x%016X thread=%d dump=%s'
                        % (code & 0xFFFFFFFF, addr & 0xFFFFFFFFFFFFFFFF,
                           thread_id, dmp or '-'))
        except Exception:
            pass
        return EXCEPTION_EXECUTE_HANDLER

    _NATIVE_FILTER_RAW = _filter  # keep raw callable reachable (test hook)
    cb = filter_proto(_filter)
    _NATIVE_FILTER_REF = cb  # module-level STRONG REF — never GC'd (dangling-ptr crash)
    try:
        kernel32.SetUnhandledExceptionFilter(cb)
    except Exception:
        # Registration failed (e.g. fake without the method); drop refs.
        _NATIVE_FILTER_REF = None
        _NATIVE_FILTER_RAW = None
        return False
    _NATIVE_FILTER_INSTALLED = True
    _NATIVE_FILTER_IS_REAL = real_os_filter
    _write_line('[FOR] NATIVE_FILTER_ARMED os=windows')
    return True


# ──────────────────────────────────────────────────────────────────────────────
#  Public API (all guarded; none may raise).
# ──────────────────────────────────────────────────────────────────────────────

def install(log_name: str = _DEFAULT_LOG_NAME, log_path=None, install_native: bool = True) -> bool:
    """Idempotent master install. Returns True on success, False on graceful degrade.

    Opens/ensures the forensic handle, arms faulthandler, installs the Windows
    native fatal filter (Layer B) and a threading.excepthook wrapper, and
    registers an atexit 'process exit' marker. Called from ``start_api_server``
    ``__main__`` right after ``_install_stderr_tee()``. A ``False`` return means
    diagnostics are disabled and the server runs normally.

    ``log_path`` is an injectable override so tests can target a ``tmp_path`` file
    instead of the production ``logs/`` directory. ``install_native=False`` skips
    Layer B (the OS SetUnhandledExceptionFilter) — used only by tests that do not
    want to arm a real OS filter; the filter body is exercised via injected fakes.
    """
    global _INSTALLED, _LOG_PATH, _FAULTHANDLER_ARMED
    global _PREV_THREADING_HOOK, _THREADING_HOOK_INSTALLED
    try:
        # Kill switch: 0 disables the whole layer (server runs with no capture).
        if _forensics_disabled():
            return False
        with _LOG_LOCK:
            if _INSTALLED:
                return True
            path = Path(log_path) if log_path else _resolve_default_path(log_name)
            _LOG_PATH = path
            if not _open_handles(path):
                return False

            # Layer A: faulthandler on its own fd (A7), all threads.
            if _FAULTHANDLER_HANDLE is not None:
                try:
                    import faulthandler
                    faulthandler.disable()  # detach any prior binding before re-arming
                    faulthandler.enable(file=_FAULTHANDLER_HANDLE, all_threads=True)
                    _FAULTHANDLER_ARMED = True
                except Exception:
                    _FAULTHANDLER_ARMED = False

            _write_line('[FOR] INSTALL pid=%d python=%s path=%s'
                        % (os.getpid(), sys.version.split()[0], str(path)))

            # Item 3 Layer B (Windows only in the real path).
            if install_native and os.name == 'nt':
                try:
                    _install_native_fatal_filter()
                except Exception:
                    pass

            # Item 4: threading.excepthook wrapper (log, then delegate). Install
            # exactly once; save the previous hook so behaviour is preserved.
            if not _THREADING_HOOK_INSTALLED:
                try:
                    prev = threading.excepthook
                    _PREV_THREADING_HOOK = prev

                    def _threading_excepthook(args):
                        try:
                            exc_type = getattr(args, 'exc_type', None)
                            exc_value = getattr(args, 'exc_value', None)
                            exc_tb = getattr(args, 'exc_traceback', None)
                            tname = getattr(getattr(args, 'thread', None), 'name', '?')
                            with _LOG_LOCK:
                                if _ensure_open():
                                    _HANDLE.write(_format_line(
                                        'THREAD_EXCEPTHOOK',
                                        {'thread': tname,
                                         'exc_type': getattr(exc_type, '__name__', str(exc_type)),
                                         'msg': str(exc_value)}) + '\n')
                                    if exc_tb is not None:
                                        _HANDLE.write(''.join(traceback.format_tb(exc_tb)))
                                    _HANDLE.flush()
                        except Exception:
                            pass
                        try:
                            if prev is not None:
                                prev(args)
                        except Exception:
                            pass

                    threading.excepthook = _threading_excepthook
                    _THREADING_HOOK_INSTALLED = True
                except Exception:
                    pass

            # atexit 'process exit' marker (best-effort; skipped on hard kill).
            try:
                atexit.register(_atexit_marker)
            except Exception:
                pass

            # B3: informational size-cap note (never rotates).
            _maybe_warn_size_cap(path)

            _INSTALLED = True
            return True
    except Exception:
        return False


def mark(event: str, **fields) -> None:
    """Write one bracketed checkpoint (ENTER/COMPLETE/etc.). Lazy-inits the handle
    on first call. Never raises.

    These brackets are the diagnostic core: an ``*_ENTER`` with no matching follow-
    on marker pinpoints a death to the bracketed line range.
    """
    try:
        _write_line(_format_line(event, fields))
    except Exception:
        pass


def dump_all_threads(reason: str) -> None:
    """Snapshot every thread's stack to the forensic file, plus a reason line.

    Driven by the EXISTING SIGINT path (``handle_shutdown``) so every console-
    originated external termination leaves a "where-was-I" record. Never raises.
    """
    try:
        _write_line(_format_line('DUMP_ALL_THREADS_BEGIN', {'reason': reason}))
        frames = sys._current_frames()
        for tid, frame in frames.items():
            try:
                _write_line('--- thread %d ---' % tid)
                _write_line(''.join(traceback.format_stack(frame)).rstrip('\n').replace('\n', '\n    '))
            except Exception:
                pass
        _write_line(_format_line('DUMP_ALL_THREADS_END', {'frames': len(frames)}))
    except Exception:
        pass


def set_state_descriptor(fn) -> None:
    """Register a zero-arg callable returning a short state string for the heartbeat.

    The heartbeat reports whatever this returns, so a descriptor can surface the
    in-flight KV restore label etc. (see agent_cascade.state_ops.current_restore_label).
    None-safe and guarded: a non-callable (or None) clears the descriptor, this never
    raises, and it is just a replace (idempotent in effect).
    """
    global _STATE_DESCRIPTOR
    try:
        _STATE_DESCRIPTOR = fn if callable(fn) else None
    except Exception:
        pass


def _current_rss_kb():
    """Best-effort process RSS in KB, or None if psutil is unavailable. Never raises."""
    try:
        import psutil
        return psutil.Process().memory_info().rss // 1024
    except Exception:
        return None


def _heartbeat_loop(stop, interval_s) -> None:
    """Heartbeat thread body: emit one HEARTBEAT line every ``interval_s`` until
    ``stop`` is set. Each tick is fully guarded — a descriptor or psutil failure just
    drops that field (``_format_line`` omits None values), it never breaks the loop.
    """
    try:
        while not stop.is_set():
            try:
                desc = None
                fn = _STATE_DESCRIPTOR
                if fn is not None:
                    try:
                        desc = fn()
                    except Exception:
                        desc = None
                _write_line(_format_line(
                    'HEARTBEAT', {'state': desc, 'rss_kb': _current_rss_kb()}))
            except Exception:
                pass
            # Event.wait() is a sleep that wakes immediately on stop (no busy spin).
            if stop.wait(interval_s):
                break
    except Exception:
        pass


def start_heartbeat(interval_s: float = 5.0) -> None:
    """Start a DAEMON heartbeat thread (BUG_0353 last-state marker).

    Idempotent: a second call is a no-op. The thread is a daemon so it never blocks
    interpreter exit, and each tick does minimal work (format one line, write, flush)
    with no blocking allocation. Never raises: a bad interval falls back to the
    default, and any handle failure is swallowed inside _write_line. The thread is
    stopped by _reset_state (test teardown).
    """
    global _HEARTBEAT_STARTED, _HEARTBEAT_THREAD, _HEARTBEAT_STOP
    try:
        with _LOG_LOCK:
            if _HEARTBEAT_STARTED:
                return
            try:
                interval_s = float(interval_s)
            except Exception:
                interval_s = 5.0
            if not interval_s > 0:
                interval_s = 5.0
            stop = threading.Event()
            thread = threading.Thread(
                target=_heartbeat_loop, args=(stop, interval_s),
                name='crash_forensics_heartbeat', daemon=True)
            _HEARTBEAT_STOP = stop
            thread.start()
            _HEARTBEAT_THREAD = thread
            _HEARTBEAT_STARTED = True
    except Exception:
        pass


def _forensics_disabled() -> bool:
    """True when the CRASH_FORENSICS kill switch is 0 (mirror of install()). Never raises."""
    try:
        from agent_cascade import settings
        return int(getattr(settings, 'CRASH_FORENSICS', 1)) == 0
    except Exception:
        return False


def compress_rss_bracket(tag) -> None:
    """Emit one ``[FOR] COMPRESS_<TAG> rss_kb=…`` bracket line (BUG_0353 §6.2).

    A capture-only per-phase RSS reading at each compression boundary, so the 5 s
    heartbeat ambiguity becomes per-phase RSS deltas. Uppercases ``tag``; omits
    the rss_kb field gracefully if psutil is unavailable. Honors the kill switch.
    Never raises (all work is inside ``_write_line`` / guards).
    """
    try:
        if _forensics_disabled():
            return
        tag_str = str(tag).upper()
        _write_line(_format_line('COMPRESS_' + tag_str, {'rss_kb': _current_rss_kb()}))
    except Exception:
        pass


def start_compress_sampler() -> None:
    """Start a DAEMON 1 s RSS sampler (BUG_0353 §6.3), active only during /compress.

    Reuses the existing ``_heartbeat_loop`` body (same descriptor-read +
    ``_format_line`` + ``_write_line`` path) at a 1.0 s interval, so sampled lines
    carry ``state=… compress=<phase>`` once the descriptor is extended. Idempotent:
    a second call is a no-op. The compression phase marker (see
    ``agent_cascade.compression.forensics.set_compress_phase``) drives start/stop,
    bounding the extra lines to the compression window. Honors the kill switch.
    Never raises: any handle/threading failure is swallowed.
    """
    global _COMPRESS_SAMPLER_STARTED, _COMPRESS_SAMPLER_THREAD, _COMPRESS_SAMPLER_STOP
    try:
        if _forensics_disabled():
            return
        with _LOG_LOCK:
            if _COMPRESS_SAMPLER_STARTED:
                return
            stop = threading.Event()
            thread = threading.Thread(
                target=_heartbeat_loop, args=(stop, 1.0),
                name='crash_forensics_compress_sampler', daemon=True)
            _COMPRESS_SAMPLER_STOP = stop
            thread.start()
            _COMPRESS_SAMPLER_THREAD = thread
            _COMPRESS_SAMPLER_STARTED = True
    except Exception:
        pass


def stop_compress_sampler() -> None:
    """Stop the 1 s RSS sampler (no-op when not running). Bounded join so it can
    never hang the caller. Clears the sampler globals so a later compression can
    restart it. Never raises."""
    global _COMPRESS_SAMPLER_STARTED, _COMPRESS_SAMPLER_THREAD, _COMPRESS_SAMPLER_STOP
    try:
        # Signal stop OUTSIDE the forensic lock (same no-deadlock reasoning as the
        # heartbeat teardown) so the sampler's handle writes never race our cleanup.
        with _LOG_LOCK:
            stop = _COMPRESS_SAMPLER_STOP
            thread = _COMPRESS_SAMPLER_THREAD
            _COMPRESS_SAMPLER_STOP = None
            _COMPRESS_SAMPLER_THREAD = None
            _COMPRESS_SAMPLER_STARTED = False
        if stop is not None:
            try:
                stop.set()
            except Exception:
                pass
        if thread is not None:
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass
    except Exception:
        pass


def _atexit_marker() -> None:
    try:
        _write_line(_format_line('PROCESS_EXIT', {}))
    except Exception:
        pass


def _reset_state() -> None:
    """TEST-ONLY reset of the singleton so idempotency/degrade paths are testable
    in isolation. Not called from production code. Re-opens nothing; leaves the
    OS-armed native filter / faulthandler alone (those are process-lifetime)."""
    global _INSTALLED, _HANDLE, _FAULTHANDLER_HANDLE, _LOG_PATH, _FAULTHANDLER_ARMED
    global _PREV_THREADING_HOOK, _THREADING_HOOK_INSTALLED
    global _NATIVE_FILTER_REF, _NATIVE_FILTER_RAW, _NATIVE_FILTER_INSTALLED, _NATIVE_FILTER_IS_REAL
    global _STATE_DESCRIPTOR, _HEARTBEAT_STARTED, _HEARTBEAT_THREAD, _HEARTBEAT_STOP
    global _COMPRESS_SAMPLER_STARTED, _COMPRESS_SAMPLER_THREAD, _COMPRESS_SAMPLER_STOP
    # Stop the BUG_0353 heartbeat OUTSIDE the forensic lock first and wait (bounded)
    # for the tick loop to exit, so no heartbeat write races with — or reopens — the
    # handle we are about to close (Windows file-in-use). The loop's stop-check and
    # Event.wait are outside the lock, so this cannot deadlock; the join is capped at
    # 1s so teardown can never hang.
    stop = _HEARTBEAT_STOP
    thread = _HEARTBEAT_THREAD
    if stop is not None:
        try:
            stop.set()
        except Exception:
            pass
    if thread is not None:
        try:
            thread.join(timeout=1.0)
        except Exception:
            pass
    # Same teardown for the compression RSS sampler (shares the heartbeat loop body,
    # so its writes can reopen the handle too) before we close anything.
    sampler_stop = _COMPRESS_SAMPLER_STOP
    sampler_thread = _COMPRESS_SAMPLER_THREAD
    if sampler_stop is not None:
        try:
            sampler_stop.set()
        except Exception:
            pass
    if sampler_thread is not None:
        try:
            sampler_thread.join(timeout=1.0)
        except Exception:
            pass
    with _LOG_LOCK:
        _HEARTBEAT_STARTED = False
        _HEARTBEAT_THREAD = None
        _HEARTBEAT_STOP = None
        _COMPRESS_SAMPLER_STARTED = False
        _COMPRESS_SAMPLER_THREAD = None
        _COMPRESS_SAMPLER_STOP = None
        _STATE_DESCRIPTOR = None
        # Detach faulthandler from our fd BEFORE closing it: otherwise faulthandler
        # writes to a closed descriptor at worker exit (xdist 'Not properly terminated').
        try:
            import faulthandler
            faulthandler.disable()
        except Exception:
            pass
        if _HANDLE is not None:
            try:
                _HANDLE.close()
            except Exception:
                pass
        if _FAULTHANDLER_HANDLE is not None:
            try:
                _FAULTHANDLER_HANDLE.close()
            except Exception:
                pass
        _INSTALLED = False
        _HANDLE = None
        _FAULTHANDLER_HANDLE = None
        _LOG_PATH = None
        _FAULTHANDLER_ARMED = False
        _PREV_THREADING_HOOK = None
        _THREADING_HOOK_INSTALLED = False
        if _NATIVE_FILTER_IS_REAL:
            # F3: a real OS SetUnhandledExceptionFilter is registered. Dropping the
            # module-level callback ref would leave that pointer dangling (the known
            # console-guard-dangling-callback-xdist-av). Refuse the drop: keep the
            # refs held and INSTALLED=True (process-lifetime registration). Tests do
            # not arm the real filter, so this stays inert unless one ever does.
            pass
        else:
            _NATIVE_FILTER_REF = None
            _NATIVE_FILTER_RAW = None
            _NATIVE_FILTER_INSTALLED = False
            _NATIVE_FILTER_IS_REAL = False
