"""Pytest configuration for AgentCascade test suite.

Provides test isolation fixtures so tests never touch production config files,
and local LLM auto-detection so integration tests can run against LM Studio /
Ollama without external API keys when a server is available, and skip cleanly
(with clear messages) when not.
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# Test isolation: unique instance ID + no console windows (set at IMPORT time)
# ---------------------------------------------------------------------------
# AGENT_CASCADE_INSTANCE_ID drives log/telemetry/console.log directory
# isolation (agent_cascade/instance_id.py).  Without it, AgentPools fall back
# to the production workspace and pollute the live zone.  We set a unique
# value per process so parallel xdist workers never collide.  The value must
# match ^[a-zA-Z0-9_]+$ (max 64 chars).
#
# Derivation: prefer the xdist worker id ("gw0", "gw1", ...) when present;
# otherwise fall back to the PID.  pytest-xdist forks workers after collection,
# so PYTEST_XDIST_WORKER is already set by the time this module is imported in
# each worker — giving every worker a distinct value from import time on.
def _derive_test_instance_id() -> str:
    worker = os.environ.get('PYTEST_XDIST_WORKER', '')
    if worker:
        suffix = f"test_{worker}"
    else:
        suffix = f"test_pid{os.getpid()}"
    return suffix[:64]


os.environ['AGENT_CASCADE_INSTANCE_ID'] = _derive_test_instance_id()

# Never pop a visible cmd window for async shell_cmd in tests.  This env var is
# an opt-out override read by agent_cascade/tools/custom/shell_cmd.py; it does
# NOT change production defaults (which still honor the pool toggle).
os.environ['AGENT_CASCADE_DISABLE_ASYNC_SHELL_CONSOLE_WINDOW'] = '1'

# Skill metrics store: SkillManager defaults to the CWD-relative
# agents/global/skills-metrics.json — the LIVE store (agent_cascade/skills/manager.py,
# AGENT_CASCADE_SKILLS_METRICS_FILE). AgentPool builds a manager on construction and flushes it
# on stop, so a test process (or a pool built at IMPORT time, before any fixture runs) would
# overwrite production ratings/load counters. Point every manager at a per-process temp file here;
# the autouse _isolate_skill_metrics_store fixture narrows it to a per-test file.
os.environ['AGENT_CASCADE_SKILLS_METRICS_FILE'] = str(
    Path(tempfile.gettempdir()) / f'agent_cascade_{_derive_test_instance_id()}' / 'skills-metrics.json')

# Default workspace: AgentPool's LoggerManager falls back to DEFAULT_WORKSPACE
# (agent_cascade/pool/logger_mgr.py:27) when built without an explicit workspace_dir, and
# detect_workspace_dir resolves that from AGENT_CASCADE_DEFAULT_WORKSPACE first
# (agent_cascade/shared_init.py:59, priority 1). Point it at a per-process temp dir so pool
# base_dir / instance log dirs land in temp instead of the project tree.
os.environ['AGENT_CASCADE_DEFAULT_WORKSPACE'] = str(
    Path(tempfile.gettempdir()) / f'agent_cascade_{_derive_test_instance_id()}' / 'workspace')

# Ensure the project root is on sys.path so top-level packages like `config`
# are importable in xdist workers (which don't inherit CWD from the launcher).
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from agent_cascade.llm.schema import SYSTEM, USER
from agent_cascade.prompts.dna import COMPRESSION_MARKER
from agent_cascade.runtime_state import state as _runtime_state

# ---------------------------------------------------------------------------
# BUG_0029 Phase 2 — process-global runtime state isolation (R1)
# ---------------------------------------------------------------------------
# runtime_state.state is a process-level singleton. Any test that mutates it must
# restore it, or the value leaks across tests (fatal under pytest -n auto where many
# files share one worker process). This autouse FUNCTION fixture snapshots vars(state)
# before each test and restores it after — per-test isolation, so a leaked mutation in
# one test can never contaminate its neighbours.


@pytest.fixture(autouse=True)
def _restore_runtime_state():
    """Snapshot and restore process-global runtime state (R1).

    Mutable attributes (sets, dicts) are copied by value so that in-test mutations
    don't leak. Lock objects are non-copyable and are left as-is — tests must not
    leave them locked (the security-handler tests use try/finally for this).
    """
    import copy
    _LOCK_TYPES = (type(_runtime_state.security_check_lock),
                   type(_runtime_state.security_execution_lock))
    snapshot = {}
    for key, value in vars(_runtime_state).items():
        if isinstance(value, _LOCK_TYPES):
            snapshot[key] = value  # locks: reference only (non-copyable)
        elif isinstance(value, (set, frozenset)):
            snapshot[key] = set(value)  # copy the set contents
        elif isinstance(value, dict):
            snapshot[key] = dict(value)  # shallow dict copy (values are scalars)
        else:
            snapshot[key] = value  # bools, ints, floats, strings: immutable
    # BUG_0180 follow-up: the Security-approval verdict cache is a mutable
    # process-singleton (reference-only in the snapshot above) — clear it before
    # AND after each test so a verdict populated by one test never
    # short-circuits a neighbour's guard (fatal under pytest -n, where many
    # files share one worker process).
    _approval_cache = getattr(_runtime_state, 'security_approval_cache', None)
    if _approval_cache is not None:
        _approval_cache.clear()
    yield
    for key, value in list(vars(_runtime_state).items()):
        if key in snapshot:
            setattr(_runtime_state, key, snapshot[key])
        else:
            try:
                delattr(_runtime_state, key)
            except AttributeError:
                pass
    if _approval_cache is not None:
        _approval_cache.clear()


@pytest.fixture(autouse=True)
def _neutralize_cli_agent_rate_limit(monkeypatch):
    """Disable the per-harness call_cli_agent start spacing (default 5 s) for every test.

    Production spaces one-shot run STARTS per harness so a burst cannot trip a provider's ban
    heuristics. Tests that spawn (real or faked docker) must not sleep, so the env-backed default
    is zeroed here and the per-harness clock is cleared. Tests that assert the limiter itself set
    ``cli_agent_rate_limit_seconds`` on their own settings double (which wins over this default).
    """
    monkeypatch.setattr('agent_cascade.settings.CLI_AGENT_RATE_LIMIT_SECONDS', 0.0, raising=False)
    try:
        from agent_cascade.engine.cli_agent_runner import _LAST_START_AT
        _LAST_START_AT.clear()
    except Exception:  # pragma: no cover — runner import is cheap; never fail collection
        pass


# ---------------------------------------------------------------------------
# Local LLM Auto-Detection — session-scoped probe at test startup
# ---------------------------------------------------------------------------

# LM Studio runs on the host machine; from inside Docker containers we reach it
# via host.docker.internal.  On bare-metal / WSL hosts, localhost works too.
_LOCAL_HOSTS = ('127.0.0.1', 'localhost', 'host.docker.internal')

# Endpoints to probe (ordered by preference)
_LOCAL_ENDPOINTS = [
    {
        'name': 'LM Studio',
        'port': 1234,
        'path': '/v1/models',
        'model_type': 'qwenvl_oai',
    },
    {
        'name': 'Ollama',
        'port': 11434,
        'path': '/v1/models',
        'model_type': 'qwenvl_oai',
    },
    {
        'name': 'vLLM / generic',
        'port': 8000,
        'path': '/v1/models',
        'model_type': 'qwenvl_oai',
    },
]

# Default lightweight models for testing (must be loaded on the server)
_DEFAULT_TEST_MODEL = 'qwen/qwen3-4b-2507'  # fast general-purpose
_DEFAULT_VL_TEST_MODEL = 'qwen/qwen3-vl-4b'  # vision + text


class _LocalLLMDetector:
    """Session-scoped detector that probes once and caches the result.

    Attributes
    ----------
    available : bool
        True when at least one local server responded with models.
    api_base : str | None
        Base URL of the first responsive endpoint (e.g. http://host.docker.internal:1234/v1).
    models : list[str]
        Full model ID list from that endpoint.
    name : str | None
        Human-readable server name ("LM Studio", "Ollama", …).
    """

    def __init__(self):
        self.available = False
        self.api_base: str | None = None
        self.models: list[str] = []
        self.name: str | None = None

    def probe(self, timeout: float = 5.0) -> bool:
        """Try each endpoint on each host; return True if one works."""
        for ep in _LOCAL_ENDPOINTS:
            for host in _LOCAL_HOSTS:
                url = f"http://{host}:{ep['port']}{ep['path']}"
                try:
                    import urllib.request
                    resp = urllib.request.urlopen(url, timeout=timeout)
                    data = json.loads(resp.read())
                    models = [m.get('id', m.get('name', '')) for m in data.get('data', [])]
                    if models:
                        self.available = True
                        self.api_base = f"http://{host}:{ep['port']}/v1"
                        self.models = models
                        self.name = ep['name']
                        return True
                except Exception:
                    continue
        return False


# Global detector instance — probed once at pytest_configure time
_local_llm_detector = _LocalLLMDetector()


def _local_tests_opted_in() -> bool:
    """Return True only when the user explicitly opted in to live local-LLM tests.

    Production-safety gate: the "local" server may be the production single-GPU
    llama.cpp box.  Running real LLM calls against it (model loads/unloads) must
    be a deliberate act, not a side-effect of mere reachability.
    """
    val = os.environ.get('AGENT_CASCADE_RUN_LOCAL_TESTS', '').strip().lower()
    return val in ('1', 'true', 'yes', 'on')


# ---------------------------------------------------------------------------
# Environment capability probes — evaluated ONCE per session, then cached
# ---------------------------------------------------------------------------
# These power the capability-based skip guards in pytest_collection_modifyitems
# (requires_docker / heavy_concurrency / windows_only). Probing once per session
# (not per test) keeps collection fast and matches the _local_llm_detector idiom
# above. See docs/ci_testing.md for what CI runs and why these exist.

_DOCKER_OK = None      # tri-state cache: None = not yet probed
_THREAD_LIMIT_OK = None  # cached thread-limit probe result (None = not yet probed)


def docker_available() -> bool:
    """True when a Docker CLI *and* a reachable daemon are present.

    Required by every test that constructs CodeInterpreter: __init__ calls
    _check_docker_availability() unconditionally (code_interpreter.py:730), which
    raises RuntimeError when the daemon is absent. Mocking subprocess in the test
    body does NOT avoid this — the check runs in the constructor.

    AGENT_CASCADE_DISABLE_DOCKER=1 forces False, so CI can deterministically
    exercise the skip path on a Docker-capable runner (e.g. GitHub Actions).
    """
    global _DOCKER_OK
    if _DOCKER_OK is None:
        if os.environ.get('AGENT_CASCADE_DISABLE_DOCKER', '').strip().lower() in ('1', 'true', 'yes', 'on'):
            _DOCKER_OK = False
        else:
            import subprocess
            try:
                r = subprocess.run(['docker', 'info'], capture_output=True, timeout=10)
                _DOCKER_OK = (r.returncode == 0)
            except (OSError, subprocess.SubprocessError):
                _DOCKER_OK = False
    return _DOCKER_OK


def thread_limit_ok(min_threads: int = 256) -> bool:
    """True when the platform can plausibly create `min_threads` OS threads.

    Used by the heavy_concurrency guard: a test that spawns ~100 raw threads is
    order-fragile when the process is near its thread ceiling. On Windows there is
    no RLIMIT_NPROC and no cgroup PID cap, so the test always runs on the dev
    platform.

    Checks BOTH limits, because they constrain thread creation independently:
      - RLIMIT_NPROC (per-user process/thread cap)
      - cgroup v2 ``pids.max`` / v1 ``pids/pids.max`` (container PID+thread cap)
    A sandbox can have an *infinite* RLIMIT_NPROC yet a low cgroup ``pids.max``
    (e.g. 100), which is what actually kills a 100-thread test with
    ``RuntimeError: can't start new thread`` — so checking RLIMIT_NPROC alone
    would miss it (see .agent_lessons/ac-ci-sandbox-thread-limit.md).

    Cached like docker_available() for consistency (the hook calls it once per
    session, but the probe may be reused elsewhere).
    """
    global _THREAD_LIMIT_OK
    if _THREAD_LIMIT_OK is not None:
        return _THREAD_LIMIT_OK
    limits = []
    try:
        import resource
        soft, _hard = resource.getrlimit(resource.RLIMIT_NPROC)
        if soft not in (resource.RLIM_INFINITY, -1):
            limits.append(soft)
    except (ImportError, ValueError):  # Windows: no RLIMIT_NPROC
        pass
    for path in ('/sys/fs/cgroup/pids.max', '/sys/fs/cgroup/pids/pids.max'):
        try:
            with open(path) as fh:
                val = fh.read().strip()
            if val.isdigit():  # 'max' == unlimited -> ignore
                limits.append(int(val))
        except OSError:
            pass
    _THREAD_LIMIT_OK = (True if not limits else min(limits) >= min_threads)
    return _THREAD_LIMIT_OK


def _find_text_model():
    """Find the best text model from detected local models.

    Priority order:
    1. Exact match for _DEFAULT_TEST_MODEL (prefer non-2507 variants if both exist)
    2. Any 'qwen3' or 'qwen2.5' model with 'vl' excluded (text-only models)
    3. First available non-embedding model as fallback
    """
    if not _local_llm_detector.available or not _local_llm_detector.models:
        return _DEFAULT_TEST_MODEL

    # Prefer exact match, but skip -2507 variants that are known to crash on LM Studio
    default = _DEFAULT_TEST_MODEL.replace('-2507', '')
    if default in _local_llm_detector.models:
        return default
    if _DEFAULT_TEST_MODEL in _local_llm_detector.models:
        return _DEFAULT_TEST_MODEL

    # Fallback: any model with 'qwen3' or 'qwen2.5' in name (text models, not VL)
    for m in _local_llm_detector.models:
        ml = m.lower()
        if 'vl' not in ml and ('qwen3' in ml or 'qwen2.5' in ml):
            return m

    # Last resort: first non-embedding model
    for m in _local_llm_detector.models:
        ml = m.lower()
        if 'embed' not in ml:
            return m

    return _DEFAULT_TEST_MODEL


def _find_vl_model():
    """Find the best VL model from detected local models.

    Priority order:
    1. Exact match for _DEFAULT_VL_TEST_MODEL
    2. Any model with 'vl' in its name (case-insensitive)
    3. Fall back to _DEFAULT_VL_TEST_MODEL if nothing found
    """
    if not _local_llm_detector.available or not _local_llm_detector.models:
        return _DEFAULT_VL_TEST_MODEL
    # Exact match first
    if _DEFAULT_VL_TEST_MODEL in _local_llm_detector.models:
        return _DEFAULT_VL_TEST_MODEL
    # Fallback: any model with 'vl' in name
    for m in _local_llm_detector.models:
        if 'vl' in m.lower():
            return m
    return _DEFAULT_VL_TEST_MODEL


def pytest_configure(config):
    """Auto-probe for local LLM servers when the test session starts."""
    _enable_worker_faulthandler()
    config.addinivalue_line(
        'markers',
        'skip_if_no_local: skip when no local LLM server is available or not opted in',
    )
    if _local_llm_detector.probe():
        if _local_tests_opted_in():
            print(f"\n[conftest] Local LLM found: {_local_llm_detector.name} "
                  f"({_local_llm_detector.api_base}) — {len(_local_llm_detector.models)} models")
        else:
            print(f"\n[conftest] Local LLM found ({_local_llm_detector.name}) — "
                  f"live tests SKIPPED (set AGENT_CASCADE_RUN_LOCAL_TESTS=1 to run them)")
    else:
        print('\n[conftest] No local LLM server detected — integration tests will be skipped')

    from tests import _flake_detect; _flake_detect.maybe_register_plugin(config)


@pytest.hookimpl
def pytest_xdist_auto_num_workers(config):
    """BUG_0418: RAM-proportional xdist worker count for `-n auto`.

    xdist calls this `firstresult` hook ONLY when `-n` is `auto`/`logical`
    (xdist/plugin.py), so an explicit numeric `-n` skips it entirely and user
    overrides win for free. Returning None defers to xdist's built-in CPU-count
    default. Uses `print` (not the terminal writer) because the terminal reporter
    does not yet exist at this hook stage — see the BUG_0036 note in
    pytest_sessionstart below. The `[conftest][BUG_0418]` transparency line is
    printed inside resolve_xdist_n() (it owns the available/nproc data it reports).
    """
    from tests.xdist_ram_balance import resolve_xdist_n
    return resolve_xdist_n()


def pytest_sessionstart(session):
    """BUG_0036: install the EBADF-tolerant terminal sink.

    MUST run at sessionstart, NOT configure: at pytest_configure time the
    terminal reporter does not exist yet (verified by live probe under -n 2 —
    tr=N/tw=N at configure, tr=Y/tw=Y with a real file at sessionstart, in both
    controller and workers). Installing earlier meant the defensive
    ``if real is not None`` guard always skipped, so the proxy was never applied
    and worker-side EBADF crashes (workers DO have tty+colorama StreamWrapper
    sinks) kept firing. See tests/_ebadf_sink.py.
    """
    from tests._ebadf_sink import install_tolerant_terminal_sink
    install_tolerant_terminal_sink(session.config)


def _enable_worker_faulthandler() -> None:
    """Enable faulthandler in every xdist worker so a native crash (segfault / fatal
    Python error) writes a real stack dump to a per-worker log file.

    Why: the suite intermittently loses an xdist worker mid-run (xdist reports
    INTERNALERROR `assert not crashitem` on a random in-flight test that passes fine
    in isolation — the named test is a victim, not the cause). Without faulthandler,
    a worker that dies from a native-level fault leaves NO traceback, making the root
    cause impossible to diagnose. With it, the next crash dumps every thread's stack
    (including the offending C frame) to `tests/_crash_dumps/<worker>.log`, turning an
    opaque flake into a diagnosable one.

    Diagnostic instrumentation only — changes no test behavior and has no effect when
    no crash occurs. faulthandler is stdlib; enabling it is safe in both the controller
    and each forked worker (PYTEST_XDIST_WORKER distinguishes them).
    """
    import faulthandler

    worker = os.environ.get('PYTEST_XDIST_WORKER', 'main')
    dump_dir = Path(__file__).resolve().parent / '_crash_dumps'
    try:
        dump_dir.mkdir(parents=True, exist_ok=True)
        log_path = dump_dir / f'{worker}.log'
        # Append mode so repeated runs accumulate; faulthandler keeps the fd open.
        log_file = open(log_path, 'a', buffering=1)  # line-buffered
        faulthandler.enable(file=log_file)
    except Exception:
        # Never let diagnostic setup break test collection/run.
        pass


def pytest_collection_modifyitems(config, items):
    """Apply capability-based skip markers to environment-gated tests.

    Two families of skips, both "minimum separation" (the test still runs by
    default when the resource is present):

    1. `skip_if_no_local` — skip unless a local LLM server is found AND the user
       opted in (AGENT_CASCADE_RUN_LOCAL_TESTS). Production-safety: the "local"
       server may be the production box.
    2. Capability markers (see the probes above + docs/ci_testing.md):
         - requires_docker   → skip when no Docker daemon
         - heavy_concurrency → skip when the OS thread limit is too low
         - windows_only      → skip off Windows (ctypes.WINFUNCTYPE et al.)
       These turn would-be environment failures on CI into clean skips.
    """
    if (not _local_llm_detector.available) or (not _local_tests_opted_in()):
        if not _local_llm_detector.available:
            reason = 'No local LLM server available (LM Studio / Ollama on localhost)'
        else:
            reason = ('Local LLM server present but live tests not opted in '
                      '(set AGENT_CASCADE_RUN_LOCAL_TESTS=1)')
        skip_marker = pytest.mark.skip(reason=reason)
        for item in items:
            if 'skip_if_no_local' in item.keywords:
                item.add_marker(skip_marker)

    # Capability-based skips (probes are cached — see docker_available /
    # thread_limit_ok above). Each marker is only applied when its resource is
    # genuinely unavailable, so the default Windows run is unchanged.
    if not docker_available():
        docker_skip = pytest.mark.skip(reason='Docker daemon not available (requires_docker)')
        for item in items:
            if 'requires_docker' in item.keywords:
                item.add_marker(docker_skip)
    if not thread_limit_ok():
        thread_skip = pytest.mark.skip(reason='OS thread limit too low for heavy concurrency (heavy_concurrency)')
        for item in items:
            if 'heavy_concurrency' in item.keywords:
                item.add_marker(thread_skip)
    if sys.platform != 'win32':
        win_skip = pytest.mark.skip(reason='Windows-only OS API (ctypes.WINFUNCTYPE) — runs on Windows only')
        for item in items:
            if 'windows_only' in item.keywords:
                item.add_marker(win_skip)


# ---------------------------------------------------------------------------
# Fixtures: real-AgentPool background-thread cleanup (prevents xdist worker crash)
# ---------------------------------------------------------------------------
#
# ROOT CAUSE of the intermittent "xdist worker crashed" INTERNALERROR:
# A real `AgentPool` (agent_cascade/pool/core.py) starts daemon background threads in
# __init__ — `_candidate_eval_thread` (skill-candidate-eval loop) and, when skill
# rebalancing is enabled, `_skill_rebalance_thread`. Tests that construct a REAL pool
# (API-server / e2e-security harnesses) often don't stop it, so the daemon threads keep
# running and ACCUMULATE across the many tests one xdist worker runs sequentially. After
# enough leaked loops pile up, one of them ticks against a half-torn-down resource and
# raises a native access violation (Windows 0xC0000005) that KILLS the whole worker
# process — faulthandler can't always flush, xdist reports `assert not crashitem` on a
# random in-flight test (a victim, not the cause), and the named test passes fine in
# isolation. Capping `-n` does NOT help (each worker leaks independently).
#
# FIX: an autouse fixture that records every real AgentPool created during a test (by
# wrapping __init__) and stops each on teardown, so no background threads leak between
# tests. This is test-layer only — it changes no production behavior.

# ---------------------------------------------------------------------------
# RAM guard: stop the suite before the host runs out of memory
# ---------------------------------------------------------------------------
#
# The xdist workers' RSS grows steadily over the course of the suite (test data
# accumulation: message lists, tool results, LLM history buffers). On a 64 GB
# host with 10-16 workers, free RAM can drop from 43 GB to <4 GB in ~5 minutes,
# triggering a Windows OOM crash (video driver hang, system freeze).
#
# This guard runs a daemon thread in the CONTROLLER process (conftest is imported
# by the controller, not the workers) that polls free RAM every 5 s and calls
# os._exit(2) when the threshold is breached. A pytest hook (pytest_runtest_logreport)
# does NOT work here because under xdist it runs in the worker processes, where
# pytest.exit only kills that one worker.
#
# Override the threshold with AGENT_CASCADE_RAM_GUARD_MB (default 2048).
# Do NOT set it to 0 for normal runs: disabling the guard re-risks a host OOM that
# can kill live agent sessions. For scoped runs keep a floor of at least 2048 MB.

_RAM_GUARD_THRESHOLD_MB = int(os.environ.get('AGENT_CASCADE_RAM_GUARD_MB', '2048'))


def _free_ram_mb() -> int:
    """Return free physical RAM in MB, or -1 on failure."""
    try:
        import subprocess as _sp
        r = _sp.run(
            ['powershell', '-NoProfile', '-Command',
             '[math]::Floor((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory/1024)'],
            capture_output=True, text=True, timeout=8,
        )
        return int(r.stdout.strip())
    except Exception:
        return -1


def _ram_guard_loop():
    """Daemon thread: poll free RAM every 5 s, os._exit(2) if below threshold."""
    import time
    while True:
        time.sleep(5)
        if _RAM_GUARD_THRESHOLD_MB <= 0:
            return
        free = _free_ram_mb()
        if free < 0:
            continue
        if free < _RAM_GUARD_THRESHOLD_MB:
            import sys
            print(
                f'\n[RAM GUARD] free RAM {free} MB < {_RAM_GUARD_THRESHOLD_MB} MB threshold. '
                f'Stopping suite to prevent host OOM crash.',
                file=sys.stderr, flush=True,
            )
            os._exit(2)


if _RAM_GUARD_THRESHOLD_MB > 0 and not os.environ.get('PYTEST_XDIST_WORKER'):
    import threading as _threading
    _ram_guard_thread = _threading.Thread(target=_ram_guard_loop, daemon=True, name='ram-guard')
    _ram_guard_thread.start()


@pytest.fixture(autouse=True)
def _stop_real_agent_pools():
    """Stop every real AgentPool created during this test so its daemon background
    threads (candidate-eval loop, rebalance pass) don't leak and accumulate across the
    tests a single xdist worker runs — the source of the intermittent worker crash.

    Wraps AgentPool.__init__ for the duration of the test to capture instances; on
    teardown sets pool.stopped = True (which signals the candidate-eval loop to exit)
    and briefly joins the threads so they're actually gone before the next test. All
    cleanup is best-effort and bounded — it must never fail or hang a test.
    """
    import threading

    created: list = []
    try:
        from agent_cascade.pool.core import AgentPool
    except Exception:
        # Pool not importable in this worker (e.g. secrets_loader unavailable) — nothing
        # to clean up; behave as a no-op fixture.
        yield
        return

    original_init = AgentPool.__init__

    def _tracking_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        created.append(self)

    AgentPool.__init__ = _tracking_init
    try:
        yield
    finally:
        AgentPool.__init__ = original_init
        for pool in created:
            try:
                pool.stopped = True  # signals candidate-eval loop + idle/async/memory-hint shutdown
            except Exception:
                pass
            # Full deterministic stop+join (work threads -> ZMQ clients -> term context).
            # Idempotent + bounded; a raising teardown is swallowed so it never hangs a test.
            try:
                pool.shutdown()
            except Exception:
                pass
            # Belt-and-suspenders bounded join so a stuck thread can't hang teardown (daemon
            # threads die with the process anyway; this just reclaims them promptly between
            # tests). Covers the idle-checker and the async-executor workers in addition to
            # the candidate-eval / rebalance / memory-hint threads. After shutdown() most of
            # these are already joined (idle._checker_thread is nulled),
            # so this is a safety net for any thread that outlived the bounded joins.
            candidates = [getattr(pool, attr, None) for attr in
                          ('_candidate_eval_thread', '_skill_rebalance_thread')]
            idle = getattr(pool, '_idle', None)
            if idle is not None:
                candidates.append(getattr(idle, '_checker_thread', None))
            mhm = getattr(pool, 'memory_hint_manager', None)
            if mhm is not None:
                candidates.append(getattr(mhm, '_worker', None))
            registry = getattr(pool, '_async_registry', None)
            if registry is not None:
                executor = getattr(registry, '_executor', None)
                for t in list(getattr(executor, '_threads', set())):
                    candidates.append(t)
            for t in candidates:
                if isinstance(t, threading.Thread) and t.is_alive():
                    try:
                        t.join(timeout=2.0)
                    except Exception:
                        pass


@pytest.fixture(autouse=True)
def _stop_real_memory_hint_managers():
    """Stop every real MemoryHintManager constructed during this test.

    `_stop_real_agent_pools` above only reaches managers that live on a real AgentPool,
    because that pool's .stopped setter is what calls manager.stop(). Managers built
    directly against a MagicMock pool — e.g. tests/memory_hint/test_memory_hint_e2e.py
    (:155-158) — leak their daemon 'memory-hint-worker', since a fake pool never signals
    shutdown. This mirrors that fixture at the manager level: capture instances via
    __init__, then on teardown stop() (enqueues the exit sentinel the worker observes in
    its 0.5s get()) + a bounded join so the worker is reclaimed before the next test.
    Mirrors the sentinel double-stop safety: stop() is safe to call twice. Best-effort and
    bounded — it must never fail or hang a test.
    """
    import threading

    created: list = []
    try:
        from agent_cascade.memory_hint.manager import MemoryHintManager
    except Exception:
        # Manager not importable in this worker — nothing to clean up; no-op fixture.
        yield
        return

    original_init = MemoryHintManager.__init__

    def _tracking_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        created.append(self)

    MemoryHintManager.__init__ = _tracking_init
    try:
        yield
    finally:
        MemoryHintManager.__init__ = original_init
        for mgr in created:
            try:
                mgr.stop()  # sentinel → worker breaks out of _run within its 0.5s poll
            except Exception:
                pass
            worker = getattr(mgr, '_worker', None)
            if isinstance(worker, threading.Thread) and worker.is_alive():
                try:
                    worker.join(timeout=2.0)
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Diagnostic: per-test live-thread counter (gated by AC_TRACE_HANDLES=1)
# ---------------------------------------------------------------------------
# Investigates the intermittent xdist worker crash. Leaked daemon background threads
# (one per real AgentPool / agent instance) are the leading suspect, so this logs the
# process's live thread count after each test to tests/_crash_dumps/<worker>_threads.log
# ("<seq> <thread_count> <test_id>"). A monotonic rise across a worker's run = thread
# leak; a flat line = threads are being cleaned up. Off by default (zero overhead).

@pytest.fixture(autouse=True)
def _trace_handle_count(request):
    if not os.environ.get('AC_TRACE_HANDLES'):
        yield
        return
    import threading as _threading

    def _threads() -> int:
        # Thread count is a reliable proxy for leaked background resources (each leaked
        # daemon thread holds handles/FDs). Win32 GetProcessHandleCount via ctypes is
        # unreliable on this setup, so we track live threads instead.
        return _threading.active_count()

    worker = os.environ.get('PYTEST_XDIST_WORKER', 'main')
    log_path = Path(__file__).resolve().parent / '_crash_dumps' / f'{worker}_threads.log'
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    seq_file = log_path.with_suffix('.seq')
    try:
        seq = int(seq_file.read_text().strip()) if seq_file.exists() else 0
    except Exception:
        seq = 0
    yield
    seq += 1
    try:
        with open(log_path, 'a', buffering=1) as f:
            f.write(f"{seq} {_threads()} {request.node.name}\n")
        seq_file.write_text(str(seq))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# BUG_0293 — neutralize the per-create_app media-cleanup scheduler thread
# ---------------------------------------------------------------------------
# api_server.create_app() calls start_media_cleanup_scheduler() (api_server.py:
# 2777), which spawns a daemon 'media-cleanup-scheduler' thread that sleeps for
# interval_hours (6h) and has NO stop signal — it is unreclaimable from outside.
# create_app() runs once per API-server / E2E test (test_api_endpoints.py has
# 40+ calls alone), so one thread leaks per test. The BUG_0293 checkpoint
# histogram shows it jump 0 -> 30 between tests 500 and 1000 (64% of live
# threads), the direct cause of the serial run hitting `can't start new thread`
# around test ~3,900. The scheduler only deletes media older than 30 days and no
# test asserts on it, so it is neutralized for the whole test session: the stub
# still returns a Thread (the documented return type is preserved, and callers
# ignore it anyway) but never starts it, so no live thread accumulates. api_server
# re-resolves the symbol from the module inside create_app, so patching the module
# attribute covers every caller regardless of fixture ordering. Test-layer only —
# production behavior is unchanged.

@pytest.fixture(scope='session', autouse=True)
def _neutralize_media_cleanup_scheduler():
    """Neutralize the leaked media-cleanup-scheduler daemon thread (BUG_0293)."""
    import threading as _threading
    try:
        import agent_cascade.utils.media_utils as _mu
    except Exception:
        yield
        return
    original = getattr(_mu, 'start_media_cleanup_scheduler', None)
    if original is None:
        yield
        return

    def _noop_scheduler(*args, **kwargs):
        # Inert: return an unstarted Thread so the call contract holds, but spawn
        # no live thread. Daemon threads leak a copy per create_app() otherwise.
        return _threading.Thread(target=lambda: None,
                                 name='media-cleanup-scheduler', daemon=True)

    _mu.start_media_cleanup_scheduler = _noop_scheduler
    try:
        yield
    finally:
        _mu.start_media_cleanup_scheduler = original


@pytest.fixture(scope='session', autouse=True)
def _neutralize_skill_rebalance():
    """Neutralize the pool's ``skill-rebalance`` background daemon (agentpool-rss / leak-researcher-3).

    ``pool/core.py`` spawns a ``skill-rebalance`` daemon whose target is
    ``SkillManager.rebalance_active_skills``. In the test environment that one-shot can fail to
    return (exact block site unattributed — there is no direct network call in agent_cascade/skills/,
    so the FINDINGS "offline model_server" theory was never confirmed against the code), leaving
    ``shutdown()``'s ``_skill_rebalance_thread.join(2.0)`` to always time out. A still-live thread is a
    process-level GC root, so every real AgentPool (and its skill graph) stays reachable for the life
    of the worker — the dominant source of per-worker RSS growth.

    The stub is DISCRIMINATE: it no-ops only invocations running on the thread named
    'skill-rebalance' (the pool's one-shot). Direct unit calls to rebalance_active_skills — e.g. the
    ~50 assertions in test_skills_system.py that read the returned dict — reach the real method and
    its real result. Test-session-scoped, restored in teardown; production behavior is unchanged."""
    try:
        import threading as _threading
        from agent_cascade.skills.manager import SkillManager
    except Exception:
        yield
        return
    original = SkillManager.rebalance_active_skills

    def _neutralized(self, *args, **kwargs):
        # Only the pool's named one-shot thread is interrupted; everything else is real behavior.
        if _threading.current_thread().name == 'skill-rebalance':
            return None
        return original(self, *args, **kwargs)

    SkillManager.rebalance_active_skills = _neutralized
    try:
        yield
    finally:
        SkillManager.rebalance_active_skills = original


# ---------------------------------------------------------------------------
# BUG_0293 — live-thread checkpoint counter + session-end histogram
# ---------------------------------------------------------------------------
# Serial (`-n 0`) full-suite runs used to abort at ~3,900 tests with
# `RuntimeError: can't start new thread` raised from pytest-timeout's
# `timer.start()`. The process hit the host thread limit because daemon
# threads from test-spawned services accumulated across the single long-lived
# process instead of being torn down per test.
#
# This hook makes the leak (and any future regression of it) diagnosable from
# the run log alone, at near-zero cost: we sample `threading.active_count()`
# plus a top thread-name histogram every 500 tests (a modulo counter — no
# per-test `enumerate()`), append it to a per-worker checkpoint file, and at
# session end emit the peak thread count and the dominant thread names. The
# histogram names the leaking subsystem (e.g. a growing `Thread-N`/`Timer-N`
# family = uncanceled timers; a named service family = a stopped-lease gap),
# so the next exhaustion is pinpointed without re-running the whole suite.
#
# Written under `_crash_dumps/<worker>_thread_leaks.log` alongside the
# existing handle-trace output. Best-effort: never raises into the test loop.

try:
    _THREAD_LEAK_INTERVAL = max(1, int(os.environ.get('AC_THREAD_LEAK_INTERVAL', '500') or '500'))
except ValueError:  # never raise into the test loop on a bad operator knob
    _THREAD_LEAK_INTERVAL = 500
_thread_leak_state = {'count': 0, 'peak': 0}


def _thread_leak_log_path() -> Path:
    worker = os.environ.get('PYTEST_XDIST_WORKER', 'main')
    return Path(__file__).resolve().parent / '_crash_dumps' / f'{worker}_thread_leaks.log'


def _thread_hist_top(limit: int = 12) -> list:
    """(name, count) pairs for the most common thread names, most frequent first."""
    from collections import Counter
    import threading as _threading
    names = Counter(t.name for t in _threading.enumerate())
    return names.most_common(limit)


def pytest_runtest_logreport(report):
    """Cheap thread-leak checkpoint: count one per executed test, sample every N.
    """
    if report.when != 'call':
        return
    state = _thread_leak_state
    state['count'] += 1
    if state['count'] % _THREAD_LEAK_INTERVAL:
        return
    try:
        import threading as _threading
        count = _threading.active_count()
        state['peak'] = max(state['peak'], count)
        top = _thread_hist_top()
        log_path = _thread_leak_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        top_str = ', '.join(f"{name}x{n}" for name, n in top[:8])
        with open(log_path, 'a', buffering=1) as f:
            f.write(f"tests={state['count']} live_threads={count} top=[{top_str}]\n")
    except Exception:
        pass  # instrumentation must never break a test run


# Threads legitimately alive at session end — created once, never accumulate, or are
# transient per-test timers. Anything NOT matching these is reported as a possible leak
# by the soft-warn guard in pytest_sessionfinish below. Deliberately NOT allowlisted:
# accumulating background threads this guard is meant to catch (watch_stream-reader,
# memory-hint-worker, IdleAgentChecker, skill-rebalance, skill-candidate-eval,
# state-restore_*).
_THREAD_LEAK_GUARD_ALLOW = frozenset({'MainThread', 'code-interpreter-watchdog', 'ram-guard'})
_THREAD_LEAK_GUARD_ALLOW_PREFIXES = ('pytest_timeout',)


def _thread_leak_guard_counts():
    """Counter of non-allowlisted live thread names (the leak report). Best-effort."""
    import threading
    from collections import Counter
    return Counter(
        t.name for t in threading.enumerate()
        if t.name not in _THREAD_LEAK_GUARD_ALLOW
        and not t.name.startswith(_THREAD_LEAK_GUARD_ALLOW_PREFIXES)
    )


def pytest_sessionfinish(session, exitstatus):
    """One-line thread summary so any run's log carries peak + dominant names."""
    state = _thread_leak_state
    if not state['count']:
        return
    try:
        import threading as _threading
        final_count = _threading.active_count()
        state['peak'] = max(state['peak'], final_count)
        top = _thread_hist_top()
        top_str = ', '.join(f"{name}x{n}" for name, n in top[:5])
        summary = (f"[thread-leak] executed={state['count']} "
                   f"peak_threads={state['peak']} final_threads={final_count} "
                   f"top=[{top_str}]")
        log_path = _thread_leak_log_path()
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, 'a', buffering=1) as f:
                f.write(summary + '\n')
        except Exception:
            pass
        print('\n' + summary)
    except Exception:
        pass

    # BUG_0318 D1 — leak visibility guard. Records leaked non-allowlisted threads and
    # soft-warns at session end so a thread-leak regression is visible in any run's log.
    # Best-effort BY DESIGN: it MUST NOT hard-fail (a hard-fail would make the guard
    # itself a flake source); promoting it to a real gate is a later follow-up.
    try:
        counts = _thread_leak_guard_counts()
        leaked_total = sum(counts.values())
        if leaked_total:
            leaked_str = ', '.join(f"{name}x{n}" for name, n in counts.most_common(8))
            guard_line = (f"[thread-leak-GUARD] leaked_threads={leaked_total} "
                          f"top=[{leaked_str}]")
            log_path = _thread_leak_log_path()
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(log_path, 'a', buffering=1) as f:
                    f.write(guard_line + '\n')
            except Exception:
                pass
            import logging
            logging.warning(guard_line)
            print('\n' + guard_line)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Fixtures: local LLM configuration dicts
# ---------------------------------------------------------------------------


@pytest.fixture(scope='session')
def local_llm_available():
    """Return True if a local LLM server was detected at session start."""
    return _local_llm_detector.available


@pytest.fixture(scope='session')
def local_llm_api_base():
    """Base URL of the detected local LLM endpoint (e.g. http://host.docker.internal:1234/v1).

    Raises pytest.skip if no server was found.
    """
    if not _local_llm_detector.available:
        pytest.skip('No local LLM server available')
    return _local_llm_detector.api_base


@pytest.fixture(scope='session')
def local_llm_models():
    """List of model IDs available on the detected local endpoint."""
    if not _local_llm_detector.available:
        pytest.skip('No local LLM server available')
    return _local_llm_detector.models


@pytest.fixture
def local_llm_cfg(local_llm_api_base):
    """LLM config dict pointing to a lightweight text model on the local server.

    Use this fixture in integration tests instead of hardcoding DashScope / OpenAI keys.
    Example::

        def test_chat(local_llm_cfg):
            llm = get_chat_model(local_llm_cfg)
            response = llm.chat(messages=[Message('user', 'hello')])
    """
    return {
        'model': _find_text_model(),
        'model_server': local_llm_api_base,
        'api_key': 'EMPTY',
        'model_type': 'qwenvl_oai',
    }


@pytest.fixture
def local_vl_llm_cfg(local_llm_api_base):
    """LLM config dict pointing to a vision+text model on the local server.

    Use this for tests that need multimodal capabilities (image understanding).
    """
    return {
        'model': _find_vl_model(),
        'model_server': local_llm_api_base,
        'api_key': 'EMPTY',
        'model_type': 'qwenvl_oai',
    }


@pytest.fixture
def local_llm_cfg_with_retry(local_llm_cfg):
    """Like local_llm_cfg but with relaxed retry settings for CI environments."""
    cfg = dict(local_llm_cfg)
    cfg.setdefault('generate_cfg', {})['max_retries'] = 2
    return cfg


# ---------------------------------------------------------------------------
# Fixtures: tool_utils tests (lightweight cache-pool fakes)
# ---------------------------------------------------------------------------


class _FakeCachePool:
    """Minimal fake cache pool for testing (mimics ArgumentCachePool)."""

    def __init__(self):
        self.enabled = True
        self._entries = {}  # index -> value

    def get(self, n):
        return self._entries.get(n)

    def add(self, kind, label, value, threshold=0):
        idx = len(self._entries) + 1
        entry = type('Entry', (), {'value': value})()
        self._entries[idx] = entry
        return idx


class _FakeInstance:
    """Minimal fake instance with a cache_pool.

    Used by tool_utils fixtures (pool_with_tool_args). For compression tests,
    prefer the richer `MockAgentPool` / `MockInstance` classes below.
    """

    def __init__(self):
        self.cache_pool = _FakeCachePool()


class _FakeAgentPool:
    """Minimal fake agent pool with an instance_conversations map for testing."""

    def __init__(self):
        self.instance_conversations = {}


# ---------------------------------------------------------------------------
# Fixtures: compression tests (MockInstance, MockAgentPool)
# ---------------------------------------------------------------------------


class MockInstance:
    """Minimal mock of AgentInstance for compression tests."""

    def __init__(self, conversation: List[Any]):
        self.conversation = list(conversation)


class _MockInstanceConversationMapping(Dict[str, List[Any]]):
    """Dict subclass that syncs writes to instances[name].conversation immediately.

    Mirrors production AgentPool.instance_conversations behavior: the mapping is
    a view onto instance.conversation lists, not separate storage.
    """

    def __init__(self, pool: 'MockAgentPool'):
        super().__init__()
        self._pool = pool

    def __getitem__(self, key: str) -> List[Any]:
        inst = self._pool.instances.get(key)
        if inst is None:
            return []
        return list(inst.conversation)

    def __setitem__(self, key: str, value: List[Any]) -> None:
        inst = self._pool.instances.get(key)
        if inst is not None:
            inst.conversation[:] = list(value)

    def __contains__(self, key: object) -> bool:
        return key in self._pool.instances


class MockAgentPool:
    """Mock AgentPool for compression tests.

    ⚠️ WARNING: This is a SIMULATION, not the real AgentPool. It implements only
    the subset of methods used by compress_context and helpers. If production code
    changes its target-set calculation or marker detection logic, this mock must be
    updated in parallel — divergence will go undetected because tests validate against
    the mock's behavior, not the real pool's.

    For higher-fidelity compression testing that uses the actual AgentPool, see
    test_compression_no_duplication.py which runs against production code.

    Method correspondence with production (agent_pool.py):
    - get_compression_target_set_from_conversation() → lines 2125-2142
    - find_last_marker() → lines 2514-2527
    """

    def __init__(self, history: Optional[List[Any]] = None):
        self.instance_name: str = 'TestAgent'
        self.instances: Dict[str, MockInstance] = {}
        self.instance_conversations = _MockInstanceConversationMapping(self)

        # Create TestAgent instance with the provided history
        if history is not None:
            self.instances['TestAgent'] = MockInstance(history)

    @staticmethod
    def _msg_field(msg: Any, field: str, default: Any = '') -> Any:
        """Extract a field from a message (dict or Message object)."""
        return msg.get(field, default) if isinstance(msg, dict) else getattr(msg, field, default)

    def get_conversation(self, agent_name: str) -> List[Any]:
        """Get the conversation list for an agent. Returns empty list if not found."""
        inst = self.instances.get(agent_name)
        if inst is None:
            return []
        return list(inst.conversation)

    def get_compression_target_set(self, instance_name: str):
        """Returns (active_start_idx, active_set, latest_summary_idx) for compression.

        Delegates to get_compression_target_set_from_conversation after fetching conv.
        Matches production logic from agent_pool.py:2093-2123.
        """
        conv = self.get_conversation(instance_name)
        if not conv:
            return 0, [], -1

        return self.get_compression_target_set_from_conversation(instance_name, conv)

    def get_compression_target_set_from_conversation(self, instance_name: str, conv: List[Any]):
        """Like get_compression_target_set but accepts a pre-fetched conversation snapshot.

        Matches production logic from agent_pool.py:2125-2142:
        - Skip SYSTEM+U0 unless a compression marker exists.
        - When marker exists, active starts right after it.
        """
        if not conv:
            return 0, [], -1

        latest_marker = self.find_last_marker(conv)

        if latest_marker >= 0:
            active_start_idx = latest_marker + 1
        else:
            # Skip system message at index 0 AND first user message (U0)
            first_role = self._msg_field(conv[0], 'role')
            active_start_idx = 2 if first_role == SYSTEM else 1

        active_set = conv[active_start_idx:]
        return active_start_idx, active_set, latest_marker

    @staticmethod
    def find_last_marker(history: List[Any]) -> int:
        """Find the index of the last COMPRESSION_MARKER message in a conversation.

        Only considers messages with role=USER (compression markers are user messages).
        Returns -1 if no marker is found.
        Matches production logic from agent_pool.py:2514-2527.
        """
        for i in range(len(history) - 1, -1, -1):
            msg = history[i]
            role = MockAgentPool._msg_field(msg, 'role')
            content = MockAgentPool._msg_field(msg, 'content')
            # Only consider USER messages (compression markers are always user role)
            if role == USER and isinstance(content, str) and content.startswith(COMPRESSION_MARKER):
                return i
        return -1

    def slice_history_for_llm(self, history):
        """Derive the [SYS][U0][markers][tail] working set from a conversation.

        Mirrors production ConversationMixin.slice_history_for_llm (minus the spine-ToC
        message, which the guard never passes). The min-usage guard measures this culled
        working set, so the mock must reproduce the superset→working-set reduction or the
        guard basis cannot be exercised against the mock.
        """
        if not history:
            return []

        marker_indices = [
            i for i in range(len(history))
            if isinstance(self._msg_field(history[i], 'content'), str)
            and self._msg_field(history[i], 'content').startswith(COMPRESSION_MARKER)
        ]
        if not marker_indices:
            return list(history)  # No markers — nothing to slice

        first_role = self._msg_field(history[0], 'role')
        has_system = (first_role == SYSTEM)
        expected_start = 1 if has_system else 0

        first_marker_pos = marker_indices[0]
        last_marker_idx = marker_indices[-1]
        markers_stacked = (first_marker_pos <= expected_start + 1 and
                           last_marker_idx == first_marker_pos + len(marker_indices) - 1)

        if markers_stacked and first_marker_pos == expected_start + 1:
            intervening = history[expected_start]
            int_role = self._msg_field(intervening, 'role')
            int_content = self._msg_field(intervening, 'content')
            if int_role != 'user' or (isinstance(int_content, str) and int_content.startswith(COMPRESSION_MARKER)):
                markers_stacked = False

        if markers_stacked:
            return list(history)  # Already culled — return a copy

        tail = list(history[last_marker_idx + 1:])
        marker_msgs = [history[i] for i in marker_indices]

        u0 = None
        for msg in history[:last_marker_idx]:
            msg_role = self._msg_field(msg, 'role')
            msg_content = self._msg_field(msg, 'content')
            if msg_role == 'user' and not (isinstance(msg_content, str) and msg_content.startswith(COMPRESSION_MARKER)):
                u0 = msg
                break

        result = []
        if has_system:
            result.append(history[0])
        if u0:
            result.append(u0)
        result.extend(marker_msgs)
        result.extend(tail)
        return result

    def get_agent(self, name: str):
        """Return None — tests mock invoke_compression_agent directly.

        Returning a MagicMock for Compressor causes issues because core.py
        inspects comp_agent.llm.generate_cfg.get('max_input_tokens'), and
        MagicMock returns another MagicMock which breaks numeric comparisons.
        """
        return None

    def load_agent(self, name: str) -> None:
        """No-op — tests mock invoke_compression_agent directly."""
        pass


# ---------------------------------------------------------------------------
# Fixtures: isolated config directory
# ---------------------------------------------------------------------------


@pytest.fixture(scope='session', autouse=True)
def _test_config_baseline(tmp_path_factory):
    """Keep AGENT_CASCADE_TEST_CONFIG_DIR set for the WHOLE session, not just per test.

    Module/session-scoped fixtures are set up BEFORE function-scoped fixtures, so a
    module-scoped app or pool (e.g. ``tests/test_api_endpoints.py::test_app``) builds its
    ``APIRouter`` while no per-test directory exists yet. If the variable were unset at that
    moment, the router would resolve to the REAL workspace config dir: it would READ the
    live endpoint list (real LLM traffic) and any ``_save()`` would overwrite the user's
    real ``config/api_endpoints.json``. This baseline makes the never-touch-real-config
    guarantee hold at every point of the session, including between tests.
    """
    baseline = tmp_path_factory.mktemp('test_config_session')
    previous = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
    os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = str(baseline)
    yield baseline
    if previous is None:
        os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
    else:
        os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = previous


@pytest.fixture(autouse=True)
def isolated_config_dir(tmp_path, _test_config_baseline):
    """Point AGENT_CASCADE_TEST_CONFIG_DIR at a FRESH temp directory for EACH test.

    This keeps every test's ``config/api_endpoints.json`` and ``config/session_state.json``
    private. It must not be session-scoped: ``APIRouter._load()`` merges a persisted
    ``default_llm_cfg`` (model, ``model_server``, ``max_input_tokens``, sampling, ...) OVER
    the cfg passed to ``__init__``, so a shared directory makes that config process-global -
    whichever test saved last changes every later test's Tier-4 default and compression
    limit (BUG_0296; the BUG_0292 freshness test was one symptom).

    Scope interactions matter: module-scoped fixtures (``test_app`` and friends) are built
    before this fixture for a given test, so they keep the session baseline directory, while
    everything created inside a test gets the private per-test directory. Teardown restores
    the baseline (never "unset"), so a test that leaks its own value - ``tests/stress``
    does - cannot hand it to the next test.

    The directory is created lazily by the writers (``APIRouter._save``/``_load`` and
    ``session_state_store`` both mkdir their parent), so tests that never touch config see
    no extra files in ``tmp_path``.

    Tests that need their own layout still patch this variable (see the ``router`` fixture
    below and ``tests/test_api_router_persistence.py``); the autouse fixture only guarantees
    each test STARTS from a clean directory.
    """
    test_config = tmp_path / 'test_config'
    os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = str(test_config)
    yield test_config
    os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = str(_test_config_baseline)


@pytest.fixture(scope='session', autouse=True)
def isolated_instance_id():
    """Set a UNIQUE AGENT_CASCADE_INSTANCE_ID per parallel worker for the test session.

    WHY: agent_cascade/instance_id.py uses this env var to suffix log/telemetry/console.log
    directories.  When empty, AgentPools fall back to the production workspace and pollute
    the live zone; when shared across xdist workers, parallel runs collide on the same files.
    Setting a per-worker value here (before any pool/logger is constructed) keeps each worker's
    logs isolated in its own instance directory and leaves the production zone untouched.

    The value is also set at module import time (see top of this file); this fixture re-derives
    it so it stays correct even if the env var was unset/cleared by the time fixtures run.
    """
    os.environ['AGENT_CASCADE_INSTANCE_ID'] = _derive_test_instance_id()
    yield os.environ['AGENT_CASCADE_INSTANCE_ID']


# ---------------------------------------------------------------------------
# Fixtures: hermetic SkillManager (test isolation — see plans/test_isolation_AUDIT_PLAN.md)
# ---------------------------------------------------------------------------

from agent_cascade.settings import SKILLS_DISABLED  # noqa: E402
from agent_cascade.skills.manager import SkillManager  # noqa: E402


def make_hermetic_skill_manager(tmp_path, with_skill_paths=False):
    """Build a SkillManager fully isolated from every production artifact.

    ``SkillManager.__init__`` reads the REAL ``agents/global/skills-metrics.json`` into
    ``_metrics`` / ``_disabled_names`` (every status==inactive name) and sets the durable
    ``_global_activity_turns`` clock BEFORE a test can redirect the path — so those fields
    leak production state. Redirect all four write roots to a per-test tmp tree and reset
    the __init__-loaded fields tests assume start clean:

    - ``_metrics = {}``            → no production ratings leak into assertions
    - ``_disabled_names = SKILLS_DISABLED`` → drop production status=inactive names so
      ``discover()`` sees the full real registry regardless of what the live file says
      (this is what makes the discovery tests order-independent)
    - ``_global_activity_turns = 0`` → frozen clock at 0

    ``_skill_paths`` is left as ``[]`` by default: only ``discover()`` populates it
    (``manager.py:1688``), and wiring it unconditionally would flip
    ``_ensure_discovered()`` from a no-op into a real ``discover()`` for every
    existing caller. Pass ``with_skill_paths=True`` to point ``_skill_paths`` at the
    redirected ``_production_skills_dir`` so disk-derived helpers scan the tmp tree
    instead of an empty corpus.

    Without ``with_skill_paths=True`` (or an explicit ``discover()``) these helpers
    stay VACUOUS — they read ``_skill_paths``, not the redirected write roots, so
    they return empty results regardless of what the test seeded, and assertions
    against them cannot fail (BUG_0693):

    - ``_servable_skill_names()`` — servable one-level names on disk
    - the metrics-prune disk walk (``_skill_paths`` roots)
    - ``_ensure_discovered()`` — no-op while ``_skill_paths`` is empty
    - ``_find_servable_skill_path()`` — cold-process guard returns ``None``

    (``_candidate_dirs()`` — used by ``archive_cold_skills()`` — reads
    ``_candidates_dir`` / ``_production_skills_dir``, which ARE redirected
    above, so archive-cold scans are NOT vacuous.)

    Tests that need a specific disabled name re-add it via ``disable_skill()`` / seeding.
    See [[skill-manager-hermetic-test-fixture]] and [[constructor-loads-state-before-redirect-leak]].
    """
    m = SkillManager()
    base = tmp_path / 'agents' / 'global'
    m._metrics_file = base / 'skills-metrics.json'
    m._pending_dir = base / 'pending-skills'
    m._candidates_dir = base / 'candidates'
    m._production_skills_dir = base / 'skills'
    if with_skill_paths:
        m._skill_paths = [m._production_skills_dir]
    # Reset fields __init__ populated from the REAL file (tests need a frozen/clean default):
    with m._metrics_lock:
        m._metrics = {}                       # don't leak production ratings into tests
    m._disabled_names = set(SKILLS_DISABLED)  # drop production status=inactive names so discover() sees all real skills
    m._global_activity_turns = 0              # frozen clock at 0 (mirrors _rebalance_manager)
    return m


@pytest.fixture
def hermetic_skill_manager(tmp_path):
    """Fixture wrapper around :func:`make_hermetic_skill_manager` for tests that take a manager."""
    return make_hermetic_skill_manager(tmp_path)


@pytest.fixture(autouse=True)
def _isolate_skill_metrics_store(tmp_path, monkeypatch):
    """Point every SkillManager built during a test at a per-test metrics store.

    ``SkillManager.__init__`` defaults its store to the CWD-relative
    ``agents/global/skills-metrics.json``, ``AgentPool.__init__`` builds one (pool/core.py:260)
    and ``pool.stopped = True`` flushes it (pool/core.py:446). Tests therefore wrote the LIVE
    store: a test-only or empty snapshot could replace the production ratings/load counters
    whenever the suite ran (BUG_0286). The env override keeps every pool/discovery test
    behaving exactly as before while making the metrics path a throwaway temp file. Tests that
    need a specific store still assign ``manager._metrics_file`` explicitly — that always wins.
    """
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE',
                       str(tmp_path / 'agents' / 'global' / 'skills-metrics.json'))
    yield


