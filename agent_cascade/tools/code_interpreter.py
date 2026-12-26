# Copyright 2023 The Qwen team, Alibaba Group. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import atexit
import base64
import hashlib
import io
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

# Optional ZMQ import for explicit error handling on kernel shutdown
try:
    import zmq
except ImportError:
    zmq = None
from typing import Dict, List, Optional, Union

import jsonschema

from agent_cascade.log import logger
from agent_cascade.shell_utils import log_process_kill
from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.tool_utils import truncate_with_spillover
from agent_cascade.tools.base import BaseToolWithFileAccess, register_tool
from agent_cascade.tools.schema_common import tool_params
from agent_cascade.utils.code_path_resolver import build_path_resolution_notice, build_upfront_fix_paths_notice, resolve_code_paths, set_active_mappings
from agent_cascade.utils.utils import (append_signal_handler, extract_code, has_chinese_chars, json_loads,
                                       print_traceback)

# --- Timeout Configuration ---
# Per-execution timeout: max seconds a single code cell can run before being killed.
# Can be overridden by env var or tool config.
CODE_EXECUTION_TIMEOUT = int(os.getenv('M6_CODE_INTERPRETER_EXEC_TIMEOUT', '120'))

# Container watchdog timeout: if the kernel becomes completely unresponsive
# for this many seconds, kill and restart the container.
CONTAINER_WATCHDOG_TIMEOUT = int(os.getenv('M6_CODE_INTERPRETER_WATCHDOG_TIMEOUT', '300'))

# IOPub per-message (silence) timeout: max consecutive seconds the kernel may go
# WITHOUT emitting any IOPub message before we treat it as hung and interrupt.
# This is INDEPENDENT of CODE_EXECUTION_TIMEOUT (the wall-clock budget). A cell that
# emits output regularly can run well beyond the wall-clock budget; a silent cell is
# killed after this many seconds regardless of total elapsed time.
# BUG_0027: previously hard-capped at min(10, timeout), which misreported a ~10s
# silence kill as a 120s wall-clock timeout.
IOPUB_IDLE_TIMEOUT = int(os.getenv('M6_CODE_INTERPRETER_IOPUB_IDLE_TIMEOUT', '30'))


def _inactivity_kill_error() -> str:
    """Canonical inactivity-kill ERROR surfaced when the kernel watchdog reaps a kernel
    (BUG_0562). Single-sourced so the two `_execute_code` kill branches stay in sync.
    NOTE: `call()`'s user-facing variant (adds a "Please try again." CTA and says
    "code_interpreter call") is kept separate on purpose — merging it here would change
    its wording, so it is intentionally NOT routed through this helper.
    """
    return (f'ERROR: The code interpreter kernel was terminated due to '
            f'inactivity (no response for {CONTAINER_WATCHDOG_TIMEOUT} seconds). '
            f'The next call will start a fresh kernel.')

# Resource limits for Docker containers (configurable via env vars)
CONTAINER_MEMORY_LIMIT = os.getenv('M6_CODE_INTERPRETER_CONTAINER_MEMORY', '2g')
CONTAINER_CPU_LIMIT = float(os.getenv('M6_CODE_INTERPRETER_CONTAINER_CPUS', '2.0'))
CONTAINER_PID_LIMIT = int(os.getenv('M6_CODE_INTERPRETER_CONTAINER_PIDS', '100'))

LAUNCH_KERNEL_PY = """
from ipykernel import kernelapp as app
app.launch_new_instance()
"""

INIT_CODE_FILE = str(Path(__file__).absolute().parent / 'resource' / 'code_interpreter_init_kernel.py')
ALIB_FONT_FILE = str(Path(__file__).absolute().parent / 'resource' / 'AlibabaPuHuiTi-3-45-Light.ttf')
DOCKER_IMAGE_FILE = str(Path(__file__).absolute().parent / 'resource' / 'code_interpreter_image.dockerfile')
# Requirements file baked into the image — lives in the same resource dir as the Dockerfile.
DOCKER_REQUIREMENTS_FILE = os.path.join(os.path.dirname(os.path.abspath(DOCKER_IMAGE_FILE)),
                                        'code_interpreter_requirements.txt')

# Base name for sandbox images; content-hashed tags are derived from it (see _compute_docker_image_tag).
DOCKER_IMAGE_BASE_NAME = 'code-interpreter'

# Length of the hex digest used in the image tag — long enough to make collisions
# negligible, short enough to keep the tag readable.
TAG_DIGEST_LENGTH = 12

# Kernel port keys written to / read from the Jupyter connection file, in fixed
# order. Shared by _start_kernel and _warm_restart_kernel so the order can never drift.
_KERNEL_PORT_NAMES = ['shell_port', 'iopub_port', 'stdin_port', 'hb_port', 'control_port']

# Drain limits for the timeout-escalation IOPub drain (_drain_iopub): cap wall time,
# message count, and accumulated output so a runaway IOPub stream can't exhaust memory.
# Defaults here are also the _drain_iopub signature defaults (single source of truth).
_DRAIN_TOTAL_TIMEOUT = 5.0  # Max seconds spent draining IOPub messages per drain
_DRAIN_MAX_MESSAGES = 100  # Max IOPub messages to read per drain cycle
_DRAIN_MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10 MB cap on accumulated output


def _extract_copy_sources(dockerfile_bytes: bytes, dockerfile_dir: str) -> list:
    """Return the local ``COPY`` sources of a Dockerfile as ``[(token, path)]``.

    Parses ``COPY`` instructions (case-insensitive) from the raw Dockerfile bytes:
    backslash line-continuations are joined, full-line comments are skipped, and
    ``--flag`` tokens (``--from=``, ``--chown=``, ``--chmod=``, ...) are dropped.
    A COPY carrying ``--from=`` is skipped entirely — it copies from another build
    stage, not a local file, so it contributes nothing to the tag. All remaining
    positional tokens except the last (the destination) are treated as sources.
    Each source is resolved relative to *dockerfile_dir* (the build context passed
    to ``docker build``) and deduped by resolved path, preserving Dockerfile order.

    Reading of the source files is intentionally left to the caller so a missing
    source can be handled by the caller's fallback path rather than raising here.
    """
    text = dockerfile_bytes.decode('utf-8', errors='replace')
    # Join backslash line-continuations into logical lines; skip full-line comments.
    logical = []
    buf = ''
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.lstrip().startswith('#'):
            if buf:
                logical.append(buf)
                buf = ''
            continue
        if line.endswith('\\'):
            buf = (buf + ' ' + line[:-1].strip()).strip()
        else:
            buf = (buf + ' ' + line.strip()).strip()
            logical.append(buf)
            buf = ''
    if buf:
        logical.append(buf)

    sources = []
    seen = set()
    for line in logical:
        tokens = line.split()
        if not tokens or tokens[0].upper() != 'COPY':
            continue
        args = tokens[1:]
        if any(a.startswith('--from') for a in args):
            continue  # copies from a build stage, not a local file — not a tag input
        positional = [a for a in args if not a.startswith('--')]
        if len(positional) < 2:
            continue  # malformed / no source token
        for token in positional[:-1]:  # last positional is the destination
            resolved = os.path.normpath(os.path.join(dockerfile_dir, token))
            if resolved in seen:
                continue
            seen.add(resolved)
            sources.append((token, resolved))
    return sources


def _compute_docker_image_tag(dockerfile: str = DOCKER_IMAGE_FILE, requirements_file: str = DOCKER_REQUIREMENTS_FILE) -> str:
    """Compute a content-derived Docker image tag for the code interpreter sandbox.

    The tag is ``code-interpreter:<hex>`` where the hash is sha256 over the
    concatenated bytes of the Dockerfile, the requirements file, and every local
    file the Dockerfile ``COPY``s, truncated to TAG_DIGEST_LENGTH hex chars. Any
    change to any build input yields a new tag, which forces a rebuild in
    _build_docker_image() so newly spawned containers always pick up the current
    dependencies — no manual ``docker rmi`` required (see BUG_0690).

    COPY sources are resolved relative to the Dockerfile's directory (the same
    build context passed to ``docker build``), deduped, and hashed in Dockerfile
    order along with their source token, so a rename also changes the tag.
    ``--from=`` COPYs (build-stage copies) are skipped.

    The files are re-read on every call (no import-time caching), so edits take
    effect for the next kernel start without a process restart.

    If any input (Dockerfile, requirements, or a COPY source) is missing/unreadable,
    falls back to ``code-interpreter:latest`` with a warning instead of crashing
    (keeps the tool usable in test envs).
    """
    try:
        with open(dockerfile, 'rb') as f:
            dockerfile_bytes = f.read()
        with open(requirements_file, 'rb') as f:
            requirements_bytes = f.read()
    except OSError as e:
        logger.warning(f'Could not read Docker image build inputs ({e}); '
                       f'falling back to default tag {DOCKER_IMAGE_BASE_NAME}:latest')
        return f'{DOCKER_IMAGE_BASE_NAME}:latest'
    # Hash every local COPY source too (resolved against the build context), so an
    # edit to any copied file — not just the Dockerfile / requirements — forces a
    # rebuild by construction (BUG_0690).
    dockerfile_dir = os.path.dirname(os.path.abspath(dockerfile))
    h = hashlib.sha256()
    h.update(dockerfile_bytes)
    h.update(requirements_bytes)
    for token, source_path in _extract_copy_sources(dockerfile_bytes, dockerfile_dir):
        try:
            with open(source_path, 'rb') as f:
                source_bytes = f.read()
        except OSError as e:
            logger.warning(f'Could not read Dockerfile COPY source {source_path} ({e}); '
                           f'falling back to default tag {DOCKER_IMAGE_BASE_NAME}:latest')
            return f'{DOCKER_IMAGE_BASE_NAME}:latest'
        # Feed the source token too so a rename (same bytes, new name) changes the tag.
        h.update(token.encode('utf-8'))
        h.update(source_bytes)
    digest = h.hexdigest()[:TAG_DIGEST_LENGTH]
    return f'{DOCKER_IMAGE_BASE_NAME}:{digest}'


def _resolve_fix_paths(params: Union[str, dict, None]) -> bool:
    """Resolve the ``fix_paths`` flag from the ALREADY-PARSED tool parameters.

    ``fix_paths`` defaults to True (path auto-resolution on). It is disabled only by
    an explicit false-ish value: a real ``False``, or the case-insensitive strings
    ``false``/``0``/``no``/``off``/empty. Everything else (including ``True`` and
    the string ``"true"``) leaves it enabled.

    This MUST read the parsed dict, not the raw ``params``: on the normal LLM path
    ``params`` is a JSON *string*, so the old ``isinstance(params, dict)`` guard was
    False and the flag silently stayed True — the parameter was never read (BUG_0113).
    ``validated_params`` is the single source of truth for all parameters; do not
    re-parse here. Non-dict input returns the default (True) so the helper is total
    and safe for the lenient-fallback path where no dict was produced.
    """
    if not isinstance(params, dict) or 'fix_paths' not in params:
        return True
    value = params['fix_paths']
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ('false', '0', 'no', 'off', '')
    return bool(value)


# BUG_0054: detect host-path-in-container artifacts in cell output.
# When a Windows drive-letter path (e.g. N:/work/...) survives into the Linux
# container and gets joined onto a mount prefix (e.g. /extra_rw_0/N:/work/...),
# the result is a doubled-prefix path that looks like a plausible error but is
# a silent container artifact.  Detection only — does not change behaviour.
_FIX_PATHS_ARTIFACT_RE = re.compile(
    r'(/[a-z_0-9]+/[A-Za-z]:[\\/]\S*)',
)


def _check_fix_paths_artifact(result: str) -> str:
    """Return a one-line note if *result* contains a host-path-in-container artifact.

    A doubled-prefix path (e.g. ``/extra_rw_0/N:/work/...``) signals that a
    Windows drive-letter path was read from a file/DB/argv at runtime and joined
    onto a container mount prefix.  This is detection only; the note does not
    alter the path or the code's behaviour.
    """
    m = _FIX_PATHS_ARTIFACT_RE.search(result)
    if m:
        return (
            f"\n[fix_paths note] possible host-path-in-container artifact: "
            f"'{m.group(1)}' — see system_info mounts"
        )
    return ''


_KERNEL_CLIENTS: dict = {}
_DOCKER_CONTAINERS: Dict[str, str] = {}

# Per-session tracking: session_name → list of kernel_ids owned by that session.
# Enables explicit cleanup when agents are dismissed instead of relying on GC.
_AGENT_KERNELS: Dict[str, List[str]] = {}

# Track last activity per kernel for watchdog.
# Value format: {'last_active': float, 'work_dir': str, 'watchdog_timeout': int, 'stale_ttl': int}
# The timeout/stale_ttl fields are set at kernel start from pool settings and allow the
# watchdog thread to use dynamic (UI-configured) values instead of module-level constants.
_KERNEL_ACTIVITY: Dict[str, dict] = {}

# Thread-safe lock + condition for mutating shared kernel state (_KERNEL_CLIENTS, _DOCKER_CONTAINERS, _KERNEL_ACTIVITY)
_KERNEL_LOCK = threading.Lock()
# Condition variable built on the same lock — allows waiting threads to block until a sentinel is replaced with a real client
_KERNEL_READY = threading.Condition(_KERNEL_LOCK)

# Track kernels killed by the watchdog so that in-flight calls can detect it and return a proper error
_WATCHDOG_KILLED: set = set()

# Track "stale" containers after Tier 3 kill for warm restart.
# Value format: {'container_id': str, 'timestamp': float} — timestamp enables TTL cleanup.
_STALE_CONTAINERS: Dict[str, dict] = {}

