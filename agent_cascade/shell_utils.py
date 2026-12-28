"""Shared shell utilities — constants and helpers used by both async_shell and operation_manager/shell.

This module eliminates duplication between the async shell tracker (background execution)
and the sync shell executor (blocking execution). Both share:
- Common pipe read sizes, timeouts, and Windows UTF-8 configuration
- Pipe draining logic for stdout/stderr capture
- The never-kill protected set for process-tree reaps
"""

import os
import re
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from agent_cascade.log import logger

# ─── Shared constants ──────────────────────────────────────────────
PIPE_READ_SIZE = 4096  # Bytes per read call on stdout/stderr pipes
DRAIN_THREAD_JOIN_TIMEOUT = 3  # Seconds to wait for drain threads after process ends
WINDOWS_UTF8_CODE_PAGE = '65001'  # Windows code page for UTF-8 output

# BUG_0139: git's automatic gc ("geometric repack") can outlive the user's git
# command and hold the shell's stdout/stderr pipes open. The shell tool then times
# out even though the commit/push/fetch already landed. The message below is the
# unambiguous marker emitted by git; detect it in partial output on timeout (and on
# non-zero completion) so agents get an actionable hint instead of a bare timeout.
_GIT_AUTOGC_MARKERS = ('geometric repack', 'geometric-repack')

GIT_AUTOGC_HINT = (
    "[SYSTEM: git's automatic garbage collection ('geometric repack') failed or was "
    'interrupted. Auto-gc is background maintenance, so the actual git operation '
    '(commit/push/fetch) may already have succeeded — verify with `git log` or '
    '`git status` before retrying. AgentCascade disables git auto-gc for shell '
    'commands by default; if this recurs, run `git config gc.auto 0` in the '
    'repository and run `git gc` manually when the host is idle.]'
)


def git_autogc_hint_for_output(output: str) -> str:
    """Return the BUG_0139 hint when *output* contains git auto-gc repack noise.

    Pure, case-insensitive substring check. Returns an empty string when the output
    has no git-geometric-repack marker, so callers can append the result blindly.
    """
    if not output:
        return ''
    lowered = output.lower()
    if any(marker in lowered for marker in _GIT_AUTOGC_MARKERS):
        return GIT_AUTOGC_HINT
    return ''


def git_autogc_disabled_env(base_env=None) -> dict:
    """Return a copy of *base_env* with git auto-gc disabled via ``GIT_CONFIG_*``.

    ``gc.auto=0`` is injected as a per-process git config entry (supported by git
    via ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_<n>``/``GIT_CONFIG_VALUE_<n>``) rather
    than writing to the user's repository config. Existing ``GIT_CONFIG_*`` entries
    are preserved and the new entry is appended. If the caller's ``GIT_CONFIG_COUNT``
    is malformed, the environment is returned unchanged (git would fail on it anyway;
    the timeout hint still covers that case).

    BUG_0139: agent-driven repos routinely hit multi-second "geometric repack"
    stalls under shell_cmd. Disabling auto-gc keeps commit/push/fetch bounded;
    explicit ``git gc`` still works, and ``gc.auto`` can be restored by the user.
    """
    env = dict(os.environ if base_env is None else base_env)
    try:
        count = int(env.get('GIT_CONFIG_COUNT', '0') or '0')
    except (TypeError, ValueError):
        return env
    if count < 0:
        return env
    env['GIT_CONFIG_COUNT'] = str(count + 1)
    env[f'GIT_CONFIG_KEY_{count}'] = 'gc.auto'
    env[f'GIT_CONFIG_VALUE_{count}'] = '0'
    return env


def build_shell_env() -> dict:
    """Build the environment for shells spawned by the shell_cmd tool.

    Includes the Windows UTF-8 child setting and disables git auto-gc so background
    repacks cannot stall (or time out) the agent's git command (BUG_0139). Set
    ``AGENT_CASCADE_GIT_AUTO_GC=1`` to keep git's normal auto-gc behavior.
    """
    env = os.environ.copy()
    if os.name == 'nt':
        env['PYTHONIOENCODING'] = 'utf-8'
    keep_default = os.getenv('AGENT_CASCADE_GIT_AUTO_GC', '').strip().lower() in (
        '1', 'true', 'on', 'yes')
    return env if keep_default else git_autogc_disabled_env(env)