# ---------------------------------------------------------------------------
# Fixtures: token_cache tests
# ---------------------------------------------------------------------------


@pytest.fixture
def short_ttl_cache():
    """AgentTokenCache with a 1-second TTL for fast expiration tests."""
    from agent_cascade.utils.token_cache import AgentTokenCache
    return AgentTokenCache(ttl=1)


@pytest.fixture
def normal_ttl_cache():
    """AgentTokenCache with the default 300-second TTL (used by thread-safety tests)."""
    from agent_cascade.utils.token_cache import AgentTokenCache
    return AgentTokenCache()


# ---------------------------------------------------------------------------
# Fixtures: tool_utils and streaming_tool_resolution tests
# ---------------------------------------------------------------------------


@pytest.fixture
def agent_pool():
    """Minimal fake AgentPool with instance_conversations for cache-pool tests."""
    return _FakeAgentPool()


# ---------------------------------------------------------------------------
# Shared router-cascade breaker fixtures + helpers
# ---------------------------------------------------------------------------
# These were originally defined in tests/test_router_cascade_breaker.py and reused by
# the opt-in stress file (tests/test_router_cascade_breaker_stress.py) via
# ``pytest_plugins``. That mechanism is FRAGILE: pointing pytest_plugins at a test
# module does not reliably register its fixtures when both files are collected in one
# session (combined runs → "fixture 'router' not found"). The canonical pattern for
# cross-module fixture sharing is conftest.py — fixtures defined here are auto-available
# to every test under tests/ regardless of collection order. Plain helper functions
# (not fixtures) are still imported by name from this module in each test file.