# BUG_0289: cumulative code-interpreter hang counts by reason, surfaced via system_info
# telemetry so operators can answer "is the kernel hung or just slow?" without a
# post-hoc container. Keys are a fixed schema; ``stuck`` intentionally stays 0 in
# this observability-only pass — the watchdog cannot distinguish an IOPub-stalled kernel
# from a generically idle one, so every unresponsive kill is recorded under ``idle_reap``
# (see _kernel_watchdog). Increment only via _record_code_interp_hang.
code_interp_hung_by_reason: Dict[str, int] = {
    'idle_reap': 0, 'exec_timeout': 0, 'stuck': 0,
}
# Guards increments: the watchdog thread and an in-flight call thread share this dict.
_HUNG_COUNTER_LOCK = threading.Lock()

# TTL for stale containers in seconds (10 minutes)
STALE_CONTAINER_TTL = int(os.getenv('M6_CODE_INTERPRETER_STALE_TTL', '600'))

# Mount point prefixes for extra work folders (used consistently across validation and mounting)
EXTRA_RW_MOUNT_PREFIX = '/extra_rw_'
EXTRA_RO_MOUNT_PREFIX = '/extra_ro_'


def _normalize_path_for_docker(path: str) -> str:
    """Convert host path to Docker-compatible format.

    On Windows, Docker expects forward slashes in mount specifications.
    This converts backslashes to forward slashes so paths like N:\\work become N:/work.
    On Linux/macOS the path is returned unchanged.
    """
    if os.name == 'nt':
        return path.replace('\\', '/')
    return path


def _check_container_healthy(container_id: str) -> bool:
    """Check if a Docker container exists and is running via docker inspect.

    Returns True if the container is in 'running' state, False otherwise.
    """
    try:
        result = subprocess.run(['docker', 'inspect', '--format', '{{.State.Status}}', container_id],
                                timeout=5,
                                capture_output=True,
                                text=True,
                                encoding='utf-8',
                                errors='replace')
        return result.stdout.strip() == 'running'
    except Exception as e:
        logger.debug(f"Container health check failed for {container_id}: {e}")
        return False


def _find_running_container(container_name: str) -> Optional[str]:
    """Find a running container by name and return its ID.

    Returns the container ID string if found and running, None otherwise.
    """
    try:
        result = subprocess.run(
            ['docker', 'ps', '-q', '--filter', f'name={container_name}', '--filter', 'status=running'],
            timeout=5,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace')
        cid = result.stdout.strip()
        return cid if cid else None
    except Exception as e:
        logger.debug(f"Failed to find running container '{container_name}': {e}")
        return None


def _shutdown_with_timeout(kc, kernel_id: str, timeout: float = 5.0) -> None:
    """Send shutdown request to kernel with a timeout to prevent blocking.

    Creates a daemon thread to call kc.shutdown(). If the shutdown does not
    complete within timeout seconds, the thread continues running in background
    while the caller proceeds with cleanup. Any exceptions from shutdown are
    captured and logged at DEBUG level.
    """
    exception = [None]
    _shutdown_exc = (RuntimeError, OSError, AttributeError) + ((zmq.ZMQError,) if zmq else ())

    def target():
        try:
            kc.shutdown()
        except _shutdown_exc as e:
            exception[0] = e

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=timeout)

    if thread.is_alive():
        logger.debug(f"kc.shutdown() timed out for {kernel_id}")
    elif exception[0]:
        logger.debug(f"kc.shutdown() failed for {kernel_id}: {exception[0]}")


def _shutdown_kernel_client(kc, kernel_id: str = '') -> None:
    """Safely and deterministically shut down a Jupyter KernelClient.

    Prevents ZMQ socket & thread leaks ("ZMQError: No buffer space available"):
    1. Sends a shutdown request to the kernel if responsive (with timeout).
    2. Calls stop_channels() to set channel exit flags, stop loops, join threads, and close sockets.
    3. Explicitly joins and closes any remaining channel threads (shell, iopub, stdin, hb, control).
    4. Destroys the ZMQ context if owned by this client.
    """
    if kc is None or getattr(kc, '_closed', False):
        return

    logger.debug(f"Shutting down kernel client for {kernel_id}")

    # 1. Attempt graceful kernel shutdown with timeout to prevent blocking on unresponsive kernel
    _shutdown_with_timeout(kc, kernel_id)

    # 2. Stop channels to signal background threads to terminate and close ZMQ sockets
    if hasattr(kc, 'stop_channels'):
        try:
            kc.stop_channels()
        except Exception as e:
            logger.debug(f"kc.stop_channels() failed for {kernel_id}: {e}")

    # 3. Explicitly join channel threads and close sockets if any remain alive
    channels = [
        getattr(kc, 'shell_channel', None),
        getattr(kc, 'iopub_channel', None),
        getattr(kc, 'stdin_channel', None),
        getattr(kc, 'hb_channel', None),
        getattr(kc, 'control_channel', None),
    ]
    for ch in channels:
        if ch is None:
            continue
        try:
            if hasattr(ch, '_running'):
                ch._running = False
            if hasattr(ch, '_exit') and hasattr(ch._exit, 'set'):
                try:
                    ch._exit.set()
                except Exception as e:
                    logger.debug(f"Channel cleanup step failed for {ch} ({kernel_id}): {e}")
            if hasattr(ch, 'is_alive') and hasattr(ch, 'join'):
                if ch.is_alive():
                    ch.join(timeout=1.0)
                # Second check: join with timeout may not be enough for stubborn threads; log a warning if still alive.
                if ch.is_alive():
                    logger.warning(f"Channel thread {ch} still alive after cleanup for {kernel_id}")
            if hasattr(ch, 'close'):
                try:
                    ch.close()
                except Exception as e:
                    logger.debug(f"Channel cleanup step failed for {ch} ({kernel_id}): {e}")
        except Exception as e:
            logger.debug(f"Channel cleanup failed for {ch} ({kernel_id}): {e}")

    # 4. Destroy ZMQ context if owned and active
    try:
        if getattr(kc, '_created_context', False) and hasattr(kc, 'context') and kc.context and not kc.context.closed:
            kc.context.destroy(linger=100)
    except Exception as e:
        logger.debug(f"kc.context.destroy() failed for {kernel_id}: {e}")

    logger.debug(f"Kernel client {kernel_id} shutdown complete")


def _kill_kernels_and_containers(_sig_num=None, _frame=None):
    # Stop the watchdog thread first
    if '_WATCHDOG_THREAD' in globals() and _WATCHDOG_THREAD.is_alive():
        _WATCHDOG_TERMINATE.set()
        _WATCHDOG_THREAD.join(timeout=5)

    # Collect all kernels and containers under lock (minimize hold time)
    kernels_to_kill = []
    container_pairs = []
    with _KERNEL_LOCK:
        for kernel_id, kc in list(_KERNEL_CLIENTS.items()):
            if kc is not None:
                kernels_to_kill.append((kernel_id, kc))
        for k in list(_KERNEL_CLIENTS.keys()):
            del _KERNEL_CLIENTS[k]

        for k, container_id in list(_DOCKER_CONTAINERS.items()):
            container_pairs.append((k, container_id))
        _KERNEL_ACTIVITY.clear()
        _WATCHDOG_KILLED.clear()
        _STALE_CONTAINERS.clear()
        _AGENT_KERNELS.clear()

    # Kill kernel clients outside lock (shutdown can block)
    for kernel_id, kc in kernels_to_kill:
        _shutdown_kernel_client(kc, kernel_id)

    # Kill containers outside lock (docker ops can be slow)
    for k, container_id in container_pairs:
        try:
            subprocess.run(['docker', 'stop', container_id],
                           timeout=10,
                           capture_output=True,
                           encoding='utf-8',
                           errors='replace')
            subprocess.run(['docker', 'rm', container_id],
                           timeout=10,
                           capture_output=True,
                           encoding='utf-8',
                           errors='replace')
        except (subprocess.SubprocessError, subprocess.TimeoutExpired, OSError, FileNotFoundError) as e:
            logger.warning(f"Failed to stop and remove Docker container {container_id} during global cleanup: {e}")


# Make sure all containers are terminated even if killed abnormally:
# If not running in the main thread, (for example run in streamlit)
# register a signal would cause a RuntimeError
if threading.current_thread() is threading.main_thread():
    atexit.register(_kill_kernels_and_containers)
    append_signal_handler(signal.SIGTERM, _kill_kernels_and_containers)
    append_signal_handler(signal.SIGINT, _kill_kernels_and_containers)

# --- Watchdog Thread: Monitors kernel responsiveness ---
_WATCHDOG_TERMINATE = threading.Event()


def _code_fingerprint(code: str, max_len: int = 60) -> str:
    """Short, log-safe fingerprint of submitted code for hang triage (BUG_0289).

    First line (truncated to ``max_len``) plus an 8-char hash of the full payload, so a
    triage reader can spot *which* snippet a stuck kernel was running without dumping the
    whole cell into server logs. Never raises.
    """
    try:
        first = (code.splitlines()[0] if code else '').strip()
        if len(first) > max_len:
            first = first[:max_len]
        digest = hashlib.sha1((code or '').encode('utf-8', 'replace')).hexdigest()[:8]
        return f'{first}…[{digest}]' if first else f'<empty>…[{digest}]'
    except Exception as e:  # noqa: BLE001 — observability must never break the caller
        return f'<unfingerprintable: {e}>'


def _record_kernel_touch(kernel_id: str, session_name: str, code: str) -> None:
    """Record who last submitted code to a kernel and what that code was (BUG_0289).

    Called at the code-submission point in ``CodeInterpreter.call``. Stored on the existing
    ``_KERNEL_ACTIVITY`` entry so the watchdog and the timeout handler can report *why* a
    kernel went idle. Updates in place only when the entry already exists (it is created at
    kernel start with the required ``last_active`` key), so we never create a partial record
    the watchdog would choke on. Never raises.
    """
    try:
        fp = _code_fingerprint(code)
        with _KERNEL_LOCK:
            act = _KERNEL_ACTIVITY.get(kernel_id)
            if isinstance(act, dict):
                act['last_touched_by'] = session_name
                act['last_code_fingerprint'] = fp
    except Exception as e:  # noqa: BLE001 — observability must never break the caller
        logger.debug(f"record kernel touch for {kernel_id} failed: {e}")


def _record_code_interp_hang(reason: str) -> None:
    """Increment the hung-by-reason counter (BUG_0289).

    Lock-guarded so the watchdog thread and an in-flight call thread can't lose increments
    on the same key. A reason not in the fixed schema still gets a key so a future reason is
    not silently dropped — the system_info render iterates the live dict.
    """
    with _HUNG_COUNTER_LOCK:
        code_interp_hung_by_reason[reason] = code_interp_hung_by_reason.get(reason, 0) + 1


def _kernel_triage(kernel_id: str) -> dict:
    """Snapshot triage context for a kernel from ``_KERNEL_ACTIVITY`` (BUG_0289).

    Returns ``idle_for_s`` (seconds since ``last_active``), ``last_touched_by`` and
    ``code_fp``; values default to ``'?'`` when the entry is missing. Never raises.
    """
    try:
        with _KERNEL_LOCK:
            act = _KERNEL_ACTIVITY.get(kernel_id, {})
        if not isinstance(act, dict):
            return {'idle_for_s': '?', 'last_touched_by': '?', 'code_fp': '?'}
        last_active = act.get('last_active')
        idle_for_s = round(time.time() - last_active, 1) if last_active else '?'
        return {
            'idle_for_s': idle_for_s,
            'last_touched_by': act.get('last_touched_by', '?'),
            'code_fp': act.get('last_code_fingerprint', '?'),
        }
    except Exception as e:  # noqa: BLE001 — observability must never break the caller
        logger.debug(f"kernel triage snapshot failed for {kernel_id}: {e}")
        return {'idle_for_s': '?', 'last_touched_by': '?', 'code_fp': '?'}


def _log_timeout_escalation(kernel_id: str, exec_timeout, partial_result: str) -> None:
    """Emit the enriched timeout WARNING with triage context, then bump the hung-by-reason
    counter (BUG_0289).

    Split out of ``CodeInterpreter.call``'s ``except TimeoutError`` so the log line is
    unit-testable without a live kernel (house convention for this module). Pure
    observability: it changes no threshold, tier, or escalation behavior — the caller
    still runs the 3-tier recovery unchanged.

    Fields: kernel id, seconds idle, last tool/session that touched the kernel, a short
    fingerprint of the last submitted code, and the length of the partial output captured
    before the timeout. The escalation path already has partial output in hand, so it is
    passed in rather than re-derived.
    """
    try:
        tri = _kernel_triage(kernel_id)
        logger.warning(f"Code interpreter execution timed out ({exec_timeout}s), escalating... "
                       f"kernel={kernel_id} idle_for_s={tri['idle_for_s']} "
                       f"last_touched_by={tri['last_touched_by']} code_fp={tri['code_fp']} "
                       f"partial_output_len={len(partial_result)}")
        _record_code_interp_hang('exec_timeout')
    except Exception as e:  # noqa: BLE001 — observability must never break the caller
        logger.debug(f"timeout-escalation observability failed for {kernel_id}: {e}")