# ─── Shared pipe drain function (line-based, used by async_shell) ──


def drain_pipe_lines(pipe, target_list: list, lock: threading.Lock) -> None:
    """Read from a pipe line-by-line and append to target_list under lock.

    Uses readline() instead of read(chunk_size) so that output arrives incrementally
    even when the shell buffers stdout in full-buffer mode (common on Linux pipes).
    This is critical for async heartbeats: if we wait for 4KB chunks, no heartbeat
    fires until the process exits.

    Used by the async shell tracker where output is consumed line-by-line for heartbeat
    tracking. Discipline: drain threads append to target_list under the per-pipe lock
    (protecting only the drain-thread side); readers snapshot the list (e.g.
    ``list(target_list)``) under ``task._lock``, relying on GIL-atomic ``list.append``
    for the append itself — the per-pipe lock is not consulted by readers.

    Args:
        pipe: TextIO pipe (stdout or stderr) to read from.
        target_list: List to extend with drained lines.
        lock: Per-pipe lock guarding drain-thread appends only.
    """
    try:
        while True:
            line = pipe.readline()
            if not line:
                break
            # Strip trailing newline; readline returns '\n'-terminated strings
            stripped = line.rstrip('\n').rstrip('\r')
            with lock:
                target_list.append(stripped)
    except Exception as e:
        logger.warning(f"[Shell] Pipe drain error: {e}")


# ─── Shared pipe drain function (chunk-based, used by sync shell) ──


def drain_pipe_chunks(pipe, chunks: list, errors: List[Exception]) -> None:
    """Read from a pipe in chunks and append full text blocks.

    Used by the sync shell executor where output is collected as complete strings
    without line-by-line tracking. Errors are appended to an error list instead of logging.

    Args:
        pipe: TextIO pipe (stdout or stderr) to read from.
        chunks: List to append drained text blocks to.
        errors: List to collect exceptions during draining.
    """
    try:
        while True:
            chunk = pipe.read(PIPE_READ_SIZE)
            if not chunk:
                break  # EOF
            chunks.append(chunk)
    except Exception as e:
        errors.append(e)


# ─── Shared UTF-8 config helper for Windows ────────────────────────


def _translate_semicolons_for_cmd(command: str) -> str:
    """Translate unquoted ``;`` separators to cmd.exe's ``&`` equivalent.

    cmd.exe does NOT treat ``;`` as a command separator (unlike Unix shells), so a
    user command like ``A; B`` would run as the single command ``A`` with ``; B``
    as arguments — the second command never runs. This walks the command tracking
    double-quote state and replaces each UNQUOTED ``;`` with ``&`` (cmd's true
    equivalent of Unix ``;``: run the next command regardless of prior exit status).

    Only double quotes are tracked: cmd.exe treats single ``'`` as a literal
    character, so ``'a;b'`` inside double quotes is still protected by the outer
    ``"``. Quoted ``;`` (e.g. ``python -c "print('a;b')"``) is preserved as data.

    Unbalanced quotes: if an odd number of ``"`` remains open, the remainder of the
    string is treated as quoted (safe default — no translation after an unclosed
    quote). This errs on the side of leaving the command untouched rather than
    splitting a literal that happens to contain an unpaired quote.

    Ordering note: this runs BEFORE ``_strip_leading_ampersands_for_cmd``. A command
    starting with ``;`` (e.g. ``"; echo hi"``) is translated to a leading ``&`` and
    then stripped — both paths converge on the same valid wrap, so no special case
    is needed (pinned by test_semicolon_starting_command_stripped_in_wrapper).

    Args:
        command: The raw user command string (before the chcp prefix is added).

    Returns:
        The command with each unquoted ``;`` replaced by ``&``.
    """
    result = []
    in_quotes = False
    for char in command:
        if char == '"':
            in_quotes = not in_quotes
            result.append(char)
        elif char == ';' and not in_quotes:
            result.append('&')
        else:
            result.append(char)
    return ''.join(result)


