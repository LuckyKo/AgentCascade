"""On-demand ComfyUI server supervisor: probe -> launch -> ready -> idle-free.

Single source of truth for ComfyUI's cold-boot lifecycle. The ComfyUI backend
(``comfyui.py``) delegates to :func:`ensure_ready` inside ``preflight`` so a
render can boot a downed server; ``media_gen.dms_bound`` reads the resolver
helpers here so the holder-DMS shield covers the cold-boot window.

Leaf-ish module: standard library + ``httpx`` only. No engine imports, so the
state machine is unit-testable without a GPU or a real ``.bat`` — the clock,
HTTP, ``Popen`` and timer seams are injectable constructor arguments (house
style: constructor injection over monkeypatch).

Per-process state machine (``_state`` in {down, launching, up}) guarded by one
lock. AC runs a single server process that executes these tools; the launch
lock and idle timer are therefore per-process. A cross-process double-launch is
still safe (probe-first), and two supervisors idling at different times are
harmless (ComfyUI defers ``/free`` while the queue is busy).

Defaults are resolved in Python (``resolve_*`` helpers below), never relied
upon from the UI: the settings checkbox hydrate can't persist a default-OFF
toggle reliably, so the read-side default is the only declaration.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import httpx

from .base import _project_root
from agent_cascade.log import _AppLoggerProxy
from agent_cascade.shell_utils import guarded_windows_descendants, log_process_kill

logger = _AppLoggerProxy()

# ── read-side defaults / bounds (single source; clamping lives ONLY here) ──────
DEFAULT_LAUNCH_TIMEOUT = 600     # s — cold-boot budget, separate from comfyui.timeout
LAUNCH_TIMEOUT_MIN, LAUNCH_TIMEOUT_MAX = 120, 1800
DEFAULT_IDLE_UNLOAD_SECONDS = 600  # s — quiet window before freeing ComfyUI VRAM
IDLE_UNLOAD_SECONDS_MIN, IDLE_UNLOAD_SECONDS_MAX = 60, 3600

_PROBE_TIMEOUT = 2.0             # s — reachability/ready probe ceiling (AC1)
_LAUNCH_POLL_INTERVAL = 2.0      # s — ready-loop poll cadence
_FREE_TIMEOUT = 10.0             # s — /free request ceiling
_READY_PATH = '/system_stats'    # ComfyUI core: VRAM/RAM stats, 200 once ready
_FREE_PATH = '/free'             # ComfyUI core: "Unload Models" endpoint
_FREE_PAYLOAD = {'unload_models': True, 'free_memory': True}

# Boot crash / timeout diagnostics tail: keep the tail reachable, not the whole log.
_LOG_TAIL_LINES = 40

# Detach so the launched server survives AC restarts (the user may keep using it
# in the ComfyUI web UI). Windows-only flags; 0 elsewhere (and not passed there).
_DETACH_FLAGS = (
    (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    if os.name == 'nt' else 0
)


def resolve_auto_launch(block: Optional[dict]) -> bool:
    """auto_launch toggle, default OFF. Only a real bool changes it.

    Normalises to ``v if isinstance(v, bool) else False`` so a hand-edited
    non-bool (e.g. the string ``"false"``) can never flip a toggle ON — matching
    the UI's ``typeof raw === 'boolean'`` hydrate. OFF is the default so a
    server is never started as a surprise GPU spend.
    """
    value = (block or {}).get('auto_launch')
    return value if isinstance(value, bool) else False


def resolve_idle_unload(block: Optional[dict]) -> bool:
    """idle_unload toggle, default OFF; same bool-only normalisation as auto_launch."""
    value = (block or {}).get('idle_unload')
    return value if isinstance(value, bool) else False


def resolve_launch_timeout(block: Optional[dict]) -> float:
    """Cold-boot budget in seconds, clamped to [120, 1800], default 600.

    Clamping is applied here and nowhere else (no dead duplicate clamp at a
    call site). A non-numeric / absent value falls to the default.
    """
    value = (block or {}).get('launch_timeout')
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = DEFAULT_LAUNCH_TIMEOUT
    return float(max(LAUNCH_TIMEOUT_MIN, min(LAUNCH_TIMEOUT_MAX, seconds)))


def resolve_idle_unload_seconds(block: Optional[dict]) -> int:
    """Idle window before freeing VRAM, clamped to [60, 3600], default 600."""
    value = (block or {}).get('idle_unload_seconds')
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = DEFAULT_IDLE_UNLOAD_SECONDS
    return max(IDLE_UNLOAD_SECONDS_MIN, min(IDLE_UNLOAD_SECONDS_MAX, seconds))


def should_auto_launch(block: Optional[dict]) -> bool:
    """True only when a launch is BOTH wanted and possible.

    The gate shared by ``ensure_ready`` and ``media_gen.dms_bound`` (single
    source): auto_launch on AND a non-empty ``launch_command``.
    """
    command = (block or {}).get('launch_command')
    return bool(
        resolve_auto_launch(block)
        and isinstance(command, str)
        and command.strip()
    )


# ── injectable seams: production defaults ─────────────────────────────────────
class _WallClock:
    """Real clock: ``now`` + ``sleep`` advance together (production)."""
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, dt: float) -> None:
        time.sleep(dt)


def _default_http_get(url: str, timeout: float) -> httpx.Response:
    return httpx.get(url, timeout=timeout)


def _default_http_post(url: str, json: dict, timeout: float) -> httpx.Response:
    return httpx.post(url, json=json, timeout=timeout)


def _kill_process_tree(pid: int) -> None:
    """Best-effort kill of a detached ``cmd.exe`` shell and its children.

    Windows uses ``taskkill /T`` to reap the whole tree (the ComfyUI server is a
    grandchild of the launched shell); elsewhere plain ``kill``. Never raises —
    the caller already failed to reach the server, so cleanup is opportunistic.
    """
    if os.name == 'nt':
        try:
            # ``/T`` has no exclusion support: plain ``/F`` on the root when a
            # protected PID is in the closure or the closure is unprovable.
            _killable, _skipped, _ok = guarded_windows_descendants(pid, 'comfyui')
            tree_args = (['taskkill', '/F', '/T', '/PID', str(pid)]
                         if _ok and not _skipped
                         else ['taskkill', '/F', '/PID', str(pid)])
            log_process_kill('comfyui', pid, action='taskkill /F /T' if '/T' in tree_args else 'taskkill /F')
            subprocess.run(
                tree_args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return
        except OSError:
            pass
    try:
        log_process_kill('comfyui', pid, action='os.kill SIGKILL')
        os.kill(pid, 9)
    except OSError:
        pass


class _Supervisor:
    """Per-process ComfyUI server lifecycle (probe/launch/ready/idle-free)."""

    def __init__(self, *,
                 clock: Optional[_WallClock] = None,
                 http_get: Optional[Callable] = None,
                 http_post: Optional[Callable] = None,
                 popen: Optional[Callable] = None,
                 kill_proc: Optional[Callable] = None,
                 timer_factory: Optional[Callable] = None,
                 log_path: Optional[Path] = None) -> None:
        # Injectable seams (constructor injection over monkeypatch, per house style).
        self._clock = clock or _WallClock()
        self._http_get = http_get or _default_http_get
        self._http_post = http_post or _default_http_post
        self._popen = popen or subprocess.Popen
        self._kill_proc = kill_proc or _kill_process_tree
        self._timer_factory = timer_factory or threading.Timer
        self._log_path = log_path
        # Lifecycle state (guarded by ``_lock``; ``_cond`` lets secondary
        # callers await an in-flight launch instead of starting a second one).
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._state = 'down'            # 'down' | 'launching' | 'up'
        # Cached config from the last successful ensure_ready (drives the idle
        # timer, which has no block argument at activity_end time).
        self._url = ''
        self._idle_unload = False
        self._idle_unload_seconds = DEFAULT_IDLE_UNLOAD_SECONDS
        # Idle timer handle (guarded by ``_lock``).
        self._idle_timer: Optional[threading.Timer] = None
        # Activity accounting (separate lock so a busy server never blocks the
        # lifecycle lock and vice versa).
        self._activity_lock = threading.Lock()
        self._inflight_count = 0

    # ── reachability / readiness ──────────────────────────────────────────────
    def _probe_ready(self, url: str) -> bool:
        """True only when ``GET {url}/system_stats`` answers 2xx.

        A 500 (server up but still booting) is NOT ready — that is how the
        launch loop distinguishes "coming up" from "up" (AC3).
        """
        try:
            resp = self._http_get(f'{url}{_READY_PATH}', timeout=_PROBE_TIMEOUT)
            return 200 <= resp.status_code < 300
        except Exception:
            return False

    # ── public entry points ───────────────────────────────────────────────────
    def ensure_ready(self, block: Optional[dict]) -> None:
        """Make the ComfyUI server reachable, launching it only when configured.

        1. Probe. Up → cache config, arm idle unload, return.
        2. Down + (auto_launch off OR no launch_command) → RETURN SILENTLY. This
           preserves today's behaviour byte-for-byte: the "not reachable" error
           continues to surface from the backend's ``run()`` path, so callers and
           existing offline preflight tests are unaffected (AC1). Raising here
           would move the error earlier and break that contract.
        3. Down + auto-launch → launch once (idempotent across concurrent
           callers), wait for ready. Raises RuntimeError with a log tail on a
           boot crash or timeout — only reachable when auto_launch is ON.
        """
        block = block or {}
        url = block.get('url')
        if not url:
            # comfyui.preflight rejects a missing url before reaching us; a no-op
            # here keeps the helper safe to call directly.
            return
        if self._probe_ready(url):
            with self._lock:
                self._state = 'up'
            self._configure_idle(block, url)
            return
        if not should_auto_launch(block):
            return  # silent — the backend's run() still reports the down server
        self._launch_and_wait(url, block)
        self._configure_idle(block, url)

    def activity_start(self) -> None:
        with self._activity_lock:
            self._inflight_count += 1

    def activity_end(self) -> None:
        with self._activity_lock:
            self._inflight_count = max(0, self._inflight_count - 1)
        # A finished render re-arms the idle window from now.
        if self._idle_unload:
            self._arm_idle_timer(self._idle_unload_seconds)

    # ── launch (idempotent) ───────────────────────────────────────────────────
    def _launch_and_wait(self, url: str, block: dict) -> None:
        """Exactly one launch per cold boot, shared across concurrent callers."""
        launch_timeout = resolve_launch_timeout(block)
        with self._lock:
            while True:
                if self._state == 'up':
                    return
                if self._state == 'launching':
                    # Another thread owns this cold boot; await its outcome.
                    self._cond.wait()
                    continue
                # state == 'down': we are the launcher.
                self._state = 'launching'
                break
        # Launch + ready-wait OUTSIDE the lock so secondary callers can observe
        # the 'launching' state and wait on _cond rather than start a second Popen.
        try:
            self._do_launch(url, block, launch_timeout)
        except Exception:
            # ANY launch failure must reset the state machine and wake every waiter,
            # then re-raise. A boot failure raises RuntimeError (with the log tail);
            # but _do_launch can also raise OSError from Popen (e.g. a bad
            # launch_command directory) or from opening the log file. Without this
            # catch-all the state stays 'launching' and _cond.wait() (no timeout,
            # no other notifier) wedges every later ensure_ready forever -> a single
            # config typo becomes a permanent silent hang until restart. Re-raise the
            # original so the caller still sees the diagnostic.
            with self._lock:
                self._state = 'down'
                self._cond.notify_all()
            raise
        with self._lock:
            self._state = 'up'
            self._cond.notify_all()
        logger.info('ComfyUI server is up (auto-launched on demand)')

    def _do_launch(self, url: str, block: dict, launch_timeout: float) -> None:
        command = block['launch_command'].strip()
        log_path = self._resolve_log_path()
        logger.info(
            f'ComfyUI cold booting (up to {launch_timeout:.0f}s, log: {log_path})'
        )
        with open(log_path, 'ab') as log_file:
            popen_kwargs: dict = {
                'cwd': os.path.dirname(command) or None,
                'stdin': subprocess.DEVNULL,
                'stdout': log_file,
                'stderr': log_file,
            }
            if _DETACH_FLAGS:
                popen_kwargs['creationflags'] = _DETACH_FLAGS
            proc = self._popen(['cmd.exe', '/c', command], **popen_kwargs)
            deadline = self._clock.now() + launch_timeout
            while self._clock.now() < deadline:
                if proc.poll() is not None:      # boot crashed
                    raise RuntimeError(self._failure_message(
                        command, log_path,
                        f'ComfyUI launch process exited unexpectedly '
                        f'(exit code {proc.returncode})',
                    ))
                if self._probe_ready(url):
                    return
                self._clock.sleep(_LAUNCH_POLL_INTERVAL)
        # Never became ready: reap the shell tree, report with the log tail.
        self._kill_proc(proc.pid)
        raise RuntimeError(self._failure_message(
            command, log_path,
            f'ComfyUI server did not become ready within {launch_timeout:.0f}s',
        ))

    # ── idle unload ────────────────────────────────────────────────────────────
    def _configure_idle(self, block: dict, url: str) -> None:
        """Cache idle config after confirming the server is up, then arm/stop.

        Arming on every confirmed-up call lets an always-on server idle-free too.
        Turning idle_unload off (config change) stops any running timer.
        """
        enabled = resolve_idle_unload(block)
        self._url = url
        self._idle_unload = enabled
        self._idle_unload_seconds = resolve_idle_unload_seconds(block)
        if enabled:
            self._arm_idle_timer(self._idle_unload_seconds)
        else:
            self._cancel_idle_timer()

    def _arm_idle_timer(self, seconds: int) -> None:
        """(Re)schedule the idle-unload tick for ``seconds`` from now."""
        with self._lock:
            self._cancel_idle_timer_locked()
            timer = self._timer_factory(seconds, self._idle_unload_tick)
            try:
                timer.daemon = True
            except (AttributeError, ValueError):
                pass  # test factory may not expose daemon
            timer.start()
            self._idle_timer = timer

    def _cancel_idle_timer(self) -> None:
        with self._lock:
            self._cancel_idle_timer_locked()

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            try:
                self._idle_timer.cancel()
            except Exception:
                pass
            self._idle_timer = None

    def _idle_unload_tick(self) -> None:
        """Fire the ComfyUI /free endpoint, guarded by the in-flight count.

        Kill-safety (AC4): if any render is in flight we reschedule instead of
        freeing VRAM mid-job. Re-probe first so a server another process stopped
        is not posted to. ComfyUI itself ALSO defers /free while its queue is
        busy (server.py) — this counter and that deferral are two independent
        guards. The state stays 'up': the next render only pays a model reload.
        """
        with self._activity_lock:
            inflight = self._inflight_count
        if inflight > 0:
            self._arm_idle_timer(self._idle_unload_seconds)
            return
        if not self._probe_ready(self._url):
            return  # server is gone; nothing to free
        try:
            self._http_post(f'{self._url}{_FREE_PATH}',
                            json=_FREE_PAYLOAD, timeout=_FREE_TIMEOUT)
            logger.info('ComfyUI idle: freed model VRAM (process kept running)')
        except Exception as exc:
            logger.warning(f'ComfyUI idle unload failed: {exc}')

    # ── diagnostics helpers ────────────────────────────────────────────────────
    def _resolve_log_path(self) -> Path:
        if self._log_path is not None:
            return self._log_path
        return _project_root() / 'logs' / 'comfyui_launch.log'

    def _failure_message(self, command: str, log_path: Path, summary: str) -> str:
        """Actionable failure text: what happened, the launch command, log tail."""
        tail = _tail_lines(log_path)
        parts = [
            summary,
            f'launch_command: {command}',
            f'launch log: {log_path}',
        ]
        if tail:
            parts.append('--- log tail ---\n' + tail)
        return '\n'.join(parts)


def _tail_lines(path: Path, count: int = _LOG_TAIL_LINES) -> str:
    """Return the last ``count`` lines of ``path`` as text, or '' on any error.

    Reads only the last 8 KB (log tails are small) so a huge launch log cannot
    blow up the error message.
    """
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            data = handle.read()
        return '\n'.join(data.decode('utf-8', errors='replace').splitlines()[-count:])
    except OSError:
        return ''


# ── module-level singleton + thin API ──────────────────────────────────────────
# One supervisor per process (the launch lock + idle timer are per-process; see
# module docstring). Tests construct their own _Supervisor with fake seams.
_supervisor = _Supervisor()


def ensure_ready(block: Optional[dict]) -> None:
    """Delegate to the per-process supervisor (see ``_Supervisor.ensure_ready``)."""
    _supervisor.ensure_ready(block)


def activity_start() -> None:
    """Mark server-touching work started (guards idle unload against kills)."""
    _supervisor.activity_start()


def activity_end() -> None:
    """Mark server-touching work finished; re-arms the idle-unload window."""
    _supervisor.activity_end()