def _kernel_watchdog():
    """Background thread that kills unresponsive kernels.

    Checks every 5 seconds if any kernel has been inactive for more than
    its configured watchdog timeout (per-kernel, from pool settings). If so, it stops
    and removes the container, cleans up the client, and logs a warning.
    """
    while not _WATCHDOG_TERMINATE.is_set():
        _WATCHDOG_TERMINATE.wait(timeout=5)
        now = time.time()
        stale_kernels: list[tuple] = []  # (kernel_id, wd_timeout, idle_for_s, last_touched_by, code_fp)
        with _KERNEL_LOCK:
            for kernel_id, activity in list(_KERNEL_ACTIVITY.items()):
                wd_timeout = activity.get('watchdog_timeout', CONTAINER_WATCHDOG_TIMEOUT)
                idle_for_s = now - activity['last_active']
                if idle_for_s > wd_timeout:
                    stale_kernels.append((
                        kernel_id, wd_timeout, round(idle_for_s, 1),
                        activity.get('last_touched_by', '?'),
                        activity.get('last_code_fingerprint', '?'),
                    ))

        for kernel_id, wd_timeout, idle_for_s, last_touched_by, code_fp in stale_kernels:
            # BUG_0289 triage context: report the ACTUAL idle duration (not just the
            # threshold), who last submitted code, and what that code was. partial_output is
            # not reachable here (it lives in a call's TimeoutError args), so it is omitted.
            # No stall detection is invented: stuck stays 0, the idle kill is recorded as idle_reap.
            logger.warning(f"Code interpreter watchdog: Kernel {kernel_id} inactive for "
                           f"{idle_for_s}s (threshold {wd_timeout}s), killing container. "
                           f"last_touched_by={last_touched_by} code_fp={code_fp}")
            _record_code_interp_hang('idle_reap')

            # Mark as watchdog-killed and remove from client/container tracking atomically
            kc_to_shutdown = None
            container_id_to_kill = None
            with _KERNEL_LOCK:
                _WATCHDOG_KILLED.add(kernel_id)

                # Pop kernel client for shutdown outside lock
                if kernel_id in _KERNEL_CLIENTS:
                    kc_to_shutdown = _KERNEL_CLIENTS.pop(kernel_id, None)

                # Record container for killing (docker ops are slow, do outside lock)
                if kernel_id in _DOCKER_CONTAINERS:
                    container_id_to_kill = _DOCKER_CONTAINERS[kernel_id]
                    del _DOCKER_CONTAINERS[kernel_id]

                # Clean up activity tracking
                work_dir_base = _KERNEL_ACTIVITY.get(kernel_id, {}).get('work_dir', '.')
                if kernel_id in _KERNEL_ACTIVITY:
                    del _KERNEL_ACTIVITY[kernel_id]

                # Remove from agent kernel tracking
                for session_list in _AGENT_KERNELS.values():
                    if kernel_id in session_list:
                        session_list.remove(kernel_id)

            # Shut down kernel client outside lock
            if kc_to_shutdown is not None:
                _shutdown_kernel_client(kc_to_shutdown, kernel_id)

            # Kill the container outside lock (docker ops can be slow)
            if container_id_to_kill is not None:
                try:
                    subprocess.run(['docker', 'stop', container_id_to_kill],
                                   timeout=10,
                                   capture_output=True,
                                   encoding='utf-8',
                                   errors='replace')
                    subprocess.run(['docker', 'rm', container_id_to_kill],
                                   timeout=10,
                                   capture_output=True,
                                   encoding='utf-8',
                                   errors='replace')
                except (subprocess.SubprocessError, OSError, FileNotFoundError) as e:
                    logger.warning(f"Failed to clean up stale container {container_id_to_kill}: {e}")

            # Clean up connection files, launch script, and path mapping — use the work_dir stored at kernel start
            for suffix in ['_host.json', '_container.json']:
                conn_file = os.path.join(work_dir_base, f'kernel_connection_file_{kernel_id}{suffix}')
                try:
                    if os.path.exists(conn_file):
                        os.remove(conn_file)
                except OSError as e:
                    logger.warning(f"Failed to remove connection file {conn_file}: {e}")

            launch_script = os.path.join(work_dir_base, f'launch_kernel_{kernel_id}.py')
            try:
                if os.path.exists(launch_script):
                    os.remove(launch_script)
            except OSError as e:
                logger.warning(f"Failed to remove launch script {launch_script}: {e}")

            # Clean up path mapping file for this kernel
            mapping_file = os.path.join(work_dir_base, f'path_mapping_{kernel_id}.json')
            try:
                if os.path.exists(mapping_file):
                    os.remove(mapping_file)
            except OSError as e:
                logger.warning(f"Failed to remove path mapping file {mapping_file}: {e}")

        _cleanup_stale_containers(now)


def _cleanup_stale_containers(now: float):
    """Remove stale containers older than their configured TTL.

    Keeps the stale container registry from accumulating entries indefinitely.
    Called from the watchdog loop on each tick. Uses per-kernel stale_ttl if set,
    falling back to module-level STALE_CONTAINER_TTL for backward compatibility.

    Lock strategy: scan under lock, docker rm outside lock, then batch-delete
    from the dict under a single lock acquisition to minimize hold time.
    """
    expired_stale = []
    with _KERNEL_LOCK:
        for kernel_id, info in list(_STALE_CONTAINERS.items()):
            # Use per-kernel TTL if available (set at kernel start from pool settings)
            activity = _KERNEL_ACTIVITY.get(kernel_id, {})
            ttl = activity.get('stale_ttl', STALE_CONTAINER_TTL)
            age = now - info.get('timestamp', 0)
            if age > ttl:
                expired_stale.append((kernel_id, info['container_id']))

    # Remove containers outside the lock (docker ops can be slow)
    removed_ids = set()
    for kernel_id, cid in expired_stale:
        try:
            subprocess.run(['docker', 'rm', '-f', cid],
                           timeout=10,
                           capture_output=True,
                           encoding='utf-8',
                           errors='replace')
            removed_ids.add(kernel_id)
        except Exception as e:
            logger.debug(f"Failed to remove expired stale container {cid}: {e}")

    # Batch-delete from dict under a single lock acquisition
    # (re-check: if another thread reused this container, it's no longer stale)
    if removed_ids:
        with _KERNEL_LOCK:
            for kernel_id in removed_ids:
                if kernel_id in _STALE_CONTAINERS:
                    del _STALE_CONTAINERS[kernel_id]


def cleanup_kernels_for_session(session_name: str, force_timeout: float = 5.0) -> int:
    """Explicitly clean up all kernels owned by a session (agent).

    This is the primary mechanism for preventing ZMQ socket leaks when agents
    are dismissed. It shuts down kernel clients and removes containers for all
    kernels tracked under the given session name.

    Uses cooperative shutdown first, then force-kills containers if they don't
    respond within force_timeout seconds.

    Args:
        session_name: The session/agent name whose kernels should be cleaned up.
        force_timeout: Max seconds to wait for docker stop before forcing removal.

    Returns:
        Number of kernels cleaned up (0 if none found).
    """
    # Single lock acquisition: collect ALL state atomically to avoid races with watchdog.
    # Watchdog can kill kernels between phases, so we must own the kernel_ids and their
    # associated state in one consistent snapshot before releasing the lock.
    kernel_clients = []  # (kernel_id, kc) pairs — avoids fragile parallel list indexing
    container_pairs = []  # (kernel_id, container_id)
    stale_cids = []
    kernel_work_dirs = {}  # kernel_id -> work_dir for temp file cleanup

    with _KERNEL_LOCK:
        if session_name not in _AGENT_KERNELS:
            return 0
        kernel_ids = list(_AGENT_KERNELS.pop(session_name, []))

        for kid in kernel_ids:
            kc = _KERNEL_CLIENTS.pop(kid, None)
            if kc is not None:
                kernel_clients.append((kid, kc))
            if kid in _DOCKER_CONTAINERS:
                container_pairs.append((kid, _DOCKER_CONTAINERS.pop(kid, None)))
            if kid in _STALE_CONTAINERS:
                stale_cids.append(_STALE_CONTAINERS.pop(kid, None))
            if kid in _KERNEL_ACTIVITY:
                kernel_work_dirs[kid] = _KERNEL_ACTIVITY[kid].get('work_dir', '.')
                del _KERNEL_ACTIVITY[kid]

    if not kernel_ids:
        return 0

    logger.info(f"Cleaning up {len(kernel_ids)} kernel(s) for session '{session_name}'")

    # Shut down kernel clients cooperatively
    for kernel_id, kc in kernel_clients:
        _shutdown_kernel_client(kc, kernel_id)

    # Stop and remove containers with timeout-based force fallback
    for kid, cid in container_pairs:
        if cid is None:
            continue
        try:
            subprocess.run(['docker', 'stop', '-t', str(int(force_timeout)), cid],
                           timeout=force_timeout + 5,
                           capture_output=True,
                           encoding='utf-8',
                           errors='replace')
            subprocess.run(['docker', 'rm', cid], timeout=10, capture_output=True, encoding='utf-8', errors='replace')
        except (subprocess.SubprocessError, OSError) as e:
            # Force remove if graceful stop fails
            logger.warning(f"Graceful container stop failed for {cid}, forcing removal: {e}")
            try:
                subprocess.run(['docker', 'rm', '-f', cid],
                               timeout=10,
                               capture_output=True,
                               encoding='utf-8',
                               errors='replace')
            except (subprocess.SubprocessError, OSError) as force_err:
                logger.error(f"Force container removal failed for {cid}: {force_err}")

    # Remove stale containers
    for info in stale_cids:
        if info is None:
            continue
        cid = info.get('container_id')
        if cid:
            try:
                subprocess.run(['docker', 'rm', '-f', cid],
                               timeout=10,
                               capture_output=True,
                               encoding='utf-8',
                               errors='replace')
            except (subprocess.SubprocessError, OSError) as e:
                logger.debug(f"Failed to remove stale container {cid}: {e}")

    # Clean up temporary files: connection files and launch scripts
    for kid, work_dir in kernel_work_dirs.items():
        # Remove connection files
        for suffix in ['_host.json', '_container.json']:
            conn_file = os.path.join(work_dir, f'kernel_connection_file_{kid}{suffix}')
            try:
                if os.path.exists(conn_file):
                    os.remove(conn_file)
            except OSError as e:
                logger.debug(f"Failed to remove connection file {conn_file}: {e}")

        # Remove launch script
        launch_script = os.path.join(work_dir, f'launch_kernel_{kid}.py')
        try:
            if os.path.exists(launch_script):
                os.remove(launch_script)
        except OSError as e:
            logger.debug(f"Failed to remove launch script {launch_script}: {e}")

    return len(kernel_ids)


def _cleanup_single_kernel(kernel_id: str, work_dir: str, force_timeout: float = 5.0):
    """Clean up resources for a single kernel: shutdown client, stop container, remove temp files.

    Shared helper to eliminate duplication across cleanup_kernels_for_session(), close(), and __del__().

    Args:
        kernel_id: The kernel identifier.
        work_dir: Directory where temp files (connection files, launch scripts) were created.
        force_timeout: Max seconds for docker stop before forcing removal.
    """
    # Shutdown kernel client cooperatively
    kc = _KERNEL_CLIENTS.pop(kernel_id, None)
    if kc is not None:
        _shutdown_kernel_client(kc, kernel_id)

    # Stop and remove container
    cid = _DOCKER_CONTAINERS.pop(kernel_id, None)
    if cid is not None:
        try:
            subprocess.run(['docker', 'stop', '-t', str(int(force_timeout)), cid],
                           timeout=force_timeout + 5,
                           capture_output=True,
                           encoding='utf-8',
                           errors='replace')
            subprocess.run(['docker', 'rm', cid], timeout=10, capture_output=True, encoding='utf-8', errors='replace')
        except (subprocess.SubprocessError, OSError) as e:
            logger.warning(f"Graceful container stop failed for {cid}, forcing removal: {e}")
            try:
                subprocess.run(['docker', 'rm', '-f', cid],
                               timeout=10,
                               capture_output=True,
                               encoding='utf-8',
                               errors='replace')
            except (subprocess.SubprocessError, OSError) as force_err:
                logger.error(f"Force container removal failed for {cid}: {force_err}")

    # Remove stale container entry if present
    stale_info = _STALE_CONTAINERS.pop(kernel_id, None)
    if stale_info is not None:
        stale_cid = stale_info.get('container_id')
        if stale_cid:
            try:
                subprocess.run(['docker', 'rm', '-f', stale_cid],
                               timeout=10,
                               capture_output=True,
                               encoding='utf-8',
                               errors='replace')
            except (subprocess.SubprocessError, OSError) as e:
                logger.debug(f"Failed to remove stale container {stale_cid}: {e}")

    # Clean up temporary files in work_dir
    for suffix in ['_host.json', '_container.json']:
        conn_file = os.path.join(work_dir, f'kernel_connection_file_{kernel_id}{suffix}')
        try:
            if os.path.exists(conn_file):
                os.remove(conn_file)
        except OSError as e:
            logger.debug(f"Failed to remove connection file {conn_file}: {e}")

    launch_script = os.path.join(work_dir, f'launch_kernel_{kernel_id}.py')
    try:
        if os.path.exists(launch_script):
            os.remove(launch_script)
    except OSError as e:
        logger.debug(f"Failed to remove launch script {launch_script}: {e}")

    # Clean up path mapping file
    mapping_file = os.path.join(work_dir, f'path_mapping_{kernel_id}.json')
    try:
        if os.path.exists(mapping_file):
            os.remove(mapping_file)
    except OSError as e:
        logger.debug(f"Failed to remove path mapping file {mapping_file}: {e}")


_WATCHDOG_THREAD = threading.Thread(target=_kernel_watchdog, daemon=True, name='code-interpreter-watchdog')
_WATCHDOG_THREAD.start()
logger.info(f"Code interpreter watchdog started (timeout={CONTAINER_WATCHDOG_TIMEOUT}s)")