def _strip_leading_ampersands_for_cmd(command: str) -> str:
    """Strip a redundant leading ``&`` operator sequence from a user command.

    The Windows wrapper prepends its own separator: ``chcp 65001 > nul 2>&1 & <command>``.
    If the user command itself *starts* with one or more ``&`` (e.g. ``& echo hi`` or
    ``&& echo hi``), the result is a double-``&`` such as ``chcp ... & & echo hi``, which
    cmd.exe rejects with ``& was unexpected at this time.`` and nothing runs (audit row W11).

    The leading ``&``/``&&`` is redundant with the wrapper's own single ``&`` separator, so
    it is stripped: a user who writes ``& cmd`` or ``&& cmd`` at the very start most likely
    means "run this command". Stripping every leading ``&`` yields ``chcp ... & <cmd>`` —
    the same run-regardless-of-exit-status semantics as the wrapper's separator.

    Quote-aware: only strip when the FIRST character is literally ``&``. A command that
    starts with a quote (e.g. ``"foo & bar"``) or whitespace is left completely untouched,
    since its leading ``&`` (if any) is data or not an operator in the first position.

    When the first character IS ``&``, the leading run of ``&`` *and* any whitespace
    immediately following it are removed so that the wrapper's single space after its own
    ``&`` is the only separator — otherwise ``& echo hi`` would wrap to ``chcp ... &  echo
    hi`` (double space). cmd.exe tolerates extra spaces, but we keep the emitted string clean.

    Commands starting with other operators (``|``, ``||``, ``(``, etc.) are out of scope —
    they are intentionally left unchanged here.

    Args:
        command: The user command string (after semicolon translation, before the chcp prefix).

    Returns:
        The command with any leading run of ``&`` (and following whitespace) removed, or the
        original string unchanged if it does not start with ``&``.
    """
    if not command.startswith('&'):
        return command
    stripped = command.lstrip('&').lstrip()
    return stripped if stripped else command


def configure_windows_utf8(command: str, create_new_console: bool = False) -> Tuple[str, int]:
    """Prepend chcp 65001 to force CMD into UTF-8 mode on Windows.

    The user command is first passed through ``_translate_semicolons_for_cmd`` so
    that unquoted ``;`` separators (Unix idiom) become cmd.exe ``&`` chains — without
    this, cmd.exe mis-parses ``A; B`` as a single command and the second part never
    runs. A redundant leading ``&`` operator sequence is then stripped via
    ``_strip_leading_ampersands_for_cmd``: because the wrapper already supplies its own
    ``&`` separator, a user command starting with ``&``/``&&`` would otherwise produce a
    double-``&`` (``chcp ... & & cmd``) that cmd.exe rejects (audit row W11). The chcp
    prefix itself is left untouched.

    Args:
        command: Shell command string to execute.
        create_new_console: If True, also pop a console window (for async shells).

    Returns:
        Tuple of (modified_command, creationflags) ready for subprocess.Popen.
        On non-Windows platforms the chcp/creation-flag logic does not apply, so the
        command is returned unchanged with flags ``0``.
    """
    if os.name != 'nt':
        # Not a Windows shell — no chcp/creationflags to apply. Return the command
        # unchanged with no creation flags so callers can use it on any platform.
        return (command, 0)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    if create_new_console:
        flags |= subprocess.CREATE_NEW_CONSOLE  # type: ignore[attr-defined]
    translated = _translate_semicolons_for_cmd(command)
    # A leading `&`/`&&` is redundant with the wrapper's own `&` separator; strip it so
    # we don't emit a double-`&` that cmd.exe rejects (audit row W11). Quote-aware: only
    # strips when the first character is literally `&`.
    translated = _strip_leading_ampersands_for_cmd(translated)
    return (f'chcp {WINDOWS_UTF8_CODE_PAGE} > nul 2>&1 & {translated}', flags)