import http.server as _http_server  # noqa: E402
import threading as _threading  # noqa: E402
from unittest.mock import patch as _patch  # noqa: E402

from agent_cascade.api_router import APIEndpoint as _APIEndpoint
from agent_cascade.api_router import APIRouter as _APIRouter  # noqa: E402
from agent_cascade.retry_policy import RetryPolicy as _RetryPolicy  # noqa: E402

# Fast retry policy — minimal backoff so breaker tests run quickly.
FAST_RETRY_POLICY = _RetryPolicy(
    retry_max_attempts=3,
    base_delay=0.01,
    max_delay=0.05,
    jitter_factor=0.0,
    endpoint_max_retries=1,
)

# Base-scoped busy signature: the SERVER is saturated (connection cap / queue), so every
# model on that base is affected and the per-base breaker is the right response.
BUSY_ERR_TEXT = '503 - Too many concurrent connections'
# Model-scoped signature: THIS model could not be loaded. Other models on the same base
# stay healthy, so this must NOT trip the per-base breaker (BUG_0297).
MODEL_LOAD_ERR_TEXT = '503 - Failed to load model: qwen2.5 failed to start'


def _busy_error():
    return Exception(BUSY_ERR_TEXT)


def _model_load_error():
    return Exception(MODEL_LOAD_ERR_TEXT)


