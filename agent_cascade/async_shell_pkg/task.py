"""AsyncShellTask data model + elapsed-time helper (moved verbatim from async_shell.py).

Phase 3c pure-move refactor.
"""

import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from agent_cascade.settings import ASYNC_SHELL_DEFAULT_TIMEOUT


def trim_command_echo(command, max_chars=80):
    """Trim an agent-facing async command echo to ``max_chars`` plus ``…``.

    Commands at or below the limit are returned unchanged.
    """
    if len(command) <= max_chars:
        return command
    return command[:max_chars] + '…'


def _elapsed_for_task(task: Optional['AsyncShellTask']) -> float:
    """Return seconds elapsed since task creation, read under the task lock.

    Returns 0.0 when there is no task or no start_time. Safe to call from any
    thread; this helper acquires ``task._lock`` internally.

    WARNING: Do NOT call this while already holding ``task._lock`` — the lock is
    non-reentrant, so a second acquire from the same thread will deadlock. If you
    are already inside a ``with task._lock:`` block, compute elapsed inline as
    ``time.time() - task.start_time`` instead (see _send_heartbeat / get_status).

    Used by every shell_cmd reply that has a live or completed task record so
    elapsed time is reported consistently.
    """
    if task is None:
        return 0.0
    with task._lock:
        return time.time() - task.start_time


@dataclass
class AsyncShellTask:
    """Tracks a background shell command execution.

    Attributes:
        tool_id: Simple counter ID (1, 2, 3...) assigned per agent
        agent_name: Which agent owns this task
        command: The shell command string
        pid: Process PID (0 until process starts)
        process: Popen handle for the running subprocess
        stdout_lines: Accumulated stdout output lines
        stderr_lines: Accumulated stderr output lines
        heartbeat_interval: Seconds between heartbeat updates (-1 = only on completion)
        timeout: Max seconds before process is killed
        start_time: When this task was created (epoch float)
        completed: Whether the command has finished
        return_code: Exit code of the process (None until complete)
        last_heartbeat_sent_pos: Index into combined output for tracking what was sent
        console_window: Pop a console window on Windows for user inspection
        completed_at_launch: Whether the command finished during launch so tracking thread skips all messages
        launch_check_done: Event signaled when launch() has finished its early completion check
        completion_delivered: Whether the completion/error result has been enqueued for the agent
    """
    tool_id: int
    agent_name: str
    command: str
    pid: int = 0
    process: Optional[subprocess.Popen] = None
    stdout_lines: List[str] = field(default_factory=list)
    stderr_lines: List[str] = field(default_factory=list)
    heartbeat_interval: float = -1.0
    timeout: int = ASYNC_SHELL_DEFAULT_TIMEOUT
    start_time: float = field(default_factory=time.time)
    completed: bool = False
    return_code: Optional[int] = None
    last_heartbeat_sent_pos: int = 0   # Index into combined output lines
    heartbeat_count: int = 0           # Number of heartbeats sent for this task
    console_window: bool = False       # Pop console window (TODO #21)
    completed_at_launch: bool = False  # If True, tracking thread skips heartbeats/output/completion

    # Lock for thread-safe access to mutable fields during heartbeat reads
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # Event to synchronize launch()'s early check with tracking thread's completed_at_launch read
    launch_check_done: threading.Event = field(default_factory=threading.Event, repr=False)

    # Flag set under _lock when task is killed externally; prevents further heartbeats.
    killed: bool = False

    # Set by kill_task before calling _kill_process_tree to prevent double-kill with tracking thread.
    kill_in_progress: bool = False

    # Secondary "viewer" process for visible console window on Windows (fire-and-forget)
    viewer_process: Optional[subprocess.Popen] = None

    # BUG_0156: ``completed`` flips as soon as the process is dead, but the result
    # message is enqueued only after the drain-thread joins / message build. A
    # SLEEPING agent polling has_active_tasks() in that window saw "no pending
    # tools" and went COMPLETING→IDLE, so the late result sat unprocessed in its
    # queue. Set True only once the completion (or error) message has been handed
    # to the pool; has_active_tasks() treats an undelivered task as still active.
    completion_delivered: bool = False

    # Output-progress tracking for the stall watchdog (BUG_0343). ``last_output_at``
    # is the epoch time a new stdout/stderr line was last observed, or 0.0 when no
    # output has been seen yet (the shared poll loop seeds/tracks it). ``stall_seconds``
    # latches the observed silence when the kill threshold trips; ``stall_kill_requested``
    # tells ``_track_task`` to terminate the run (the poll loop itself never kills).
    last_output_at: float = 0.0
    stall_seconds: float = 0.0
    stall_kill_requested: bool = False

    # Target file path when the command redirects its output to a file (> / >> / 2> /
    # &> / 1>), else None. Such runs capture nothing on stdout/stderr, so the stall
    # watchdog's silence measurement is meaningless for them and they are exempted
    # from the stall kill — only the hard timeout can stop them.
    redirect_target: Optional[str] = None

    # BUG_0606: descendant PIDs captured EARLY (at spawn, while they were still visible
    # children of the wrapper), mapped ``pid -> (creation_time, name)``. A grandchild the
    # wrapper backgrounds (e.g. a ``start /b`` worker) leaves the wrapper's live descendant
    # closure once it detaches, so at __kill time ``taskkill /T`` and the survivor sweep can
    # no longer see it — this early snapshot is the only handle on such a stray. ``creation_time``
    # (WMI ``Win32_Process.CreationDate``) is the recycling-safety fingerprint: ``_kill_process_tree``
    # kills a stored PID ONLY when its current creation time still matches this value, so a PID
    # recycled by an unrelated process (different start time) is never touched. Written once under
    # ``_lock`` at spawn; read under ``_lock`` in the kill path. Empty on POSIX (which uses killpg).
    tracked_pids: Dict[int, Tuple[str, str]] = field(default_factory=dict)

    # Durable-registry opt-in: when True, spawn appends a JSONL record so a
    # fresh tracker after a hard crash can kill (not re-adopt) the orphan.
    durable: bool = False

    # Human-readable descriptions (e.g. "PID 2000 (worker.exe)") of reparented strays that
    # survived BOTH the tree-kill and the creation-time-gated auto-reap. Populated by
    # ``_kill_process_tree`` and surfaced in the agent-facing __kill/timeout/stall result.
    surviving_strays: List[str] = field(default_factory=list)