def build_protected_kill_pids(root_pid: int, get_parent_pid: Callable[[int], Optional[int]],
                              max_depth: int = 10) -> set:
    """PIDs a process-tree reap must NEVER terminate.

    Always contains the current process (``os.getpid()``) and ``root_pid`` itself,
    then walks the parent chain of ``root_pid`` upward collecting every ancestor.

    Why this exists: a descendant sweep walks the ParentProcessId map downward from
    a shell wrapper that has exited (or is about to). Windows recycles PIDs eagerly,
    so the map can name a process that is actually OURS — the AgentCascade server,
    or one of its ancestors — as a child of that wrapper. An unguarded sweep then
    taskkills the server and the whole instance dies silently (empty stderr, no
    atexit). Excluding this set before any kill makes the sweep safe against its
    own host. Skipping at *discovery* time (not just at kill time) also stops the
    walk from descending into the server's subtree and enumerating its children.

    Args:
        root_pid: PID of the process tree being reaped.
        get_parent_pid: Returns the parent PID of ``pid``, or None when the lookup
            fails or the process is gone. Best-effort: a raising lookup ends the
            walk rather than propagating into the caller's kill flow.
        max_depth: Hard bound on the upward walk, so a malformed or cyclic parent
            chain cannot loop.

    Returns:
        Set of PIDs to exclude from every kill decision. A stopped or failed
        ancestor walk still yields ``{os.getpid(), root_pid}``, which alone blocks
        the catastrophic self-kill.
    """
    protected: set = {os.getpid()}
    if not root_pid:
        return protected
    protected.add(root_pid)

    current = root_pid
    visited: set = {current}
    for _ in range(max_depth):
        try:
            parent = get_parent_pid(current)
        except Exception:
            break  # Best-effort: an unusable lookup leaves the partial chain.
        if not parent or parent in visited:
            break  # Gone / System (0) / already-seen (cycle) — chain complete.
        protected.add(parent)
        visited.add(parent)
        current = parent
    return protected


# ─── Kill-site forensics: the [ProcessKill] marker + protected sweeps ─────────
# Every code path that can terminate a process must emit a greppable marker
# immediately BEFORE issuing the kill, so ``grep "[ProcessKill]"`` reconstructs
# the full kill history and attributes an otherwise-silent process death to the
# path that issued it (see reports/kill_sites_audit_2026-12-22.md).


def log_process_kill(site: str, pid: Optional[int] = None, *, action: str = '',
                     container_id: Optional[str] = None,
                     kernel_id: Optional[str] = None) -> None:
    """Emit the standard ``[ProcessKill]`` marker for one kill, BEFORE the kill.

    One format for every kill site — ``[ProcessKill] <site>: <action> <ids>``
    (debug level) — matching the convention already used by the tracker/shell
    chokepoints. PID sites carry ``pid=``; container-scoped kills have no host
    PID and carry ``container=`` (plus ``kernel=`` where a kernel id is known).

    Args:
        site: Short site label identifying the code path, e.g. ``'comfyui'``.
        pid: Numeric PID of the target. Required for every host-PID kill.
        action: What the kill does, e.g. ``'taskkill /F /T'`` or
            ``'proc.kill() (timeout)'``.
        container_id: Container identifier for container-scoped kills.
        kernel_id: Kernel identifier for container-scoped kills.

    Raises:
        ValueError: when no identifier can be emitted — a marker without a
            numeric PID or a container id is not attributable, i.e. the same
            forensic hole as having no marker at all.
    """
    ids = []
    if pid is not None:
        ids.append(f"pid={int(pid)}")
    if container_id is not None:
        ids.append(f"container={container_id}")
    if kernel_id is not None:
        ids.append(f"kernel={kernel_id}")
    if not ids:
        raise ValueError(
            f"log_process_kill({site!r}): requires a numeric pid or container_id")
    parts = [f"[ProcessKill] {site}:"]
    if action:
        parts.append(action)
    parts.append(' '.join(ids))
    logger.debug(' '.join(parts))