@pytest.fixture
def router(tmp_path_factory):
    """Isolated APIRouter with its own config dir (no real endpoints)."""
    test_config_dir = str(tmp_path_factory.mktemp('cascade_breaker_test'))
    with _patch.dict(os.environ, {'AGENT_CASCADE_TEST_CONFIG_DIR': test_config_dir}):
        r = _APIRouter(default_llm_cfg={
            'api_base': 'http://default-api',
            'model': 'default-model',
            'max_tokens': 2048,
        },
                       policy=FAST_RETRY_POLICY)
        r._pool = None
        yield r


def _add_endpoint(router,
                  name,
                  api_base,
                  model='test-model',
                  enabled=True,
                  concurrency_limit=-1,
                  max_retries=3,
                  rate_limit_rpm=0):
    """Add an endpoint to the router. Returns the (possibly regenerated) endpoint ID."""
    ep = _APIEndpoint(
        id=f"ep_{name}",
        name=name,
        api_base=api_base,
        model=model,
        enabled=enabled,
        concurrency_limit=concurrency_limit,
        max_retries=max_retries,
        rate_limit_rpm=rate_limit_rpm,
    )
    return router.add_endpoint(ep)


def _set_max_retries(router, value):
    """RetryPolicy is a frozen dataclass — use object.__setattr__ to mutate it.

    Returns the previous value for restoration in a finally block."""
    prev = router.policy.endpoint_max_retries
    object.__setattr__(router.policy, 'endpoint_max_retries', value)
    return prev


