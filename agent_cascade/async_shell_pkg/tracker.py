"""AsyncShellTracker — background shell process manager (moved verbatim from async_shell.py).

Phase 3c pure-move refactor. Top of the dependency DAG (imports task, windows, constants).

``KILL_WAIT_TIMEOUT`` is read as ``constants.KILL_WAIT_TIMEOUT`` (module-attribute access)
inside ``kill_task`` so that patching ``agent_cascade.async_shell_pkg.constants.
KILL_WAIT_TIMEOUT`` takes effect at call time. All other timing constants are imported
by name (they are never patched by tests).
"""

import atexit
import csv
import io
import os
import re
import subprocess
import threading
import time
import weakref
from typing import Dict, Iterable, List, Optional, Tuple

from agent_cascade.async_shell_pkg import constants
from agent_cascade.async_shell_pkg import job_registry
# Bare-name timing constants (never patched by tests). KILL_WAIT_TIMEOUT is deliberately
# NOT imported here — it is read via `constants.KILL_WAIT_TIMEOUT` so test patches take effect.
from agent_cascade.async_shell_pkg.constants import (DRAIN_THREAD_FLUSH_DELAY, LAUNCH_POLL_INTERVAL,
                                                     PROCESS_KILL_SETTLE_DELAY, SPAWN_PUBLISH_TIMEOUT,
                                                     SPAWN_THREAD_JOIN_TIMEOUT, VIEWER_EXIT_WAIT_TIMEOUT)
from agent_cascade.async_shell_pkg.task import AsyncShellTask, _elapsed_for_task, trim_command_echo
from agent_cascade.async_shell_pkg.windows import ON_WINDOWS, _send_windows_ctrl_c
from agent_cascade.log import logger
from agent_cascade.settings import (ASYNC_SHELL_DEFAULT_TIMEOUT, EARLY_OUTPUT_CHECK_TIMEOUT, HEARTBEAT_CHECK_INTERVAL,
                                    MAX_ASYNC_SHELL_PER_AGENT)
# BUG_0385 — async shell stall (wedge) watchdog idle-floor policy knobs. Read as module
# attributes so tests can monkeypatch them on the tracker namespace. See settings.py rationale.
from agent_cascade.settings import (ASYNC_SHELL_STALL_KILL_DEFAULT, ASYNC_SHELL_STALL_KILL_FRACTION,
                                    ASYNC_SHELL_STALL_WARN_FRACTION)
from agent_cascade.shell_utils import (DRAIN_THREAD_JOIN_TIMEOUT, build_protected_kill_pids, build_shell_env,
                                       configure_windows_utf8, drain_pipe_lines, git_autogc_hint_for_output)
from agent_cascade.tool_utils import truncate_with_spillover


class _PendingSpawn:
    """Placeholder Popen published to ``task.process`` before the real spawn returns.

    The real ``subprocess.Popen`` can block for several seconds on some platforms.
    To avoid stalling ``launch()`` and the tracking thread's early-completion check,
    a lightweight placeholder is published immediately; the real Popen is swapped in
    under ``task._lock`` once the spawn thread finishes.

    ``poll()`` returns ``None`` to mean "still starting" — readers that catch this
    placeholder simply keep polling until the swap lands. Pipe buffers hold all
    output until the drain threads start, so nothing is lost.

    Stub attributes (``pid``, ``stdin``, etc.) return safe placeholder values
    (e.g., ``pid=0``, ``stdin=None``) so accidental access does not raise
    ``AttributeError`` — callers that check truthiness will see "not available".
    """

    pid = 0
    returncode = None
    stdin = None
    stdout = None
    stderr = None

    def poll(self) -> None:
        """Return None to indicate the real process has not started yet."""
        return None


# ── Stdout-redirect detection (stall-watchdog exemption) ─────────────────────
# BUG_0689: the exemption keys on whether STDOUT (fd 1) is thrown away to a file —
# only then does the captured stdout/stderr streams stay empty and the heartbeat-
# based stall watchdog become spurious. So we classify the descriptor the redirect
# captures:
#   `> f` / `>> f`      default fd 1 -> stdout, counts
#   `1> f` / `1>> f`    explicit stdout, counts
#   `&> f` / `&>> f`    bash both-streams, counts (stdout is still captured)
#   `2> f` / `2>> f`    stderr only -> stdout STILL streams to the tracker, NOT an
#                       exemption (the historical false-positive that disabled the
#                       watchdog for any command merely suppressing stderr)
#   any other `N> f`    other fd, not stdout, does not count.
# fd-to-fd duplicates (2>&1, 1>&2, 2>&0) target a descriptor, not a file, so they
# are stripped before matching. Quoted argument spans are masked first so a `>`
# inside `echo "a > b"` / `echo 'a > b'` cannot false-positive; an unmatched quote
# is treated conservatively as "the rest is quoted" (no redirect), which only ever
# keeps the watchdog ON — a missed exemption costs an early stall-kill, never a
# hang. No clear stdout redirect -> None (pre-existing stall-watchdog behavior).
_FD_DUP_RE = re.compile(r'\d?>\s*&\s*\d')
# prefix group captures any digit/& glued to the operator so the fd is classifiable:
# None (default fd 1), '1' (stdout) or '&' (both streams) count; any other digit skips.
_STDOUT_REDIRECT_RE = re.compile(
    r'(?P<prefix>[0-9]+|&)?(?P<gt>>{1,2})\s*(?P<target>[^\s&>][^\s]*)'
)


def _mask_quoted_spans(command: str) -> str:
    """Return ``command`` with single- and double-quoted argument spans blanked to
    spaces (length-preserving) so redirect operators inside quotes are not matched.

    Backslash escapes the next char inside double quotes (``\\"`` does not close the
    quote); single quotes are literal. An unmatched quote makes the remainder count
    as quoted — the conservative fail-safe that keeps the stall watchdog enabled.
    """
    chars = list(command)
    n = len(command)
    i = 0
    while i < n:
        ch = command[i]
        if ch == "'":
            chars[i] = ' '
            j = i + 1
            while j < n and command[j] != "'":
                chars[j] = ' '
                j += 1
            if j < n:
                chars[j] = ' '
            i = j + 1          # unmatched single quote: j == n, remainder already masked
        elif ch == '"':
            chars[i] = ' '
            j = i + 1
            closed = False
            while j < n:
                c = command[j]
                if c == '\\':          # escape: blank backslash and the escaped char
                    chars[j] = ' '
                    if j + 1 < n:
                        chars[j + 1] = ' '
                        j += 2
                    else:
                        j += 1
                elif c == '"':
                    chars[j] = ' '
                    closed = True
                    break
                else:
                    chars[j] = ' '
                    j += 1
            i = j + 1 if closed else n  # unmatched double quote: remainder masked
        else:
            i += 1
    return ''.join(chars)


def _detect_file_redirect(command: str) -> Optional[str]:
    """Return the redirect target file path if ``command`` throws STDOUT away to a file.

    Counts ``> f``, ``>> f``, ``1> f``, ``1>> f`` and ``&> f``/``&>> f`` (both streams).
    Stderr-only redirects (``2> f`` / ``2>> f``) and other-fd redirects do NOT count —
    stdout still streams to the tracker, so the stall watchdog stays enabled. fd-to-fd
    duplicates (``2>&1`` and friends) are ignored and ``>``, ``>&`` ... inside quoted
    arguments are masked out. Returns ``None`` when no clear stdout-to-file redirect is
    found (any ambiguous / missed edge case falls back to the normal stall-watchdog behavior).
    """
    if '>' not in command:
        return None
    stripped = _FD_DUP_RE.sub(' ', _mask_quoted_spans(command))
    for match in _STDOUT_REDIRECT_RE.finditer(stripped):
        prefix = match.group('prefix')
        if prefix is None or prefix == '1' or prefix == '&':
            return match.group('target')
    return None


def _dead_shell_message(agent_name: str, tool_id: int) -> str:
    """Error message for control calls against a shell whose record was cleaned up.

    The shell has completed or crashed and its task entry is gone. The message must
    stay unambiguously terminal so agents do not misread it as transient and re-poll
    in a loop (see reports/async_shell_polling_bug_status.md). The "No running shell
    found" substring is asserted by tests and must be kept; the message is prefixed
    with "ERROR: " to match the tool-result error convention.
    """
    return (f"ERROR: No running shell found for agent '{agent_name}' with tool_id {tool_id} — "
            f"TERMINAL: this shell has completed or crashed and its record was cleaned up. "
            f"Do NOT poll again; the result is unobtainable from here (any completion message "
            f"was already queued). Continue without it.")


# Process-wide registry of live tracker instances for the atexit safety net.
# A single atexit callback (registered once per process) iterates this list so
# that tasks from EVERY tracker instance are cleaned up — not just the first
# one created (tests and pool restarts create multiple instances).
# Entries are WEAKREFS (memory-leak fix): a strong list is a permanent CPython
# GC root, so every registered tracker pinned its owning AgentPool — and thus
# all of that pool's message lists / tool results / LLM history buffers — forever.
# Neither gc.collect() nor pool.shutdown() could reclaim them while the process
# lived. The pool holds the strong refs (_async_shell_tracker / _cli_agent_tracker),
# so a live tracker's weakref resolves for the whole pool lifetime; a dead ref means
# the tracker (and its tasks) were already retired, so the atexit net has nothing to kill.
_ATRACKERS: 'list' = []  # list[weakref.ref[AsyncShellTracker]]
_ATEXIT_REGISTERED = [False]  # mutable guard so __init__ flips it without `global`

# BUG_0061: bounds for the completed-run store. A late __wait/__status after the live
# task is reaped should still return the buffered output, but we must not retain every
# run forever — cap entries per agent and drop records older than the TTL. 5 minutes is
# comfortably longer than the "agent busy with other tool calls" window that motivated
# this bug, while the size cap keeps memory flat for chatty agents.
COMPLETED_RUNS_MAX_ENTRIES = 64
COMPLETED_RUNS_TTL = 300.0  # seconds


def _prune_dead_refs() -> None:
    """Drop weakref entries whose tracker object has already been collected.

    Keeps ``_ATRACKERS`` bounded to live trackers. Callers resolve each ref before
    use; a dead ref has no owner left and no live tasks to clean up. Mutates the
    list in place (slice assignment) so existing module-level references — and the
    test save/restore — observe the pruned list rather than a rebound one.
    """
    _ATRACKERS[:] = [r for r in _ATRACKERS if r() is not None]


def _atexit_kill_all_trackers() -> None:
    """Single process-wide atexit hook: kill live tasks in every still-alive tracker."""
    _prune_dead_refs()
    for ref in list(_ATRACKERS):
        tracker = ref()
        if tracker is None:  # tracker already collected: nothing left to kill
            continue
        try:
            tracker._atexit_kill_all()
        except Exception as e:  # atexit must never raise or hang shutdown
            logger.debug(f"[AsyncShell] atexit cleanup failed for a tracker instance: {e}")