def get_windows_child_pids(parent_pid: int, timeout: int = 5) -> Optional[List[int]]:
    """Direct child PIDs of ``parent_pid`` via one WMIC query; None on failure.

    None (the query could not answer) and [] (the query succeeded with no
    children) are deliberately distinct: the guarded sweep treats None as
    "closure cannot be proven" and keeps the conservative accounting.
    """
    try:
        res = subprocess.run(
            ['wmic', 'process', 'where', f'ParentProcessId={int(parent_pid)}',
             'get', 'ProcessId'],
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding='utf-8',
            errors='replace',
        )
    except Exception as e:
        logger.debug(f"[ProcessKill] Child-PID query for pid={parent_pid} "
                     f"failed (non-critical): {e}")
        return None
    if res.returncode != 0:
        return None
    return [int(line.strip()) for line in res.stdout.splitlines() if line.strip().isdigit()]


def _default_get_parent_pid_windows(pid: int) -> Optional[int]:
    """Parent-PID lookup for the protected set: delegate to the OM chokepoint's
    WMIC helper. Lazy import — ``operation_manager.shell`` imports this module
    at top level, so a top-level import back the other way would be circular."""
    from agent_cascade.operation_manager.shell import _get_parent_pid_windows
    return _get_parent_pid_windows(pid)


def guarded_windows_descendants(root_pid: int, site: str,
                                get_parent_pid: Optional[Callable[[int], Optional[int]]] = None,
                                child_func: Optional[Callable[[int], Optional[List[int]]]] = None,
                                max_depth: int = 10) -> Tuple[List[int], List[int], bool]:
    """Protected-PID-filtered descendant closure for a Windows ``/T`` tree sweep.

    ``taskkill /T`` resolves the process tree internally and supports NO
    exclusions, so a stale/recycled ParentProcessId that places a never-kill
    process inside the root's closure makes ``/T`` unsafe (the BUG_0353 class:
    PID reuse makes the server look like a child of a dead wrapper). Callers
    that want a ``/T`` sweep first ask this function: it walks the PPID map
    downward from ``root_pid``, stops at the never-kill boundary, and logs every
    protected PID it skips (skip-and-log), so a caller never reaps its own host.

    Args:
        root_pid: PID of the tree root being reaped.
        site: Marker label, used for the skip lines' ``[ProcessKill] <site>``.
        get_parent_pid: Parent-PID lookup (defaults to the OM WMIC helper);
            injectable so tests are deterministic without a live process table.
        child_func: Child-PID query (defaults to ``get_windows_child_pids``);
            returns None when the query cannot answer.
        max_depth: Hard bound on the BFS, mirroring the ancestor-walk bound.

    Returns:
        ``(killable, protected_skipped, enumeration_ok)``:
        ``killable`` — discovered killable descendants in BFS order (reverse it
        to kill leaves first); ``protected_skipped`` — never-kill PIDs seen
        inside the closure (may be non-empty even when ``enumeration_ok`` is
        False, e.g. a protected hit at level 1 followed by a failed query at
        level 2; callers must branch on ``protected_skipped`` truthiness, which
        is conservative either way); ``enumeration_ok`` — True only when every
        child query succeeded.
    """
    get_pp = get_parent_pid or _default_get_parent_pid_windows
    children_of = child_func or get_windows_child_pids
    protected = build_protected_kill_pids(root_pid, get_pp, max_depth=max_depth) - {root_pid}
    killable: List[int] = []
    skipped_protected: List[int] = []
    seen = {root_pid}
    enumeration_ok = True
    level = [root_pid]
    for _ in range(max_depth):
        if not level:
            break
        next_level = []
        for current in level:
            children = children_of(current)
            if children is None:  # Cannot answer — never treat unknown as proven.
                enumeration_ok = False
                continue
            for child in children:
                if child in protected:
                    if child not in skipped_protected:
                        skipped_protected.append(child)
                        logger.debug(
                            f"[ProcessKill] {site}: skipping protected PID {child} "
                            f"(never-kill set for tree root {root_pid})")
                    continue
                if child not in seen and child != root_pid:
                    seen.add(child)
                    killable.append(child)
                    next_level.append(child)
        level = next_level
    return killable, skipped_protected, enumeration_ok