class _MockLLMHandler(_http_server.BaseHTTPRequestHandler):
    """Busy server: 503 'Too many concurrent connections' for /chat/completions; /models lists models.

    ``server_ref`` points at a dict shared with the test so hit counts are tracked
    PER SERVER (two mock servers run concurrently in one process). The busy body is
    deliberately BASE-scoped: a model-scoped 503 ('Failed to load model') must not trip
    the per-base breaker (BUG_0297).
    """
    busy = True
    server_ref = None  # set per-server: {'busy': bool, 'hits': {path: int}}

    def log_message(self, *a):
        pass

    def _count(self, path):
        ref = self.server_ref or {}
        hits = ref.setdefault('hits', {})
        hits[path] = hits.get(path, 0) + 1

    def do_GET(self):
        self._count('/models')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        import json
        body = {'data': [{'id': f'model-{i}', 'context_length': 8192} for i in range(3)]}
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        path = self.path.split('?')[0]
        self._count(path)
        length = int(self.headers.get('Content-Length', 0))
        self.rfile.read(length)
        import json
        if self.server_ref and self.server_ref.get('busy'):
            body = {'error': 'Too many concurrent connections'}
            self.send_response(503)
        else:
            body = {'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]}
            self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


@pytest.fixture
def mock_servers():
    """Two local mock servers: busy (port A) + healthy (port B), per-server hit counters."""
    import socket

    def free_port():
        s = socket.socket()
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
        s.close()
        return port

    busy_ref = {'busy': True, 'hits': {}}
    healthy_ref = {'busy': False, 'hits': {}}

    def make_server(port, ref):

        class Handler(_MockLLMHandler):
            server_ref = ref

        srv = _http_server.ThreadingHTTPServer(('127.0.0.1', port), Handler)
        # Expose the per-server ref for the test to flip busy→healthy after the window.
        srv.ref = ref
        return srv

    busy_srv = make_server(free_port(), busy_ref)
    healthy_srv = make_server(free_port(), healthy_ref)
    t1 = _threading.Thread(target=busy_srv.serve_forever, daemon=True)
    t2 = _threading.Thread(target=healthy_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        yield {
            'busy': f'http://127.0.0.1:{busy_srv.server_address[1]}/v1',
            'healthy': f'http://127.0.0.1:{healthy_srv.server_address[1]}/v1',
            'busy_ref': busy_ref,
            'healthy_ref': healthy_ref,
        }
    finally:
        # BUG_0531: shut down in finally so an erroring test can't pin the
        # servers + listening sockets + handler threads.
        busy_srv.shutdown()
        busy_srv.server_close()
        healthy_srv.shutdown()
        healthy_srv.server_close()


class _EchoRequiredHandler(_http_server.BaseHTTPRequestHandler):
    """Echo-required encrypted-reasoning mock (NEW handler; _MockLLMHandler untouched).

    Reuses the mock_servers scaffolding (ThreadingHTTPServer + daemon thread + free_port).
    Unlike _MockLLMHandler's busy/healthy retry semantics, this handler PARSES the request
    body (the base handler discards it) and turns "did AC echo the blob?" into a HARD,
    deterministic assertion:

      - If the request carries an assistant message, it MUST carry reasoning.encrypted_content
        AND reasoning.id. Missing either -> HTTP 400 with a distinctive string. (In production a
        missing blob is NOT an error — the model silently restarts reasoning; we make it loud here.)
      - Turn 1 (no assistant message) -> return a valid Chat Completions body WITH a byte-deterministic
        reasoning blob (id + encrypted_content) so the round-trip can assert equality.
    """
    def log_message(self, *a):
        pass

    def do_POST(self):
        import json as _json
        length = int(self.headers.get('Content-Length', 0))
        raw = self.rfile.read(length) if length else b''
        try:
            req = _json.loads(raw)
        except Exception:
            req = {}
        msgs = req.get('messages') or []
        assistant_msgs = [m for m in msgs if m.get('role') == 'assistant']
        if assistant_msgs:
            # Validate every assistant message echoes a complete reasoning block.
            for am in assistant_msgs:
                r = am.get('reasoning')
                if not (isinstance(r, dict) and r.get('encrypted_content') and r.get('id')):
                    self.send_response(400)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    body = {'error': {'message': 'missing reasoning.encrypted_content (or id)'}}
                    self.wfile.write(_json.dumps(body).encode())
                    return
            body = {'choices': [{'message': {'role': 'assistant', 'content': 'answer-2'}}]}
        else:
            body = {'choices': [{
                'message': {
                    'role': 'assistant',
                    'content': 'answer-1',
                    'reasoning': {
                        'id': 'rs_test_1',
                        'encrypted_content': 'gAAAAABdeterministic_test_blob',
                    },
                }
            }]}
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(_json.dumps(body).encode())


@pytest.fixture
def echo_server():
    """Single echo-required mock server for encrypted-reasoning round-trip tests (no cloud key)."""
    import socket

    def free_port():
        s = socket.socket()
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
        s.close()
        return port

    srv = _http_server.ThreadingHTTPServer(('127.0.0.1', free_port()), _EchoRequiredHandler)
    t = _threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f'http://127.0.0.1:{srv.server_address[1]}/v1'
    finally:
        # BUG_0531: shut down in finally so an erroring test can't pin the
        # server + listening socket + handler threads.
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Fixtures: _queue_tool_warning recording spy (shared by warning-surfacing tests)
# ---------------------------------------------------------------------------


class _QueueToolWarningSpy(MagicMock):
    """Recording spy for ``operation_manager.path_security._queue_tool_warning``.

    A bare ``MagicMock(return_value=True)`` records every call and NEVER dedups, so
    it cannot tell apart the two producer patterns the real function drives
    (``agent_cascade/operation_manager/path_security.py:75``):

    * a producer that VARIES the warning_text across rounds so the banner
      re-surfaces each time — each text is a distinct string, so it survives the
      exact-string dedup guard at ``path_security.py:103``; versus
    * a producer that REPEATS an identical text, which that guard collapses to a
      single append.

    Set ``emulate_dedup = True`` to mirror :103 exactly: a text lands in
    ``._queued`` only on its first occurrence, and the per-call return value follows
    the real ``bool`` contract (``True`` on append, ``False`` on an exact-dup).
    Default (``False``) is pure recording returning ``return_value`` (``True``) —
    matching the hand-rolled spies this fixture replaces.
    """

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('return_value', True)
        super().__init__(*args, **kwargs)
        # REAL attributes on purpose: they must not be auto-created as truthy
        # MagicMock children, else ``if self.emulate_dedup`` would read truthy by
        # accident (see .agent_lessons/magicmock-pool-setting-truthy-default.md).
        self.emulate_dedup = False
        self._queued: List[str] = []

    def _record(self, *args, **kwargs) -> bool:
        if self.emulate_dedup:
            warning_text = args[2] if len(args) > 2 else kwargs.get('warning_text', '')
            if warning_text in self._queued:
                return False
            self._queued.append(warning_text)
            return True
        return self.return_value

    @property
    def warning_texts(self) -> List[str]:
        """warning_text (arg 2) of every recorded call, in order."""
        return [c.args[2] for c in self.call_args_list]

    @property
    def targets(self) -> List[str]:
        """instance_name (arg 1) of every recorded call, in order."""
        return [c.args[1] for c in self.call_args_list]

    def assert_payloads_distinct(self, expected: Optional[int] = None) -> None:
        """Assert every recorded warning_text is pairwise distinct.

        Pairwise-distinct payloads ⇒ each would survive the real exact-string dedup at
        ``path_security.py:103`` (the intended re-surfacing pattern). If ``expected``
        is given, also assert the recorded call count.
        """
        texts = self.warning_texts
        dupes = sorted({t for t in texts if texts.count(t) > 1})
        assert len(set(texts)) == len(texts), (
            f"warning_texts not pairwise distinct — repeats {dupes} would be "
            f"collapsed by the real _queue_tool_warning dedup guard "
            f"(path_security.py:103); got {texts}"
        )
        if expected is not None:
            assert len(texts) == expected, (
                f"expected {expected} recorded warnings, got {len(texts)}: {texts}"
            )

    def assert_dedup_collapsed(self, warning_text: str) -> None:
        """Assert ``warning_text`` was emitted >=2x but landed exactly once.

        Demonstrates the repeat-suppression path; requires ``emulate_dedup`` so the
        landing list mirrors the real dedup guard.
        """
        assert self.emulate_dedup, (
            'assert_dedup_collapsed requires spy.emulate_dedup=True — the landing '
            'list ._queued is only maintained in dedup-emulation mode'
        )
        raw = self.warning_texts.count(warning_text)
        landed = self._queued.count(warning_text)
        assert raw >= 2, (
            f"{warning_text!r} recorded {raw}x — needs >=2 to demonstrate "
            f"repeat-suppression collapsing"
        )
        assert landed == 1, (
            f"{warning_text!r} landed {landed}x in ._queued — the exact-string dedup "
            f"guard (path_security.py:103) collapses repeats to a single append"
        )


@pytest.fixture
def spy_tool_warning(monkeypatch) -> _QueueToolWarningSpy:
    """Monkeypatch ``path_security._queue_tool_warning`` with a recording spy.

    Yields the spy (a ``MagicMock`` subclass); request it by name and use it
    directly — no ``with`` block needed. Teardown restore is handled by
    monkeypatch, so the real function is reinstated after the test.

    Patch target is the home module ``agent_cascade.operation_manager.path_security``
    — the binding most production callers resolve via a lazy in-function
    ``from ...path_security import _queue_tool_warning`` (re-looked-up at call time,
    so patching the module attribute intercepts every emit).

    ⚠️ CAVEAT (re-export seam): two callers — ``tools/mcp_manager.py`` and
    ``tools/custom/shell_cmd.py`` — instead import it as a PACKAGE re-export
    (``from agent_cascade.operation_manager import _queue_tool_warning``, bound in
    ``operation_manager/__init__.py``). Patching the home module does NOT retarget
    those import-time bindings, so a test that drives mcp_manager/shell_cmd must ALSO
    patch that importing module's own attribute, or the spy silently misses the call
    (a vacuously-passing spy). See the helper-move patch-retarget lesson.

    Spy API: ``.warning_texts`` / ``.targets`` (list of arg[2]/arg[1] per call),
    ``._queued`` (dedup-emulated landing list), ``.emulate_dedup`` flag (default
    False = pure record), and helpers ``assert_payloads_distinct`` /
    ``assert_dedup_collapsed``.
    """
    import agent_cascade.operation_manager.path_security as path_security_mod

    spy = _QueueToolWarningSpy()
    spy.side_effect = spy._record
    monkeypatch.setattr(path_security_mod, '_queue_tool_warning', spy)
    return spy