@register_tool('code_interpreter')
class CodeInterpreter(BaseToolWithFileAccess):
    description = TOOL_METADATA['code_interpreter']['description']
    parameters = tool_params(
        properties={
            'code': {
                'description': TOOL_METADATA['code_interpreter']['parameters']['code'],
                'type': 'string',
            },
            'fix_paths': {
                'description':
                    ('Auto-translate Windows host path LITERALS in the submitted code '
                     '(e.g. N:\\work\\...) to Docker container paths (/workspace/...). '
                     'Paths obtained at runtime from files, databases, or argv are NOT rewritten. '
                     'Set to false to disable.'),
                'type':
                    'boolean',
                'default':
                    True,
            },
            'fresh': {
                'description': 'Force a fresh kernel with a new container (discard existing state). Default is false.',
                'type': 'boolean',
                'default': False,
            },
            'idle_timeout': {
                'description':
                    ('Seconds of no output before the kernel is killed. Default 30. Raise for code that '
                     'runs silently (blocking I/O, big-file parse, subprocess). Silence limit, not wall-clock.'),
                'type': 'integer',
                'default': 30,
            }
        },
        required=['code'],
    )

    def __init__(self, cfg: Optional[Dict] = None):
        super().__init__(cfg)
        # Priority: config > env var > inherited default — merged into single assignment
        env_work_dir = os.getenv('M6_CODE_INTERPRETER_WORK_DIR')
        self.work_dir: str = str(self.cfg.get('work_dir', env_work_dir or self.work_dir))
        # Extra work folder paths to mount into the Docker container (copied to avoid shared mutable state)
        self.extra_work_folders_ro: List[str] = list(self.cfg.get('extra_work_folders_ro', []))
        self.extra_work_folders_rw: List[str] = list(self.cfg.get('extra_work_folders_rw', []))
        # Store reference to operation_manager for dynamic extra-folder resolution at kernel start time
        self._operation_manager = None
        self.instance_id: str = str(uuid.uuid4())
        # Content-derived tag: changes whenever the Dockerfile or requirements file change,
        # forcing an image rebuild for newly spawned containers.
        self.docker_image_name: str = _compute_docker_image_tag()
        self.container_work_dir = '/workspace'
        _check_docker_availability()
        _check_host_deps()

    @property
    def args_format(self) -> str:
        fmt = self.cfg.get('args_format')
        if fmt is None:
            if has_chinese_chars([self.name_for_human, self.name, self.description, self.parameters]):
                fmt = '此工具的输入应为Markdown代码块。'
            else:
                fmt = 'Enclose the code within triple backticks (`) at the beginning and end of the code.'
        return fmt

    @staticmethod
    def _resolve_iopub_idle_timeout(*param_sources: object) -> int:
        """BUG_0046: resolve the per-call IOPub silence window.

        Accepts one or more candidate param dicts (typically the raw ``params`` and, when
        available, the parsed ``validated_params``). The first source that is a dict with a
        positive-integer ``idle_timeout`` wins; otherwise the 30s default applies. This mirrors
        how ``fresh`` is resolved from both ``params`` and ``validated_params`` — important because
        the LLM may send ``params`` as a JSON *string*, in which case only ``validated_params``
        carries the parsed override. Non-numeric, zero, or negative values fall back to the 30s
        default. Agent control ONLY — no settings/cfg wiring.
        """
        iopub_idle = IOPUB_IDLE_TIMEOUT
        for source in param_sources:
            if not isinstance(source, dict):
                continue
            idle_param = source.get('idle_timeout')
            if idle_param is None:
                continue
            try:
                if int(idle_param) > 0:
                    iopub_idle = int(idle_param)
                    break
            except (TypeError, ValueError):
                pass  # non-numeric — keep scanning / fall back to the 30s default
        return iopub_idle

    def _resolve_execution_budget(self, pool, timeout: Optional[int] = None, *param_sources) -> tuple:
        """Resolve (exec_timeout, iopub_idle) — the wall-clock budget and IOPub silence window.

        SINGLE source of truth for the code_interpreter timeout, used by BOTH call() (to enforce
        the wall-clock budget) and dms_bound() (to shield the holder-side DMS for the same budget).
        Deriving the DMS bound from this helper guarantees the shield equals the enforced budget and
        the two cannot drift (see [[safety-shield-bound-must-be-tail-inclusive]]).

        exec_timeout precedence: explicit param > cfg['execution_timeout'] >
        pool.settings.ci_execution_timeout > CODE_EXECUTION_TIMEOUT. iopub_idle: per-call
        `idle_timeout` override (first dict source) > IOPUB_IDLE_TIMEOUT default (BUG_0046).
        """
        exec_timeout = timeout
        if exec_timeout is None:
            exec_timeout = self.cfg.get('execution_timeout')
        if pool is not None and hasattr(pool, 'settings') and exec_timeout is None:
            exec_timeout = pool.settings.ci_execution_timeout
        exec_timeout = exec_timeout or CODE_EXECUTION_TIMEOUT
        iopub_idle = self._resolve_iopub_idle_timeout(*param_sources)
        return exec_timeout, iopub_idle

    def dms_bound(self, tool_args, instance) -> Optional[float]:
        """Holder-DMS bound for code_interpreter: the enforced wall-clock budget PLUS the IOPub
        silence tail (see [[safety-shield-bound-must-be-tail-inclusive]]).

        The wall-clock check in _execute_code runs at the TOP of each loop iteration, then
        get_iopub_msg(timeout=per_message_timeout) blocks AFTER it, where
        per_message_timeout = min(iopub_idle, exec_timeout). So the real worst-case overrun is
        exec_timeout + min(iopub_idle, exec_timeout) — a shield of exec_timeout alone would kill a
        healthy run in its final silence window. Derived from _resolve_execution_budget so the shield
        equals the enforced budget exactly.
        """
        params = tool_args
        if isinstance(params, str):
            # Mirror call(): the LLM may send a JSON string, in which case the idle_timeout override
            # only exists after parsing. Parse defensively so the bound matches the enforced budget.
            try:
                parsed = json_loads(params)
                if isinstance(parsed, dict):
                    params = parsed
            except Exception:
                params = {}
        if not isinstance(params, dict):
            params = {}
        pool = getattr(instance, '_pool_ref', None) if instance is not None else None
        exec_timeout, iopub_idle = self._resolve_execution_budget(pool, None, params)
        return float(exec_timeout + min(iopub_idle, exec_timeout))

    def call(self, params: Union[str, dict], files: List[str] = None, timeout: Optional[int] = None, **kwargs) -> str:
        super().call(params=params, files=files)  # copy remote files to work_dir

        # Validate arguments like all other tools do — this catches empty/None/malformed args early
        # and also strips thinking block contamination from parameter values.
        # Strategy: try strict JSON validation first; if it fails, fall back to lenient parsing
        # to preserve backward compatibility with LLMs that send non-JSON input (e.g., raw code blocks).
        try:
            validated_params = self._verify_json_format_args(params)
            code = validated_params.get('code', '')
        except (ValueError, jsonschema.ValidationError
               ):  # _verify_json_format_args can raise ValueError or jsonschema.ValidationError on failure
            # Fallback: try lenient parsing, then extract raw code blocks
            if isinstance(params, dict):
                code = params.get('code', '')
            else:
                try:
                    params_dict = json_loads(params)
                    if isinstance(params_dict, dict):
                        code = params_dict.get('code', '')
                    else:
                        code = extract_code(params)
                except (ValueError, TypeError):
                    code = extract_code(params)

        # Legacy fallback: strip markdown wrappers only if code was JSON-embedded
        # (XML-extracted code arrives clean and should not be modified)
        if isinstance(code, str) and code.strip().startswith('```'):
            code = extract_code(code)

        if not code.strip():
            return ''

        # Determine if path fixing is enabled (default: True).
        # Read from the PARSED parameters (validated_params) — the single source of truth.
        # The old code read the raw `params`, which is a JSON *string* on the normal LLM
        # path, so `isinstance(params, dict)` was False and the flag silently stayed True
        # (BUG_0113). _resolve_fix_paths also coerces stringly-typed false/0/no/off.
        if 'validated_params' in dir():
            fix_paths = _resolve_fix_paths(validated_params)
        else:
            # Lenient-fallback path (no validated_params): fall back to the raw params if
            # it is already a dict; _resolve_fix_paths returns the default (True) otherwise.
            fix_paths = _resolve_fix_paths(params)

        # ── Resolve session name for shared container (session-scoped kernels) ──
        session_name = kwargs.get('session_name', kwargs.get('agent_instance_name', 'default'))

        # ── Handle fresh flag: force a new container even if one exists ────────
        fresh = False
        if isinstance(params, dict):
            fresh = bool(params.get('fresh', False))
        if 'validated_params' in dir():
            fresh = bool(validated_params.get('fresh', False)) or fresh

        # ── Resolve timeouts: explicit param > config > pool settings > module default ──
        # Shared with dms_bound() via _resolve_execution_budget so the holder-DMS shield equals
        # the enforced wall-clock budget and the two cannot drift (t292).
        agent_obj = kwargs.get('agent_obj')
        pool = getattr(agent_obj, 'pool', None) if agent_obj is not None else None
        iopub_sources = [params]
        if 'validated_params' in dir():
            iopub_sources.append(validated_params)
        exec_timeout, iopub_idle = self._resolve_execution_budget(pool, timeout, *iopub_sources)

        wd_timeout = self.cfg.get('wd_timeout')
        stale_ttl = self.cfg.get('stale_ttl')
        if pool is not None and hasattr(pool, 'settings'):
            if wd_timeout is None:
                wd_timeout = pool.settings.ci_watchdog_timeout
            if stale_ttl is None:
                stale_ttl = pool.settings.ci_stale_container_ttl
        wd_timeout = wd_timeout or CONTAINER_WATCHDOG_TIMEOUT
        stale_ttl = stale_ttl or STALE_CONTAINER_TTL

        # ── Build session-scoped kernel_id (all agents in same session share one container) ──
        # Sanitize session_name: replace non-alphanumeric chars with underscores for safe Docker naming
        safe_session = ''.join(c if c.isalnum() or c == '_' else '_' for c in session_name)
        # Add short hash to prevent collision between different names that sanitize to the same string
        session_hash = str(hash(session_name))[:6]
        kernel_id: str = f'ci_{safe_session}_{session_hash}_{os.getpid()}'

        # Store resolved timeouts as instance attrs so _start_kernel/_warm_restart can use them
        self._wd_timeout = wd_timeout
        self._stale_ttl = stale_ttl

        # Phase 1: Acquire lock, check state, and reserve kernel slot atomically.
        # Use a condition variable so concurrent callers wait for the starter to finish
        # instead of all racing to start duplicate kernels (TOCTOU fix).
        with _KERNEL_READY:
            # ── Handle fresh flag: clean up existing kernel for this session ───
            if fresh:
                logger.info(f"Fresh kernel requested for session {session_name}; cleaning up existing kernel.")
                _WATCHDOG_KILLED.discard(kernel_id)

                # Shutdown the kernel client cooperatively
                kc_to_clean = _KERNEL_CLIENTS.pop(kernel_id, None)

                # Stop and remove the old container
                if kernel_id in _DOCKER_CONTAINERS:
                    cid = _DOCKER_CONTAINERS[kernel_id]
                    try:
                        subprocess.run(['docker', 'stop', '-t', '2', cid], capture_output=True, timeout=5)
                        subprocess.run(['docker', 'rm', '-f', cid], capture_output=True, timeout=5)
                    except Exception as e:
                        logger.debug(f"Fresh cleanup: container stop/rm failed: {e}")

                # Clear state so a fresh kernel is started below
                _DOCKER_CONTAINERS.pop(kernel_id, None)
                _KERNEL_ACTIVITY.pop(kernel_id, None)
                _STALE_CONTAINERS.pop(kernel_id, None)

                if kc_to_clean is not None:
                    _shutdown_kernel_client(kc_to_clean, kernel_id)

                # Remove from agent kernel tracking to prevent stale entries
                # (already inside _KERNEL_READY lock, no nested acquire needed)
                for session_list in list(_AGENT_KERNELS.values()):
                    if kernel_id in session_list:
                        session_list.remove(kernel_id)

                # Clean up connection files and launch scripts
                work_dir_base = self.work_dir
                for suffix in ['_host.json', '_container.json']:
                    conn_file = os.path.join(work_dir_base, f'kernel_connection_file_{kernel_id}{suffix}')
                    try:
                        if os.path.exists(conn_file):
                            os.remove(conn_file)
                    except OSError:
                        pass
                launch_script = os.path.join(work_dir_base, f'launch_kernel_{kernel_id}.py')
                try:
                    if os.path.exists(launch_script):
                        os.remove(launch_script)
                except OSError:
                    pass
                mapping_file = os.path.join(work_dir_base, f'path_mapping_{kernel_id}.json')
                try:
                    if os.path.exists(mapping_file):
                        os.remove(mapping_file)
                except OSError:
                    pass

            # Check if the kernel was killed by the watchdog — clean up and start fresh (thread-safe)
            while True:
                if kernel_id in _WATCHDOG_KILLED:
                    logger.warning(f"Kernel {kernel_id} was killed by watchdog; starting fresh.")
                    _WATCHDOG_KILLED.discard(kernel_id)

                # Check for existing ready kernel
                if kernel_id in _KERNEL_CLIENTS and _KERNEL_CLIENTS[kernel_id] is not None:
                    kc = _KERNEL_CLIENTS[kernel_id]
                    container_id = _DOCKER_CONTAINERS.get(kernel_id)
                    break

                # If sentinel (None) exists, another thread is starting it — wait for completion
                if kernel_id in _KERNEL_CLIENTS and _KERNEL_CLIENTS[kernel_id] is None:
                    try:
                        _KERNEL_READY.wait(timeout=30)  # Wait up to 30s for starter to finish
                    except RuntimeError:
                        pass
                    continue

                # No entry at all — reserve the slot and become the starter
                _KERNEL_CLIENTS[kernel_id] = None  # sentinel: kernel is being started
                kc = None
                container_id = None
                break

        # Phase 2: Start kernel if needed (outside lock to avoid holding during docker ops)
        needs_init = False
        if kc is None:
            # Try warm restart: check if a container with the same name is already running.
            warm_restart_ok = False
            found_cid = None
            container_name = f'code_interpreter_{kernel_id}'

            with _KERNEL_LOCK:
                # Check stale containers first (most likely candidate)
                stale_info = _STALE_CONTAINERS.get(kernel_id)

            if stale_info:
                stale_cid = stale_info['container_id']
                if _check_container_healthy(stale_cid):
                    logger.info(f"Warm restart: Reusing healthy container {stale_cid} for kernel {kernel_id}")
                    found_cid = stale_cid
                    warm_restart_ok = True

            # Also check for any running container with the same name (e.g., from a crash)
            if not warm_restart_ok:
                found_cid = _find_running_container(container_name)
                if found_cid:
                    logger.info(f"Warm restart: Found running container {found_cid} for kernel {kernel_id}")
                    warm_restart_ok = True

            needs_init = True
            try:
                if warm_restart_ok:
                    kc, container_id = self._warm_restart_kernel(kernel_id, found_cid)
                else:
                    kc, container_id = self._start_kernel(kernel_id)
            except Exception:
                # Clean up state on failure so next call starts fresh; notify waiters
                with _KERNEL_READY:
                    _KERNEL_CLIENTS.pop(kernel_id, None)
                    _KERNEL_READY.notify_all()

                # Cleanup any container that might have been created during startup
                try:
                    if 'container_id' in locals() and container_id:
                        subprocess.run(['docker', 'stop', container_id],
                                       timeout=10,
                                       capture_output=True,
                                       encoding='utf-8',
                                       errors='replace')
                        subprocess.run(['docker', 'rm', '-f', container_id],
                                       timeout=10,
                                       capture_output=True,
                                       encoding='utf-8',
                                       errors='replace')
                except Exception:
                    pass  # Don't mask original exception

                raise

            # Register kernel state and notify any waiting threads
            with _KERNEL_READY:
                _KERNEL_CLIENTS[kernel_id] = kc
                _DOCKER_CONTAINERS[kernel_id] = container_id
                if kernel_id in _STALE_CONTAINERS:
                    del _STALE_CONTAINERS[kernel_id]
                # Track which session owns this kernel for explicit cleanup on dismissal
                if session_name not in _AGENT_KERNELS:
                    _AGENT_KERNELS[session_name] = []
                if kernel_id not in _AGENT_KERNELS[session_name]:
                    _AGENT_KERNELS[session_name].append(kernel_id)
                _KERNEL_READY.notify_all()

        if needs_init:
            # First time — run initialization code (defines _M6CountdownTimer etc.)
            try:
                with open(INIT_CODE_FILE) as fin:
                    start_code = fin.read()
                    container_font_path = f'{self.container_work_dir}/{os.path.basename(ALIB_FONT_FILE)}'
                    start_code = start_code.replace('{{M6_FONT_PATH}}', repr(container_font_path)[1:-1])
                    start_code += '\n%xmode Minimal'
                self._execute_code(kc, start_code, timeout=exec_timeout, kernel_id=kernel_id,
                                   iopub_idle_timeout=iopub_idle)
            except Exception as init_err:
                # Init failed — clean up the broken kernel so next call recreates fresh
                kc_to_clean = None
                with _KERNEL_LOCK:
                    if kernel_id in _KERNEL_CLIENTS:
                        kc_to_clean = _KERNEL_CLIENTS.pop(kernel_id, None)
                    if kernel_id in _DOCKER_CONTAINERS:
                        container_id = _DOCKER_CONTAINERS[kernel_id]
                        try:
                            subprocess.run(['docker', 'stop', container_id],
                                           timeout=10,
                                           capture_output=True,
                                           encoding='utf-8',
                                           errors='replace')
                            subprocess.run(['docker', 'rm', container_id],
                                           timeout=10,
                                           capture_output=True,
                                           encoding='utf-8',
                                           errors='replace')
                        except (subprocess.SubprocessError, OSError) as cleanup_err:
                            logger.warning(f"Container stop/rm failed during init error cleanup: {cleanup_err}")
                        del _DOCKER_CONTAINERS[kernel_id]
                    # Remove from agent kernel tracking
                    for session_list in _AGENT_KERNELS.values():
                        if kernel_id in session_list:
                            session_list.remove(kernel_id)
                if kc_to_clean is not None:
                    _shutdown_kernel_client(kc_to_clean, kernel_id)
                logger.warning(f"Kernel initialization failed for {kernel_id}: {init_err}")
                raise  # Re-raise so caller sees the failure

        # Auto-resolve Windows paths to Docker container paths if enabled
        resolved_code = code
        path_resolve_count = 0
        if fix_paths:
            try:
                resolved_code, path_resolve_count = resolve_code_paths(code)
            except Exception as e:
                logger.warning(f"Path resolution failed: {e}. Executing code as-is.")
                resolved_code = code
                path_resolve_count = 0

        # BUG_0718: up-front notice that a rewrite WILL happen, shown before the
        # execution output. Keyed on path_resolve_count (the rewrite predicate) so
        # it can never advertise a rewrite that did not occur. Built here — while
        # resolved_code is still the raw resolver output — because the countdown-timer
        # line below would misalign the line-by-line diff used to name the literals.
        upfront_notice = build_upfront_fix_paths_notice(
            code, resolved_code, path_resolve_count,
        )

        if exec_timeout:
            resolved_code = f'_M6CountdownTimer.start({exec_timeout})\n{resolved_code}'

        fixed_code = []
        for line in resolved_code.split('\n'):
            fixed_code.append(line)
            if line.startswith('sns.set_theme('):
                fixed_code.append('plt.rcParams["font.family"] = _m6_font_prop.get_name()')
        fixed_code = '\n'.join(fixed_code)
        fixed_code += '\n\n'  # Prevent code not executing in notebook due to no line breaks at the end

        # Record who submitted this code and what it was, so a later timeout/watchdog event
        # can name the last snippet the kernel was running (BUG_0289).
        _record_kernel_touch(kernel_id, session_name, code)

        try:
            result = self._execute_code(kc, fixed_code, timeout=exec_timeout, kernel_id=kernel_id,
                                        iopub_idle_timeout=iopub_idle)
        except TimeoutError as e:
            # Collect any partial output accumulated before the timeout
            # The TimeoutError carries partial_output in its args if available
            partial_result = ''
            if e.args and isinstance(e.args[0], dict):
                partial_result = e.args[0].get('partial_output', '')

            # On timeout, escalate through 3 tiers to recover the kernel.
            # BUG_0289 triage context (enriched WARNING + hung-by-reason counter); the
            # 3-tier recovery below is unchanged.
            _log_timeout_escalation(kernel_id, exec_timeout, partial_result)

            interrupted = False

            # Tier 1: Jupyter-level interrupt via control channel + poll for idle status,
            # collecting all remaining output. BlockingKernelClient has no .interrupt() method
            # (that lives on KernelManager), so we send an interrupt_request message directly.
            try:
                msg = kc.session.msg('interrupt_request', content={})
                kc.session.send(kc.control_channel.socket, msg)
                for _ in range(3):
                    time.sleep(0.5)

                    with _KERNEL_LOCK:
                        if kernel_id in _WATCHDOG_KILLED:
                            break

                    # Drain ALL messages that arrived during the sleep window, not just one
                    interrupted_flag, output = self._drain_iopub(
                        kc,
                        kernel_id,
                        msg_timeout=1.0,
                        drain_total_timeout=_DRAIN_TOTAL_TIMEOUT,
                        drain_max_messages=_DRAIN_MAX_MESSAGES,
                        drain_max_output_bytes=_DRAIN_MAX_OUTPUT_BYTES,
                    )
                    if interrupted_flag:
                        interrupted = True
                    partial_result += output
            except Exception as interrupt_err:
                logger.warning(f"Tier 1 interrupt failed: {interrupt_err}")

            # Tier 2: Docker-level SIGINT if still not interrupted
            if not interrupted:
                with _KERNEL_LOCK:
                    container_id = _DOCKER_CONTAINERS.get(kernel_id)

                if container_id:
                    try:
                        log_process_kill('code-interpreter', container_id=container_id,
                                         kernel_id=kernel_id, action='docker exec kill -INT 1')
                        subprocess.run(['docker', 'exec', container_id, 'kill', '-INT', '1'],
                                       timeout=5,
                                       capture_output=True,
                                       encoding='utf-8',
                                       errors='replace')
                        time.sleep(2)

                        # Drain ALL remaining messages after SIGINT, not just one
                        interrupted_flag, output = self._drain_iopub(
                            kc,
                            kernel_id,
                            msg_timeout=2.0,
                            drain_total_timeout=_DRAIN_TOTAL_TIMEOUT,
                            drain_max_messages=_DRAIN_MAX_MESSAGES,
                            drain_max_output_bytes=_DRAIN_MAX_OUTPUT_BYTES,
                        )
                        if interrupted_flag:
                            interrupted = True
                        partial_result += output
                    except Exception as sigint_err:
                        logger.warning(f"Tier 2 docker SIGINT failed: {sigint_err}")

            # Tier 3: Kill the container entirely if still unresponsive.
            # Instead of fully removing it, keep a stale record for warm restart (reduces ~7s overhead).
            if not interrupted:
                with _KERNEL_LOCK:
                    container_id = _DOCKER_CONTAINERS.get(kernel_id)

                if container_id:
                    try:
                        log_process_kill('code-interpreter', container_id=container_id,
                                         kernel_id=kernel_id, action='docker kill -s KILL')
                        subprocess.run(['docker', 'kill', '-s', 'KILL', container_id],
                                       timeout=10,
                                       capture_output=True,
                                       encoding='utf-8',
                                       errors='replace')
                        # Don't remove the container — keep it for warm restart on next call.
                        # Record as stale with timestamp for TTL-based cleanup (prevents accumulation).
                        with _KERNEL_LOCK:
                            _STALE_CONTAINERS[kernel_id] = {'container_id': container_id, 'timestamp': time.time()}
                            if kernel_id in _DOCKER_CONTAINERS:
                                del _DOCKER_CONTAINERS[kernel_id]

                        logger.info(f"Tier 3: Container {container_id} killed (kept for warm restart)")
                    except Exception as kill_err:
                        logger.warning(f"Tier 3 container kill failed: {kill_err}")

                # Also clean up the dead kernel client so next call starts fresh
                kc_to_clean = None
                with _KERNEL_LOCK:
                    if kernel_id in _KERNEL_CLIENTS:
                        kc_to_clean = _KERNEL_CLIENTS.pop(kernel_id, None)
                if kc_to_clean is not None:
                    _shutdown_kernel_client(kc_to_clean, kernel_id)

            # Update activity timestamp so watchdog doesn't double-kill
            with _KERNEL_LOCK:
                if kernel_id in _KERNEL_ACTIVITY and isinstance(_KERNEL_ACTIVITY[kernel_id], dict):
                    _KERNEL_ACTIVITY[kernel_id]['last_active'] = time.time()
                else:
                    _KERNEL_ACTIVITY[kernel_id] = self._make_activity_entry()

            # Return timeout message along with any partial output collected
            if exec_timeout and isinstance(e, TimeoutError):
                # e.args[0] is the dict raised by _execute_code; it carries 'kind' and 'message'.
                err = e.args[0] if (e.args and isinstance(e.args[0], dict)) else {}
                kind = err.get('kind', 'wall_clock')
                base_msg = err.get('message') or (
                    f'Timeout: Code execution exceeded the {exec_timeout}-second wall-clock time limit.'
                    if kind == 'wall_clock' else
                    'Code execution stalled: the kernel produced no output and was interrupted.'
                )
                timeout_msg = base_msg
                if partial_result.strip():
                    return f'{timeout_msg}\n\nPartial output:\n{partial_result}'
                if kind == 'silence':
                    hint = ('This is a SILENCE limit, not a wall-clock limit — the cell may be doing real '
                            'work (blocking I/O, sleep, subprocess) with no output. Pass '
                            'idle_timeout=<seconds> to this tool for a per-call override, print a heartbeat '
                            'at least every few seconds, or raise M6_CODE_INTERPRETER_IOPUB_IDLE_TIMEOUT.')
                    return f'{timeout_msg} {hint}'
                return f'{timeout_msg}. Please optimize your code or break it into smaller steps.'
            raise
        except Exception as e:
            # Check if the kernel was killed by the watchdog while we were executing (thread-safe)
            with _KERNEL_LOCK:
                was_killed = kernel_id in _WATCHDOG_KILLED
            if was_killed:
                logger.warning(f"Code interpreter execution failed because the kernel was killed "
                               f"by the watchdog (inactive for {CONTAINER_WATCHDOG_TIMEOUT}s). "
                               f"Original error: {e}")
                # Deliberate user-facing variant of `_inactivity_kill_error()` (adds a
                # "Please try again." CTA and says "code_interpreter call"). Kept separate
                # on purpose — routing it through the helper would change its wording.
                return (f'ERROR: Code interpreter kernel was terminated due to inactivity '
                        f'(no response for {CONTAINER_WATCHDOG_TIMEOUT} seconds). '
                        f'The next code_interpreter call will start a fresh kernel. '
                        f'Please try again.')
            # Re-raise any other exceptions
            raise

        if exec_timeout:
            try:
                self._execute_code(kc, '_M6CountdownTimer.cancel()', timeout=10, kernel_id=kernel_id)
            except Exception as e:
                logger.debug(f"Cancel timer failed (non-critical): {e}")

        # Update activity timestamp so watchdog knows this kernel is still healthy
        with _KERNEL_LOCK:
            if kernel_id in _KERNEL_ACTIVITY and isinstance(_KERNEL_ACTIVITY[kernel_id], dict):
                _KERNEL_ACTIVITY[kernel_id]['last_active'] = time.time()

        # Add path resolution feedback if paths were auto-resolved
        path_notice = build_path_resolution_notice(path_resolve_count)

        if not result.strip():
            if upfront_notice:
                tail = f'\n\n{path_notice}' if path_notice else ''
                return f'{upfront_notice}\nFinished execution.{tail}'
            if path_notice:
                return f'Finished execution.\n\n{path_notice}'
            return 'Finished execution.'

        # Get the truncation limit from agent/tool options
        char_limit = 2000
        agent_obj = kwargs.get('agent_obj')
        agent_pool = getattr(agent_obj, 'agent_pool', None)

        if agent_pool:
            llm_cfg = getattr(agent_pool, 'llm_cfg', {})
            char_limit = llm_cfg.get('code_char_limit', char_limit)
        elif self.cfg.get('code_char_limit'):
            char_limit = self.cfg.get('code_char_limit')

        # Append path resolution notice to result (before truncation check so it's included in spill file)
        if path_notice:
            result = f'{result}\n\n{path_notice}'

        # BUG_0054: detect host-path-in-container artifacts (doubled-prefix paths)
        artifact_note = _check_fix_paths_artifact(result)
        if artifact_note:
            result = f'{result}{artifact_note}'

        # BUG_0718: prepend the up-front rewrite notice so it appears BEFORE the
        # execution output, and before truncation so it survives in the visible
        # head (and the spill file). Placed after the artifact check above so that
        # check scans exactly the string it always did; the post-run note is kept
        # (both serve different moments — up-front = "about to happen", post-run =
        # "what did happen").
        if upfront_notice:
            result = f'{upfront_notice}\n{result}'

        if char_limit != -1 and len(result) > char_limit:
            instance_name = kwargs.get('agent_instance_name', 'unknown')
            base_dir = Path(self.work_dir)
            # Use agent_pool's base_dir for correct relative path resolution if available
            if agent_pool and agent_pool.operation_manager:
                base_dir = agent_pool.operation_manager.base_dir

            result = truncate_with_spillover(
                result,
                char_limit=char_limit,
                instance_name=instance_name,
                tool_name='code_interpreter',
                base_dir=base_dir,
                operation_mode='head',
            )

        return result

    @staticmethod
    def _drain_iopub(
        kc,
        kernel_id: str,
        msg_timeout: float = 1.0,
        drain_total_timeout: float = _DRAIN_TOTAL_TIMEOUT,
        drain_max_messages: int = _DRAIN_MAX_MESSAGES,
        drain_max_output_bytes: int = _DRAIN_MAX_OUTPUT_BYTES,
    ) -> tuple[bool, str]:
        """Read all available IOPub messages until queue is empty or timeout.

        Guards against resource exhaustion:
        - Total drain time capped at drain_total_timeout seconds
        - Message count capped at drain_max_messages per call
        - Accumulated output size capped at drain_max_output_bytes (10 MB)

        Args:
            kc: The kernel client.
            kernel_id: Kernel identifier for watchdog checks and logging.
            msg_timeout: Timeout for each individual message read.
            drain_total_timeout: Max total seconds spent draining.
            drain_max_messages: Max IOPub messages to read per drain cycle.
            drain_max_output_bytes: Cap on accumulated output size.

        Returns:
            Tuple of (interrupted, partial_output) where interrupted is True if
            an idle status was received, and partial_output contains collected text.
        """
        interrupted = False
        # Buffers to consolidate stdout/stderr into single blocks (fix output splitting bug)
        stdout_buf: list[str] = []
        stderr_buf: list[str] = []
        start = time.time()
        msg_count = 0

        while True:
            if time.time() - start >= drain_total_timeout:
                break
            if msg_count >= drain_max_messages:
                break
            # Check watchdog before the blocking get_iopub_msg call (reduces latency)
            with _KERNEL_LOCK:
                if kernel_id in _WATCHDOG_KILLED:
                    break

            try:
                msg = kc.get_iopub_msg(timeout=msg_timeout)
            except queue.Empty:
                break
            except Exception as err:
                logger.debug(f"IOPub drain error for kernel {kernel_id}: {err}")
                break

            msg_count += 1
            mtype = msg['msg_type']
            content = msg['content']

            if mtype == 'status':
                if content.get('execution_state') == 'idle':
                    interrupted = True
            elif mtype in ('execute_result', 'display_data'):
                text = content['data'].get('text/plain', '')
                if text:
                    stdout_buf.append(text)
            elif mtype == 'stream':
                name = content['name']
                text = content['text']
                if text:
                    if name == 'stderr':
                        stderr_buf.append(text)
                    else:
                        stdout_buf.append(text)
            elif mtype == 'error':
                text = _escape_ansi('\n'.join(content['traceback']))
                if text:
                    stderr_buf.append(text)
            else:
                logger.debug(f"IOPub drain: ignoring unknown msg type '{mtype}' "
                             f"for kernel {kernel_id}")

        # Consolidate stdout/stderr into single blocks (fix output splitting bug)
        parts = []
        if stdout_buf:
            _stdout_joined = ''.join(stdout_buf)
            parts.append(f'\n\nstdout:\n```\n{_stdout_joined}\n```')
        if stderr_buf:
            _stderr_joined = ''.join(stderr_buf)
            parts.append(f'\n\nstderr:\n```\n{_stderr_joined}\n```')
        partial_output = ''.join(parts) if parts else ''
        if len(partial_output) > drain_max_output_bytes:
            kept = partial_output[:drain_max_output_bytes - 50]
            partial_output = (f'{kept}\n\n[OUTPUT TRUNCATED — exceeded '
                              f'{drain_max_output_bytes // (1024*1024)}MB limit]')

        return interrupted, partial_output

    def close(self) -> int:
        """Explicitly shut down all kernels owned by this CodeInterpreter instance.

        Call this method to ensure ZMQ sockets are properly released instead of
        relying on non-deterministic __del__ garbage collection. This is the
        primary defense against "No buffer space available" errors under load.

        Use close() when you want to clean up all kernels for this CodeInterpreter instance
        (e.g., when shutting down an agent). Use cleanup_kernels_for_session() when you need
        to clean up by session name (e.g., when dismissing an agent and knowing its session),
        as that is the preferred path in orchestrator workflows.

        Returns:
            Number of kernels cleaned up.
        """
        pid = os.getpid()
        kernel_ids_to_cleanup = []
        kernel_work_dirs = {}  # kernel_id -> work_dir from _KERNEL_ACTIVITY

        # Collect all kernel IDs matching this PID, plus their per-kernel work_dirs
        with _KERNEL_LOCK:
            for k in list(_KERNEL_CLIENTS.keys()):
                if k.endswith(f'_{pid}'):
                    kernel_ids_to_cleanup.append(k)
                    activity = _KERNEL_ACTIVITY.pop(k, {})
                    kernel_work_dirs[k] = activity.get('work_dir', self.work_dir)

        if not kernel_ids_to_cleanup:
            return 0

        logger.info(f"CodeInterpreter.close(): shutting down {len(kernel_ids_to_cleanup)} kernel(s)")

        # Clean up _AGENT_KERNELS entries for these kernels
        with _KERNEL_LOCK:
            for kid in kernel_ids_to_cleanup:
                for session_list in list(_AGENT_KERNELS.values()):
                    if kid in session_list:
                        session_list.remove(kid)

        # Delegate cleanup of each kernel to the shared helper
        for kid in kernel_ids_to_cleanup:
            work_dir = kernel_work_dirs.get(kid, self.work_dir)
            _cleanup_single_kernel(kid, work_dir)

        return len(kernel_ids_to_cleanup)

    def __del__(self):
        # Recycle all kernels owned by this process. Session-scoped kernel_ids are
        # "ci_{safe_session}_{hash}_{pid}" (and the _execute_code fallback
        # "ci_default_{pid}"); matching is on the trailing "_{pid}" suffix.
        # NOTE: This is a fallback — explicit cleanup via close() or cleanup_kernels_for_session()
        # is preferred to avoid non-deterministic GC timing causing ZMQ socket leaks.
        pid = os.getpid()

        kernel_ids_to_cleanup = []
        kernel_work_dirs = {}  # kernel_id -> work_dir from _KERNEL_ACTIVITY

        with _KERNEL_LOCK:
            for k in list(_KERNEL_CLIENTS.keys()):
                if not k.endswith(f'_{pid}'):
                    continue
                kernel_ids_to_cleanup.append(k)
                activity = _KERNEL_ACTIVITY.pop(k, {})
                kernel_work_dirs[k] = activity.get('work_dir', self.work_dir)

            # Also remove from _AGENT_KERNELS to prevent orphaned tracking entries.
            for kid in kernel_ids_to_cleanup:
                for session_list in list(_AGENT_KERNELS.values()):
                    if kid in session_list:
                        session_list.remove(kid)

        # Delegate cleanup of each kernel to the shared helper
        for kid in kernel_ids_to_cleanup:
            work_dir = kernel_work_dirs.get(kid, self.work_dir)
            _cleanup_single_kernel(kid, work_dir, force_timeout=0)  # __del__ uses fast force-remove

    def _is_path_allowed(self, abs_path: str, allowed_prefixes: List[str]) -> bool:
        """Check if a path is within an allowed directory using proper containment check.

        Uses os.path.commonpath() instead of .startswith() to prevent sibling-directory escape.
        E.g., /workspace_extra would pass .startswith('/workspace') but fails commonpath check.
        """
        for prefix in allowed_prefixes:
            try:
                if os.path.commonpath([abs_path, prefix]) == prefix:
                    return True
            except ValueError:
                # Different drive letters on Windows (e.g., C:\ vs D:\)
                continue
        return False

    def _resolve_extra_folders(self):
        """Resolve extra work folders, reading from operation_manager if available for dynamic config.

        Falls back to stored defaults if no operation_manager is set (e.g., standalone use).
        Returns:
            Tuple of (extra_rw_list, extra_ro_list) as lists of strings.
        """
        if getattr(self, '_operation_manager', None) is not None:
            om = self._operation_manager
            extra_rw = [str(p) for p in getattr(om, 'extra_work_folders_rw', [])]
            extra_ro = [str(p) for p in getattr(om, 'extra_work_folders_ro', [])]
        else:
            # Fall back to config-set values (backward compatible)
            # Note: In production via agent_factory.py, _operation_manager is always set,
            # so this path primarily serves standalone/testing use cases.
            extra_rw = list(getattr(self, 'extra_work_folders_rw', []))
            extra_ro = list(getattr(self, 'extra_work_folders_ro', []))
        return extra_rw, extra_ro

    def _process_extra_folders(self, folders: List[str], allowed_prefixes: set, is_ro: bool) -> List[dict]:
        """Validate and resolve extra work folders into mount entries.

        Each folder is resolved via realpath (symlink-safe), checked for existence,
        validated against allowed prefixes, and returned as a dict with Docker-ready
        host paths (normalized for Windows) and container mount points.

        Args:
            folders: List of folder paths to process.
            allowed_prefixes: Set of allowed real-path prefixes for security check.
            is_ro: True for read-only mounts, False for read-write.
        Returns:
            List of {'host': ..., 'container': ...} dicts for valid folders.
        """
        mounted = []
        prefix = EXTRA_RO_MOUNT_PREFIX if is_ro else EXTRA_RW_MOUNT_PREFIX
        label = 'RO' if is_ro else 'RW'

        for folder_path in folders:
            resolved = os.path.realpath(folder_path)  # resolve symlinks
            if not os.path.isdir(resolved):
                logger.warning('Extra %s mount path does not exist, skipping: %s', label, resolved)
                continue
            if not self._is_path_allowed(resolved, allowed_prefixes):
                logger.warning('Extra %s mount path %s is outside allowed directories, skipping', label, resolved)
                continue
            # Normalize host path for Docker (Windows backslash → forward slash)
            docker_host = _normalize_path_for_docker(resolved)
            mount_point = f"{prefix}{len(mounted)}"
            mounted.append({'host': docker_host, 'container': mount_point})

        return mounted

    def _build_path_mapping(self, kernel_id: str, mounted_rw: List[dict], mounted_ro: List[dict]) -> dict:
        """Build the path mapping dict for a kernel.

        Args:
            kernel_id: The kernel identifier.
            mounted_rw: List of {'host': ..., 'container': ...} dicts for RW mounts.
            mounted_ro: List of {'host': ..., 'container': ...} dicts for RO mounts.
        Returns:
            Path mapping dict ready to be serialized to JSON.
        """
        path_mapping = {
            'work_dir': self.container_work_dir,
            'extra_rw': [m['container'] for m in mounted_rw],
            'extra_ro': [m['container'] for m in mounted_ro],
        }
        path_mapping['host_to_container'] = {}
        # Use realpath consistently (matches validation path resolution) and normalize for Docker
        work_host = _normalize_path_for_docker(os.path.realpath(self.work_dir) if self.work_dir else '')
        path_mapping['host_to_container']['work_dir'] = {
            'host': work_host,
            'container': self.container_work_dir,
        }
        # Mapping keys strip the leading '/' from mount points (e.g., '/extra_rw_0' → 'extra_rw_0')
        for i, m in enumerate(mounted_rw):
            key = f'{EXTRA_RW_MOUNT_PREFIX.strip(' / ')}{i}'
            path_mapping['host_to_container'][key] = {
                'host': m['host'],
                'container': m['container'],
                'access': 'read-write',
            }
        for i, m in enumerate(mounted_ro):
            key = f'{EXTRA_RO_MOUNT_PREFIX.strip(' / ')}{i}'
            path_mapping['host_to_container'][key] = {
                'host': m['host'],
                'container': m['container'],
                'access': 'read-only',
            }
        return path_mapping

    def _prune_superseded_docker_images(self, current_tag: str):
        """Best-effort removal of old code-interpreter images superseded by a new tag.

        Only removes images whose tag differs from ``current_tag`` AND which are not
        referenced by any container (running or stopped), so live kernels are never
        orphaned. All failures are logged, never raised — pruning is cosmetic cleanup.
        """
        try:
            list_result = subprocess.run(
                ['docker', 'images', '--format', '{{.ID}} {{.Repository}}:{{.Tag}}', DOCKER_IMAGE_BASE_NAME],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=10)
            if list_result.returncode != 0:
                logger.warning(f'Prune skipped: failed to list images: {list_result.stderr.strip()}')
                return

            for line in list_result.stdout.splitlines():
                parts = line.strip().split(' ', 1)
                if len(parts) != 2:
                    continue
                image_id, repo_tag = parts
                if repo_tag == current_tag or not image_id:
                    continue
                # Guard: skip images still referenced by any container (running or stopped)
                usage = subprocess.run(
                    ['docker', 'ps', '-a', '--filter', f'ancestor={image_id}', '--format', '{{.ID}}'],
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    timeout=10)
                if usage.returncode == 0 and usage.stdout.strip():
                    logger.info(f'Keeping image {repo_tag} (still used by a container)')
                    continue
                rmi = subprocess.run(['docker', 'rmi', repo_tag],
                                     capture_output=True,
                                     text=True,
                                     encoding='utf-8',
                                     errors='replace',
                                     timeout=10)
                if rmi.returncode != 0:
                    logger.warning(f'Failed to remove superseded image {repo_tag}: {rmi.stderr.strip()}')
                else:
                    logger.info(f'Removed superseded Docker image {repo_tag}')
        except Exception as e:
            logger.warning(f'Docker image pruning failed (non-fatal): {e}')

    def _build_docker_image(self):
        """Build Docker image from Dockerfile if not exists.

        The image tag is content-hashed from the Dockerfile + requirements file, so a
        changed requirements file yields a new tag that does not exist yet → rebuild.
        An unchanged build input set keeps the same tag → existing image short-circuits.
        """
        # Re-evaluate the tag per call so requirements/Dockerfile edits take effect
        # for the next kernel start without re-instantiating the tool.
        self.docker_image_name = _compute_docker_image_tag()

        # Check if image already exists
        result = subprocess.run(['docker', 'images', '-q', self.docker_image_name],
                                capture_output=True,
                                text=True,
                                encoding='utf-8',
                                errors='replace')

        if result.stdout.strip():
            logger.info(f'Docker image {self.docker_image_name} already exists')
            return

        logger.info(f'Building Docker image {self.docker_image_name} from {DOCKER_IMAGE_FILE}')
        dockerfile_dir = os.path.dirname(os.path.abspath(DOCKER_IMAGE_FILE))

        build_process = subprocess.run(
            ['docker', 'build', '-t', self.docker_image_name, '-f', DOCKER_IMAGE_FILE, dockerfile_dir],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace')

        if build_process.returncode != 0:
            raise RuntimeError(f'Failed to build Docker image: {build_process.stderr}')

        logger.info(f'Successfully built Docker image {self.docker_image_name}')
        self._prune_superseded_docker_images(self.docker_image_name)

    def _get_free_ports(self, n=5):
        ports = []
        sockets = []
        for _ in range(n):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(('', 0))
            ports.append(s.getsockname()[1])
            sockets.append(s)
        for s in sockets:
            s.close()
        return ports

    @staticmethod
    def _create_kernel_client(host_connection_file: str, container_id: str, kernel_id: str = '') -> 'BlockingKernelClient':
        """Create a Jupyter kernel client, start channels, and wait for readiness.

        Shared helper used by both _start_kernel and _warm_restart_kernel to avoid
        duplicating connection setup and readiness-wait logic (~60% overlap).

        Args:
            host_connection_file: Path to the host-side connection JSON file.
            container_id: Container ID (used for log retrieval on failure).
            kernel_id: Kernel identifier (debug-log label for cleanup on a failed
                readiness wait, BUG_0320).

        Returns:
            A ready BlockingKernelClient instance.
        """
        from jupyter_client import BlockingKernelClient

        kc = BlockingKernelClient(connection_file=host_connection_file)
        asyncio.set_event_loop_policy(AnyThreadEventLoopPolicy())
        kc.load_connection_file()
        kc.start_channels()

        # Adaptive backoff: shorter initial timeout, progressively longer if needed.
        # This reduces wasted time on slow hosts (WSL2 overhead) where the kernel
        # may take 4-6s to initialize but responds quickly once ready.
        try:
            timeouts = [3, 5, 10]  # Progressive backoff: fast first, longer if needed
            max_retries = len(timeouts)
            for attempt in range(max_retries):
                try:
                    kc.wait_for_ready(timeout=timeouts[attempt])
                    logger.info(f"Kernel is ready (attempt {attempt+1}/{max_retries})")
                    break
                except Exception as e:
                    if attempt < max_retries - 1:
                        logger.warning(f"Kernel not ready (attempt {attempt + 1}/{max_retries}, "
                                       f"timeout={timeouts[attempt]}s), retrying with timeout={timeouts[attempt+1]}s...")
                        time.sleep(2)
                    else:
                        logs = subprocess.run(['docker', 'logs', container_id],
                                              capture_output=True,
                                              text=True,
                                              encoding='utf-8',
                                              errors='replace')
                        raise RuntimeError(f'Kernel failed to start: {e}\nContainer logs:\n{logs.stdout}\n{logs.stderr}')
        except Exception:
            # BUG_0320: start_channels() above lazily created a real zmq.Context and
            # left the channels running. If readiness never succeeds we must tear this
            # half-started client down here, or its owned context leaks and later blocks
            # in zmq.Context.__del__ -> term(). _shutdown_kernel_client is safe on a
            # partially-started client (every destructive step is internally guarded) and
            # runs exactly once on this path (the client is never registered). The cleanup
            # call is wrapped so a teardown hiccup can never mask the real startup error.
            try:
                _shutdown_kernel_client(kc, kernel_id)
            except Exception as e:
                logger.debug(f"BUG_0320 cleanup of half-started client failed: {e}")
            raise

        return kc

    @staticmethod
    def _new_host_conn_data() -> dict:
        """Fresh host-side connection-file payload (loopback-bound, new session key).

        Pure constructor; deduplicates the byte-identical dict literal previously
        repeated in _start_kernel and _warm_restart_kernel.
        """
        return {
            'ip': '127.0.0.1',
            'key': str(uuid.uuid4()),
            'transport': 'tcp',
            'signature_scheme': 'hmac-sha256',
            'kernel_name': ''
        }

    def _make_activity_entry(self) -> dict:
        """Build a fresh ``_KERNEL_ACTIVITY`` entry.

        Pure constructor (no lock, no state mutation): single source of truth for
        the entry shape the watchdog reads, deduplicating four identical literals.
        Callers must hold ``_KERNEL_LOCK`` when storing the result (they all do).
        """
        return {
            'last_active': time.time(),
            'work_dir': self.work_dir,
            'watchdog_timeout': getattr(self, '_wd_timeout', CONTAINER_WATCHDOG_TIMEOUT),
            'stale_ttl': getattr(self, '_stale_ttl', STALE_CONTAINER_TTL),
        }

    def _start_kernel(self, kernel_id: str):
        self._build_docker_image()

        host_connection_file = os.path.join(self.work_dir, f'kernel_connection_file_{kernel_id}_host.json')
        container_connection_file = os.path.join(self.work_dir, f'kernel_connection_file_{kernel_id}_container.json')
        launch_kernel_script = os.path.join(self.work_dir, f'launch_kernel_{kernel_id}.py')

        for f in [host_connection_file, container_connection_file, launch_kernel_script]:
            if os.path.exists(f):
                logger.info(f'WARNING: {f} already exists')
                os.remove(f)

        os.makedirs(self.work_dir, exist_ok=True)
        with open(launch_kernel_script, 'w') as fout:
            fout.write(LAUNCH_KERNEL_PY)

        work_dir_font = os.path.join(self.work_dir, os.path.basename(ALIB_FONT_FILE))
        if not os.path.exists(work_dir_font):
            shutil.copy(ALIB_FONT_FILE, work_dir_font)

        # prepare host connection file
        host_conn_data = self._new_host_conn_data()
        ports = self._get_free_ports(5)
        port_config = dict(zip(_KERNEL_PORT_NAMES, ports))
        host_conn_data.update(port_config)
        with open(host_connection_file, 'w') as f:
            json.dump(host_conn_data, f)

        # Prepare container connection file: use 0.0.0.0 inside container for Windows Docker port forwarding
        # Kernel binds to all interfaces, while host-side ports are restricted to 127.0.0.1
        container_conn_data = host_conn_data.copy()
        container_conn_data['ip'] = '0.0.0.0'
        with open(container_connection_file, 'w') as f:
            json.dump(container_conn_data, f)

        # Resolve extra folders dynamically (picks up runtime config changes if operation_manager is set)
        extra_rw, extra_ro = self._resolve_extra_folders()

        # Allowed prefixes for path security validation — prevent mounting arbitrary host paths.
        # Include work_dir as root; extra folders may be siblings of work_dir, not children.
        allowed_prefixes = {os.path.realpath(self.work_dir)} if self.work_dir else set()
        for fp in [*extra_rw, *extra_ro]:
            allowed_prefixes.add(os.path.realpath(fp))

        # Validate and resolve extra folders into mount entries (deduplicated helper)
        mounted_rw = self._process_extra_folders(extra_rw, allowed_prefixes, is_ro=False)
        mounted_ro = self._process_extra_folders(extra_ro, allowed_prefixes, is_ro=True)

        # Build path mapping data (written AFTER container starts to avoid orphaned files)
        path_mapping = self._build_path_mapping(kernel_id, mounted_rw, mounted_ro)
        path_mapping_file = os.path.join(self.work_dir, f'path_mapping_{kernel_id}.json')

        # Remove any leftover container with the same name from a previous crash
        container_name = f'code_interpreter_{kernel_id}'
        subprocess.run(['docker', 'rm', '-f', container_name],
                       capture_output=True,
                       text=True,
                       timeout=10,
                       encoding='utf-8',
                       errors='replace')

        # prepare Docker launch cmd
        docker_run_cmd = [
            'docker',
            'run',
            '-d',
            '--name',
            container_name,
            # Drop all Linux capabilities and prevent privilege escalation
            '--cap-drop=ALL',
            '--security-opt=no-new-privileges',
            # Enforce resource limits (memory, CPU, PID count) to prevent container exhaustion
            '--memory=' + CONTAINER_MEMORY_LIMIT,
            '--cpus=' + str(CONTAINER_CPU_LIMIT),
            '--pids-limit=' + str(CONTAINER_PID_LIMIT),
        ]

        # Add extra mounts BEFORE the main work_dir so Docker processes more specific
        # paths first, avoiding overlay filesystem stacking issues (Fix MountStacking).
        for entry in mounted_rw:
            docker_run_cmd.extend(['-v', f"{entry['host']}:{entry['container']}"])

        for entry in mounted_ro:
            docker_run_cmd.extend(['-v', f"{entry['host']}:{entry['container']}:ro"])

        # Mount main work directory AFTER extra mounts so specific subdirectory mounts take precedence.
        # Use realpath (consistent with validation) and normalize for Docker on Windows.
        docker_run_cmd.extend([
            '-v',
            f'{_normalize_path_for_docker(os.path.realpath(self.work_dir))}:{self.container_work_dir}',
            '-w',
            self.container_work_dir,
        ])

        # Bind forwarded ports to 127.0.0.1 only (not all interfaces, for security)
        for p in ports:
            docker_run_cmd.extend(['-p', f'127.0.0.1:{p}:{p}'])

        docker_run_cmd.extend([
            self.docker_image_name,
            'python',
            f'{self.container_work_dir}/{os.path.basename(launch_kernel_script)}',
            '--IPKernelApp.connection_file',
            f'{self.container_work_dir}/{os.path.basename(container_connection_file)}',
            '--KernelApp.allow_remote_access=False',
            '--matplotlib=inline',
            '--quiet',
        ])

        # start Docker container
        result = subprocess.run(docker_run_cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
        if result.returncode != 0:
            raise RuntimeError(f'Failed to start Docker container: {result.stderr}')

        # Container started successfully — now write the path mapping file (avoids orphaned files on failure)
        with open(path_mapping_file, 'w') as f:
            json.dump(path_mapping, f, indent=2)

        # Update code_path_resolver with actual mounts so path resolution matches reality
        set_active_mappings(path_mapping['host_to_container'])

        container_id = result.stdout.strip()
        logger.info(f"INFO: Docker container ID = {container_id}")

        # Brief delay to let the container initialize before connecting.
        # Cold start uses a longer delay than warm restart (4s vs 2s) to account for
        # Windows WSL2 overhead where kernel initialization can take 4-6 seconds.
        time.sleep(4)

        # Create client and wait for kernel readiness (shared helper). If the kernel
        # never becomes ready, BUG_0320 has already torn down the client's zmq context
        # inside _create_kernel_client, but the container is NOT yet registered in
        # _DOCKER_CONTAINERS (that only happens in call() after this returns), so no
        # later close()/kill/session cleanup can see it -> orphaned live container.
        # Tear it down here, reusing the existing startup-failure cleanup idiom from
        # call() (docker stop + docker rm -f). Wrapped so a teardown hiccup can never
        # mask the real startup error. No-op if the container is already gone.
        try:
            kc = self._create_kernel_client(host_connection_file, container_id, kernel_id)

            # Initialize activity tracking for watchdog (include work_dir + dynamic timeouts)
            with _KERNEL_LOCK:
                _KERNEL_ACTIVITY[kernel_id] = self._make_activity_entry()
        except Exception:
            # The container is live (started above) but was never registered in
            # _DOCKER_CONTAINERS, so call()'s cleanup cannot see it (its container_id
            # local stays None because the tuple-unpack aborts on this raise). Stop +
            # force-remove it here with the same idiom; guarded so a cleanup error
            # cannot replace the original startup exception, then re-raise it.
            try:
                subprocess.run(['docker', 'stop', container_id],
                               timeout=10,
                               capture_output=True,
                               encoding='utf-8',
                               errors='replace')
                subprocess.run(['docker', 'rm', '-f', container_id],
                               timeout=10,
                               capture_output=True,
                               encoding='utf-8',
                               errors='replace')
            except Exception as cleanup_err:
                logger.warning(f"Container stop/rm failed during kernel-start cleanup: {cleanup_err}")
            raise

        return kc, container_id

    def _warm_restart_kernel(self, kernel_id: str, container_id: str):
        """Reconnect to an existing Docker container and launch a new kernel inside it.

        The container_id is passed from the caller (call()) which already located it,
        avoiding redundant docker ps calls. This saves ~7s by skipping docker rm + run.

        Args:
            kernel_id: Kernel identifier.
            container_id: Container ID discovered by the caller.

        Returns:
            Tuple of (kernel_client, container_id)
        """
        host_connection_file = os.path.join(self.work_dir, f'kernel_connection_file_{kernel_id}_host.json')
        container_connection_file = os.path.join(self.work_dir, f'kernel_connection_file_{kernel_id}_container.json')

        # Read original ports from existing connection file BEFORE deleting it.
        # The container has fixed port bindings that we must reuse for traffic forwarding.
        original_ports = None
        try:
            with open(host_connection_file, 'r') as f:
                old_conn_data = json.load(f)
            original_ports = [old_conn_data.get(p) for p in _KERNEL_PORT_NAMES]
            if None in original_ports:
                logger.warning('Warm restart: incomplete port data, falling back to full start')
                raise RuntimeError('Connection file missing required ports')
        except FileNotFoundError:
            pass  # No connection file yet; new ports will be assigned below
        except Exception as e:
            logger.warning(f"Warm restart: failed to read connection file ({e}), falling back to full start")
            raise

        # Delete old connection files so we start fresh
        for f in [host_connection_file, container_connection_file]:
            if os.path.exists(f):
                os.remove(f)

        # Prepare host connection file with original ports (or new ones if not available)
        host_conn_data = self._new_host_conn_data()
        if original_ports:
            ports = original_ports
            logger.info(f"Warm restart: reusing original ports {ports}")
        else:
            ports = self._get_free_ports(5)
            logger.info(f"Warm restart: no original ports found, using new ports {ports}")

        port_config = dict(zip(_KERNEL_PORT_NAMES, ports))
        host_conn_data.update(port_config)
        with open(host_connection_file, 'w') as f:
            json.dump(host_conn_data, f)

        # Prepare container connection file (use 0.0.0.0 inside container for Windows Docker port forwarding)
        container_conn_data = host_conn_data.copy()
        container_conn_data['ip'] = '0.0.0.0'
        with open(container_connection_file, 'w') as f:
            json.dump(container_conn_data, f)

        # Launch a new kernel process inside the existing container using docker exec.
        launch_script = os.path.join(self.work_dir, f'launch_kernel_{kernel_id}.py')
        if not os.path.exists(launch_script):
            os.makedirs(self.work_dir, exist_ok=True)
            with open(launch_script, 'w') as fout:
                fout.write(LAUNCH_KERNEL_PY)

        exec_cmd = [
            'docker',
            'exec',
            '-i',
            container_id,
            'python',
            f'{self.container_work_dir}/{os.path.basename(launch_script)}',
            '--IPKernelApp.connection_file',
            f'{self.container_work_dir}/{os.path.basename(container_connection_file)}',
            '--KernelApp.allow_remote_access=False',
            '--matplotlib=inline',
            '--quiet',
        ]

        # Start kernel process in background inside container (single docker call)
        subprocess.Popen(exec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        time.sleep(2)

        # Create client and wait for kernel readiness
        kc = self._create_kernel_client(host_connection_file, container_id, kernel_id)

        # Initialize activity tracking for watchdog (include dynamic timeouts)
        with _KERNEL_LOCK:
            _KERNEL_ACTIVITY[kernel_id] = self._make_activity_entry()

        return kc, container_id

    def _execute_code(self, kc, code: str, timeout: Optional[int] = None, kernel_id: Optional[str] = None,
                      iopub_idle_timeout: Optional[int] = None) -> str:
        """Execute code in the Jupyter kernel with a message-level timeout.

        Args:
            kc: The kernel client connection.
            code: Python code to execute.
            timeout: Overall wall-clock budget in seconds for the cell (default: CODE_EXECUTION_TIMEOUT).
                    None falls back to CODE_EXECUTION_TIMEOUT.
            kernel_id: Kernel identifier for watchdog tracking (passed from caller).
                      Defaults to 'ci_default_<pid>' if not provided.
            iopub_idle_timeout: BUG_0046 — IOPub silence window (seconds) for this call.
                    The kernel may go this long without emitting ANY IOPub message before it is
                    treated as stalled. Default: IOPUB_IDLE_TIMEOUT (30s). The effective per-message
                    timeout is min(iopub_idle_timeout, timeout).

        Returns:
            Formatted string with stdout, stderr, execution results, and images.

        Raises:
            TimeoutError: If code execution exceeds the time limit.
        """
        if kernel_id is None:
            logger.warning('kernel_id not passed to _execute_code; using default')
            # Use session-based format consistent with call() method
            kernel_id = f'ci_default_{os.getpid()}'
        if timeout is None:
            timeout = CODE_EXECUTION_TIMEOUT
        if iopub_idle_timeout is None:
            iopub_idle_timeout = IOPUB_IDLE_TIMEOUT

        # Drain any leftover messages from the probe execute before sending real code
        try:
            while True:
                kc.get_iopub_msg(timeout=0.5)
        except (zmq.ZMQError, queue.Empty):
            pass

        kc.execute(code)

        # Mark execution start as "active" so watchdog doesn't kill during CPU-bound computation
        with _KERNEL_LOCK:
            if kernel_id in _KERNEL_ACTIVITY and isinstance(_KERNEL_ACTIVITY[kernel_id], dict):
                _KERNEL_ACTIVITY[kernel_id]['last_active'] = time.time()

        result = ''
        image_idx = 0

        # Buffers to consolidate stdout/stderr into single blocks (fix output splitting bug)
        stdout_buf: list[str] = []
        stderr_buf: list[str] = []

        # OVERALL wall-clock budget: prevents runaway execution when the kernel
        # keeps producing output (e.g. rglob scanning thousands of files). Each
        # individual message still has a per-message timeout to catch kernel hangs.
        start_time = time.time()
        # Per-message (silence) tolerance: how long the kernel may go quiet before we interrupt.
        # Capped by the overall wall-clock budget so a small `timeout` still bounds it, but no
        # longer hard-capped at 10s — see IOPUB_IDLE_TIMEOUT / BUG_0027. BUG_0046: the silence leg
        # is now per-call (`iopub_idle_timeout`), defaulting to IOPUB_IDLE_TIMEOUT (30s).
        per_message_timeout = min(iopub_idle_timeout, timeout)

        while True:
            # Check if the kernel was killed by the watchdog during execution (thread-safe)
            with _KERNEL_LOCK:
                was_killed = kernel_id in _WATCHDOG_KILLED
            if was_killed:
                # Surface the inactivity ERROR in `result` (overwriting the partial
                # accumulator) so the caller sees it. A dead `text` store here was
                # silently dropped by the break (skipping the `if text: result += …`
                # below), masking the kill as an empty 'Finished execution.' — BUG_0562.
                result = _inactivity_kill_error()
                break

            # Check overall wall-clock budget at the top of each iteration
            # Raise TimeoutError so the caller's except block can interrupt the kernel
            if time.time() - start_time > timeout:
                raise TimeoutError({
                    'partial_output': result,
                    'kind': 'wall_clock',
                    'message': f'Code execution exceeded the {timeout}-second wall-clock time limit.'
                })

            text = ''
            image = ''
            finished = False
            msg_type = 'error'
            try:
                # Per-message timeout catches kernel hangs (no output at all)
                msg = kc.get_iopub_msg(timeout=per_message_timeout)

                # C2 fix: check for watchdog kill immediately after get_iopub_msg returns,
                # before processing the message — a kill could happen during the blocking call
                with _KERNEL_LOCK:
                    was_killed = kernel_id in _WATCHDOG_KILLED
                if was_killed:
                    # Surface the inactivity ERROR in `result` (overwriting the partial
                    # accumulator) — a dead `text` store here was dropped by the break
                    # (BUG_0562).
                    result = _inactivity_kill_error()
                    break

                msg_type = msg['msg_type']
                if msg_type == 'status':
                    if msg['content'].get('execution_state') == 'idle':
                        finished = True
                elif msg_type == 'execute_result':
                    text = msg['content']['data'].get('text/plain', '')
                    if 'image/png' in msg['content']['data']:
                        image_b64 = msg['content']['data']['image/png']
                        image_url = self._serve_image(image_b64)
                        image_idx += 1
                        image = '![fig-%03d](%s)' % (image_idx, image_url)
                elif msg_type == 'display_data':
                    if 'image/png' in msg['content']['data']:
                        image_b64 = msg['content']['data']['image/png']
                        image_url = self._serve_image(image_b64)
                        image_idx += 1
                        image = '![fig-%03d](%s)' % (image_idx, image_url)
                    else:
                        text = msg['content']['data'].get('text/plain', '')
                elif msg_type == 'stream':
                    name = msg['content']['name']  # stdout, stderr
                    stream_text = msg['content']['text']
                    if stream_text:
                        if name == 'stderr':
                            stderr_buf.append(stream_text)
                        else:
                            stdout_buf.append(stream_text)
                elif msg_type == 'error':
                    text = _escape_ansi('\n'.join(msg['content']['traceback']))
                    if 'M6_CODE_INTERPRETER_TIMEOUT' in text:
                        # Kernel-side SIGALRM timer (redundant backstop with the host wall-clock
                        # budget). Wording kept in sync with the 'wall_clock' TimeoutError raised
                        # earlier in this loop.
                        text = f'Timeout: Code execution exceeded the {timeout}-second wall-clock time limit.'
                    if text:
                        stderr_buf.append(text)
                        text = ''  # Prevent duplicate output via direct append below
            except queue.Empty:
                # Raised by get_iopub_msg() when the kernel goes silent for per_message_timeout.
                # This is a SILENCE timeout, NOT a wall-clock timeout — the cell may be doing real
                # work (blocking I/O, sleep, subprocess) and simply produced no output. BUG_0027.
                raise TimeoutError({
                    'partial_output': result,
                    'kind': 'silence',
                    'message': (f'Code execution stalled: the kernel produced no output for '
                                f'{per_message_timeout:.0f}s and was interrupted.')
                })
            except Exception as e:
                logger.debug(f"Unexpected IOPub error during execution for kernel {kernel_id}: {e}")
                text = 'The code interpreter encountered an unexpected error.'
                print_traceback()
                finished = True

            # Update kernel activity timestamp for watchdog (thread-safe)
            with _KERNEL_LOCK:
                # Preserve the dict structure (watchdog reads _KERNEL_ACTIVITY[kernel_id].get('work_dir'))
                if kernel_id in _KERNEL_ACTIVITY and isinstance(_KERNEL_ACTIVITY[kernel_id], dict):
                    _KERNEL_ACTIVITY[kernel_id]['last_active'] = time.time()
                else:
                    _KERNEL_ACTIVITY[kernel_id] = self._make_activity_entry()

            if text:
                result += f'\n\n{msg_type}:\n\n```\n{text}\n```'
            if image:
                result += f'\n\n{image}'
            if finished:
                break

        # Flush consolidated stdout/stderr buffers as single blocks (fix output splitting bug)
        if stdout_buf:
            combined_stdout = ''.join(stdout_buf)
            result += f'\n\nstdout:\n```\n{combined_stdout}\n```'
        if stderr_buf:
            combined_stderr = ''.join(stderr_buf)
            result += f'\n\nstderr:\n```\n{combined_stderr}\n```'

        result = result.lstrip('\n')
        return result

    def _serve_image(self, image_base64: str) -> str:
        import PIL.Image

        image_file = f'{uuid.uuid4()}.png'
        local_image_file = os.path.join(self.work_dir, image_file)

        png_bytes = base64.b64decode(image_base64)
        assert isinstance(png_bytes, bytes)
        bytes_io = io.BytesIO(png_bytes)
        PIL.Image.open(bytes_io).save(local_image_file, 'png')

        image_server_url = os.getenv('M6_CODE_INTERPRETER_STATIC_URL', '')
        if image_server_url:
            return f'{image_server_url}/{image_file}'
        return local_image_file


def _check_docker_availability():
    try:
        result = subprocess.run(['docker', '--version'],
                                capture_output=True,
                                text=True,
                                timeout=5,
                                encoding='utf-8',
                                errors='replace')
        if result.returncode != 0:
            raise RuntimeError('Docker is not available')

        result = subprocess.run(['docker', 'info'],
                                capture_output=True,
                                text=True,
                                timeout=5,
                                encoding='utf-8',
                                errors='replace')
        if result.returncode != 0:
            raise RuntimeError('Docker daemon is not running')

        logger.info('Docker is available and running')
    except FileNotFoundError:
        raise RuntimeError('Docker is not installed. Please install Docker first.')
    except subprocess.TimeoutExpired:
        raise RuntimeError('Docker command timed out. Please check Docker installation.')
    except Exception as e:
        raise RuntimeError(f'Failed to check Docker availability: {str(e)}')


def _check_host_deps():
    """Check if host has required dependencies to connect to Docker container kernel"""
    try:
        import PIL.Image  # noqa
        from jupyter_client import BlockingKernelClient  # noqa
    except ImportError as e:
        raise ImportError(
            'The dependencies for Code Interpreter support are not installed. '
            'Please install the required dependencies by running: pip install "agent-cascade[code_interpreter]"') from e


def _escape_ansi(line: str) -> str:
    ansi_escape = re.compile(r'(?:\x1B[@-_]|[\x80-\x9F])[0-?]*[ -/]*[@-~]')
    return ansi_escape.sub('', line)


#
# The _BasePolicy and AnyThreadEventLoopPolicy below are borrowed from Tornado.
# Ref: https://www.tornadoweb.org/en/stable/_modules/tornado/platform/asyncio.html#AnyThreadEventLoopPolicy
#

if sys.platform == 'win32' and hasattr(asyncio, 'WindowsSelectorEventLoopPolicy'):
    _BasePolicy = asyncio.WindowsSelectorEventLoopPolicy  # type: ignore
else:
    _BasePolicy = asyncio.DefaultEventLoopPolicy


class AnyThreadEventLoopPolicy(_BasePolicy):  # type: ignore
    """Event loop policy that allows loop creation on any thread.

    The default `asyncio` event loop policy only automatically creates
    event loops in the main threads. Other threads must create event
    loops explicitly or `asyncio.get_event_loop` (and therefore
    `.IOLoop.current`) will fail. Installing this policy allows event
    loops to be created automatically on any thread.

    Usage::
        asyncio.set_event_loop_policy(AnyThreadEventLoopPolicy())
    """

    def get_event_loop(self) -> asyncio.AbstractEventLoop:
        try:
            return super().get_event_loop()
        except RuntimeError:
            # "There is no current event loop in thread %r"
            loop = self.new_event_loop()
            self.set_event_loop(loop)
            return loop