# ─── BUG_0663: creation-time gate for descendant sweeps ──────────────────────
# A descendant sweep walks the Windows ParentProcessId map downward from a shell
# wrapper. That map is a mutable snapshot and can be wrong: PID reuse / stale
# ParentProcessId can report a long-lived EXTERNAL process (e.g. a healthy LLM
# backend) as a child of the wrapper's cursor, so a clean-exit reap taskkills it
# (BUG_0663). The gate below is the second protection layer — distinct from
# build_protected_kill_pids (which only guards the server + its ancestors). It
# keys on a fact the PPID map cannot fake: a process created BEFORE the command
# launched cannot have been spawned by that command, so it is never killed
# regardless of what ParentProcessId claims.

# CIM/WMIC ``CreationDate`` renders as ``YYYYMMDDHHMMSS.mmm+ZZZ`` (fractional
# seconds and a UTC-minutes offset; the offset is omitted on some locales).
# Parsed to a host-independent unix epoch so it can be compared to ``time.time()``.
_WMIC_DATETIME_RE = re.compile(
    r'^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:\.\d*)?(?:([+-]\d{1,4}))?')


def parse_wmic_creation_date(raw: str) -> Optional[float]:
    """Convert a WMIC/CIM ``CreationDate`` string to unix epoch seconds, or None.

    Tolerant of a missing fractional part and a missing UTC-minutes offset; an
    unusable value returns None so callers can treat it as "ungatatable" rather
    than guessing. The offset (when present) is applied as real UTC minutes, so
    the result is clock-locale independent and directly comparable to
    ``time.time()``.
    """
    m = _WMIC_DATETIME_RE.match(raw.strip()) if raw else None
    if not m:
        return None
    try:
        year, mon, day, hh, mi, ss = (int(g) for g in m.groups()[:6])
        offset = m.group(7)
        if offset is not None:
            dt = datetime(year, mon, day, hh, mi, ss,
                          tzinfo=timezone(timedelta(minutes=int(offset))))
        else:
            # No offset: interpret as host-local wall time, which is the same
            # reference time.time() uses, so the comparison still holds.
            dt = datetime(year, mon, day, hh, mi, ss)
        return dt.timestamp()
    except (ValueError, OverflowError):
        return None


def query_windows_pid_creation_times(pids: Iterable[int], timeout: int = 5) -> Optional[Dict[int, float]]:
    """``{pid: unix_epoch_seconds}`` for live ``pids`` via one batched WMIC call.

    Single source of truth for the Windows ``CreationDate`` lookup used by the
    descendant-sweep gate. WQL has no literal ``IN (...)`` verb (that idiom is
    PowerShell CIM, NOT wmic), so the where-clause is an OR-joined equality
    predicate, e.g. ``wmic process where "ProcessId=123 OR ProcessId=456" get
    CreationDate,ProcessId``. A single call avoids a per-PID round-trip.

    WMIC emits the two columns in a FIXED order (``CreationDate  ProcessId``)
    regardless of the ``get`` order, so parsing locates each column by HEADER
    NAME rather than by position.

    Returns:
        ``None`` when the query CANNOT answer at all (no pids, wmic missing,
        non-zero exit, empty output, unparseable header, or any exception) —
        callers must then fail OPEN and leave the sweep ungated, so a broken
        query never silently under-reaps the command's real descendants. A dict
        (possibly missing a given pid) means the query worked; a pid absent from
        it is not alive / has no resolvable CreationDate and is treated as
        ungatatable by the gate.
    """
    pids_int = [int(p) for p in pids if str(p).isdigit()]
    if not pids_int:
        return None
    where = ' OR '.join(f'ProcessId={p}' for p in pids_int)
    try:
        res = subprocess.run(
            ['wmic', 'process', 'where', where,
             'get', 'CreationDate,ProcessId'],
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding='utf-8',
            errors='replace',
        )
    except Exception as e:
        logger.debug(f"[ProcessKill] CreationDate query failed (non-critical): {e}")
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    # WMIC pads rows with blank lines; collapse to non-empty ones.
    lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
    if not lines:
        return None
    header = lines[0].split()
    try:
        c_idx = header.index('CreationDate')
        p_idx = header.index('ProcessId')
    except ValueError:
        # Unexpected table shape -> fail open rather than trust a guessed parse.
        return None
    out: Dict[int, float] = {}
    last_idx = max(c_idx, p_idx)
    for line in lines[1:]:
        parts = line.split()
        if len(parts) <= last_idx or not parts[p_idx].isdigit():
            continue
        ts = parse_wmic_creation_date(parts[c_idx])
        if ts is not None:
            out[int(parts[p_idx])] = ts
    return out


