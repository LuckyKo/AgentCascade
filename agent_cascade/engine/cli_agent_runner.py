"""One-shot runner for external CLI coding agents (``call_cli_agent``).

Harness-AGNOSTIC. Given a resolved harness + task, this spawns the external CLI exactly
once as a synchronous, one-shot process **inside a Docker container**, blocks, captures
stdout/stderr + exit code, persists a raw log for ``read_logs``, and returns a
:class:`CliAgentResult`. It owns: the concurrency cap, credential stripping, the hard
wall-clock timeout, and container/process-tree teardown. It has NO slot/KV awareness and
does NOT wrap output in trust delimiters — the universal wrap site
(``engine/tool_execution.py`` ``_UNTRUSTED_TOOLS``) is the single source of truth.

Containment reuses the ``code_interpreter`` ``docker run`` recipe as a template (same
caps / limits / path-normalization / scoped mounts) but launches the harness as a
one-shot ``docker run --rm ... <image> <harness-argv>`` and captures stdout+exit via
``subprocess.run(timeout=...)`` — NOT via the per-kernel-id Jupyter kernel client.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from agent_cascade.engine.cli_agent_adapters import (
    HarnessNotFoundError, RuntimeAdapter, get_adapter)
from agent_cascade.log import logger
from agent_cascade.shell_utils import log_process_kill

# Repo-root logs/ — same directory the agent JSONL logs use, so read_logs finds the file.
_LOGS_DIR = Path(__file__).resolve().parents[2] / 'logs'

# Concurrency cap: a module-level semaphore is sized from pool.settings.max_cli_agent_children.
# Re-sizing a live Semaphore is impossible, so we lazily build it under _SEM_LOCK and rebuild
# only when the configured cap actually changes (rare: settings are read once at startup).
# _SEM_LOCK guards (semaphore, size) so two threads cannot create two semaphores and silently
# defeat serialization. Holding the cap is ONLY steps 3–10 (never the approval/advisor gates,
# which run before acquisition in the handler); the `with` below guarantees release on every
# exit path — success, timeout, preflight failure, or spawn error.
_SEM_LOCK = threading.Lock()
_CLI_SEMAPHORE: Optional[threading.Semaphore] = None
_CLI_SEMAPHORE_SIZE: Optional[int] = None


@dataclass(frozen=True)
class CliAgentResult:
    """Outcome of one one-shot external-CLI run (returned unwrapped; the wrap site trusts it)."""

    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    log_path: str
    requested_posture: str  # posture the caller requested (adapters may resolve to different argv)


@dataclass
class PreparedCliAgentRun:
    """Post-gate spawn body for one ``call_cli_agent`` run, shared by the synchronous
    :func:`run_cli_agent` and the async :class:`CliAgentTracker` background path.

    ``prepare_cli_agent_run`` runs the per-harness ENABLE gate, auth-env injection, OAuth-volume
    gate, model resolution, and extra-RO-mount logic ONCE; both callers then consume this record
    so that logic is never duplicated. When ``early_result`` is non-None the run was decided
    WITHOUT spawning (a disabled harness, or an unauthenticated OAuth volume — both exit 126) —
    the caller returns it directly and must not read the spawn fields. When it is None,
    ``docker_cmd`` / ``container_name`` / ``clean_env`` are ready to launch and ``cap`` is the
    concurrency cap the caller must hold around the actual ``Popen``/``subprocess.run``.
    """

    early_result: Optional[CliAgentResult]
    docker_cmd: Optional[list[str]]
    container_name: Optional[str]
    clean_env: Optional[dict]
    cap: int
    harness: str
    caller_name: str
    requested_posture: str


def _get_semaphore(cap: int) -> threading.Semaphore:
    """Return the shared concurrency semaphore, sized to ``cap`` (rebuilt only on change)."""
    global _CLI_SEMAPHORE, _CLI_SEMAPHORE_SIZE
    with _SEM_LOCK:
        if _CLI_SEMAPHORE is None or _CLI_SEMAPHORE_SIZE != cap:
            _CLI_SEMAPHORE = threading.Semaphore(cap)
            _CLI_SEMAPHORE_SIZE = cap
        return _CLI_SEMAPHORE


_REPO_ROOT = str(_LOGS_DIR.parent)  # repo root (contains logs/ and the cli_agent Dockerfiles)
_DOCKERFILE = _LOGS_DIR.parent / 'Dockerfile.cli_agent'
# Per-harness Dockerfile overrides: any harness not listed here builds the shared image.
# antigravity has its own file (agy is not in the shared image); single source of truth.
_HARNESS_DOCKERFILE: dict[Optional[str], Path] = {
    'antigravity': _LOGS_DIR.parent / 'Dockerfile.cli_agent_agy',
}

# Image auto-build memo: tag -> unix epoch until which the tag is considered verified-OK, so
# steady-state calls do no docker work. When the epoch passes the present/age check re-runs, so a
# stale image is refreshed within a running process (not only on restart). _BUILD_LOCK serializes
# concurrent first-miss builds so two threads never `docker build` the same tag at once. A tag
# whose build FAILS is dropped (the next call retries — fail-open).
_BUILD_LOCK = threading.Lock()
_BUILD_OK: dict[str, float] = {}

# Short-TTL cache so repeated status calls don't hammer `docker image inspect`.
# value is (ts, present: bool | None). None means docker was unavailable (indeterminate).
_QUOTA_TTL_SECONDS: float = 120.0
_IMAGE_PRESENT_CACHE: dict[str, tuple[float, Optional[bool]]] = {}

# Short-TTL cache for the binary-presence probe (fail-fast check), same semantics as
# _IMAGE_PRESENT_CACHE: value is (ts, present: bool | None); None means docker unavailable.
_BINARY_IN_IMAGE_CACHE: dict[tuple[str, str], tuple[float, Optional[bool]]] = {}

# Short-TTL cache for the OAuth-volume population probe (status + run gate): the value is
# (ts, populated: bool | None); None means docker was unavailable (indeterminate, never blocks).
_AGY_AUTH_CACHE_TTL_SECONDS: float = 60.0
_AGY_AUTH_CACHE: dict[tuple[str, str], tuple[float, Optional[bool]]] = {}

# Candidate credential files inside an OAuth harness's container store. The exact Linux filename
# is unverified (on Windows the token lives in Credential Manager, DPAPI-bound), so the probe
# accepts any of these, and falls back to any cred/token/auth-named file in agy's own dir.
_AGY_AUTH_CREDENTIAL_CANDIDATES: tuple[str, ...] = (
    '/root/.gemini/antigravity-cli/credentials.json',
    '/root/.gemini/credentials.json',
    '/root/.gemini/oauth_creds.json',
)
_AGY_AUTH_PROBE_SCRIPT: str = '\n'.join(
    [f'[ -s {p} ] && exit 0' for p in _AGY_AUTH_CREDENTIAL_CANDIDATES] + [
        'ls -A /root/.gemini/antigravity-cli 2>/dev/null | grep -qiE "cred|token|auth" && exit 0',
        'exit 1',
    ])


def _image_present(tag: str) -> Optional[bool]:
    """True if ``docker image inspect <tag>`` succeeds, False if the tag is missing,
    None if docker itself is unavailable/unreachable (indeterminate). Never raises."""
    try:
        r = subprocess.run(['docker', 'image', 'inspect', tag],
                           capture_output=True, text=True, timeout=15,
                           encoding='utf-8', errors='replace')
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001 — docker not installed / timeout → indeterminate
        logger.debug('call_cli_agent image inspect failed for %s: %s', tag, e)
        return None


def _image_present_cached(tag: str) -> Optional[bool]:
    """TTL-cached wrapper around :func:`_image_present` (status calls only)."""
    now = datetime.now(timezone.utc).timestamp()
    cached = _IMAGE_PRESENT_CACHE.get(tag)
    if cached and (now - cached[0]) < _QUOTA_TTL_SECONDS:
        return cached[1]
    present = _image_present(tag)
    _IMAGE_PRESENT_CACHE[tag] = (now, present)
    return present


def _image_age_days(tag: str) -> Optional[float]:
    """Age of ``tag`` in fractional days from ``docker inspect --format {{.Created}}``.

    Returns ``None`` when the age is indeterminate (docker unavailable/unreachable, a non-zero
    inspect exit, or an unparseable timestamp) — callers treat that as "not stale" and do NOT
    force a rebuild. Never raises."""
    try:
        r = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Created}}', tag],
                           capture_output=True, text=True, timeout=15,
                           encoding='utf-8', errors='replace')
        if r.returncode != 0:
            return None
        s = (r.stdout or '').strip()
        if not s:
            return None
        if s.endswith('Z'):
            s = s[:-1] + '+00:00'
        # Docker's Created carries nanosecond precision (7-9 fractional digits); fromisoformat
        # only accepts up to 6, so trim any excess. Exactly-6-or-fewer is left untouched.
        s = re.sub(r'\.(\d{6})\d+', r'.\1', s)
        created = datetime.fromisoformat(s)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created).total_seconds() / 86400.0
    except Exception as e:  # noqa: BLE001 — docker unavailable / parse failure → indeterminate
        logger.debug('call_cli_agent image age inspect failed for %s: %s', tag, e)
        return None


def _binary_in_image(image: str, binary: str) -> Optional[bool]:
    """True if ``binary`` resolves (``command -v``) inside ``image``, False if it is missing,
    None if docker itself is unavailable/unreachable (indeterminate). TTL-cached per
    ``(image, binary)``; never raises."""
    now = datetime.now(timezone.utc).timestamp()
    key = (image, binary)
    cached = _BINARY_IN_IMAGE_CACHE.get(key)
    if cached and (now - cached[0]) < _QUOTA_TTL_SECONDS:
        return cached[1]
    try:
        r = subprocess.run(['docker', 'run', '--rm', '--entrypoint', 'sh', image,
                            '-c', f'command -v {binary}'],
                           capture_output=True, text=True, timeout=60,
                           encoding='utf-8', errors='replace')
        present = r.returncode == 0
    except Exception as e:  # noqa: BLE001 — docker not installed / timeout → indeterminate
        logger.debug('call_cli_agent binary probe failed for %s in %s: %s', binary, image, e)
        present = None
    _BINARY_IN_IMAGE_CACHE[key] = (now, present)
    return present


def _resolve_auth_volume(pool, adapter) -> Optional[str]:
    """Docker volume name that backs ``adapter``'s OAuth store, or None when no volume applies.

    Applies only to ``auth_type == 'oauth'`` adapters that declare an ``auth_volume_target``.
    The pool setting wins; absent/non-str (e.g. a MagicMock test double) falls back to the
    env-backed module constant. ``''`` and ``'0'`` are the documented OFF values.
    """
    if getattr(adapter, 'auth_type', 'api_key') != 'oauth':
        return None
    if not getattr(adapter, 'auth_volume_target', None):
        return None
    raw = getattr(getattr(pool, 'settings', None), 'cli_agent_agy_auth_volume', None)
    if not isinstance(raw, str):
        from agent_cascade.settings import CLI_AGENT_AGY_AUTH_VOLUME
        raw = CLI_AGENT_AGY_AUTH_VOLUME
    name = raw.strip()
    return None if (not name or name == '0') else name


# Rate limiting: a minimum spacing between STARTS of one-shot runs, keyed by harness. Some
# providers ban an account that receives fast automated bursts, so a burst is spread out instead of
# fired back-to-back. Process-global (one Docker host == one provider account), and enforced at the
# spawn site, so a gated/disabled/early-exit run never consumes a provider request or a window.
# A caller RESERVES its own start instant under the lock and sleeps outside it, so several callers
# queue deterministically (t, t+interval, t+2*interval, ...) rather than racing for one slot.
_RATE_LOCK = threading.Lock()
_LAST_START_AT: dict[str, float] = {}
# Waits at or above this are logged, so an operator can see a queued burst (seconds).
_RATE_LIMIT_LOG_WAIT_SECONDS: float = 1.0


def _rate_limit_interval(settings) -> float:
    """Minimum spacing between run starts for one harness (seconds; ``<= 0`` = off).

    Non-numeric values (e.g. a MagicMock settings double) fall back to the env-backed module
    constant, so a misconfigured pool setting can never silently disable the throttle by accident.
    """
    from agent_cascade.settings import CLI_AGENT_RATE_LIMIT_SECONDS
    raw = getattr(settings, 'cli_agent_rate_limit_seconds', None)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return CLI_AGENT_RATE_LIMIT_SECONDS
    return float(raw)


def _reserve_start_slot(harness: str, interval: float, *, now: Optional[float] = None) -> float:
    """Reserve the next allowed start for ``harness``; return the seconds the caller must wait.

    The stamp moves forward even when the caller is already late, which keeps every future caller
    spaced from the *reserved* instant. ``interval <= 0`` disables throttling (returns 0.0). A
    reserved-but-abandoned slot idles that window — a deliberate trade: never risk two provider
    requests inside one interval.
    """
    if interval <= 0:
        return 0.0
    with _RATE_LOCK:
        t = time.monotonic() if now is None else now
        start = max(t, _LAST_START_AT.get(harness, t - interval) + interval)
        _LAST_START_AT[harness] = start
        return start - t


def _next_start_in(harness: str, interval: float) -> float:
    """Seconds until another run of ``harness`` may start without waiting (0.0 when ready)."""
    if interval <= 0:
        return 0.0
    with _RATE_LOCK:
        last = _LAST_START_AT.get(harness)
        if last is None:
            return 0.0
        return max(0.0, last + interval - time.monotonic())


def _wait_for_start_slot(harness: str, interval: float, *, _sleep=time.sleep) -> float:
    """Block until this caller's reserved start slot; return the seconds actually waited.

    Called immediately before spawning a container (sync runner or the async tracking thread), so
    the wait never holds the tool-call thread in async mode.
    """
    wait = _reserve_start_slot(harness, interval)
    if wait > 0:
        if wait >= _RATE_LIMIT_LOG_WAIT_SECONDS:
            logger.info('call_cli_agent rate limit: %s spawn queued for %.1fs (min gap %.1fs)',
                        harness, wait, interval)
        _sleep(wait)
    return wait


def _invalidate_agy_auth_cache(volume: Optional[str] = None) -> None:
    """Drop cached OAuth-volume probe results (all volumes, or one) — called after a login."""
    if volume is None:
        _AGY_AUTH_CACHE.clear()
        return
    for key in [k for k in _AGY_AUTH_CACHE if k[0] == volume]:
        del _AGY_AUTH_CACHE[key]


def _agy_auth_volume_populated(volume: str, image: str,
                                target: str = '/root/.gemini') -> Optional[bool]:
    """True if ``volume`` holds a credential file for the OAuth harness, False if it does not,
    None if docker was unavailable/timed out (indeterminate). TTL-cached; never raises.

    The check is deliberately tolerant: the Linux credential filename is unverified, so explicit
    candidates are tried first and then any cred/token/auth-named file in agy's own directory.
    Only a definitive False may block a run — an indeterminate probe fails open.
    """
    now = datetime.now(timezone.utc).timestamp()
    key = (volume, image)
    cached = _AGY_AUTH_CACHE.get(key)
    if cached and (now - cached[0]) < _AGY_AUTH_CACHE_TTL_SECONDS:
        return cached[1]
    try:
        r = subprocess.run(
            ['docker', 'run', '--rm', '-v', f'{volume}:{target}', '--entrypoint', 'sh',
             image, '-c', _AGY_AUTH_PROBE_SCRIPT],
            capture_output=True, text=True, timeout=60, encoding='utf-8', errors='replace')
        populated: Optional[bool] = r.returncode == 0
    except Exception as e:  # noqa: BLE001 — docker unavailable / timeout → indeterminate
        logger.debug('call_cli_agent auth volume probe failed for %s: %s', volume, e)
        populated = None
    _AGY_AUTH_CACHE[key] = (now, populated)
    return populated


def _ensure_image(tag: str, harness: Optional[str] = None, max_age_days: Optional[float] = 7) -> None:
    """Best-effort ensure ``tag`` exists and is not stale, re-checking on a refresh cadence.

    Picks the per-harness Dockerfile when known (``_HARNESS_DOCKERFILE``) else the shared one. A
    tag verified present and younger than ``max_age_days`` (or just built) is memoized in
    ``_BUILD_OK`` until its refresh window elapses, so steady-state calls do no docker work; once
    the window passes the present/age check re-runs and a now-stale image is rebuilt (so npm-
    installed CLIs and the agy installer pick up the latest within a running process, not only on
    restart). ``max_age_days`` None or <= 0 skips the staleness check (build only when missing). A
    build failure logs a warning and drops the memo so the next call retries — the caller's spawn
    path then surfaces a clean result instead of crashing the turn (fail-open)."""
    # Coerce defensively: a pool could supply a non-numeric override; the "never raises" guarantee
    # must hold. None or <= 0 -> no staleness (build only when missing).
    max_age_window: Optional[float] = None
    if max_age_days is not None:
        try:
            val = float(max_age_days)
        except (TypeError, ValueError):
            val = 0.0
        if math.isfinite(val) and val > 0:
            max_age_window = val
    now = datetime.now(timezone.utc).timestamp()
    with _BUILD_LOCK:
        next_check = _BUILD_OK.get(tag)
        if next_check is not None and now < next_check:
            return
        if _image_present(tag) is True:
            age = _image_age_days(tag) if max_age_window is not None else None
            if age is None or age <= max_age_window:
                # Fresh: re-check right as it would go stale. Indeterminate (age None): short TTL.
                _BUILD_OK[tag] = (now + (max_age_window - age) * 86400.0) if age is not None \
                    else now + _QUOTA_TTL_SECONDS
                return
            logger.info('call_cli_agent image %s is %.1fd old (> max_age %s), refreshing',
                        tag, age, max_age_window)
        df = _HARNESS_DOCKERFILE.get(harness, _DOCKERFILE)
        try:
            r = subprocess.run(
                ['docker', 'build', '-t', tag, '-f', str(df), _REPO_ROOT],
                capture_output=True, text=True, timeout=1800,
                encoding='utf-8', errors='replace')
            if r.returncode == 0:
                # Re-verified: schedule the next staleness re-check, and drop any cached
                # binary-presence probe for this tag so the freshly-built contents win.
                _BUILD_OK[tag] = (now + max_age_window * 86400.0) if max_age_window is not None \
                    else now + _QUOTA_TTL_SECONDS
                for key in [k for k in _BINARY_IN_IMAGE_CACHE if k[0] == tag]:
                    del _BINARY_IN_IMAGE_CACHE[key]
                logger.info('call_cli_agent built image %s', tag)
            else:
                _BUILD_OK.pop(tag, None)
                logger.warning('call_cli_agent image build failed for %s (rc=%s): %s',
                               tag, r.returncode, (r.stderr or '')[-500:])
        except Exception as e:  # noqa: BLE001 — fail-open; caller's spawn path handles it
            _BUILD_OK.pop(tag, None)
            logger.warning('call_cli_agent image build error for %s: %s', tag, e)


def _cli_agent_image(harness: Optional[str] = None, pool: Optional[Any] = None) -> str:
    """Docker image for the one-shot container (per-harness config → shared default → auto-build).

    Resolution order (escape-hatch precedence preserved byte-for-byte for ops who set it today):
      1. ``M6_CLI_AGENT_DOCKER_IMAGE`` env override.
      2. ``pool.settings.cli_agent_images[harness]`` per-harness override.
      3. shared default ``cli_agent_default_image(harness)`` → ``cli_agent:all``.
    When a harness/pool is supplied, a missing image is auto-built once (see :func:`_ensure_image`).
    With no harness/pool (legacy callers) it falls back to the ``code_interpreter`` content-hashed
    image tag exactly as before, so any existing caller stays byte-safe.
    """
    override = os.getenv('M6_CLI_AGENT_DOCKER_IMAGE')
    if override:
        return override
    if harness is not None and pool is not None:
        from agent_cascade.settings import cli_agent_default_image
        images = getattr(getattr(pool, 'settings', None), 'cli_agent_images', None) or {}
        tag = images.get(harness) or cli_agent_default_image(harness)
        # Out of scope to elevate to a PoolSettings field; read the (optional) per-pool override,
        # else the env-backed module constant. None -> _ensure_image builds only when missing.
        max_age = getattr(getattr(pool, 'settings', None), 'cli_agent_image_max_age_days', None)
        if max_age is None:
            from agent_cascade.settings import CLI_AGENT_IMAGE_MAX_AGE_DAYS
            max_age = CLI_AGENT_IMAGE_MAX_AGE_DAYS
        _ensure_image(tag, harness=harness, max_age_days=max_age)
        return tag
    from agent_cascade.tools.code_interpreter import _compute_docker_image_tag
    return _compute_docker_image_tag()


def _build_docker_cmd(*, container_name: str, workspace: str, harness_cmd: list[str],
                      image: str, env_vars: Optional[dict[str, str]] = None,
                      extra_paths: Optional[list[str]] = None,
                      extra_ro_mounts: Optional[list[dict]] = None,
                      extra_volumes: Optional[list[dict]] = None) -> list[str]:
    """Build the one-shot ``docker run --rm`` argv, reusing the code_interpreter containment recipe.

    Same caps/limits/path-normalization as ``code_interpreter`` (imported lazily to keep this
    module light and avoid a heavy import-time dependency), scoped to the target workspace RW.
    NO ``-d`` (no detached Jupyter kernel), NO forwarded ports, NO ``--name`` reuse — this is a
    foreground one-shot; ``--rm`` auto-cleans on exit.

    Auth keys are injected as ``-e <VAR>=<value>`` flags (NEVER a ``secrets.json`` bind-mount)
    so the container sees only the one native key it needs. ``extra_paths`` are additional
    read-write host dirs mounted at ``/extra_1``, ``/extra_2``, … (1-based, in order) while the
    primary ``workspace`` stays at ``/workspace`` + the ``-w`` workdir. ``extra_ro_mounts`` are
    mounted ``:ro`` when the pool's ``cli_agent_paths_ro`` toggle is on. ``extra_volumes`` are
    named Docker volumes (``{'name', 'target'}``) used to persist an OAuth harness's account
    store across one-shot runs. With all four empty the argv is byte-identical to the
    pre-auto-setup recipe (default OFF = no behavior change).
    """
    # Lazy import: same source of truth for limits + path normalization, no copy-paste drift.
    from agent_cascade.tools.code_interpreter import (
        CONTAINER_CPU_LIMIT, CONTAINER_MEMORY_LIMIT, CONTAINER_PID_LIMIT, _normalize_path_for_docker)
    cmd = [
        'docker', 'run',
        '--rm',
        '--name', container_name,
        '--cap-drop=ALL',
        '--security-opt=no-new-privileges',
        '--memory=' + CONTAINER_MEMORY_LIMIT,
        '--cpus=' + str(CONTAINER_CPU_LIMIT),
        '--pids-limit=' + str(CONTAINER_PID_LIMIT),
        '-v', f'{_normalize_path_for_docker(os.path.realpath(workspace))}:/workspace',
        '-w', '/workspace',
    ]
    for _i, _p in enumerate(extra_paths or [], 1):
        cmd += ['-v', f'{_normalize_path_for_docker(os.path.realpath(_p))}:/extra_{_i}']
    for _k, _v in (env_vars or {}).items():
        cmd += ['-e', f'{_k}={_v}']
    for _m in (extra_ro_mounts or []):
        cmd += ['-v', f"{_m['host']}:{_m['container']}:ro"]
    for _vol in (extra_volumes or []):
        cmd += ['-v', f"{_vol['name']}:{_vol['target']}"]
    cmd += [image, *harness_cmd]
    return cmd


def _kill_container(container_name: str) -> None:
    """Best-effort ``docker kill`` to tear down the container and its whole process tree.

    ``--rm`` handles removal; kill handles termination. Never raises — teardown must not mask
    the original timeout result.
    """
    try:
        log_process_kill('cli-agent', container_id=container_name, action='docker kill')
        subprocess.run(['docker', 'kill', container_name],
                       capture_output=True, text=True, timeout=15,
                       encoding='utf-8', errors='replace')
    except Exception as e:  # noqa: BLE001 — teardown is best-effort
        logger.debug('call_cli_agent container kill failed for %s: %s', container_name, e)


def _persist_log(*, caller_name: str, harness: str, exit_code: int, timed_out: bool,
                 stdout: str, stderr: str, requested_posture: str) -> str:
    """Write stdout/stderr/exit to ``logs/call_cli_agent_{caller}_{uuid}.jsonl`` for read_logs."""
    try:
        _LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = _LOGS_DIR / f'call_cli_agent_{caller_name}_{uuid.uuid4().hex[:12]}.jsonl'
        record = {
            'harness': harness, 'caller': caller_name, 'exit_code': exit_code,
            'timed_out': timed_out, 'requested_posture': requested_posture,
            'ts': datetime.now(timezone.utc).isoformat(),
            'stdout': stdout, 'stderr': stderr,
        }
        log_path.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        return str(log_path)
    except Exception as e:  # noqa: BLE001 — log failure must not fail the call
        logger.warning('call_cli_agent log persist failed: %s', e)
        return '<persist-failed>'


# Mid-point truncation cap for the in-band result message: a CLI's useful content sits at BOTH
# ends (task setup + final result); a long middle of progress noise is dropped with a marker
# that names how much was omitted and where the full output lives. The full stdout/stderr is
# ALWAYS persisted to log_path (the JSONL record is untruncated), so this only trims the
# in-band message the agent sees, never the record.
_CLI_RESULT_MAX_CHARS = 12000


def _truncate_midpoint(text: str, max_chars: int = _CLI_RESULT_MAX_CHARS,
                      log_path: str = '') -> str:
    """Keep the head + tail of ``text`` and drop the middle when it exceeds ``max_chars``.

    Returns ``text`` unchanged when it fits. The marker names how many chars were dropped and
    points at the full-output log so the agent can retrieve the middle via read_logs if needed.
    """
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    omitted = len(text) - 2 * half
    where = f' — full output: {log_path}' if log_path else ''
    return text[:half] + f"\n[… {omitted} chars omitted from the middle{where} …]\n" + text[-half:]


def format_cli_result_message(harness: str, result: CliAgentResult) -> str:
    """Render a CliAgentResult into the handler's user-facing result string. Shared by the
    synchronous handler and the async early-completion path so both present an identical shape
    (the universal _UNTRUSTED_TOOLS wrap site still wraps the returned string). Large
    stdout/stderr are mid-point truncated (head + tail kept, middle dropped) so a 150KB run does
    not flood the in-band message; the full output stays in result.log_path."""
    header = (f"call_cli_agent harness={harness} "
              f"exit={result.exit_code} posture={result.requested_posture} "
              f"timed_out={result.timed_out} full_output={result.log_path}")
    stdout = _truncate_midpoint(result.stdout, log_path=result.log_path)
    stderr = _truncate_midpoint(result.stderr, log_path=result.log_path)
    return f"{header}\n\n=== STDOUT ===\n{stdout}\n\n=== STDERR ===\n{stderr}"


def _extra_mount_context(extra_paths: Optional[list[str]]) -> str:
    """CLI-facing header mapping each extra RW mount to its host path ('' when none)."""
    if not extra_paths:
        return ''
    pairs = ', '.join(f'/extra_{i} -> {os.path.realpath(p)}'
                      for i, p in enumerate(extra_paths, 1))
    return f'Additional read-write dirs mounted at: {pairs}\n\n'


def prepare_cli_agent_run(*, adapter: RuntimeAdapter = None, harness: str = None, task: str,
                          workspace: str, permission_posture: str, pool,
                          caller_name: str, extra_paths: Optional[list[str]] = None,
                          model: Optional[str] = None) -> PreparedCliAgentRun:
    """Resolve the adapter, run the per-harness ENABLE/auth/volume/model/RO gates, and build the
    one-shot ``docker run`` argv — WITHOUT spawning.

    Shared by :func:`run_cli_agent` (synchronous) and the async ``CliAgentTracker`` so the ENABLE
    gate, auth-key injection, OAuth-volume gate, model resolution, and extra-RO-mount logic are
    written exactly once. Returns a :class:`PreparedCliAgentRun`; when its ``early_result`` is
    non-None (disabled harness, or unauthenticated OAuth volume) the caller returns it directly
    and must not read the spawn fields. The concurrency semaphore is deliberately NOT acquired
    here: the caller holds it only around the actual spawn, so a disabled harness never occupies
    a slot, and in async mode the slot is held across the whole background run rather than
    released the instant launch returns.
    """
    if adapter is None:
        # Defensive direct-runner path: caller supplied only a harness name. The handler path
        # passes an already-preflighted adapter, so the normal path resolves + probes once.
        if harness is None:
            raise HarnessNotFoundError('run_cli_agent requires an adapter or a harness name.')
        adapter = get_adapter(harness)
        if not adapter.preflight():
            raise HarnessNotFoundError(
                f"Harness CLI for '{harness}' not installed (presence probe failed).")
    harness = harness or adapter.harness

    # (A) Per-harness ENABLE gate (D6: every harness defaults OFF until explicitly enabled in
    # pool_settings). When off, return exit 126 "disabled" WITHOUT spawning a container. Placed
    # before any semaphore so a disabled harness never occupies a slot.
    _settings = getattr(pool, 'settings', None)
    _enabled_map = (getattr(_settings, 'cli_agent_enabled', None) or {}) if _settings is not None else {}
    if not _enabled_map.get(harness, False):
        msg = f"harness '{harness}' is disabled (enable it in the Web UI: CLI Agents section)."
        log_path = _persist_log(caller_name=caller_name, harness=harness, exit_code=126,
                                timed_out=False, stdout='', stderr=msg,
                                requested_posture=permission_posture)
        return PreparedCliAgentRun(
            early_result=CliAgentResult(stdout='', stderr=msg, exit_code=126, timed_out=False,
                                        log_path=log_path, requested_posture=permission_posture),
            # early_result is set, so the caller returns this directly and must not read the
            # spawn fields — they are None to make that contract type-enforceable. cap is unused
            # in this branch; mirror the configured default (real path: same getattr) instead of
            # a magic literal.
            docker_cmd=None, container_name=None, clean_env=None,
            cap=getattr(_settings, 'max_cli_agent_children', 2),
            harness=harness, caller_name=caller_name, requested_posture=permission_posture)

    # (B) Auth key: inject the single native env var the harness reads, via docker -e (never a
    # secrets.json bind-mount). Skipped for key-less harnesses (adapter.auth_env_var is None).
    _env_vars: dict[str, str] = {}
    _auth_env_var = getattr(adapter, 'auth_env_var', None)
    if _auth_env_var:
        from config.secrets_loader import get_secret
        _key = get_secret(f'cli_{harness}_key')
        if _key:
            _env_vars[_auth_env_var] = _key

    # (B2) OAuth-volume gate for harnesses without an env-var API key (agy). The credential store
    # lives in a named Docker volume; an unauthenticated volume would spawn a container, print the
    # OAuth URL, wait agy's 60 s window and exit — so fail fast with an actionable message
    # instead. Only a definitive False blocks; None (docker unavailable/indeterminate) fails open.
    image = _cli_agent_image(harness, pool)
    _auth_volume = _resolve_auth_volume(pool, adapter)
    _extra_volumes: list[dict] = []
    if _auth_volume:
        if _agy_auth_volume_populated(_auth_volume, image) is False:
            msg = (f"antigravity OAuth volume '{_auth_volume}' is unauthenticated — click "
                   f"'Authenticate' in the Web UI (Settings → CLI Agents), or run the one-time "
                   f"interactive login against that volume. See docs/SYSTEM_DOCS.md "
                   f"('call_cli_agent' CLI agents).")
            log_path = _persist_log(caller_name=caller_name, harness=harness, exit_code=126,
                                    timed_out=False, stdout='', stderr=msg,
                                    requested_posture=permission_posture)
            return PreparedCliAgentRun(
                early_result=CliAgentResult(stdout='', stderr=msg, exit_code=126,
                                            timed_out=False, log_path=log_path,
                                            requested_posture=permission_posture),
                docker_cmd=None, container_name=None, clean_env=None,
                cap=getattr(_settings, 'max_cli_agent_children', 2),
                harness=harness, caller_name=caller_name,
                requested_posture=permission_posture)
        _extra_volumes.append({'name': _auth_volume,
                               'target': adapter.auth_volume_target})

    # (C) Model: call-level argument wins, else the per-harness default map. Dict-guarded so a
    # MagicMock settings (test doubles) never leaks an auto-attribute into the adapter argv.
    _model = model
    if not _model:
        _models = getattr(_settings, 'cli_agent_models', None)
        _model = _models.get(harness) if isinstance(_models, dict) else None

    # (D) Inherited extra-paths read-only mounts, gated by cli_agent_paths_ro (default OFF).
    # Only real dirs are mounted; RO only — the external CLI is untrusted. `is True` so a
    # MagicMock settings does not spuriously enter the mount-building path.
    # Scoped mode (AGENT_CASCADE_CLI_AGENT_SCOPED_ROOT=runs/<id>, set by GGE): RW mounts
    # must live inside the scoped root (never AC root / parent runs/), and RO mounts are
    # taken from extra_work_folders_ro unconditionally but must not be an ancestor of the
    # scoped root (that would leak parent runs/). Unset -> behavior above, byte-identical.
    _extra_ro: list[dict] = []
    _scoped_root = os.getenv('AGENT_CASCADE_CLI_AGENT_SCOPED_ROOT')
    if _scoped_root:
        _scoped = os.path.realpath(_scoped_root)
        for _rw in [workspace, *(extra_paths or [])]:
            if os.path.realpath(_rw) != _scoped and not os.path.realpath(_rw).startswith(_scoped + os.sep):
                raise ValueError(f'call_cli_agent RW path outside scoped root {_scoped}: {_rw}')
    if getattr(_settings, 'cli_agent_paths_ro', False) is True or _scoped_root:
        from agent_cascade.tools.code_interpreter import EXTRA_RO_MOUNT_PREFIX, _normalize_path_for_docker
        _om = getattr(pool, 'operation_manager', None)
        _ro_roots = getattr(_om, 'extra_work_folders_ro', None)
        if isinstance(_ro_roots, (list, tuple)):
            for _i, _p in enumerate(sorted(str(x) for x in _ro_roots)):
                _real = os.path.realpath(_p)
                if _scoped_root and (_real == _scoped or _scoped.startswith(_real + os.sep) or _real == os.path.dirname(_scoped)):
                    continue  # ancestor of runs/<id> (e.g. parent runs/ or AC root) — never RO-mount
                if os.path.isdir(_real):
                    _extra_ro.append({'host': _normalize_path_for_docker(_real),
                                      'container': f'{EXTRA_RO_MOUNT_PREFIX}{_i}'})

    cap = getattr(pool.settings, 'max_cli_agent_children', 2)
    container_name = f'cli_agent_{uuid.uuid4().hex[:12]}'
    harness_cmd = adapter.build_launch_cmd(task=_extra_mount_context(extra_paths) + task,
                                           workspace=workspace,
                                           posture=permission_posture, model=_model)
    # Fail-fast: a present-but-wrong image (e.g. silently failed build or a mis-pinned tag) would
    # otherwise spawn and die with a cryptic in-container module error. Only a definitive False
    # rejects; None (docker unavailable / indeterminate) falls through to the normal spawn path.
    if _binary_in_image(image, adapter.binary) is False:
        raise HarnessNotFoundError(
            f"CLI binary '{adapter.binary}' (harness '{harness}') is not present in image "
            f"'{image}'. Build or pin a dedicated image that includes '{adapter.binary}' "
            f"(e.g. set cli_agent_images['{harness}'] to a tag that has it).")
    docker_cmd = _build_docker_cmd(container_name=container_name, workspace=workspace,
                                   harness_cmd=harness_cmd, image=image,
                                   env_vars=_env_vars, extra_paths=extra_paths,
                                   extra_ro_mounts=_extra_ro,
                                   extra_volumes=_extra_volumes)
    clean_env = adapter.child_env(os.environ.copy())
    return PreparedCliAgentRun(early_result=None, docker_cmd=docker_cmd,
                               container_name=container_name, clean_env=clean_env, cap=cap,
                               harness=harness, caller_name=caller_name,
                               requested_posture=permission_posture)


def run_cli_agent(*, adapter: RuntimeAdapter = None, harness: str = None, task: str,
                  workspace: str, permission_posture: str, timeout: int, pool,
                  caller_name: str, extra_paths: Optional[list[str]] = None,
                  model: Optional[str] = None) -> CliAgentResult:
    """Spawn ONE external CLI as a one-shot Docker container, block, capture stdout+exit.

    Raises HarnessNotFoundError if ``harness`` is unregistered or its preflight (presence
    probe) fails. Always strips AC credential env vars from the child env before spawn.
    Always kills the container (whole process tree) on wall-clock timeout. The concurrency
    slot is released on every exit path via the ``with`` below.

    Args:
        adapter: already-resolved, already-preflighted RuntimeAdapter — the normal handler path
            passes this so the runner does not re-resolve or re-probe (probe happens exactly once).
        harness: optional registry key. Used only by the defensive direct path (when ``adapter``
            is None) to resolve + preflight, and for log attribution; defaults to ``adapter.harness``.
        task: prompt handed to the CLI as a single positional token (no shell → no injection).
        workspace: already-validated host path to run in (mounted RW at /workspace).
        extra_paths: already-validated additional RW host paths (mounted at /extra_1, /extra_2, …).
        permission_posture: already-authorized posture ('acceptEdits' in Phase 0).
        timeout: hard wall-clock seconds.
        pool: AgentPool (for settings; also the defensive-path preflight when adapter is None).
        caller_name: calling agent instance name (log attribution).
    """
    prepared = prepare_cli_agent_run(
        adapter=adapter, harness=harness, task=task, workspace=workspace,
        permission_posture=permission_posture, pool=pool, caller_name=caller_name,
        extra_paths=extra_paths, model=model)
    if prepared.early_result is not None:
        return prepared.early_result

    sem = _get_semaphore(prepared.cap)
    with sem:  # release guaranteed on every path from here to return
        container_name = prepared.container_name
        docker_cmd = prepared.docker_cmd
        clean_env = prepared.clean_env

        timed_out = False
        stdout = stderr = ''
        exit_code = -1

        # Per-harness minimum spacing (provider anti-ban). Held under the concurrency semaphore so
        # a burst cannot outrun the interval, and skipped entirely when the interval is 0/off.
        _wait_for_start_slot(prepared.harness,
                             _rate_limit_interval(getattr(pool, 'settings', None)))

        try:
            proc = subprocess.run(docker_cmd, env=clean_env, capture_output=True, text=True,
                                  timeout=timeout, encoding='utf-8', errors='replace')
            stdout = proc.stdout or ''
            stderr = proc.stderr or ''
            exit_code = proc.returncode
        except subprocess.TimeoutExpired as e:
            timed_out = True
            stdout = (e.stdout or b'').decode('utf-8', 'replace') if isinstance(e.stdout, bytes) else (e.stdout or '')
            stderr = (e.stderr or b'').decode('utf-8', 'replace') if isinstance(e.stderr, bytes) else (e.stderr or '')
            _kill_container(container_name)
            exit_code = 124  # conventional timeout exit code
        except OSError as e:
            # docker binary missing / spawn failure — surface as a clean error result.
            stderr = f'spawn failed: {e}'
            _kill_container(container_name)
            exit_code = 127

        log_path = _persist_log(caller_name=caller_name, harness=harness, exit_code=exit_code,
                                timed_out=timed_out, stdout=stdout, stderr=stderr,
                                requested_posture=permission_posture)
        return CliAgentResult(stdout=stdout, stderr=stderr, exit_code=exit_code,
                              timed_out=timed_out, log_path=log_path,
                              requested_posture=permission_posture)


def cli_agent_status(pool) -> dict[str, dict]:
    """Per-harness readiness snapshot for the Web UI + ``system_info`` render. Never raises.

    Shape: ``{harness: {enabled, auth_type, key_configured, image_present, quota_available,
    model}}`` plus ``authenticated`` for ``auth_type == 'oauth'`` harnesses.
      * ``auth_type`` is the adapter's declared auth model ('api_key' | 'oauth').
      * ``key_configured`` is ``None`` for key-less harnesses (``adapter.auth_env_var`` is None,
        e.g. antigravity's cached OAuth) and ``bool`` otherwise.
      * ``authenticated`` (OAuth only) is the TTL-cached credential-volume probe:
        True/False, or None when docker is unavailable or the volume is disabled.
      * ``image_present`` is a TTL-cached ``docker image inspect`` result (``None`` when docker
        itself is unavailable — indeterminate, not a hard "missing").
      * ``quota_available`` is always ``'unknown'`` in Phase 0; an adapter MAY add a
        ``probe_quota(self) -> str`` ('ok'|'exhausted'|'unknown') and any exception maps to 'unknown'.
      * ``rate_limit_seconds`` is the configured minimum spacing between starts of this harness
        (0 = off) and ``next_run_in_seconds`` is how long a new call would wait right now, so a
        caller can pace itself instead of queuing blind.
    """
    from agent_cascade.engine.cli_agent_adapters import get_adapter, registered_harnesses
    from agent_cascade.settings import cli_agent_default_image
    from config.secrets_loader import get_secret
    out: dict[str, dict] = {}
    _settings = getattr(pool, 'settings', None)
    _rate_limit = _rate_limit_interval(_settings)
    enabled_map = getattr(_settings, 'cli_agent_enabled', None) or {}
    images_map = getattr(_settings, 'cli_agent_images', None) or {}
    models_map = getattr(_settings, 'cli_agent_models', None) or {}
    for h in registered_harnesses():
        try:
            adapter = get_adapter(h)
            _auth = getattr(adapter, 'auth_env_var', None)
            auth_type = getattr(adapter, 'auth_type', 'api_key')
            key_configured = None if _auth is None else bool(get_secret(f'cli_{h}_key'))
            image = images_map.get(h) or cli_agent_default_image(h)
            image_present = _image_present_cached(image)
            _probe = getattr(adapter, 'probe_quota', None)
            if _probe is None:
                quota_available = 'unknown'
            else:
                try:
                    quota_available = _probe()
                except Exception:  # noqa: BLE001 — a failing probe is 'unknown', never fatal
                    quota_available = 'unknown'
            entry = {
                'enabled': bool(enabled_map.get(h, False)),
                'auth_type': auth_type,
                'key_configured': key_configured,
                'image_present': image_present,
                'quota_available': quota_available,
                'model': models_map.get(h),
                'rate_limit_seconds': _rate_limit,
                'next_run_in_seconds': round(_next_start_in(h, _rate_limit), 1),
            }
            if auth_type == 'oauth':
                vol = _resolve_auth_volume(pool, adapter)
                entry['authenticated'] = (_agy_auth_volume_populated(vol, image)
                                          if vol else None)
            out[h] = entry
        except Exception as e:  # noqa: BLE001 — status must never crash the caller
            logger.debug('cli_agent_status failed for %s: %s', h, e)
            out[h] = {'enabled': False, 'auth_type': 'api_key', 'key_configured': None,
                      'image_present': None, 'quota_available': 'unknown', 'model': None,
                      'rate_limit_seconds': _rate_limit, 'next_run_in_seconds': 0.0}
    return out