class AsyncShellTracker:
    """Manages background shell processes across all agents.

    Singleton per AgentPool — one tracker instance shared by all agents in the pool.
    Each agent has its own counter for tool_ids (simple 1,2,3... numbering).

    Attributes:
        _id_counters: Per-agent counter dict {agent_name: next_id}
        _tasks: Active tasks dict {agent_name: {tool_id: AsyncShellTask}}
        _lock: Lock protecting _id_counters and _tasks mutations
        _pool: Reference to AgentPool for enqueueing messages
    """

    # ── Label hooks ───────────────────────────────────────────────────────────
    # A non-shell runner (CliAgentTracker) overrides these to relabel every
    # user-facing string instead of copying get_status / kill_task /
    # _build_completion_header wholesale. Every default reproduces shell_cmd's
    # output byte-for-byte, so the shell path is unaffected.
    _TOOL_NAME: str = 'shell_cmd'                   # ⟨{name} completed⟩ / status / heartbeat prefixes
    _RUN_NOUN: str = 'Shell'                        # leading noun of "Shell killed …" control messages
    _RUN_NOUN_LOWER: str = 'shell'                  # the lone lowercase noun ("Ctrl+C sent to shell")
    _SPILLOVER_TOOL_NAME: str = 'shell_cmd_async'   # spillover-file naming for truncated output
    _SHOW_HEARTBEAT_LINE: bool = True               # gate get_status's "Heartbeat interval:" line
    _SHOW_COMMAND_LINE: bool = True                 # gate get_status's "Command:" line

    def _dead_run_message(self, agent_name: str, tool_id: int) -> str:
        """Terminal message for a run whose record was cleaned up.

        Default is the module-level shell message. Subclasses override to relabel
        the whole string — the override and the default are intentionally
        structurally independent (no substring rewrite is composed on top).
        """
        return _dead_shell_message(agent_name, tool_id)

    def _timeout_header_line(self, timeout_val, elapsed: float) -> str:
        """Second line of the timeout completion header (below the Tool-ID line)."""
        return (f"Timed out after {timeout_val}s ({elapsed:.1f}s total). "
                f"All child processes terminated.")

    def _timeout_hint(self, task: 'AsyncShellTask') -> str:
        """Optional actionable hint appended to a timed-out completion.

        Shell appends the git-autogc hint; non-shell runners override to return
        '' so a shell-only hint never reaches them.
        """
        return git_autogc_hint_for_output('\n'.join(self._get_combined_output(task)))

    # ── Stall watchdog hooks (BUG_0343 / BUG_0385) ─────────────────────
    # Shell enables an idle floor derived from task.timeout so a wedged-but-alive child (alive,
    # zero new output) is closed BEFORE the deadline; the timeout stays the unconditional
    # top-down tree-kill backstop. Rationale + threshold derivation: the ASYNC_SHELL_STALL_*
    # constants in settings.py. 0 disables the watchdog (legacy).
    def _stall_warn_seconds(self, task: 'AsyncShellTask') -> float:
        """Seconds of output silence before __status reports "STALLED" (0 = off).

        Derived as a fraction of the kill floor, so it always precedes the kill. Status/
        log only — never terminates the run by itself.
        """
        kill = self._stall_kill_seconds(task)
        return ASYNC_SHELL_STALL_WARN_FRACTION * kill

    def _stall_kill_seconds(self, task: 'AsyncShellTask') -> float:
        """Seconds of output silence before the async shell is terminated (0 = off).

        Threshold derivation + rationale: see ASYNC_SHELL_STALL_* in settings.py.
        """
        if ASYNC_SHELL_STALL_KILL_DEFAULT <= 0:
            return 0.0
        # 1s clamp so a tiny timeout never asks us to reap on sub-second silence. If the clamp
        # dominates (timeout so small that min(...) >= timeout), the _poll_loop timeout branch
        # fires at the deadline instead — still a single tree-kill (killed/kill_in_progress).
        cap = max(1.0, ASYNC_SHELL_STALL_KILL_FRACTION * task.timeout)
        return min(ASYNC_SHELL_STALL_KILL_DEFAULT, cap)

    def _status_progress_lines(self, task: 'AsyncShellTask', *, elapsed: float,
                               silent_for: float, has_output: bool) -> List[str]:
        """Extra status lines describing output progress (default: none).

        Returned lines are appended verbatim to ``get_status`` while the run is still
        active. The default returns [] so shell status output is unchanged.
        """
        return []

    def _stall_header_line(self, task: 'AsyncShellTask', elapsed: float) -> str:
        """Second line of a stall-kill completion header (only used when stalled=True)."""
        silent = getattr(task, 'stall_seconds', 0.0) if task is not None else 0.0
        return (f"Stalled: no new output for {silent:.0f}s ({elapsed:.1f}s total). "
                f"Process terminated by the stall watchdog.")


    def _completion_body(self, agent_name: str, tool_id: int, header: str, *,
                        timed_out: bool = False, error: Optional[str] = None) -> str:
        """Turn the completion header into the final delivered body (error route).

        Default returns the header unchanged. The standalone error route composes:
        ``header → self._completion_body(...) → self._deliver_completion(...)`` so a
        subclass can persist + trust-wrap here without overriding ``_send_completion_message``.
        """
        return header

    def __init__(self, pool=None):
        """Initialize the async shell tracker.

        Args:
            pool: Optional reference to AgentPool instance for message injection.
        """
        self._id_counters: Dict[str, int] = {}
        self._tasks: Dict[str, Dict[int, AsyncShellTask]] = {}
        # BUG_0061: short-lived record of recently-completed runs so a late __wait /
        # __status (after the live task was reaped from _tasks) can still return the
        # buffered output instead of "No running shell found". Bounded by size + TTL.
        self._completed_runs: Dict[str, Dict[int, dict]] = {}
        self._lock = threading.Lock()
        self._pool = pool

        # Register the process-wide atexit safety net ONCE, and track this instance
        # so tasks from EVERY tracker (tests, pool restarts create multiple) are
        # cleaned up on shutdown. See _atexit_kill_all_trackers / _atexit_kill_all.
        # We store a WEAKREF so a retired tracker never pins its owning pool (the
        # registry is a process-global GC root), and prune dead refs opportunistically
        # so the list stays bounded across pool restarts in a long-lived process.
        if not _ATEXIT_REGISTERED[0]:
            _ATEXIT_REGISTERED[0] = True
            atexit.register(_atexit_kill_all_trackers)
        _prune_dead_refs()
        _ATRACKERS.append(weakref.ref(self))
        # Boot-time orphan sweep (background, off the init critical path) —
        # only when the durable registry is enabled; default-off is inert.
        self._job_registry_dir: Optional[str] = None  # test/override hook
        self._sweep_thread: Optional[threading.Thread] = None
        if self._durable_enabled():
            self._start_job_sweep()

    def _durable_enabled(self) -> bool:
        """Pool-level durable-registry gate (default off)."""
        pool = self._pool
        if pool is None:
            return False
        # `is True` (not truthiness): a bare MagicMock pool auto-creates a
        # truthy child attribute, which must not silently enable the feature.
        return getattr(pool, '_enable_async_shell_durable_registry', False) is True

    def _registry_base_dir(self) -> Optional[str]:
        """Directory holding async_shell_jobs/ (test hook wins, else pool logs)."""
        if self._job_registry_dir:
            return self._job_registry_dir
        try:
            from agent_cascade.instance_id import get_session_log_dir
            return str(get_session_log_dir(self._pool))
        except Exception:
            return None

    def _record_durable_job(self, task: 'AsyncShellTask', proc) -> None:
        """Append one registry record for a just-spawned process (best-effort)."""
        try:
            base = self._registry_base_dir()
            if not base:
                return
            creation_time, process_name = '', ''
            if ON_WINDOWS:
                current = self._get_windows_pid_ctimes([proc.pid])
                if proc.pid in current:
                    creation_time, process_name = current[proc.pid]
            try:
                pgid = os.getpgid(proc.pid)
            except Exception:
                pgid = proc.pid
            if not ON_WINDOWS and pgid == proc.pid:
                creation_time = 'posix-session-leader'
            job_registry.append_record(base, {
                'pid': proc.pid,
                'pgid': pgid,
                'creation_time': creation_time,
                'process_name': process_name,
                'agent': task.agent_name,
                'tool_id': task.tool_id,
                'command': task.command,
                'output_file': task.redirect_target,
                'started_at': task.start_time,
                'timeout': task.timeout,
            })
        except Exception as e:  # registry failure must never break a spawn
            logger.debug(f"[AsyncShell] Durable registry record failed: {e}")

    def _fingerprint_for(self, pid: int) -> Optional[str]:
        """Live creation-time fingerprint for ``pid`` (None = dead/unanswerable).

        Windows reuses the spawn-time query; POSIX has no creation-time
        source, so a live session leader (pgid == pid) is the identity proof
        and its fingerprint is the sentinel 'posix-session-leader'.
        """
        if ON_WINDOWS:
            current = self._get_windows_pid_ctimes([pid])
            return current[pid][0] if pid in current else None
        try:
            os.kill(pid, 0)
            return 'posix-session-leader' if os.getpgid(pid) == pid else None
        except OSError:
            return None

    def sweep_orphans(self) -> int:
        """Kill fingerprint-matching registry orphans and reap every record.

        Synchronous core of the boot sweep; errors are logged, never fatal.
        """
        base = self._registry_base_dir()
        if not base:
            return 0
        try:
            return job_registry.sweep(
                base, fingerprint_of=self._fingerprint_for,
                kill=self._kill_registry_record)
        except Exception as e:
            logger.debug(f'[AsyncShell] Orphan sweep failed: {e}')
            return 0

    def _kill_registry_record(self, record: dict) -> None:
        """Kill one verified orphan via the guarded tree-kill path."""
        class _OrphanProc:
            def __init__(self, pid: int):
                self.pid = pid
            def poll(self):
                return None  # fingerprint already proved it alive
        self._kill_process_tree(_OrphanProc(record['pid']),
                                record.get('agent', 'unknown'),
                                record.get('tool_id', 0))

    def _start_job_sweep(self) -> None:
        """Launch the one-shot orphan sweep on a daemon thread."""
        def _run():
            try:
                self.sweep_orphans()
            except Exception as e:
                logger.debug(f'[AsyncShell] Boot orphan sweep failed: {e}')
        self._sweep_thread = threading.Thread(
            target=_run, daemon=True, name='async_shell_job_sweep')
        self._sweep_thread.start()

    # ────────────────────────────────────────────────────────────────
    def _atexit_kill_all(self) -> None:
        """Interpreter-shutdown safety net: kill every still-running tracked task.

        If the owning process (e.g. a pytest-xdist worker) dies without calling
        kill_task, its child shells are orphaned and loop forever (``ping -t`` is
        infinite). This hook runs on atexit and force-kills any live OS processes.

        Deliberately simple: plain ``taskkill /F /T`` per task (covers the
        cmd.exe→child tree, which is the real orphan case). We do NOT use
        _get_windows_descendant_pids here — PowerShell startup is too slow for an
        exit hook. Every step is time-bounded (~2s per task, ~5s total) and wrapped
        in try/except so this can never hang shutdown or raise from atexit.
        """
        deadline = time.time() + 5.0  # total budget — atexit must not hang shutdown
        try:
            with self._lock:
                all_tasks = [task for agent in self._tasks.values() for task in agent.values()]
            for task in all_tasks:
                if time.time() >= deadline:
                    logger.debug('[AsyncShell] atexit cleanup budget exhausted; skipping remaining tasks')
                    break
                try:
                    with task._lock:
                        proc = task.process
                    if proc is None or isinstance(proc, _PendingSpawn):
                        continue
                    if proc.poll() is not None:
                        continue  # already finished
                    logger.debug(f"[ProcessKill] atexit: killing pid={proc.pid}")
                    if ON_WINDOWS:
                        # ``/T`` has no exclusion support: plain ``/F`` when a
                        # protected PID is in the closure (gate is best-effort
                        # at shutdown; /F on the root only is the safe fallback).
                        tree_args = (['taskkill', '/F', '/T', '/PID', str(proc.pid)] if AsyncShellTracker._tree_flag_safe(proc.pid) else ['taskkill', '/F', '/PID', str(proc.pid)])
                        subprocess.run(
                            tree_args,
                            capture_output=True, timeout=2, text=True,
                        )
                    else:
                        try:
                            import signal
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except OSError:
                            proc.kill()
                except Exception as e:
                    logger.debug(f"[AsyncShell] atexit cleanup failed for task {task.tool_id}: {e}")
        except Exception as e:
            # Never raise from an atexit hook.
            logger.debug(f"[AsyncShell] atexit kill-all aborted: {e}")

    # ────────────────────────────────────────────────────────────────
    def _next_id(self, agent_name: str) -> int:
        """Get the next tool_id for an agent (thread-safe)."""
        with self._lock:
            current = self._id_counters.get(agent_name, 0)
            current += 1
            self._id_counters[agent_name] = current
            return current

    # ────────────────────────────────────────────────────────────────
    def _get_task(self, agent_name: str, tool_id: int) -> Optional[AsyncShellTask]:
        """Get a task by agent name and tool_id (thread-safe read)."""
        with self._lock:
            return self._tasks.get(agent_name, {}).get(tool_id)

    # ────────────────────────────────────────────────────────────────
    def _record_completed_run(self, agent_name: str, tool_id: int, task: 'AsyncShellTask') -> None:
        """Snapshot a just-finished task into the bounded completed-run store (BUG_0061).

        Called from the tracking thread's finally block right before the task is popped
        from _tasks. Captures enough to answer a late __wait/__status: exit code, elapsed
        seconds, and the full buffered stdout+stderr text. The store is capped at
        COMPLETED_RUNS_MAX_ENTRIES per agent and pruned by COMPLETED_RUNS_TTL so it can
        never grow unbounded even if agents churn through many short commands.
        """
        if task is None:
            return
        try:
            with task._lock:
                rc = task.return_code
                elapsed = time.time() - task.start_time
                combined = list(task.stdout_lines) + list(task.stderr_lines)
            output = '\n'.join(l for l in combined if l.strip()) or None
            record = {
                'return_code': rc,
                'elapsed': elapsed,
                'output': output,
                'completed_at': time.time(),
            }
        except Exception as e:
            logger.debug(f'[AsyncShell] _record_completed_run failed for {agent_name} '
                         f'tool_id={tool_id}: {e}')
            return
        with self._lock:
            agent_runs = self._completed_runs.setdefault(agent_name, {})
            agent_runs[tool_id] = record
            # Prune by TTL first (cheap), then enforce the size cap by dropping oldest.
            now = time.time()
            stale = [tid for tid, r in agent_runs.items()
                     if now - r.get('completed_at', 0) > COMPLETED_RUNS_TTL]
            for tid in stale:
                agent_runs.pop(tid, None)
            if len(agent_runs) > COMPLETED_RUNS_MAX_ENTRIES:
                # Drop the oldest entries beyond the cap.
                overflow = len(agent_runs) - COMPLETED_RUNS_MAX_ENTRIES
                oldest = sorted(agent_runs.items(), key=lambda kv: kv[1].get('completed_at', 0))
                for tid, _ in oldest[:overflow]:
                    agent_runs.pop(tid, None)

    def _get_completed_run(self, agent_name: str, tool_id: int) -> Optional[dict]:
        """Return the completed-run record for a reaped task, or None (thread-safe read)."""
        with self._lock:
            return self._completed_runs.get(agent_name, {}).get(tool_id)

    # ────────────────────────────────────────────────────────────────
    def _active_count(self, agent_name: str) -> int:
        """Count active (non-completed) tasks for an agent."""
        with self._lock:
            return len(self._tasks.get(agent_name, {}))

    # ────────────────────────────────────────────────────────────────
    def _get_shell_char_limit(self) -> int:
        """Get shell output char limit from pool config.

        Reads shell_char_limit from llm_cfg to align with sync mode behavior.
        Default is 2048, matching the sync shell_cmd default.

        Returns:
            Character limit for shell output truncation (positive int).
            Returns -1 if configured that way (no limit).
        """
        if self._pool:
            llm_cfg = getattr(self._pool, 'llm_cfg', {})
            val = llm_cfg.get('shell_char_limit')
            if val is not None and isinstance(val, (int, float)):
                return int(val)
        return 2048  # default matching sync mode

    # ────────────────────────────────────────────────────────────────
    def has_active_tasks(self, agent_name: str) -> bool:
        """Check if there are active (non-completed) async shell tasks for an agent.

        Used by AgentPool.has_pending() to determine if an agent should SLEEP
        while waiting for background shell commands to complete.

        A task whose process has finished but whose completion message has not yet
        been enqueued (BUG_0156) is ALSO reported active: ``task.completed`` flips
        before the drain-thread joins and message build, and reporting "no pending
        tools" in that window sent a SLEEPING agent to COMPLETING→IDLE, leaving the
        late result unprocessed in its queue.

        Thread safety: self._lock protects _tasks dict structure only.
        Individual task state (task.completed/completion_delivered) is protected
        by task._lock. We snapshot the task dict reference under self._lock, then
        iterate and read each task's state under its own lock.
        """
        with self._lock:
            agent_tasks = dict(self._tasks.get(agent_name, {}))
        # Read task state under task._lock for thread safety
        for task in agent_tasks.values():
            with task._lock:
                if not task.completed or not task.completion_delivered:
                    return True
        return False

    # ────────────────────────────────────────────────────────────────
    def launch(
        self,
        agent_name: str,
        command: str,
        heartbeat_interval: float = -1.0,
        timeout: int = ASYNC_SHELL_DEFAULT_TIMEOUT,
        cwd: Optional[str] = None,
        console_window: bool = False,
        durable: bool = False,
    ) -> Tuple[int, int, Optional[List[str]], bool, Optional[int]]:
        """Launch a shell command in the background.

        Briefly polls after launch (up to 500ms) for early output or completion.
        A dedicated tracking thread monitors the process for heartbeats and completion.

        Args:
            agent_name: Which agent owns this task
            command: Shell command string to execute
            heartbeat_interval: Seconds between heartbeat updates (-1 = only notify on completion)
            timeout: Max seconds before killing the process tree
            cwd: Working directory (resolved by caller before passing here)
            console_window: If True, pop a visible console window on Windows. Default is False.

        Returns:
            Tuple of (tool_id, pid, early_output, completed_early, return_code):
              - tool_id: Simple counter per agent.
              - pid: OS process ID (0 if the process hadn't started by the time the launch wait expired).
              - early_output: List of non-empty output lines captured during launch wait, or None.
              - completed_early: True if the command finished within the launch wait period.
              - return_code: Exit code if completed_early is True, else None.

        Raises:
            ValueError: If the agent already has MAX_ASYNC_SHELL_PER_AGENT active tasks.
        """
        # Enforce per-agent concurrency limit
        if self._active_count(agent_name) >= MAX_ASYNC_SHELL_PER_AGENT:
            raise ValueError(f"Agent '{agent_name}' already has {MAX_ASYNC_SHELL_PER_AGENT} "
                             f"async shell commands running. Wait for one to finish or kill it first.")

        # Clamp invalid heartbeat intervals to -1 (completion-only mode)
        if heartbeat_interval < -1:
            logger.debug(f"[AsyncShell] Invalid heartbeat_interval={heartbeat_interval} for "
                         f"{agent_name}, clamping to -1 (completion only)")
            heartbeat_interval = -1

        # Opt-out override (e.g. test harnesses): force no console window regardless of caller state.
        # Does NOT change production defaults — only takes effect when this env var is set truthy.
        if console_window and os.getenv('AGENT_CASCADE_DISABLE_ASYNC_SHELL_CONSOLE_WINDOW',
                                        '').strip() not in ('', '0', 'false', 'False'):
            console_window = False

        tool_id = self._next_id(agent_name)

        task = AsyncShellTask(
            tool_id=tool_id,
            agent_name=agent_name,
            command=command,
            heartbeat_interval=heartbeat_interval,
            timeout=timeout,
            console_window=console_window,
            redirect_target=_detect_file_redirect(command),
            durable=bool(durable or self._durable_enabled()),
        )

        # Register the task before launching so tracking thread can find it
        with self._lock:
            self._tasks.setdefault(agent_name, {})[tool_id] = task

        # Spawn the tracking thread (daemon so it doesn't block process exit)
        tracker_thread = threading.Thread(
            target=self._track_task,
            args=(agent_name, tool_id, command, cwd),
            daemon=True,
            name=f'async_shell_tracker_{agent_name}_{tool_id}',
        )
        tracker_thread.start()

        # Briefly poll for early output or completion to avoid redundant messages.
        # The tracking thread now polls immediately (no blocking wait), so it can detect
        # fast completions and set task.completed before we check here. If we see
        # completed=True, we set completed_at_launch=True so the tracking thread skips
        # sending any messages (heartbeats, output, completion).
        try:
            pid, early_output, completed_early, return_code = self._get_launch_result(
                agent_name, tool_id, timeout=EARLY_OUTPUT_CHECK_TIMEOUT)
        finally:
            # Always signal tracking thread that launch check is complete, even on exception.
            # This prevents deadlock if _get_launch_result raises unexpectedly.
            task.launch_check_done.set()

        return tool_id, pid, early_output, completed_early, return_code

    # ────────────────────────────────────────────────────────────────
    def _get_launch_result(
            self,
            agent_name: str,
            tool_id: int,
            timeout: float = EARLY_OUTPUT_CHECK_TIMEOUT) -> Tuple[int, Optional[List[str]], bool, Optional[int]]:
        """Briefly poll after launch for early output or completion.

        After spawning the tracking thread, waits up to `timeout` seconds checking
        if the process has already produced output or finished. This avoids sending
        a redundant "launched" message when a command completes very quickly.

        Three possible outcomes:
        - Process started and completed within timeout: returns pid, output (if any), True, return_code
        - Process started with output but still running: returns pid, output lines, False, None
        - Timeout elapsed before process started: returns 0, None, False, None (normal launched behavior)

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier
            timeout: Maximum seconds to wait (default EARLY_OUTPUT_CHECK_TIMEOUT)

        Returns:
            Tuple of (pid, early_output_lines_or_None, completed_early_bool, return_code_or_None).
            pid is 0 if the process hasn't started yet. If completion was detected early,
            sets task.completed_at_launch=True so the tracking thread skips all messages.
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            logger.warning(f"[AsyncShell] Task not found during launch result check: "
                           f"{agent_name} tool_id={tool_id}")
            return 0, None, False, None

        start_wait = time.time()
        while True:
            pid = 0
            early_output = None
            completed_early = False
            return_code = None
            process_started = False
            with task._lock:
                # Bounded wait: applies whether or not the process has started yet.
                # A spawn that never publishes must not spin forever here.
                if time.time() - start_wait >= timeout:
                    break

                # Wait until process has actually started
                if task.process is not None:
                    process_started = True
                    pid = task.pid
                    combined = list(task.stdout_lines) + list(task.stderr_lines)
                    # Filter empty lines, mirroring _format_output_text's logic (returns list here, not joined string)
                    early_output = [l for l in combined if l.strip()] if combined else None
                    completed_early = task.completed
                    return_code = task.return_code

                    # If already completed, mark it so tracking thread skips all messages.
                    # The caller will return the full result inline instead.
                    if completed_early:
                        task.completed_at_launch = True

                    # Update heartbeat position so subsequent heartbeats don't resend
                    # lines already shown in the launch message.
                    if early_output is not None:
                        task.last_heartbeat_sent_pos = len(combined)

            if not process_started:
                # Sleep OUTSIDE the task lock so a concurrent get_status/__status never
                # blocks on the launch-time check.
                time.sleep(LAUNCH_POLL_INTERVAL)
                continue

            # Got process info — if completed, return immediately.
            # If we have output but not completion, keep polling briefly to see if
            # completion is detected (for fast commands like echo). Only return with
            # early_output if timeout is about to expire without completion.
            if completed_early:
                logger.info(f"[AsyncShell] Early completion detected for {agent_name} "
                            f"tool_id={tool_id}, PID={pid}, rc={return_code}")
                return pid, early_output, completed_early, return_code

            # Process started but not yet completed — continue polling briefly.
            # This allows fast commands to be detected as complete even after output arrives.
            time.sleep(LAUNCH_POLL_INTERVAL)

        # Timeout elapsed — do one final check in case process completed right at the boundary.
        with task._lock:
            if task.process is not None:
                combined = list(task.stdout_lines) + list(task.stderr_lines)
                final_output = [l for l in combined if l.strip()] if combined else None
                pid = task.pid

                # Check completion one last time before giving up
                if task.completed:
                    task.completed_at_launch = True
                    return pid, final_output, True, task.return_code

                # Mark output as shown so tracking thread doesn't resend it
                if final_output is not None:
                    task.last_heartbeat_sent_pos = len(combined)

                return pid, final_output, False, None
            return 0, None, False, None

    # ────────────────────────────────────────────────────────────────
    @staticmethod
    def _format_output_text(lines: List[str]) -> str:
        """Filter empty lines and join into output text.

        Used by both _send_heartbeat and _get_remaining_output_text to avoid duplication.
        """
        output_lines = [line for line in lines if line.strip()]
        return '\n'.join(output_lines) if output_lines else ''

    # ────────────────────────────────────────────────────────────────
    def _truncate_output(self, output_text: str, agent_name: str, where: str) -> str:
        """Truncate output text to shell_char_limit via mid-mode spillover.

        Shared by _send_heartbeat, _get_remaining_output_text and get_status.
        Returns the text unchanged when shell_char_limit is disabled, the pool has
        no operation_manager/base_dir, or truncate_with_spillover raises — a
        truncation failure must never break the caller, so the raw text is always
        returned. `where` labels the call site in the debug log only.
        """
        char_limit = self._get_shell_char_limit()
        if char_limit > 0:
            try:
                base_dir = self._pool.operation_manager.base_dir if self._pool and hasattr(
                    self._pool, 'operation_manager') else None
                if base_dir:
                    output_text = truncate_with_spillover(
                        output_text,
                        char_limit,
                        instance_name=agent_name,
                        tool_name=self._SPILLOVER_TOOL_NAME,
                        base_dir=base_dir,
                        operation_mode='mid',
                    )
            except Exception as e:
                logger.debug(f"[AsyncShell] truncate_with_spillover failed in {where} for {agent_name}: {e}")
        return output_text

    # ────────────────────────────────────────────────────────────────
    def _spawn_process(self, agent_name: str, tool_id: int, command: str, cwd: Optional[str]) -> 'AsyncShellTask':
        """Launch the subprocess and configure pipe drain threads.

        Args:
            agent_name: Owner agent name (for logging).
            tool_id: Task identifier (for logging).
            command: Shell command string.
            cwd: Working directory path.

        Returns:
            The AsyncShellTask with process, PID, and drain threads attached.
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            logger.debug(f"[AsyncShell] Task not found at spawn: {agent_name} tool_id={tool_id}")
            raise RuntimeError(f"Task {agent_name}/{tool_id} vanished before spawn")

        original_command = command
        creationflags = 0
        # BUG_0139: includes Windows UTF-8 setup and disables git auto-gc so a
        # background "geometric repack" cannot hold the pipes open past timeout.
        env = build_shell_env()

        if ON_WINDOWS:
            # Add -NoProfile to PowerShell commands to suppress profile.ps1 loading errors.
            # Transform from original_command first, then apply UTF-8 config once to the
            # final command (the earlier configure result was discarded for PowerShell).
            if original_command.strip().lower().startswith('powershell'):
                # Insert -NoProfile after powershell executable name (handles paths like C:\...\powershell.exe)
                command = re.sub(
                    r'^(powershell(?:\.exe)?\s+)(?!.*-NoProfile)',
                    r'\1-NoProfile ',
                    original_command,
                    count=1,
                    flags=re.IGNORECASE,
                )
            # Use shared UTF-8 config with console window popup for async shells
            command, creationflags = configure_windows_utf8(command, create_new_console=task.console_window)

        # ── Publish a placeholder IMMEDIATELY, Popen happens off-thread ──
        # subprocess.Popen with pipes can block for several seconds on this
        # platform (observed: 3-17 s stalls while the child is already done).
        # If that happens inside _spawn_process, launch()'s early check spins
        # on "task.process is None" for the whole stall and misses fast
        # completions — the root cause of the TestStderrCapture flake.
        # Fix: publish a placeholder process object right away so launch() and
        # _poll_loop proceed within ~50 ms; the real Popen runs in a spawn
        # thread and is swapped in under task._lock when it returns. Readers
        # that catch the placeholder poll() (returns None → "still running")
        # simply keep polling until the swap lands. Pipe buffers hold all
        # output until the drain threads start, so nothing is lost.
        with task._lock:
            task.pid = 0
            task.process = _PendingSpawn()

        spawn_result = {}

        def _do_spawn():
            try:
                # BUG_0746: these three pipes become the command process's stdio. When the
                # command itself spawns a child (e.g. a pytest E2E suite launching a python
                # grandchild), that grandchild can deterministically stall before executing
                # any bytecode — root cause not diagnosed (needs handle-level trace). The
                # verified workaround is to run such suites with execution_mode=sync, which
                # uses ShellMixin's sync Popen (operation_manager/shell.py) — note it passes
                # no stdin=PIPE, the only spawn-arg difference from this path.
                p = subprocess.Popen(
                    command,
                    cwd=str(cwd) if cwd else None,
                    shell=True,
                    stdin=subprocess.PIPE,  # Enable stdin for interactive input via send_input()
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    creationflags=creationflags,
                    start_new_session=True,
                    env=env,
                )
                spawn_result['proc'] = p
            except Exception as e:  # noqa: BLE001 - surfaced below after cleanup
                spawn_result['error'] = e

        spawn_thread = threading.Thread(
            target=_do_spawn,
            daemon=True,
            name=f'async_shell_spawn_{tool_id}',
        )
        spawn_thread.start()

        # Wait for the spawn thread to finish (or fail). Bounded: a
        # pathological Popen stall must not hang launch() forever.
        deadline = time.time() + SPAWN_PUBLISH_TIMEOUT
        while 'proc' not in spawn_result and 'error' not in spawn_result:
            if time.time() >= deadline:
                with task._lock:
                    if isinstance(task.process, _PendingSpawn):
                        task.process = None  # Revert placeholder
                # The spawn thread may still be running. Join briefly; if it
                # created a process in the meantime, kill it to avoid orphans.
                self._recover_orphaned_spawn(spawn_result, spawn_thread, agent_name, tool_id)
                if spawn_result.get('proc') is None and spawn_thread.is_alive():
                    logger.warning(f"[AsyncShell] Spawn thread for {agent_name} tool_id={tool_id} "
                                   f"did not finish after timeout — daemon thread will be abandoned "
                                   f"(it dies at interpreter exit)")
                raise RuntimeError(f"Subprocess spawn did not complete within {SPAWN_PUBLISH_TIMEOUT:.0f}s "
                                   f"for {agent_name} tool_id={tool_id}")
            time.sleep(0.05)

        if 'error' in spawn_result:
            # Spawn failed — revert placeholder so readers see no process.
            with task._lock:
                if isinstance(task.process, _PendingSpawn):
                    task.process = None
            # Join the spawn thread and clean up a process that may have been
            # created before the error was recorded (defensive; rare).
            self._recover_orphaned_spawn(spawn_result, spawn_thread, agent_name, tool_id)
            raise spawn_result['error']
        proc = spawn_result['proc']

        # Swap the real Popen in under lock (readers may be polling the placeholder).
        with task._lock:
            task.pid = proc.pid
            task.process = proc

        # BUG_0606: snapshot the descendant (pid, creation_time, name) closure NOW — this is
        # the one moment a grandchild the wrapper backgrounds (e.g. a ``start /b`` worker) is
        # still a visible descendant. After it detaches it disappears from the live PPID tree,
        # so ``_kill_process_tree``'s ``taskkill /T`` and survivor sweep can no longer reach it;
        # this early set (fingerprinted by creation time) is the only handle. Runs here on the
        # background tracking thread (not in launch()), so the PowerShell round-trip adds no
        # latency to the caller; best-effort — a capture failure must never fail the launch.
        if ON_WINDOWS:
            try:
                captured = self._get_windows_descendant_pids_ctimes(proc.pid)
                if captured:
                    with task._lock:
                        task.tracked_pids.update(captured)
            except Exception as e:
                logger.warning(f"[AsyncShell] Early PID capture failed for {agent_name} "
                             f"tool_id={tool_id}: {e}")

        if task.durable:
            self._record_durable_job(task, proc)

        logger.debug(f"[AsyncShell] Launched tool_id={tool_id} for {agent_name}, "
                     f"PID={proc.pid}, cmd='{original_command[:80]}'")

        # ── Spawn viewer process for visible console window on Windows ───
        # When console_window=True and stdout/stderr are piped, Windows doesn't show
        # a visible conhost window even with CREATE_NEW_CONSOLE. Workaround: spawn a
        # secondary cmd.exe WITHOUT pipes that inherits console output to display visibly.
        # The viewer is killed in _kill_process_tree only on timeout or external kill.
        # On normal completion, the viewer is left to exit naturally so the console
        # window stays visible until the command truly finishes.
        if ON_WINDOWS and task.console_window:
            try:
                # Reuse configure_windows_utf8 to get consistent chcp prefix
                viewer_cmd, _ = configure_windows_utf8(original_command, create_new_console=True)

                # Use shell=False to avoid quoting issues with special characters in command.
                # The command string is passed as a single argument to cmd.exe /c, preserving its structure.
                viewer = subprocess.Popen(
                    ['cmd.exe', '/c', viewer_cmd],
                    cwd=str(cwd) if cwd else None,
                    creationflags=subprocess.CREATE_NEW_CONSOLE |
                    subprocess.CREATE_NEW_PROCESS_GROUP,  # type: ignore[attr-defined]
                    env=env,
                    # No stdout/stderr args → inherit from parent so it shows in its own window
                )
                with task._lock:
                    task.viewer_process = viewer
                logger.debug(f"[AsyncShell] Viewer process spawned for tool_id={tool_id}, "
                             f"PID={viewer.pid}")
            except Exception as e:
                # Viewer failure affects user-facing behavior (no visible window); log at warning level
                logger.warning(f"[AsyncShell] Failed to spawn viewer for tool_id={tool_id}: {e}")

        # ── Pipe draining threads (use shared drain_pipe_lines) ─────
        stdout_lock = threading.Lock()
        stderr_lock = threading.Lock()

        t_out = threading.Thread(
            target=drain_pipe_lines,
            args=(proc.stdout, task.stdout_lines, stdout_lock),
            daemon=True,
            name=f'shell_stdout_{tool_id}',
        )
        t_err = threading.Thread(
            target=drain_pipe_lines,
            args=(proc.stderr, task.stderr_lines, stderr_lock),
            daemon=True,
            name=f'shell_stderr_{tool_id}',
        )
        t_out.start()
        t_err.start()

        # Store drain thread refs on task so _track_task can join them later
        with task._lock:
            task._drain_t_out = t_out
            task._drain_t_err = t_err

        return task

    # ────────────────────────────────────────────────────────────────
    def _recover_orphaned_spawn(self, spawn_result, spawn_thread, agent_name: str, tool_id: int) -> None:
        """Join the off-thread spawn and kill a late-arriving orphan, best-effort.

        Shared recovery leaf for the spawn-timeout and spawn-error branches of
        ``_spawn_process``: join the spawn thread briefly, then force-kill any
        process that appeared while we were waiting so we never leak an orphan.
        Each caller keeps its own branch-specific follow-up (abandon-log +
        ``RuntimeError`` on timeout; re-raise of the recorded error on failure).
        """
        spawn_thread.join(timeout=SPAWN_THREAD_JOIN_TIMEOUT)
        orphan_proc = spawn_result.get('proc')
        if orphan_proc is not None:
            try:
                self._kill_process_tree(orphan_proc, agent_name, tool_id)
            except Exception as kill_err:
                logger.warning(f"[AsyncShell] Failed to kill orphaned spawn process "
                               f"for {agent_name} tool_id={tool_id}: {kill_err}")

    # ────────────────────────────────────────────────────────────────
    def _poll_loop(self, agent_name: str, tool_id: int, proc: subprocess.Popen, task: 'AsyncShellTask') -> bool:
        """Main heartbeat/timeout polling loop.

        Args:
            agent_name: Owner agent name.
            tool_id: Task identifier.
            proc: Popen handle for the running subprocess.
            task: AsyncShellTask being tracked.

        Returns:
            True if the process timed out, False otherwise.
        """
        timed_out = False
        last_heartbeat_time = time.time()

        # Stall watchdog (BUG_0343). Both thresholds default to 0 (= off), so the shell
        # path performs none of this work. The baseline is the last observed output line;
        # the spawn path seeds task.last_output_at so silence is measured from start.
        stall_warn = self._stall_warn_seconds(task)
        stall_kill = self._stall_kill_seconds(task)
        # stdout-redirected runs throw fd 1 to a file, so stdout silence is no longer a
        # progress signal — exempt them from the stall kill; the hard timeout stays the
        # only backstop. (stderr may still stream; that is acceptable — stdout silence
        # was the progress signal the watchdog relies on.) The target file's
        # mtime/size is deliberately NOT used as a progress signal: Python
        # block-buffers stdout when redirected, so the file updates unreliably.
        if task.redirect_target and (stall_warn > 0 or stall_kill > 0):
            logger.info(
                f"[AsyncShell] Stall watchdog disabled for {self._TOOL_NAME} "
                f"{agent_name} tool_id={tool_id}: stdout is redirected to "
                f"'{task.redirect_target}' (stdout capture stays empty); "
                f"only the hard timeout ({task.timeout}s) can stop this run "
                f"(barring a manual kill).")
            stall_warn = 0.0
            stall_kill = 0.0
        stall_watched = stall_warn > 0 or stall_kill > 0
        stall_warned = False
        with task._lock:
            last_output_at = task.last_output_at or time.time()
            output_count = len(task.stdout_lines) + len(task.stderr_lines)

        while True:
            # Re-check liveness every iteration (not just at the loop head). A
            # process that exits right after the 0.5s poll sleep must not be
            # allowed to fall through into timeout handling — doing so would
            # kill an already-dead tree, mark the task as timed out, and
            # corrupt the recorded return code (see TestStderrCapture flakiness).
            if proc.poll() is not None:
                break

            # Exit immediately if killed externally (prevents further heartbeats).
            with task._lock:
                if task.killed:
                    break

            elapsed = time.time() - task.start_time
            if elapsed > task.timeout:
                timed_out = True
                # Don't kill here — let _track_task be the single owner of process termination.
                # Just break so it can handle cleanup consistently.
                break

            # ── Stall watchdog: never break on warn, only on the optional kill limit.
            # Line counts only grow (status consumption advances a position, it never pops),
            # so any change means genuinely new output.
            if stall_watched:
                with task._lock:
                    new_count = len(task.stdout_lines) + len(task.stderr_lines)
                    if new_count != output_count:
                        output_count = new_count
                        last_output_at = time.time()
                        task.last_output_at = last_output_at
                silent_for = time.time() - last_output_at
                if stall_kill > 0 and silent_for >= stall_kill:
                    with task._lock:
                        task.stall_kill_requested = True
                        task.stall_seconds = silent_for
                    # Don't kill here — _track_task is the single owner of termination.
                    logger.warning(
                        f"[AsyncShell] Stall watchdog: {self._TOOL_NAME} {agent_name} "
                        f"tool_id={tool_id} produced no output for {silent_for:.0f}s "
                        f"(kill threshold {stall_kill:.0f}s) — terminating.")
                    break
                if stall_warn > 0 and not stall_warned and silent_for >= stall_warn:
                    stall_warned = True
                    logger.warning(
                        f"[AsyncShell] Stall watchdog: {self._TOOL_NAME} {agent_name} "
                        f"tool_id={tool_id} produced no output for {silent_for:.0f}s "
                        f"(warn {stall_warn:.0f}s, kill "
                        f"{stall_kill:.0f}s = off). Still running.")

            # Send heartbeat if interval configured and enough time passed.

            # Re-read heartbeat_interval each iteration so __heartbeat=-1 takes effect immediately.
            with task._lock:
                current_hb_interval = task.heartbeat_interval
                is_killed = task.killed  # Read under same lock as heartbeat_interval
            if current_hb_interval > 0 and not is_killed:
                since_last_hb = time.time() - last_heartbeat_time
                if since_last_hb >= current_hb_interval:
                    self._send_heartbeat(agent_name, tool_id)
                    last_heartbeat_time = time.time()

            # Sleep briefly to avoid busy-waiting (poll interval)
            time.sleep(HEARTBEAT_CHECK_INTERVAL)

        return timed_out

    @staticmethod
    def _cleanup_viewer(viewer: Optional[subprocess.Popen], tool_id: int) -> None:
        """Wait for viewer to exit naturally, force-kill if it doesn't.

        Called after normal task completion to avoid leaving orphaned viewer processes.
        The viewer_process reference on the task must already be cleared before calling.
        """
        if viewer is None:
            return

        try:
            viewer.wait(timeout=VIEWER_EXIT_WAIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            # Viewer didn't exit in time — kill it directly to avoid orphaned processes.
            if viewer.poll() is None:
                AsyncShellTracker._kill_viewer_now(viewer)
        except Exception as e:
            logger.debug(f"[AsyncShell] Viewer wait failed for tool_id={tool_id}: {e}")

    def _reap_completed_tree(self, proc, agent_name: str, tool_id: int, tag: str) -> None:
        """Best-effort, dead-root-quiet reap of a finished command's orphaned
        descendants. Safe to call from the completion/delivery path: it never raises
        (failures are logged at debug), so it can never gate result delivery. The root
        is known to have already exited (poll() not None), hence expect_root_exited=True.
        ``tag`` only distinguishes the caller in the log ("Post-kill" / "Completion").
        """
        if proc is not None and proc.poll() is not None:
            try:
                self._kill_process_tree(proc, agent_name, tool_id, expect_root_exited=True)
            except Exception as e:
                logger.debug(f"[AsyncShell] {tag} reap failed (non-critical) "
                             f"for {agent_name} tool_id={tool_id}: {e}")

    # ────────────────────────────────────────────────────────────────
    def _track_task(self, agent_name: str, tool_id: int, command: str, cwd: Optional[str]) -> None:
        """Track a single shell task from launch to completion.

        This runs in its own thread and handles:
        1. Process launch with UTF-8 config on Windows + console window popup
        2. Stdout/stderr draining via background threads
        3. Periodic heartbeat injection into agent's message queue
        4. Final result injection on completion or timeout
        5. Cleanup of the task from _tasks dict

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier
            command: Shell command string
            cwd: Working directory path
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            logger.debug(f"[AsyncShell] Task not found at start of _track_task: {agent_name} tool_id={tool_id}")
            return

        t_out, t_err = None, None  # Track drain threads for join in finally
        timed_out = False  # Ensure defined even if exception occurs before _poll_loop

        try:
            # ── Spawn process and pipe drain threads ────────────────
            self._spawn_process(agent_name, tool_id, command, cwd)

            # Read process and thread refs under lock for thread safety.
            # These are set atomically in _spawn_process under the same lock.
            with task._lock:
                proc = task.process
                t_out, t_err = task._drain_t_out, task._drain_t_err

            # ── Poll loop: start immediately to detect fast completions ───
            timed_out = self._poll_loop(agent_name, tool_id, proc, task)

            # If killed externally or timed out, kill process tree (main + viewer).
            # For normal completion, don't kill the viewer — let it finish naturally
            # so the console window stays visible until the command is actually done.
            with task._lock:
                killed_externally = task.killed
                kill_in_progress = task.kill_in_progress
                stall_killed = task.stall_kill_requested
            if killed_externally and not kill_in_progress:
                # External kill requested but kill_task hasn't started yet (e.g., race).
                # Only kill main process if still alive; _kill_process_tree handles viewer cleanup.
                if proc is not None and proc.poll() is None:
                    self._kill_process_tree(proc, agent_name, tool_id)
                    time.sleep(PROCESS_KILL_SETTLE_DELAY)
                else:
                    # Main already exited (kill raced natural completion). Clean up any
                    # viewer, then reap orphaned descendants — the alive tree-kill above is
                    # skipped here because the root is gone, so grandchildren it detached
                    # would otherwise leak. Best-effort, never raises into the result path.
                    if task.viewer_process is not None:
                        self._kill_viewer_process(task)
                    self._reap_completed_tree(proc, agent_name, tool_id, 'Post-kill')
            elif timed_out or stall_killed:
                # Timeout / stall watchdog — kill both main process tree and viewer.
                self._kill_process_tree(proc, agent_name, tool_id)
                time.sleep(PROCESS_KILL_SETTLE_DELAY)
            else:
                # Normal completion: main process has finished (poll_loop exited).
                # Don't kill the viewer — let it complete on its own so the console
                # window stays visible until the command is truly done. The viewer
                # will exit naturally when its copy of the command finishes.
                with task._lock:
                    viewer = task.viewer_process
                    task.viewer_process = None  # Cleanup reference before waiting

                self._cleanup_viewer(viewer, tool_id)

                # Contract: an async command must not leave orphans on normal completion.
                # The poll_loop exited because the main proc finished, so reap any grandchild
                # it detached with the same tree-killer, dead-root-quiet mode. viewer_process is
                # already None above, so _kill_process_tree's viewer cleanup is a no-op and the
                # console window is not disturbed. Best-effort: placed before task.completed but
                # must never raise into the result/delivery path.
                self._reap_completed_tree(proc, agent_name, tool_id, 'Completion')

            # ── Mark completed immediately so _get_launch_result() can detect it ───
            # Set completed and return_code right after poll_loop exits (process finished).
            # This allows launch()'s early check to see completion before we do cleanup.
            # If launch() detects it first, it sets completed_at_launch=True and returns
            # the full result inline; we skip all messages below when that flag is set.
            if killed_externally:
                rc = proc.returncode if proc.returncode is not None else -1  # Killed externally
            else:
                rc = proc.returncode if proc.returncode is not None else (
                    1 if (timed_out or stall_killed) else 0)
            with task._lock:
                task.completed = True
                task.return_code = rc

            # Wait for reader threads to drain remaining buffers. Both joins share ONE
            # deadline: after a timeout-kill, surviving child processes can keep the pipes
            # open (the taskkill rc=128 / orphan case), and two sequential full-timeout
            # joins would hold the completion message back for up to 2× the join timeout
            # — the window that let a SLEEPING agent exit before the result landed
            # (BUG_0156). Orphan cleanup must never gate result delivery.
            drain_deadline = time.time() + DRAIN_THREAD_JOIN_TIMEOUT
            for drain_thread in (t_out, t_err):
                if drain_thread is None:
                    continue
                remaining = drain_deadline - time.time()
                if remaining <= 0:
                    break
                drain_thread.join(timeout=remaining)

            # ── Wait for launch() to finish its early check ───────────
            # Ensure launch_check_done is set before reading completed_at_launch.
            # This prevents a race where we check the flag before _get_launch_result
            # has had a chance to set it for fast-completing commands.
            task.launch_check_done.wait()

            # ── Check if command completed during launch ───────────
            # If launch() detected completion and returned the full result inline,
            # skip all messages (heartbeats, remaining output, completion).
            with task._lock:
                done_at_launch = task.completed_at_launch

            if done_at_launch:
                logger.debug(f"[AsyncShell] Task completed at launch for {agent_name} "
                             f"tool_id={tool_id}, skipping all messages")
                # The result went back inline through launch(), so there is no queue
                # message to wait for — release has_active_tasks() immediately.
                self._mark_completion_delivered(task)
            else:
                # Build a SINGLE merged completion message containing status + elapsed
                # time + any remaining output. Previously this was two separate messages
                # (a "final output" message followed by a "completed" message); merging
                # them avoids the useless duplicate and keeps everything in one reply.
                task = self._get_task(agent_name, tool_id)
                msg = self._build_completion_message(agent_name, tool_id, task, timed_out=timed_out,
                                                     stalled=stall_killed)

                # Enqueue the merged message BEFORE the finally block removes the task
                # from _tasks. Order matters: while the message is in flight the task is
                # still reported as active (see completion_delivered), so a sleeping
                # agent cannot observe "no pending tools" before the result lands.
                # _deliver_completion() also relaunches the agent if it already went
                # IDLE (BUG_0156: e.g. the process was killed while the drain threads
                # were still blocked on surviving children, delaying this enqueue).
                self._deliver_completion(agent_name, msg)
                self._mark_completion_delivered(task)

        except Exception as e:
            logger.warning(f"[AsyncShell] Track error for {agent_name} tool_id={tool_id}: {e}")
            # Clean up processes if they exist to avoid orphans.
            # Skip the placeholder (spawn never produced a real process).
            with task._lock:
                proc = task.process
            if proc is not None and not isinstance(proc, _PendingSpawn):
                try:
                    self._kill_process_tree(proc, agent_name, tool_id)
                except Exception as kill_err:
                    logger.warning(
                        f"[AsyncShell] Kill on track error failed for {agent_name} tool_id={tool_id}: {kill_err}")
            self._send_completion_message(
                agent_name,
                tool_id,
                timed_out=False,
                error=str(e),
            )
            self._mark_completion_delivered(task)
            with task._lock:
                task.completed = True
                task.return_code = -1

        finally:
            # Join drain threads before removing from _tasks to prevent data races.
            if t_out is not None and t_out.is_alive():
                t_out.join(timeout=DRAIN_THREAD_JOIN_TIMEOUT)
            if t_err is not None and t_err.is_alive():
                t_err.join(timeout=DRAIN_THREAD_JOIN_TIMEOUT)

            # BUG_0061: snapshot the finished run into the completed-run store BEFORE it
            # is reaped from _tasks, so a late __wait/__status can still return output.
            self._record_completed_run(agent_name, tool_id, task)

            # Cleanup from _tasks dict
            with self._lock:
                if agent_name in self._tasks:
                    self._tasks[agent_name].pop(tool_id, None)
                    if not self._tasks[agent_name]:
                        del self._tasks[agent_name]

    # ────────────────────────────────────────────────────────────────
    @staticmethod
    def _kill_viewer_now(viewer: 'subprocess.Popen') -> None:
        """Force-kill a console viewer process and log the outcome.

        Shared kill leaf for _cleanup_viewer and _kill_viewer_process. Callers
        keep their own wait/alive guard; this performs the kill (``taskkill /F /T``
        on Windows, ``viewer.kill()`` elsewhere) and logs debug success/failure so
        the two call sites cannot drift apart.
        """
        try:
            logger.debug(f"[ProcessKill] viewer: killing pid={viewer.pid}")
            if ON_WINDOWS:
                # ``/T`` has no exclusion support: fall back to a plain ``/F``
                # on the viewer itself when a protected PID is in its closure.
                tree_args = (['taskkill', '/F', '/T', '/PID', str(viewer.pid)] if AsyncShellTracker._tree_flag_safe(viewer.pid) else ['taskkill', '/F', '/PID', str(viewer.pid)])
                subprocess.run(
                    tree_args,
                    capture_output=True,
                    timeout=5,
                    text=True,
                )
            else:
                viewer.kill()
        except Exception as e:
            logger.debug(f"[AsyncShell] Failed to kill viewer PID {viewer.pid}: {e}")

    # ────────────────────────────────────────────────────────────────
    def _kill_viewer_process(self, task: 'AsyncShellTask') -> None:
        """Atomically retrieve and kill the viewer process under the task's lock.

        Called from _kill_process_tree to clean up the secondary console window.
        Resets task.viewer_process after cleanup to prevent stale references.

        Args:
            task: The AsyncShellTask whose viewer should be killed.
        """
        with task._lock:
            viewer = task.viewer_process
            task.viewer_process = None  # Reset immediately to avoid re-kill race

        if viewer and viewer.poll() is None:
            AsyncShellTracker._kill_viewer_now(viewer)

    # ────────────────────────────────────────────────────────────────
    @staticmethod
    def _query_windows_processes_csv(ps_cmd: str) -> Optional[str]:
        """Run a ``Get-CimInstance Win32_Process ... ConvertTo-Csv`` query; return stdout or ``None``.

        Shared by the four Windows process-table queries below. Returns ``None``
        on a non-zero exit (debug-logged) or empty output; exceptions propagate
        to the caller, whose ``try``/``except`` owns its fallback and log line.
        Callers keep their own CSV parsing (positional vs header-based) and
        per-method filtering/sorting/ctime handling.
        """
        result = subprocess.run(['powershell', '-NoProfile', '-Command', ps_cmd],
                                capture_output=True,
                                text=True,
                                timeout=10)
        if result.returncode != 0:
            logger.debug(
                f"[AsyncShell] PowerShell CIM query failed (rc={result.returncode}): "
                f"{(getattr(result, 'stderr', '') or '').strip()}")
            return None
        if not result.stdout.strip():
            return None
        return result.stdout

    def _get_windows_descendant_pids(self, parent_pid: int,
                                     exclude_pids: Optional[Iterable[int]] = None) -> List[int]:
        """Get all descendant PIDs of a process on Windows using WMI via PowerShell.

        Uses Get-CimInstance Win32_Process to get PID/PPID mapping for all processes,
        then recursively collects descendants. This is more reliable than tasklist which
        doesn't expose PPID in its CSV output.

        Args:
            parent_pid: The root PID whose descendants to find.
            exclude_pids: Optional PIDs at which to stop the walk. A child in this set is
                neither collected nor descended into, so the protected subtree beneath it
                is never enumerated. Omit (or pass an empty iterable) for the full walk.

        Returns:
            List of descendant PIDs (children, grandchildren, etc.), excluding parent itself.
        """
        try:
            # Query all processes with their PPIDs using PowerShell/CIM
            stdout = self._query_windows_processes_csv(
                'Get-CimInstance Win32_Process | '
                'Select-Object ProcessId, ParentProcessId | '
                'ConvertTo-Csv -NoTypeInformation')
            if stdout is None:
                return []

            # Build PPID -> [child_pids] mapping from output
            ppid_to_children: Dict[int, List[int]] = {}
            reader = csv.reader(io.StringIO(stdout))
            next(reader, None)  # Skip header row
            for row in reader:
                if len(row) < 2:
                    continue
                try:
                    pid = int(row[0])
                    ppid = int(row[1])
                    ppid_to_children.setdefault(ppid, []).append(pid)
                except (ValueError, IndexError):
                    continue

            # Normalize the never-kill boundary once for O(1) membership checks.
            # An empty iterable is treated as "no exclusions" (None).
            excluded = set(exclude_pids) if exclude_pids else None

            # Recursively collect descendants starting from parent_pid
            # Use visited set to prevent infinite loops from process tree cycles
            descendants: List[int] = []
            visited: set = set()
            to_visit = [parent_pid]
            while to_visit:
                current = to_visit.pop()
                if current in visited:
                    continue
                visited.add(current)
                for child in ppid_to_children.get(current, []):
                    if child != parent_pid and child not in visited:  # Exclude root + prevent duplicates
                        if excluded is not None and child in excluded:
                            # Protected PID boundary: neither collect it nor descend
                            # into its subtree, so collateral kills are impossible.
                            continue
                        descendants.append(child)
                        to_visit.append(child)

            return descendants
        except Exception as e:
            logger.debug(f"[AsyncShell] Failed to get descendant PIDs for {parent_pid}: {e}")
            return []

    @staticmethod
    def _ppid_closure_contains_any(ppid_map: Dict[int, int], root_pid: int,
                                   targets: Iterable[int]) -> bool:
        """True if any PID in ``targets`` is a descendant of ``root_pid`` per ``ppid_map``.

        ``ppid_map`` maps ``{pid: parent_pid}``. Used before the Windows tree-kill
        first pass to detect a protected PID (our process or an ancestor) that a
        PID-reuse/query race exposed inside the root's closure: ``taskkill /T``
        resolves the tree internally and cannot honor the exclusion set, so the
        caller must fall back to individual kills of the guarded closure instead.
        Cycle-safe and bounded by the live map size.
        """
        targets_set = set(targets)
        if not ppid_map or not targets_set:
            return False
        children: Dict[int, List[int]] = {}
        for child, parent in ppid_map.items():
            children.setdefault(parent, []).append(child)
        visited = {root_pid}
        to_visit = [root_pid]
        while to_visit:
            current = to_visit.pop()
            for child in children.get(current, ()):
                if child in visited:
                    continue
                if child in targets_set:
                    return True
                visited.add(child)
                to_visit.append(child)
        return False

    @staticmethod
    def _tree_flag_safe(root_pid: int) -> bool:
        """True only when a live PPID map including ``root_pid`` proves no
        protected PID (this process or an ancestor) sits in its closure.

        ``taskkill /T`` resolves the tree internally with no exclusion support,
        so callers use this before any ``/T``; on False they fall back to
        individual guarded ``/F`` kills. An empty/unanswerable map is False.
        """
        try:
            ppid_map = AsyncShellTracker._get_windows_ppid_map()
        except Exception:
            return False
        if root_pid not in ppid_map:
            return False
        protected_pids = build_protected_kill_pids(root_pid, ppid_map.get) - {root_pid}
        return not AsyncShellTracker._ppid_closure_contains_any(
            ppid_map, root_pid, protected_pids)

    @staticmethod
    def _get_windows_ppid_map() -> Dict[int, int]:
        """Map every live PID to its parent PID (PowerShell/CIM); empty on failure.

        Single query, used to build the never-kill protected set for the Windows
        kill paths (see ``_kill_process_tree``). Kept separate from
        ``_get_windows_descendant_pids`` on purpose: that function's contract and
        mocked-by-tests behavior must not shift.
        """
        try:
            stdout = AsyncShellTracker._query_windows_processes_csv(
                'Get-CimInstance Win32_Process | '
                'Select-Object ProcessId, ParentProcessId | '
                'ConvertTo-Csv -NoTypeInformation')
            if stdout is None:
                return {}
            ppid_map: Dict[int, int] = {}
            reader = csv.reader(io.StringIO(stdout))
            next(reader, None)  # Skip header row
            for row in reader:
                if len(row) < 2:
                    continue
                try:
                    ppid_map[int(row[0])] = int(row[1])
                except (ValueError, IndexError):
                    continue
            return ppid_map
        except Exception as e:
            logger.debug(f"[AsyncShell] Failed to get PID/PPID map: {e}")
            return {}

    # ────────────────────────────────────────────────────────────────
    def _check_windows_pids_alive(self, pids: List[int]) -> List[int]:
        """Check which of the given PIDs are still alive on Windows.

        Uses a single PowerShell call to query all PIDs at once via Get-CimInstance
        with one batched ``-Filter``, avoiding one subprocess per PID.

        Args:
            pids: List of PIDs to check.

        Returns:
            Subset of pids that are still running.
        """
        if not pids:
            return []

        alive = []
        try:
            # WQL has no literal IN (...) value list (BUG_0665): OR-join the equalities.
            filter_expr = ' OR '.join(f'ProcessId={p}' for p in pids)
            ps_cmd = (f'Get-CimInstance Win32_Process -Filter "{filter_expr}" | '
                      'Select-Object -ExpandProperty ProcessId')
            result = subprocess.run(['powershell', '-NoProfile', '-Command', ps_cmd],
                                    capture_output=True,
                                    text=True,
                                    timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                target_set = set(pids)
                for line in result.stdout.strip().splitlines():
                    line = line.strip()
                    if line.isdigit():
                        pid = int(line)
                        if pid in target_set:
                            alive.append(pid)
        except Exception as e:
            logger.debug(f"[AsyncShell] Failed to check PIDs {pids}: {e}")

        return alive

    # ────────────────────────────────────────────────────────────────
    @staticmethod
    def _parse_pid_csv_rows(stdout: str, require_parent: bool) -> Dict[int, List[Tuple[int, Tuple[str, str]]]]:
        """Parse a PowerShell ``ConvertTo-Csv`` dump of ``Win32_Process`` into records.

        Locates the ``ProcessId`` / (``ParentProcessId``) / ``CreationDate`` / ``Name``
        columns by header name (order-agnostic, so a localized header still parses), and
        skips malformed rows. ``require_parent`` additionally rejects the result if the
        ``ParentProcessId`` column is absent (the descendant-closure query needs it).
        Returns ``{ppid: [(child_pid, (creation_time, name)), ...]}`` for the closure
        caller; the subset caller ignores the key grouping. Creation time is kept as an
        opaque string: it is only ever compared against a value captured by the SAME kind
        of query on the SAME host, so locale/format variance is irrelevant.
        """
        reader = csv.reader(io.StringIO(stdout))
        header = next(reader, None)
        if not header:
            return {}
        cols = {c.strip().lower(): i for i, c in enumerate(header)}
        if 'processid' not in cols or (require_parent and 'parentprocessid' not in cols):
            return {}
        i_pid = cols['processid']
        i_ppid = cols['parentprocessid'] if require_parent else None
        i_date = cols.get('creationdate')
        i_name = cols.get('name')
        out: Dict[int, List[Tuple[int, Tuple[str, str]]]] = {}
        for row in reader:
            if i_pid >= len(row):
                continue
            try:
                pid = int(row[i_pid])
            except (ValueError, IndexError):
                continue
            if require_parent:
                if i_ppid >= len(row):
                    continue
                try:
                    ppid = int(row[i_ppid])
                except (ValueError, IndexError):
                    continue
            else:
                ppid = pid
            ctime = row[i_date].strip() if (i_date is not None and i_date < len(row)) else ''
            name = row[i_name].strip() if (i_name is not None and i_name < len(row)) else ''
            out.setdefault(ppid, []).append((pid, (ctime, name)))
        return out

    def _get_windows_descendant_pids_ctimes(self, parent_pid: int) -> Dict[int, Tuple[str, str]]:
        """Descendant closure of ``parent_pid`` as ``{pid: (creation_time, name)}``.

        Windows-only (returns ``{}`` elsewhere); the POSIX path reaps via ``killpg`` and
        needs no fingerprint. Same WMI/PowerShell PPID-closure walk as
        ``_get_windows_descendant_pids`` but additionally projects ``CreationDate`` and
        ``Name``. Used for the EARLY capture at spawn, the one moment a not-yet-detached
        grandchild is visible in the closure. The creation time is the recycling-safety
        fingerprint later required by ``_kill_process_tree``; the name is best-effort for
        the survivor report.
        """
        if not ON_WINDOWS:
            return {}
        try:
            stdout = self._query_windows_processes_csv(
                'Get-CimInstance Win32_Process | '
                'Select-Object ProcessId, ParentProcessId, CreationDate, Name | '
                'ConvertTo-Csv -NoTypeInformation')
            if stdout is None:
                return {}
            ppid_to_children = self._parse_pid_csv_rows(stdout, require_parent=True)
            descendants: Dict[int, Tuple[str, str]] = {}
            visited = {parent_pid}
            to_visit = [parent_pid]
            while to_visit:
                current = to_visit.pop()
                for child, val in ppid_to_children.get(current, []):
                    if child != parent_pid and child not in visited:  # exclude root, prevent cycles
                        visited.add(child)
                        descendants[child] = val
                        to_visit.append(child)
            return descendants
        except Exception as e:
            logger.debug(f"[AsyncShell] Failed to capture descendant PID/ctime for {parent_pid}: {e}")
            return {}

    def _get_windows_pid_ctimes(self, pids: List[int]) -> Dict[int, Tuple[str, str]]:
        """``{pid: (creation_time, name)}`` for exactly those PIDs that are alive right now.

        Windows-only (returns ``{}`` when off-Windows or ``pids`` is empty). A single
        ``Get-CimInstance`` query with one batched ``-Filter``, mirroring
        ``_check_windows_pids_alive`` but also projecting ``CreationDate`` and ``Name``.
        PIDs absent from the returned map have exited. Comparing each PID's creation time
        against the value captured at spawn is what lets ``_kill_process_tree`` reject a
        recycled PID before killing it. The ``CreationDate`` here is the PowerShell-rendered
        culture string (e.g. ``12/10/2026 4:14:00 AM``), never raw CIM ``YYYYMMDDHHMMSS.mmm+ZZZ``
        — it stays an opaque string and must NOT be fed to ``parse_wmic_creation_date``.
        """
        if not ON_WINDOWS or not pids:
            return {}
        try:
            # WQL has no literal IN (...) value list (BUG_0665): OR-join the equalities.
            filter_expr = ' OR '.join(f'ProcessId={p}' for p in pids)
            stdout = self._query_windows_processes_csv(
                f'Get-CimInstance Win32_Process -Filter "{filter_expr}" | '
                'Select-Object ProcessId, CreationDate, Name | ConvertTo-Csv -NoTypeInformation')
            if stdout is None:
                return {}
            # require_parent=False: the ProcessId IS the grouping key for this per-PID
            # snapshot (no closure walk needed here).
            grouped = self._parse_pid_csv_rows(stdout, require_parent=False)
            return {pid: val for pid_vals in grouped.values() for pid, val in pid_vals}
        except Exception as e:
            logger.debug(f"[AsyncShell] Failed to get PID/ctime for {pids}: {e}")
            return {}

    # ────────────────────────────────────────────────────────────────
    def _kill_process_tree(self, proc: subprocess.Popen, agent_name: str, tool_id: int,
                           expect_root_exited: bool = False) -> None:
        """Kill the main process tree and its associated viewer process (if any).

        Terminates the primary shell subprocess plus all descendants via taskkill/killpg.
        On Windows, captures descendant PIDs before killing, verifies after, and warns
        about any survivors. The ``taskkill /T`` first pass is used only when the PPID
        map is available and shows no protected PID (this process or an ancestor) in
        the root's closure; otherwise every PID of the guarded closure is killed
        individually, because ``/T`` resolves the tree inside taskkill without
        exclusion support.

        Known survivor scenarios (processes NOT in the kill tree):
        - cmd.exe & operator: spawns sibling processes under same parent, not children of cmd
        - start command: creates detached processes adopted by explorer/System
        - PowerShell Start-Process with separate window: similar detachment behavior

        For these cases, taskkill /T cannot reach them as they are not descendants.
        A warning is logged listing surviving PIDs so users can investigate.

        Also cleans up the secondary "viewer" console window spawned on Windows when
        console_window=True. Uses _kill_viewer_process to avoid race conditions around
        viewer_process access.

        Args:
            proc: Popen handle for the main process.
            agent_name: Owner agent name (for task lookup).
            tool_id: Task identifier (for task lookup and logging).
            expect_root_exited: The main process is known to have already exited (async
                completion). The finished-root skip below is bypassed, the Windows root
                ``taskkill /F /T`` pass is skipped (a dead root only logs a spurious
                failure), and POSIX kills the process group via the stored PID — the leader
                is reaped so ``os.getpgid`` would raise ESRCH, but pgid == pid by
                start_new_session. The descendant sweep still runs: a dead wrapper still
                owns orphaned children in the PPID map. False (default) keeps the live-root
                kill used by timeout/stall/__kill.
        """
        pid = proc.pid
        logger.debug(f"[AsyncShell] Killing process tree for {agent_name} tool_id={tool_id}, PID={pid}")

        # Skip if already dead — UNLESS the root is known to have exited (completion
        # reap) and we still need to sweep its descendants. A dead root still owns
        # orphaned children in the PPID map, so the sweep below is meaningful post-exit.
        if proc.poll() is not None and not expect_root_exited:
            logger.debug(f"[AsyncShell] Process {pid} already finished, skipping kill")
            return

        if ON_WINDOWS:
            # Kill-safety guard: this process and its ancestors must never be
            # reaped, even when PID reuse makes them appear in the descendant
            # closure or the survivor check. See build_protected_kill_pids.
            # The root is subtracted: it is the tracked *child*, and a root that
            # survives the /T pass is deliberately reaped by the survivor sweep —
            # only our own process/ancestry are off-limits.
            ppid_map = self._get_windows_ppid_map()
            protected_pids = build_protected_kill_pids(
                pid, ppid_map.get) - {pid}

            # Capture descendant PIDs before killing to verify later. The walk
            # stops at the protected boundary (exclude_pids) so it never descends
            # through the server/ancestry; the output filter is defense-in-depth.
            descendant_pids = [p for p in self._get_windows_descendant_pids(
                pid, exclude_pids=protected_pids)
                               if p not in protected_pids]
            all_target_pids = [pid] + descendant_pids
            if descendant_pids:
                logger.debug(
                    f"[AsyncShell] Captured {len(descendant_pids)} descendant PID(s) for tool_id={tool_id}: {descendant_pids}"
                )

            # ``taskkill /T`` resolves the tree internally with no exclusion support,
            # so it can still reach a protected PID that PID reuse/query race placed
            # in the root's closure even though the enumeration is guarded. Only use
            # it when the PPID map is available and proves the closure is clean;
            # otherwise fall back to individual kills of the guarded closure.
            tree_flag_safe = (
                pid in ppid_map
                and not self._ppid_closure_contains_any(ppid_map, pid, protected_pids)
            )

            if not expect_root_exited:
                if tree_flag_safe:
                    try:
                        # First pass: taskkill with tree flag (main process). Only when the
                        # root is alive — under expect_root_exited it is already dead, so this
                        # would only log a spurious failure; the survivor/second-pass below
                        # reaps the still-running descendants instead.
                        logger.debug(
                            f"[ProcessKill] tree: taskkill /F /T pid={pid} "
                            f"+ {len(descendant_pids)} descendant(s) {descendant_pids}"
                        )
                        result = subprocess.run(
                            ['taskkill', '/F', '/T', '/PID', str(pid)],
                            capture_output=True,
                            timeout=10,
                            text=True,
                        )
                        time.sleep(PROCESS_KILL_SETTLE_DELAY)
                        if result.returncode == 0:
                            logger.debug(f"[AsyncShell] Successfully killed PID {pid} (taskkill succeeded)")
                        else:
                            logger.warning(
                                f"[AsyncShell] taskkill for PID {pid} failed with rc={result.returncode}: {result.stderr.strip()}"
                            )
                    except Exception as e:
                        logger.warning(f"[AsyncShell] taskkill for PID {pid}: {e}")
                else:
                    # Guarded fallback: kill the known closure leaf-by-leaf (root
                    # last), never asking taskkill to walk a tree itself. The
                    # survivor sweep below still runs unconditionally.
                    guarded_targets = list(reversed(all_target_pids))
                    logger.debug(
                        f"[ProcessKill] guarded tree: taskkill /F per-PID "
                        f"pids={guarded_targets} (no /T)"
                    )
                    try:
                        for target_pid in guarded_targets:
                            try:
                                result = subprocess.run(
                                    ['taskkill', '/F', '/PID', str(target_pid)],
                                    capture_output=True,
                                    timeout=10,
                                    text=True,
                                )
                                if result.returncode == 0:
                                    logger.debug(
                                        f"[AsyncShell] Successfully killed PID {target_pid} (taskkill succeeded)"
                                    )
                                else:
                                    logger.warning(
                                        f"[AsyncShell] taskkill for PID {target_pid} failed with rc={result.returncode}: {result.stderr.strip()}"
                                    )
                            except Exception as e:
                                logger.warning(f"[AsyncShell] taskkill for PID {target_pid}: {e}")
                        time.sleep(PROCESS_KILL_SETTLE_DELAY)
                    except Exception as e:
                        logger.warning(
                            f"[AsyncShell] guarded tree kill failed for PID {pid}: {e}")

            # Verify all captured PIDs are dead; warn about survivors. Runs unconditionally
            # (not gated on descendant_pids) so a surviving main process with no descendants
            # still gets the second-pass kill + orphan warning.
            time.sleep(0.3)  # Allow process table to update after kill
            survivors_reported = self._check_windows_pids_alive(all_target_pids)
            # Second guard: the survivor list can name our own PID/ancestors when the
            # wrapper PID was recycled, so filter it again immediately before killing.
            survivors = [p for p in survivors_reported if p not in protected_pids]
            skipped_protected = [p for p in survivors_reported if p in protected_pids]
            if skipped_protected:
                logger.debug(f"[ProcessKill] survivor-sweep: skipping protected PID(s) "
                             f"{skipped_protected} for tool_id={tool_id}")
            if survivors:
                # Second pass: individually re-kill each survivor. These are
                # already-identified leaf processes, so we use plain taskkill /F
                # (NOT /T) — /T on an orphaned process could reach unrelated
                # adopted children. Wrapped in try/except so a failure here can
                # never break the kill path.
                logger.debug(f"[ProcessKill] survivor-sweep: taskkill /F pids={survivors}")
                try:
                    for pid_to_kill in survivors:
                        try:
                            subprocess.run(
                                ['taskkill', '/F', '/PID', str(pid_to_kill)],
                                capture_output=True, timeout=5, text=True,
                            )
                        except Exception as e:
                            logger.debug(f"[AsyncShell] Second-pass taskkill for PID {pid_to_kill} failed: {e}")
                    # Re-check once more; only warn about PIDs that survived BOTH passes.
                    time.sleep(0.3)
                    still_alive = self._check_windows_pids_alive(survivors)
                    if still_alive:
                        logger.warning(f"[AsyncShell] __kill: {len(still_alive)} process(es) survived tree kill "
                                       f"for tool_id={tool_id}: {still_alive}. They will be orphaned.")
                except Exception as e:
                    logger.debug(f"[AsyncShell] Second-pass kill escalation failed for tool_id={tool_id}: {e}")

            # ── BUG_0606: re-parented (detached) grandchild auto-reap ────────────
            # A stray the wrapper backgrounds leaves the live descendant closure once it
            # detaches, so ``taskkill /T`` and the survivor sweep above cannot reach it. We
            # instead reap from the (pid, creation_time) set captured EARLY at spawn (see
            # ``AsyncShellTask.tracked_pids``), re-checking liveness + start time right now.
            # A stored PID is killed ONLY when it is alive AND its current creation time still
            # equals the captured one — a PID recycled by an unrelated process has a different
            # start time and is skipped. This creation-time gate is what makes kill-by-stored-PID
            # safe; a false kill of an innocent process is the #1 risk here. Deliberately NOT
            # merged with the kill-time descendant closure: live descendants are already reaped
            # by the two-pass sweep above, and adding newly-seen PIDs (with no prior creation
            # time to compare) to the kill-by-PID path would either double-kill or weaken the
            # gate. Restricting to the early set guarantees every killed PID has a known
            # creation-time baseline. Best-effort: never raises into the kill flow.
            task = self._get_task(agent_name, tool_id)
            if task is not None:
                with task._lock:
                    stored = dict(task.tracked_pids)
                if stored:
                    try:
                        current = self._get_windows_pid_ctimes(list(stored.keys()))
                        to_kill: List[int] = []
                        recycled: List[int] = []
                        for p, (cur_ct, _name) in current.items():
                            if p == pid:
                                continue  # root is handled by the tree kill above
                            if p in protected_pids:
                                # Defense in depth: a tracked PID that is our own
                                # process or an ancestor is never a stray — skip it
                                # regardless of what the creation-time gate says.
                                logger.debug(f"[AsyncShell] Stray gate: PID {p} for tool_id={tool_id} is this "
                                             f"process or an ancestor — skipping.")
                                continue
                            # No usable creation-time baseline on either side means we cannot
                            # prove this PID is still the process we captured — treat it as
                            # ungatatable and skip, rather than letting an empty ``'' == ''``
                            # pass the gate. (Win32_Process always projects CreationDate, so
                            # this is defensive; skipping is the kill-safe default.)
                            if not stored[p][0] or not cur_ct:
                                logger.debug(f"[AsyncShell] Stray gate: PID {p} for tool_id={tool_id} "
                                             f"has no creation-time baseline (stored={stored[p][0]!r}, "
                                             f"current={cur_ct!r}) — skipping (cannot prove identity).")
                                continue
                            if cur_ct != stored[p][0]:
                                recycled.append(p)  # PID reused by an unrelated process — never kill
                                continue
                            to_kill.append(p)
                        if recycled:
                            logger.info(f"[AsyncShell] __kill: {len(recycled)} tracked PID(s) for "
                                        f"tool_id={tool_id} are alive but now have a DIFFERENT "
                                        f"creation time (PID recycled): {recycled}. Skipping to "
                                        f"avoid killing unrelated processes.")
                        if to_kill:
                            logger.debug(f"[ProcessKill] auto-reap: taskkill /F pids={to_kill} (ctime-gated)")
                        for p in to_kill:
                            try:
                                subprocess.run(['taskkill', '/F', '/PID', str(p)],
                                               capture_output=True, timeout=5, text=True)
                            except Exception as e:
                                logger.debug(f"[AsyncShell] Stray taskkill for PID {p} failed: {e}")
                        if to_kill:
                            time.sleep(0.3)  # Let the process table settle before the re-check.
                            after = self._get_windows_pid_ctimes(to_kill)
                            survivors: List[str] = []
                            for p in to_kill:
                                rec = after.get(p)
                                # Survived only if still alive with the SAME creation time; a
                                # changed ctime here means it died and the PID was reused.
                                if rec is not None and rec[0] == stored[p][0]:
                                    survivors.append(f"PID {p} ({rec[1]})" if rec[1] else f"PID {p}")
                            if survivors:
                                with task._lock:
                                    task.surviving_strays = survivors
                                logger.warning(f"[AsyncShell] __kill: {len(survivors)} stray "
                                               f"process(es) survived the tree-kill and auto-reap "
                                               f"for tool_id={tool_id}: {survivors}. They may need "
                                               f"to be stopped by name.")
                    except Exception as e:
                        logger.debug(f"[AsyncShell] Stray-reap for tool_id={tool_id} failed "
                                     f"(non-critical): {e}")

        else:
            try:
                import signal
                if expect_root_exited:
                    # Leader already reaped → getpgid would raise ESRCH; pgid == pid by
                    # start_new_session, so killpg(pid) still signals the in-group orphans.
                    logger.debug(f"[ProcessKill] posix: killpg SIGKILL pgid={pid} (root exited)")
                    os.killpg(pid, signal.SIGKILL)
                else:
                    logger.debug(f"[ProcessKill] posix: killpg SIGKILL pgid={pid}")
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
            except OSError:
                try:
                    logger.debug(f"[ProcessKill] posix: proc.kill() pid={pid} (fallback)")
                    proc.kill()
                except Exception as e:
                    logger.warning(f"[AsyncShell] kill fallback for PID {pid}: {e}")

        # Kill viewer process after main (separate console window)
        task = self._get_task(agent_name, tool_id)
        if task is not None:
            self._kill_viewer_process(task)

    # ────────────────────────────────────────────────────────────────
    def _get_combined_output(self, task: AsyncShellTask) -> List[str]:
        """Get combined stdout+stderr output lines from a task."""
        with task._lock:
            combined = list(task.stdout_lines) + list(task.stderr_lines)
        return combined

    # ────────────────────────────────────────────────────────────────
    def _send_heartbeat(self, agent_name: str, tool_id: int) -> None:
        """Send a periodic heartbeat with new output since last heartbeat.

        Reads accumulated stdout/stderr lines from the task that haven't been sent yet,
        truncates to shell_char_limit from llm_cfg (same as sync mode), and enqueues as a user message.

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier
        """
        # Ensure task is still registered and not killed before sending heartbeat.
        task = self._get_task(agent_name, tool_id)
        if task is None:
            return

        with task._lock:
            if task.killed:
                return
            # Read output + update position atomically under the same lock
            combined = list(task.stdout_lines) + list(task.stderr_lines)
            new_lines = combined[task.last_heartbeat_sent_pos:]
            task.last_heartbeat_sent_pos = len(combined)
            # Increment heartbeat counter for this task
            task.heartbeat_count += 1
            beat = task.heartbeat_count
            # NOTE: computed inline (already holding task._lock above); must NOT use
            # _elapsed_for_task() here as it re-acquires the non-reentrant lock -> deadlock.
            elapsed = time.time() - task.start_time

        # Re-check killed flag after reading output to avoid sending heartbeat for killed tasks.
        with task._lock:
            if task.killed:
                return

        if not new_lines:
            # Still running with no new output — send minimal heartbeat so sleeping
            # agents wake up and know the process hasn't died.
            logger.debug('[async_shell] heartbeat(no output) agent=%s tool_id=%s beat=%s', agent_name, tool_id, beat)
            msg = f"⟨{self._TOOL_NAME} heartbeat⟩ Beat {beat} ({elapsed:.0f}s), Tool ID: {tool_id} | No new output (still running)"
            self._enqueue(agent_name, msg)
            return

        logger.debug('[async_shell] heartbeat with output agent=%s tool_id=%s lines=%d', agent_name, tool_id,
                     len(new_lines))
        output_text = self._format_output_text(new_lines)
        if not output_text:
            return

        # Count original lines before truncation (so header reflects actual data sent)
        line_count = len(output_text.split('\n'))

        # Truncate to shell_char_limit from config (same as sync mode)
        output_text = self._truncate_output(output_text, agent_name, 'heartbeat')

        msg = (f"⟨{self._TOOL_NAME} heartbeat⟩ Beat {beat} ({elapsed:.0f}s), Tool ID: {tool_id} | "
               f"{line_count} line{'s' if line_count != 1 else ''} since last tick\n"
               f"{output_text}")
        # Send heartbeat via message queue (wakes sleeping agents)
        self._enqueue(agent_name, msg)

    # ────────────────────────────────────────────────────────────────
    def _get_remaining_output_text(self, agent_name: str, tool_id: int) -> Optional[str]:
        """Return the not-yet-sent output text (truncated), or None if there is none.

        Advances ``task.last_heartbeat_sent_pos`` under ``task._lock`` exactly as the
        old ``_send_remaining_output`` did, so the same output is never re-sent by a
        later heartbeat/status call. The returned text is truncated to
        shell_char_limit (mid-truncation with spillover). Does NOT enqueue anything —
        callers assemble and send the final message themselves.
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            return None

        # Read output + update position atomically under the same lock
        with task._lock:
            combined = list(task.stdout_lines) + list(task.stderr_lines)
            remaining = combined[task.last_heartbeat_sent_pos:]
            task.last_heartbeat_sent_pos = len(combined)

        if not remaining:
            return None

        output_text = self._format_output_text(remaining)

        # Truncate large remaining output using mid-truncation with spillover
        output_text = self._truncate_output(output_text, agent_name, 'remaining output')

        return output_text or None

    # ────────────────────────────────────────────────────────────────
    def _surviving_strays_suffix(self, task: Optional['AsyncShellTask']) -> str:
        """One-line report of reparented strays that survived the auto-reap, or ``''``.

        Single source of truth for the BUG_0606 survivor message: read by both the merged
        completion message (timeout / stall / external-kill) and ``kill_task``'s synchronous
        ``__kill`` reply so the wording cannot drift between the two seams. Returns ``''`` when
        there are no strays, so callers can append unconditionally.
        """
        if task is None:
            return ''
        with task._lock:
            strays = list(task.surviving_strays)
        if not strays:
            return ''
        return (f"{len(strays)} stray process(es) survived the tree-kill and auto-reap: "
                f"{', '.join(strays)}. You may need to stop them by name.")

    # ────────────────────────────────────────────────────────────────
    def _build_completion_message(
        self,
        agent_name: str,
        tool_id: int,
        task: Optional['AsyncShellTask'],
        timed_out: bool = False,
        stalled: bool = False,
    ) -> str:
        """Build the merged completion message (header + remaining output + hint).

        On timeout, if the accumulated output mentions git's "geometric repack"
        (BUG_0139), append an actionable hint: the primary git operation often
        succeeded before auto-gc hung, so the agent should verify state instead of
        blindly retrying. ``stalled`` selects the stall-kill header (BUG_0343).
        """
        header = self._build_completion_header(tool_id, task, timed_out=timed_out, stalled=stalled)
        remaining_text = self._get_remaining_output_text(agent_name, tool_id)
        msg = header if not remaining_text else f"{header}\n\nOutput:\n{remaining_text}"
        if timed_out and task is not None:
            hint = self._timeout_hint(task)
            if hint:
                msg += f"\n\n{hint}"
        strays = self._surviving_strays_suffix(task)
        if strays:
            msg += f"\n\n{strays}"
        return msg

    # ────────────────────────────────────────────────────────────────
    def _build_completion_header(
        self,
        tool_id: int,
        task: Optional['AsyncShellTask'],
        timed_out: bool = False,
        error: Optional[str] = None,
        stalled: bool = False,
    ) -> str:
        """Build the two-line completion header (no output) for a finished shell.

        Pure helper shared by the merged completion message (_track_task), the
        standalone error path (_send_completion_message), and the early-completion
        path in shell_cmd.py so the format cannot drift between call sites.

        Formats (label from ``_TOOL_NAME``; the timeout tail from ``_timeout_header_line``):
          - Normal : "⟨{self._TOOL_NAME} completed⟩ Tool ID: {id}\\nCompleted in {elapsed:.1f} s ({status})."
          - Timeout: "⟨{self._TOOL_NAME} completed⟩ Tool ID: {id}\\n" + _timeout_header_line(timeout, elapsed)
          - Stall  : "⟨{self._TOOL_NAME} completed⟩ Tool ID: {id}\\n" + _stall_header_line(task, elapsed)
          - Error  : "⟨{self._TOOL_NAME} completed⟩ Tool ID: {id}\\nError: {error} ({elapsed:.1f}s elapsed)."
        """
        elapsed = _elapsed_for_task(task)

        if stalled and not error:
            return (f"⟨{self._TOOL_NAME} completed⟩ Tool ID: {tool_id}\n"
                    + self._stall_header_line(task, elapsed))
        if timed_out and not error:
            timeout_val = task.timeout if task else '?'
            return (f"⟨{self._TOOL_NAME} completed⟩ Tool ID: {tool_id}\n"
                    + self._timeout_header_line(timeout_val, elapsed))
        elif error:
            return (f"⟨{self._TOOL_NAME} completed⟩ Tool ID: {tool_id}\n"
                    f"Error: {error} ({elapsed:.1f}s elapsed).")
        else:
            rc = task.return_code if task and task.return_code is not None else 0
            if rc == -1:
                status = 'killed externally (via __kill)'
            elif rc == 0:
                status = 'success'
            else:
                status = f"exit code {rc}"
            return (f"⟨{self._TOOL_NAME} completed⟩ Tool ID: {tool_id}\n"
                    f"Completed in {elapsed:.1f} s ({status}).")

    # ────────────────────────────────────────────────────────────────
    def _send_completion_message(
        self,
        agent_name: str,
        tool_id: int,
        timed_out: bool = False,
        error: Optional[str] = None,
    ) -> None:
        """Send the final completion message to the agent.

        Used by the exception path in _track_task (error=...) and any caller that
        wants a standalone completion message without merging output. The normal/
        timeout completion path instead uses the merged single-message build in
        _track_task so the agent sees one message, not two.
        """
        task = self._get_task(agent_name, tool_id)
        header = self._build_completion_header(tool_id, task, timed_out=timed_out, error=error)
        body = self._completion_body(agent_name, tool_id, header,
                                     timed_out=timed_out, error=error)

        # Send completion via message queue (wakes sleeping/IDLE agents)
        self._deliver_completion(agent_name, body)

    # ────────────────────────────────────────────────────────────────
    def _deliver_completion(self, agent_name: str, text: str) -> None:
        """Enqueue a completion/error result and wake an IDLE agent if it missed it.

        BUG_0156: the SLEEPING → COMPLETING gap is closed by ``completion_delivered``
        (has_active_tasks keeps the task "pending" until this enqueue lands), but an
        agent that already exited run() as IDLE has no thread left to drain its queue —
        the result would sit there until the next user message. Mirror the async-tool
        registry's idle-wakeup path (async_tools._execute) so the result is always
        acted on. ``relaunch_idle_agent`` is a no-op unless the instance is IDLE and
        neither stopped nor terminated.
        """
        self._enqueue(agent_name, text)
        if not self._pool:
            return
        try:
            from agent_cascade.utils.wakeup_helpers import relaunch_idle_agent
            relaunch_idle_agent(self._pool, agent_name)
        except Exception as e:
            logger.debug(f"[AsyncShell] Idle relaunch failed for {agent_name} (non-critical): {e}")

    # ────────────────────────────────────────────────────────────────
    @staticmethod
    def _mark_completion_delivered(task: Optional['AsyncShellTask']) -> None:
        """Clear the "result still in flight" bit read by has_active_tasks()."""
        if task is None:
            return
        with task._lock:
            task.completion_delivered = True

    # ────────────────────────────────────────────────────────────────
    def _enqueue(self, agent_name: str, text: str) -> None:
        """Inject a message into the agent's queue via the pool."""
        if self._pool:
            try:
                self._pool.enqueue_message(agent_name, text)
            except Exception as e:
                logger.warning(f"[AsyncShell] Enqueue failed for {agent_name}: {e}")

    # ────────────────────────────────────────────────────────────────
    def send_input(self, agent_name: str, tool_id: int, input_text: str) -> Optional[str]:
        """Send stdin input to a running shell process.

        Note: All async shells use stdin=PIPE. Some Windows commands (e.g., 'timeout')
        fail when stdin is redirected. Use alternative delay commands like
        'ping -n N 127.0.0.1 >nul' instead.

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier
            input_text: Text to write to the process's stdin

        Returns:
            Confirmation string or error message.
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            return self._dead_run_message(agent_name, tool_id)

        elapsed = _elapsed_for_task(task)
        try:
            with task._lock:
                proc = task.process
            if isinstance(proc, _PendingSpawn):
                return f"{self._RUN_NOUN} process still starting for tool_id {tool_id} — retry in a moment."
            if proc and proc.stdin:
                proc.stdin.write(input_text + '\n')
                proc.stdin.flush()
                return f"Input sent to {self._RUN_NOUN_LOWER} [Tool ID: {tool_id}, PID: {task.pid}] (elapsed {elapsed:.0f}s)."
            else:
                return f"{self._RUN_NOUN} stdin not available for tool_id {tool_id} (PID: {task.pid}) (elapsed {elapsed:.0f}s)."
        except Exception as e:
            return f"Failed to send input to tool_id {tool_id}: {e}"

    # ────────────────────────────────────────────────────────────────
    def kill_task(self, agent_name: str, tool_id: int) -> Optional[str]:
        """Request termination of a running async shell task and wait for confirmation.

        Sets the killed flag so the tracking thread detects it and exits poll_loop.
        Then force-kills the process tree directly (no race with tracking thread).
        Waits until proc.poll() confirms the process is actually dead before returning.

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier

        Returns:
            Confirmation string or error message.
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            return self._dead_run_message(agent_name, tool_id)

        try:
            with task._lock:
                proc = task.process
                pid = task.pid
                if isinstance(proc, _PendingSpawn):
                    # Process still starting — set killed flag so the tracking
                    # thread kills it once the real Popen is swapped in.
                    task.killed = True
                    return f"{self._RUN_NOUN} kill requested while process was still starting [Tool ID: {tool_id}]; will terminate after launch completes."
                if proc and proc.poll() is None:
                    # Set killed flag under same lock as poll check to prevent TOCTOU.
                    task.killed = True
                    task.kill_in_progress = True
                else:
                    proc = None  # Signal that process already finished

            if proc is not None:
                # Force-kill the process tree directly for immediate termination.
                try:
                    self._kill_process_tree(proc, agent_name, tool_id)
                finally:
                    # Always clear the flag — a kill failure must not leave it set,
                    # which would otherwise mislead the tracking thread's external-kill
                    # handling (it would skip its own kill/cleanup path).
                    with task._lock:
                        task.kill_in_progress = False

                # Wait until the process is confirmed dead before returning.
                deadline = time.time() + constants.KILL_WAIT_TIMEOUT
                while proc.poll() is None and time.time() < deadline:
                    time.sleep(0.1)

                elapsed = _elapsed_for_task(task)
                # BUG_0606: report any re-parented strays that survived the tree-kill +
                # auto-reap so the agent can stop them by name (the async completion message
                # carries the same line; both read the one _surviving_strays_suffix source).
                strays = self._surviving_strays_suffix(task)
                if proc.poll() is not None:
                    return f"{self._RUN_NOUN} killed [Tool ID: {tool_id}, PID: {pid}] (elapsed {elapsed:.0f}s)." + (
                        f" {strays}" if strays else '')
                else:
                    logger.warning(f"[AsyncShell] kill_task timed out waiting for PID {pid} to die")
                    return f"{self._RUN_NOUN} kill requested but process PID {pid} did not terminate within {constants.KILL_WAIT_TIMEOUT}s (elapsed {elapsed:.0f}s)." + (
                        f" {strays}" if strays else '')
            else:
                with task._lock:
                    rc = task.return_code
                elapsed = _elapsed_for_task(task)
                return f"{self._RUN_NOUN} already finished [Tool ID: {tool_id}], return code: {rc or 0} (elapsed {elapsed:.0f}s)."
        except Exception as e:
            return f"Failed to kill tool_id {tool_id}: {e}"

    # ────────────────────────────────────────────────────────────────
    def send_ctrl_c(self, agent_name: str, tool_id: int) -> Optional[str]:
        """Send Ctrl+C (SIGINT / console event) to a running shell.

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier

        Returns:
            Confirmation string or error message.
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            return self._dead_run_message(agent_name, tool_id)

        try:
            with task._lock:
                proc = task.process
                pid = task.pid

            if isinstance(proc, _PendingSpawn):
                return f"{self._RUN_NOUN} process still starting for tool_id {tool_id} — retry in a moment."
            if not proc or proc.poll() is not None:
                elapsed = _elapsed_for_task(task)
                return f"{self._RUN_NOUN} already finished [Tool ID: {tool_id}] (elapsed {elapsed:.0f}s)."

            if ON_WINDOWS:
                # proc.send_signal(CTRL_C_EVENT) fails for cmd.exe commands running with
                # CREATE_NEW_CONSOLE. Use GenerateConsoleCtrlEvent via helper subprocess.
                success = _send_windows_ctrl_c(pid)
                if not success:
                    logger.debug(f"[AsyncShell] Ctrl+C helper failed for {agent_name} tool_id={tool_id}")
                    return f"Failed to send Ctrl+C to tool_id {tool_id}: GenerateConsoleCtrlEvent returned failure."
            else:
                import signal as sig
                os.killpg(os.getpgid(proc.pid), sig.SIGINT)

            elapsed = _elapsed_for_task(task)
            return f"Ctrl+C sent to {self._RUN_NOUN_LOWER} [Tool ID: {tool_id}, PID: {pid}] (elapsed {elapsed:.0f}s)."
        except Exception as e:
            return f"Failed to send Ctrl+C to tool_id {tool_id}: {e}"

    # ────────────────────────────────────────────────────────────────
    def update_heartbeat(self, agent_name: str, tool_id: int, new_interval: float) -> Optional[str]:
        """Update the heartbeat interval for a running task.

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier
            new_interval: New interval in seconds (-1 to disable heartbeats)

        Returns:
            Confirmation string or error message.
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            return self._dead_run_message(agent_name, tool_id)

        with task._lock:
            old = task.heartbeat_interval
            task.heartbeat_interval = new_interval
        elapsed = _elapsed_for_task(task)
        return f"Heartbeat interval updated from {old}s to {new_interval}s [Tool ID: {tool_id}] (elapsed {elapsed:.0f}s)."

    # ────────────────────────────────────────────────────────────────
    def get_status(self, agent_name: str, tool_id: int) -> Optional[str]:
        """Get current status and consume all accumulated output (manual heartbeat).

        Returns PID, lifetime, and full accumulated stdout/stderr since last consumption.
        Updates last_heartbeat_sent_pos so subsequent heartbeats don't re-send this output.

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier

        Returns:
            Status string with process info and consumed output lines.
        """
        task = self._get_task(agent_name, tool_id)
        if task is None:
            # BUG_0061: the live task may already have been reaped after completion.
            # Fall back to the bounded completed-run record so __status on a just-finished
            # shell returns its buffered output instead of the terminal "No running shell"
            # message. Only when there is no completed record either do we report dead.
            run = self._get_completed_run(agent_name, tool_id)
            if run is not None:
                rc = run.get('return_code')
                elapsed = run.get('elapsed', 0.0) or 0.0
                output = run.get('output')
                msg = (f"⟨{self._TOOL_NAME} status⟩ Tool ID: {tool_id}\n"
                       f"Process already completed (exit code {rc}, {elapsed:.0f}s).")
                if output:
                    msg += f"\n\nOutput:\n{output}"
                return msg
            return self._dead_run_message(agent_name, tool_id)

        # Read status fields under lock
        with task._lock:
            pid = task.pid
            completed = task.completed
            return_code = task.return_code
            heartbeat = task.heartbeat_interval
            last_output_at = task.last_output_at
            # NOTE: computed inline (already holding task._lock above); must NOT use
            # _elapsed_for_task() here as it re-acquires the non-reentrant lock -> deadlock.
            now = time.time()
            elapsed = now - task.start_time

            # Consume all output since last consumption (same pattern as _send_heartbeat)
            combined = list(task.stdout_lines) + list(task.stderr_lines)
            consumed_lines = combined[task.last_heartbeat_sent_pos:]
            task.last_heartbeat_sent_pos = len(combined)

        # Format status header
        if completed:
            rc = return_code if return_code is not None else '?'
            status_label = f"completed (exit code {rc}, {elapsed:.0f}s)"
        else:
            status_label = f"running ({elapsed:.0f}s elapsed)"

        msg = (f"⟨{self._TOOL_NAME} status⟩ Tool ID: {tool_id}\n"
               f"Status: {status_label}\n"
               f"PID: {pid}\n")
        # Output-progress / stall verdict (BUG_0343). Only while active: a completed run's
        # header already says so. Default hook returns [] -> shell status is unchanged.
        if not completed:
            silent_for = max(0.0, now - last_output_at) if last_output_at > 0 else elapsed
            for progress_line in self._status_progress_lines(
                    task, elapsed=elapsed, silent_for=silent_for,
                    has_output=last_output_at > 0):
                msg += f"{progress_line}\n"
        if self._SHOW_HEARTBEAT_LINE:
            msg += f"Heartbeat interval: {heartbeat}s\n"
        if self._SHOW_COMMAND_LINE:
            msg += f"Command: `{trim_command_echo(task.command)}`\n"

        # Append consumed output if any
        if consumed_lines:
            output_text = self._format_output_text(consumed_lines)

            # Truncate large outputs using mid-truncation with spillover
            output_text = self._truncate_output(output_text, agent_name, 'get_status')

            msg += f"\nOutput ({len(consumed_lines)} lines):\n{output_text}"
        else:
            msg += '\nNo new output since last status check.'

        return msg

    # ────────────────────────────────────────────────────────────────
    def kill_all(self, agent_name: str) -> int:
        """Kill all async shell tasks for a specific agent (primarily async).

        Called during agent dismissal to clean up background processes.
        Sets killed flags on all active tasks; tracking threads detect these and
        perform the actual process termination. Waits briefly after setting flags
        to allow tracking threads time to propagate kills, then confirms the
        processes are dead with a bounded poll (KILL_WAIT_TIMEOUT) so the return
        reflects a confirmed-dead tree rather than a fire-and-forget flag.

        Args:
            agent_name: Agent whose shells should be killed

        Returns:
            Number of shells terminated.
        """
        with self._lock:
            tasks = dict(self._tasks.get(agent_name, {}))

        count = 0
        for tool_id, task in tasks.items():
            try:
                with task._lock:
                    proc = task.process

                # Set killed flag — tracking thread will detect this and handle
                # the actual process termination via _kill_process_tree.
                # Note: if proc is a _PendingSpawn placeholder, poll() returns None
                # (intentionally treated as "still running") and the killed flag is
                # set; the tracking thread will kill the real process after the swap.
                if proc and proc.poll() is None:
                    with task._lock:
                        task.killed = True
                    count += 1
            except Exception as e:
                logger.debug(f"[AsyncShell] Kill-all error for {agent_name} tool_id={tool_id}: {e}")

        # Wait briefly so tracking threads can propagate the kill and flush output.
        if count > 0:
            time.sleep(DRAIN_THREAD_FLUSH_DELAY)
            # Confirm-dead wait (mirrors kill_task's bounded poll): keep scanning the
            # flagged procs until they exit or KILL_WAIT_TIMEOUT elapses, so callers
            # see a confirmed-dead tree rather than a fire-and-forget flag. One shared
            # deadline across all procs. _PendingSpawn placeholders are excluded — the
            # tracking thread has not swapped in the real Popen yet, so there is
            # nothing to confirm.
            deadline = time.time() + constants.KILL_WAIT_TIMEOUT
            survivors = []
            while time.time() < deadline:
                survivors = []
                with self._lock:
                    agent_tasks = dict(self._tasks.get(agent_name, {}))
                for task in agent_tasks.values():
                    try:
                        with task._lock:
                            proc = task.process
                        if (proc is not None
                                and not isinstance(proc, _PendingSpawn)
                                and proc.poll() is None):
                            survivors.append(proc)
                    except Exception as e:
                        logger.debug(f"[AsyncShell] kill_all confirm-dead scan error: {e}")
                if not survivors:
                    break
                time.sleep(0.1)
            if survivors:
                pids = [getattr(p, 'pid', '?') for p in survivors]
                logger.warning(
                    f"[AsyncShell] kill_all timed out waiting for PID(s) {pids} "
                    f"of {agent_name} to die after {constants.KILL_WAIT_TIMEOUT}s"
                )

        with self._lock:
            if agent_name in self._tasks:
                # Mark all remaining tasks as completed to prevent stale heartbeats.
                # Don't delete entries — let tracking threads' finally blocks handle cleanup.
                for task in self._tasks[agent_name].values():
                    with task._lock:
                        task.completed = True

        return count