def killable_descendants_by_creation_time(
        candidate_pids: Set[int], exec_start: float, slack_s: float = 2.0,
        query_func: Optional[Callable[[Iterable[int]], Optional[Dict[int, float]]]] = None
) -> Tuple[Set[int], Dict[int, str]]:
    """Split sweep candidates into killable vs gate-skipped by creation time.

    A descendant is killable only if its ``Win32_Process.CreationDate`` falls at
    or after ``exec_start - slack_s`` (the command's own lifetime window, bounded
    above by "now" — anything reported alive in the snapshot is ≤ now). A process
    that predates the command launch cannot belong to it, so it is spared
    regardless of what the (possibly stale) ``ParentProcessId`` map asserted.

    This is a WINDOW gate, deliberately NOT the async tracker's BUG_0606
    equality-vs-spawn-baseline check: the sync sweep has no per-PID baseline to
    compare against, and comparing to ``exec_start`` keeps a wedged-but-alive
    command child (created after launch) killable.

    Fail-safe rules (both kill-safe, in the direction of NOT over-killing an
    unrelated process while never silently under-reaping the command's own tree):
      (a) total query failure/empty -> return the FULL candidate set (gate not
          applied), so a broken query cannot under-reap real descendants.
      (b) a specific pid with no resolvable CreationDate -> excluded from the
          killable set (ungatatable), reported under reason
          ``'unresolvable creation time'``.

    Trade-off of rule (b): on a timeout/abort path, a genuinely command-spawned
    child whose CreationDate WMIC could not read would be SKIPPED rather than
    reaped, risking a rare orphan leak. This exposure is nil in practice — WMIC
    resolves CreationDate for any live process, so a missing row means the PID is
    already gone (dead), not a still-running descendant we failed to capture.

    Args:
        candidate_pids: PIDs the sweep discovered (already protected-pid-filtered).
        exec_start: ``time.time()`` captured before the command's Popen.
        slack_s: Tolerance below ``exec_start`` for clock/launch ordering; a
            process created at/after ``exec_start - slack_s`` is treated as
            command-spawned (killable). Biases toward KILLING ambiguous near-launch
            PIDs, so it never under-reaps a real command child.
        query_func: Injectable CreationDate query (defaults to
            ``query_windows_pid_creation_times``); used by tests to make the
            decision deterministic without a live WMIC process table.

    Returns:
        ``(killable, skipped)`` where ``killable`` ⊆ candidates and ``skipped``
        maps each excluded pid to its reason string (for house-style logging).
        When the gate does not run (rule a), ``skipped`` is empty.
    """
    if not candidate_pids:
        return set(), {}
    query = query_func or query_windows_pid_creation_times
    ctimes = query(list(candidate_pids))
    if not ctimes:  # rule (a): query unusable -> fail open, do not gate.
        return set(candidate_pids), {}
    lower_bound = exec_start - slack_s
    killable: Set[int] = set()
    skipped: Dict[int, str] = {}
    for pid in candidate_pids:
        ts = ctimes.get(pid)
        if ts is None:  # rule (b): unresolvable -> never "unknown = kill".
            skipped[pid] = 'unresolvable creation time'
            continue
        if ts < lower_bound:
            skipped[pid] = 'predates command launch'
        else:
            killable.add(pid)
    return killable, skipped
