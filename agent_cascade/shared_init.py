"""
Shared initialization utilities for start_api_server.py and start_multi_agent.py.

Extracts the common infrastructure setup (workspace detection, OperationManager,
AgentPool) into reusable functions to eliminate duplicated code across both entry points.

Issue: C2 - Extract shared initialization code
"""

import json
import os
import signal as _signal_mod  # internal alias — avoids polluting module namespace with bare 'signal'
import time
from pathlib import Path
from typing import Optional, List

from agent_cascade.log import logger
from agent_cascade.telemetry import TelemetryCollector
from agent_cascade.utils import boot_timing

# BUG_0480 stale-daemon guard: captured once at import of this daemon-init module.
# Tool modules (propose_skill's schema, dna.py's TOOL_METADATA, ...) bind model-facing
# code at IMPORT time; a daemon left alive while those files are edited on disk keeps
# serving the OLD in-memory code — the stale-daemon class behind BUG_0480's recurring
# empty propose_skill payloads. check_stale_tool_modules() below compares on-disk
# mtimes against this timestamp and warns loudly so the operator restarts: it detects
# on-disk tool-module code NEWER than the process boot (stale daemon → restart
# required). It is not boot-only: maybe_check_stale_tool_modules() re-checks it
# (throttled) at session-load so post-boot edits are caught too.
_PROCESS_BOOT_TIME = time.time()


def check_stale_tool_modules(files: Optional[List[str]] = None) -> List[str]:
    """Warn when tool-module source files are NEWER than this process's boot time.

    Returns the list of stale file paths (empty in a healthy fresh process). Non-fatal:
    any internal error is swallowed — but logged at WARNING with the [STALE] tag, so a
    broken check can never crash daemon boot and can never hide silently either.
    Unthrottled mtime comparison; the throttled session-load re-check lives in
    maybe_check_stale_tool_modules() below.
    """
    stale: List[str] = []
    try:
        pkg_root = Path(__file__).resolve().parent
        if files is None:
            files = [pkg_root / 'prompts' / 'dna.py']
            files += sorted((pkg_root / 'tools').rglob('*.py'))
        for path in files:
            path = Path(path)
            if path.exists() and path.stat().st_mtime > _PROCESS_BOOT_TIME:
                stale.append(str(path))
                logger.warning(
                    '[STALE] AgentCascade daemon is running STALE code — %s was modified '
                    'after process start; restart the daemon to load the current on-disk code.',
                    path)
    except Exception as e:
        # WARNING (not DEBUG): the app logger drops DEBUG at the default INFO level, so a
        # debug-level swallow here would silently kill the exact signal this guard exists
        # to raise (crash-launderer). Keep the [STALE] tag greppable.
        logger.warning('[STALE] staleness check failed (non-fatal): %s', e, exc_info=True)
    return stale


# BUG_0480: throttled re-check wrapper. The boot-only check can only see edits made in
# the sub-second import→check window; the real stale-daemon failure mode is an edit
# AFTER boot (timeline: import 12:35 → disk edit 19:33 → failure 20:51). Session-load
# paths call this so post-boot staleness surfaces at the moment a session comes back to
# life and will use the code. The mtime scan runs at most once per interval; every other
# call is a single float comparison — no per-call filesystem walk.
_LAST_STALE_CHECK = 0.0
STALE_RECHECK_INTERVAL = 300.0


def maybe_check_stale_tool_modules() -> None:
    """Throttled wrapper around check_stale_tool_modules() (see _LAST_STALE_CHECK)."""
    global _LAST_STALE_CHECK
    now = time.time()
    if now - _LAST_STALE_CHECK < STALE_RECHECK_INTERVAL:
        return
    check_stale_tool_modules()
    _LAST_STALE_CHECK = now


def _env_float(name: str) -> Optional[float]:
    """Read a float env var, returning None when the var is ABSENT.

    Returning None (instead of a hardcoded default) lets boot-time startup config leave
    the user's persisted value untouched: a key is only applied/saved when its env var is
    explicitly set. Mirrors api_server.py main()'s "only apply when explicitly set" logic.
    """
    raw = os.getenv(name)
    return float(raw) if raw is not None else None


# Single source of truth for "system agents with a stable, reusable conversation[0]". For these
# classes the per-run identity lines (Supervisor+log filename, own log path) are NOT emitted into
# the system prompt. Security additionally receives the same data relocated into its task message;
# Compressor receives none. Canonical set is lowercase; each consumer normalizes with .lower() so
# exact-case and lower-case agent_class values behave identically (replaces the case-inconsistent
# copies that lived in child_runner.py and pool/idle_manager.py).
STABLE_SYSTEM_PROMPT_CLASSES = frozenset({'security', 'compressor'})

# ──────────────────────────────────────────────────────────────────────────────
#  1. Workspace detection & directory creation
# ──────────────────────────────────────────────────────────────────────────────


def detect_workspace_dir(project_root: Path) -> str:
    """
    Detect the workspace directory to use. Prefers a sibling 'AgentWorkspace'
    folder or Docker /workspace mount, falls back to <project_root>/workspace.
    Sets the env var so downstream modules can read it.

    Priority (identical to settings.py _resolve_default_workspace()):
    1. AGENT_CASCADE_DEFAULT_WORKSPACE env var (if set)
    2. Docker mount point /workspace (only if running inside a Docker container)
    3. Sibling AgentWorkspace directory relative to project root
    4. workspace/ under project root

    Returns the resolved workspace path as a string.
    """
    env_val = os.getenv('AGENT_CASCADE_DEFAULT_WORKSPACE')
    if env_val:
        workspace_dir = os.path.abspath(env_val)
    else:
        workspace_dir = None

    if not workspace_dir:
        # Docker deployment: /workspace is mounted as AgentWorkspace
        # Only use this if we're actually inside a Docker container (/.dockerenv marker)
        if os.path.exists('/.dockerenv') and Path('/workspace').exists():
            workspace_dir = str(Path('/workspace').resolve())
            logger.info('[INIT] Using Docker workspace mount: %s', workspace_dir)

    if not workspace_dir:
        # Prefer sibling AgentWorkspace directory (e.g., N:\work\WD\AgentWorkspace)
        sibling_ws = project_root.parent / 'AgentWorkspace'
        if sibling_ws.exists():
            workspace_dir = str(sibling_ws.resolve())
            logger.info('[INIT] Detected sibling workspace: %s', workspace_dir)

    if not workspace_dir:
        # Check for workspace/ under project root
        local_ws = project_root / 'workspace'
        if local_ws.exists():
            workspace_dir = str(local_ws.resolve())
            logger.info('[INIT] Using local workspace: %s', workspace_dir)

    if not workspace_dir:
        # Ultimate fallback: workspace/ under project root (always valid, will be created)
        workspace_dir = str((project_root / 'workspace').resolve())
        logger.warning('[INIT] Workspace not found, creating at: %s', workspace_dir)

    os.environ['AGENT_CASCADE_DEFAULT_WORKSPACE'] = workspace_dir
    return workspace_dir


def ensure_workspace(workspace_dir: str) -> Path:
    """Create the workspace directory if it doesn't exist. Raises SystemExit on failure."""
    try:
        path = Path(workspace_dir)
        path.mkdir(parents=True, exist_ok=True)
        logger.debug('[INIT] Workspace directory verified: %s', workspace_dir)
        return path
    except Exception as e:
        logger.error('[FATAL] Cannot create/access workspace directory %s: %s', workspace_dir, e)
        raise SystemExit(1)


# ──────────────────────────────────────────────────────────────────────────────
#  1b. Config file initialization (secrets.json, api_endpoints.json)
# ──────────────────────────────────────────────────────────────────────────────


def ensure_config_files(project_root_path: Path):
    """
    Ensure config files exist at startup by triggering their auto-generation logic.

    Calls existing loaders so secrets.json and api_endpoints.json are created
    deterministically on server start if missing, surfacing warnings immediately.
    """
    # 1) Trigger secrets_loader to create secrets.json if missing
    secrets_ok = True
    try:
        from config.secrets_loader import _load_secrets
        _load_secrets()
    except ImportError as e:
        logger.error('[INIT] Failed to import config.secrets_loader: %s', e)
        secrets_ok = False
    except Exception as e:
        logger.error('[INIT] Failed to ensure secrets.json: %s', e)
        secrets_ok = False

    # 2) Ensure api_endpoints.json via lightweight helper (no APIRouter instantiation)
    endpoints_ok = True
    try:
        from agent_cascade.api_router import ensure_api_endpoints_config
        if not ensure_api_endpoints_config(config_dir=str(project_root_path / 'config')):
            endpoints_ok = False
    except ImportError as e:
        logger.error('[INIT] Failed to import agent_cascade.api_router.ensure_api_endpoints_config: %s', e)
        endpoints_ok = False

    # 3) Accurate summary logging based on actual outcomes
    if secrets_ok and endpoints_ok:
        logger.info('[INIT] Config files ensured: secrets.json, api_endpoints.json')
    else:
        failed = []
        if not secrets_ok:
            failed.append('secrets.json')
        if not endpoints_ok:
            failed.append('api_endpoints.json')
        logger.warning('[INIT] Config initialization issues with: %s', ', '.join(failed))


# ──────────────────────────────────────────────────────────────────────────────
#  2. OperationManager & AgentPool initialization
# ──────────────────────────────────────────────────────────────────────────────


def create_operation_manager(workspace_dir: str):
    """Create and return an OperationManager instance."""
    from agent_cascade.operation_manager import OperationManager
    try:
        op_mgr = OperationManager(base_dir=workspace_dir)
        logger.debug('[INIT] OperationManager initialized with base_dir: %s', op_mgr.base_dir)
        return op_mgr
    except Exception as e:
        logger.error('[FATAL] OperationManager initialization failed: %s', e)
        raise SystemExit(1)


def create_agent_pool(llm_cfg, agents_path: str, workspace_dir: str, operation_manager):
    """Create and return an AgentPool instance with TelemetryCollector wired up."""
    from agent_cascade.agent_pool import AgentPool
    try:
        # Create TelemetryCollector — logs go into workspace/telemetry/ relative to the workspace dir
        telemetry = TelemetryCollector(log_dir=str(Path(workspace_dir) / 'telemetry'))
        logger.debug('[INIT] TelemetryCollector initialized, log_dir=%s', telemetry.log_dir)

        pool = AgentPool(
            llm_cfg,
            agents_path,
            workspace_dir=workspace_dir,
            operation_manager=operation_manager,
            telemetry=telemetry,
        )
        logger.debug('[INIT] AgentPool created successfully')
        return pool
    except Exception as e:
        logger.error('[FATAL] AgentPool creation failed: %s', e)
        raise SystemExit(1)


def configure_and_start_pool(agent_pool, idle_timeout: Optional[float],
                             system_agent_idle_timeout: Optional[float],
                             idle_check_interval: Optional[float]):
    """
    Configure pool settings (idle timeout), set the back-reference on OperationManager,
    and start background services.

    Only explicitly-overridden values (non-None) are applied to pool.settings and persisted.
    A None value means "leave the user's persisted value untouched" — so when no env var is
    set, boot does NOT clobber pool_settings.json. Mirrors api_server.py main()'s guarded logic.
    """
    # Set back-reference so OperationManager can check pool.stopped during approval loops
    agent_pool.operation_manager.agent_pool = agent_pool

    # Configure pool settings before starting background services (avoids race window).
    # Uses config handlers directly for consistency with runtime updates and validation.
    # Only explicitly-overridden (non-None) keys are applied + persisted; None leaves the
    # user's persisted value untouched (no clobber, no re-save).
    if hasattr(agent_pool, 'settings'):
        from agent_cascade.config_handlers import CONFIG_HANDLERS

        startup_cfg = {}
        if idle_timeout is not None:
            startup_cfg['idle_timeout_seconds'] = idle_timeout
        if system_agent_idle_timeout is not None:
            startup_cfg['system_agent_idle_timeout_seconds'] = system_agent_idle_timeout
        if idle_check_interval is not None:
            startup_cfg['idle_check_interval'] = idle_check_interval

        for key in startup_cfg:
            handler = CONFIG_HANDLERS.get(key)
            if handler:
                try:
                    handler(startup_cfg, agent_pool, [])
                except Exception as e:
                    logger.warning(f"[INIT] Config update failed for '{key}': {e}")

        if startup_cfg and hasattr(agent_pool, '_save_pool_settings'):
            agent_pool._save_pool_settings()  # Persist the explicitly-overridden values

    # Boot-recovery sweep: clear any compression halts stranded by a previous process or a
    # quick-job worker that died before its finally (BUG_0523), before background services
    # observe fleet state. Best-effort; a failure here must not abort boot.
    try:
        from agent_cascade.pool.lifecycle import reconcile_stranded_halts
        reclaimed = reconcile_stranded_halts(agent_pool)
        if reclaimed:
            logger.info('[INIT] Reconciled %d stranded compression halt(s) at boot', reclaimed)
    except Exception as e:
        logger.warning('[INIT] Boot halt reconcile failed (non-fatal): %s', e)

    try:
        agent_pool.start()
        logger.debug('[INIT] AgentPool background services started')
    except Exception as e:
        logger.error('[FATAL] Failed to start AgentPool background services: %s', e)
        raise SystemExit(1)


# ──────────────────────────────────────────────────────────────────────────────
#  3. Orchestrator loading with fallback
# ──────────────────────────────────────────────────────────────────────────────


def load_orchestrator(agent_pool):
    """
    Retrieve the orchestrator from the pool. Falls back to manual loading if not found.
    Raises SystemExit if neither path works.
    """
    from agent_cascade.agent_factory import load_orchestrator_agent

    orchestrator = agent_pool.get_agent('orchestrator')
    if orchestrator is None:
        try:
            # llm_cfg is passed through the pool; we need to retrieve it
            orchestrator = load_orchestrator_agent(agent_pool, agent_pool.llm_cfg)
            logger.info('[INIT] Orchestrator loaded via fallback path')
        except Exception as e:
            logger.error('[FATAL] Orchestrator agent could not be loaded: %s', e)
            raise SystemExit(1)

    return orchestrator


# ──────────────────────────────────────────────────────────────────────────────
#  4. Build the all_agents list from pool + orchestrator
# ──────────────────────────────────────────────────────────────────────────────


def build_all_agents_list(agent_pool, orchestrator):
    """Return a list of [orchestrator, *other_agents_from_pool]."""
    all_agents = [orchestrator]
    for agent_name in agent_pool.list_agents():
        if agent_name != 'orchestrator':
            sub_agent = agent_pool.get_agent(agent_name)
            if sub_agent:
                all_agents.append(sub_agent)

    if not all_agents:
        logger.error('[FATAL] No agents available after initialization')
        raise SystemExit(1)

    return all_agents


# ──────────────────────────────────────────────────────────────────────────────
#  5. High-level convenience function (for callers that want one-liner init)
# ──────────────────────────────────────────────────────────────────────────────


def initialize_infrastructure(project_root: Path, llm_cfg):
    """
    Full infrastructure initialization in a single call.

    Parameters
    ----------
    project_root : Path
        Root of the AgentCascade project (parent of ``agents/`` directory).
    llm_cfg : dict
        LLM configuration dictionary.

    Returns
    -------
    tuple[OperationManager, AgentPool]
        (operation_manager, agent_pool)
    """
    # BUG_0480 defense-in-depth: boot-once staleness check (warn-only, non-fatal) —
    # alerts the operator when tool-module code on disk is newer than this process.
    check_stale_tool_modules()

    workspace_dir = detect_workspace_dir(project_root)
    ensure_workspace(workspace_dir)

    # Ensure config files exist before any agent/infrastructure that depends on them
    ensure_config_files(project_root)
    boot_timing.mark('config_files')

    # Read env vars with NO hardcoded default: an absent var yields None so the user's
    # persisted value in pool_settings.json is left untouched (no boot clobber).
    idle_timeout = _env_float('AGENT_CASCADE_IDLE_TIMEOUT')
    system_agent_idle_timeout = _env_float('AGENT_CASCADE_SYSTEM_AGENT_IDLE_TIMEOUT')
    idle_check_interval = _env_float('AGENT_CASCADE_IDLE_CHECK_INTERVAL')

    operation_mgr = create_operation_manager(workspace_dir)
    boot_timing.mark('operation_manager')

    from agent_cascade.settings import resolve_agents_dir
    agents_path = str(resolve_agents_dir(fallback=project_root))  # C1: AGENT_CASCADE_AGENTS_DIR
    agent_pool = create_agent_pool(llm_cfg, agents_path, workspace_dir, operation_mgr)
    configure_and_start_pool(agent_pool, idle_timeout, system_agent_idle_timeout, idle_check_interval)
    boot_timing.mark('pool_start')

    return operation_mgr, agent_pool


def initialize_mcp_servers(agent_pool, project_root) -> None:
    """Connect enabled MCP servers from ``<project_root>/config/mcp_servers.json`` at startup.

    This is the single shared implementation of the MCP-at-startup step (BUG_0269). It
    mirrors the block that previously lived only inline in ``api_server.py::main`` so the
    active boot path (``start_api_server.py`` / ``start_multi_agent.py`` via
    ``shared_init``) also connects MCP servers after a restart — they used to stay
    disconnected until a UI config push.

    Must run AFTER the pool + templates exist: the ``mcpServers`` handler registers each
    tool into every template's ``function_map``. The whole body is wrapped in try/except so
    a single failing server can never abort boot; guard cases (missing/empty config, no
    handler) log a warning and return cleanly.
    """
    from agent_cascade.config_handlers import CONFIG_HANDLERS

    try:
        # Unified config dir: honors AGENT_CASCADE_CONFIG_DIR, else falls back to the
        # caller-supplied project_root/config (tests pass arbitrary tmp roots).
        from agent_cascade.settings import resolve_config_dir
        mcp_config_path = resolve_config_dir(fallback=project_root) / 'mcp_servers.json'
        if not mcp_config_path.exists():
            logger.warning('[INIT] No MCP config file found (skipping MCP startup): %s', mcp_config_path)
            return

        mcp_servers = json.loads(mcp_config_path.read_text(encoding='utf-8'))
        if not mcp_servers:
            logger.warning('[INIT] MCP config is empty (skipping MCP startup): %s', mcp_config_path)
            return

        mcp_handler = CONFIG_HANDLERS.get('mcpServers')
        if not mcp_handler:
            logger.warning('[INIT] No handler registered for "mcpServers" (skipping MCP startup)')
            return

        # Templates (Assistant/FnCallAgent) carry function_map; AgentInstance does not.
        # Registering into instances instead would raise AttributeError (see memory).
        all_templates = list(agent_pool.templates.values())

        from agent_cascade.tools.mcp_manager import MCPManager
        from agent_cascade import settings

        if settings.MCP_LAZY_CONNECT:
            # Lazy mode (BUG_0310 follow-up, directive #1): park every server + register stub
            # tool objects from the metadata cache, connecting ZERO of them — so the
            # synchronous `mcp_connect` phase measures ≈0. Any cold/stale server is
            # interrogated by a background one-shot daemon thread (if cold-interrogation is
            # enabled), OFF this phase. No mcp_handler needed on this path.
            with boot_timing.Phase('mcp_connect'):
                # init_lazy iterates the {server_name: config} map. Accept both
                # file shapes: wrapped {'mcpServers': {...}} and the flat
                # convention used by config/mcp_servers.json + PUT /api/mcp-config.
                _server_map = mcp_servers.get('mcpServers') if isinstance(mcp_servers.get('mcpServers'), dict) else mcp_servers
                result = MCPManager().init_lazy(_server_map, all_templates)
            logger.info('[INIT] MCP lazy: parked=%d stubs=%d cold=%d connected=0',
                        result['parked'], result['registered'], len(result['cold']))
            return

        # Eager path (AGENT_CASCADE_MCP_LAZY_CONNECT=0 kill-switch): the EXACT previous
        # connect-at-boot behavior, unchanged.
        mcp_handler = CONFIG_HANDLERS.get('mcpServers')
        if not mcp_handler:
            logger.warning('[INIT] No handler registered for "mcpServers" (skipping MCP startup)')
            return

        with boot_timing.Phase('mcp_connect'):
            mcp_handler({'mcpServers': mcp_servers}, agent_pool, all_templates)

        mcp_mgr = MCPManager()
        if mcp_mgr._connected_servers:
            logger.info('[INIT] MCP servers initialized: %s', list(mcp_mgr._connected_servers.keys()))
        else:
            logger.warning('[INIT] MCP handler ran but no servers connected (config: %s)', list(mcp_servers.keys()))
    except Exception as e:
        # Best-effort: a failing MCP server must not abort boot. Log with traceback so a
        # silent no-op stays diagnosable rather than looking like "MCP is disabled".
        logger.warning('[INIT] MCP server initialization failed: %s', e, exc_info=True)


# ──────────────────────────────────────────────────────────────────────────────
#  6. Signal handler for graceful shutdown (shared across entry points)
# ──────────────────────────────────────────────────────────────────────────────


def setup_signal_handler(agent_pool, server=None):
    """Set up graceful shutdown signal handlers for SIGINT and SIGTERM.

    Parameters
    ----------
    agent_pool : AgentPool
        The agent pool whose ``stopped`` flag will be set on shutdown.
    server : uvicorn.Server | None
        Optional uvicorn server object. If provided, its ``should_exit`` flag
        is set for a clean uvicorn shutdown (avoids resource leaks from sys.exit).
    """

    def handle_shutdown(signum, frame):
        # Forensic capture (capture-only): snapshot every thread BEFORE the graceful
        # path runs. This handle_shutdown is the LIVE SIGINT handler only because
        # setup_signal_handler() below re-registers it at start_api_server.py AFTER
        # create_app()'s earlier registration — last signal.signal() wins; a future
        # reorder (or the duplicate handler in api_server.py) would silently lose this.
        # The existing console guard funnels Ctrl+C/Ctrl+Break/window-close/shutdown
        # here via SIGINT, so this single hook covers the external-kill class. No new
        # signal.signal() registration, no second SetConsoleCtrlHandler.
        try:
            from agent_cascade import crash_forensics
            crash_forensics.dump_all_threads(f'reason=signal signum={signum}')
        except Exception:
            pass
        logger.info('\n[INFO] Initiating graceful shutdown...')
        agent_pool.stopped = True

        # Write session_end telemetry event with final stats (BUG 8 fix)
        if hasattr(agent_pool, 'telemetry') and agent_pool.telemetry is not None:
            try:
                agent_pool.telemetry.record_session_end()
                logger.debug('[INIT] Telemetry session_end recorded')
            except Exception as e:
                logger.warning('Failed to record telemetry session_end: %s', e)
            finally:
                # Issue #6: close the log file handle during shutdown
                try:
                    agent_pool.telemetry.close()
                except Exception as e:
                    logger.debug('[INIT] Telemetry close failed (non-critical): %s', e)

        if hasattr(agent_pool, 'operation_manager') and agent_pool.operation_manager:
            try:
                agent_pool.operation_manager.cleanup_backups()
            except Exception as e:
                logger.warning('Cleanup backups failed during shutdown: %s', e)
        if server is not None:
            # Set should_exit for graceful uvicorn shutdown (avoids resource leaks from sys.exit)
            server.should_exit = True

    _signal_mod.signal(_signal_mod.SIGINT, handle_shutdown)
    if os.name != 'nt':
        _signal_mod.signal(_signal_mod.SIGTERM, handle_shutdown)

    # Defense-in-depth: on Windows, install a console Ctrl+C guard so a
    # console-wide Ctrl+C broadcast cannot hard-kill the server. Must run AFTER
    # the signal.signal(...) calls above so the Python SIGINT handler exists first.
    install_console_ctrl_guard()


# ──────────────────────────────────────────────────────────────────────────────
#  6b. Windows console Ctrl+C defense-in-depth guard
# ──────────────────────────────────────────────────────────────────────────────

_console_ctrl_handler = None  # KEEP REFERENCE — ctypes callback must not be GC'd (dangling ptr crash)
_console_ctrl_raw_handler = None  # raw Python callable behind the ctypes wrapper (test hook / introspection)
_console_guard_installed = False


def install_console_ctrl_guard() -> bool:
    """Idempotent. No-op returning False on non-Windows. On Windows installs a console
    control handler that re-dispatches SIGINT for CTRL_C/CTRL_BREAK/CTRL_CLOSE/CTRL_SHUTDOWN
    (graceful shutdown) and returns handled; returns False for CTRL_LOGOFF. Safe to call repeatedly."""
    if os.name != 'nt':
        return False
    return _install_windows_console_guard()


def _install_windows_console_guard(kernel32=None) -> bool:
    """Testable core (injectable kernel32). Returns True if a handler was registered this call.
    Idempotent via _console_guard_installed."""
    global _console_ctrl_handler, _console_ctrl_raw_handler, _console_guard_installed
    import ctypes
    if _console_guard_installed:
        return False
    if kernel32 is None:
        kernel32 = ctypes.windll.kernel32

    # CTRL_* event types (wincon.h): CTRL_C=0, CTRL_BREAK=1, CTRL_CLOSE=2,
    # CTRL_LOGOFF=4, CTRL_SHUTDOWN=5.
    CTRL_LOGOFF_EVENT = 4

    def _handler(ctrl_type):
        # Runs on a raw Windows control thread — must re-acquire the GIL.
        try:
            gil = ctypes.pythonapi.PyGILState_Ensure()
        except Exception:
            # GIL unavailable / interpreter finalizing -> fall through to default handler
            return False
        try:
            if ctrl_type == CTRL_LOGOFF_EVENT:
                # Must not block logoff; no re-dispatch.
                return False
            logger.warning('console Ctrl+C received (type=%s) — initiating graceful shutdown', ctrl_type)
            _signal_mod.raise_signal(_signal_mod.SIGINT)
            return True
        except Exception:
            # Never propagate out of the control handler -> fall through to default.
            return False
        finally:
            ctypes.pythonapi.PyGILState_Release(gil)

    # WINFUNCTYPE signature for SetConsoleCtrlHandler: BOOL CALLBACK Handler(DWORD dwCtrlType)
    _console_ctrl_raw_handler = _handler  # keep the raw callable reachable (test hook / introspection)
    # WINFUNCTYPE is Windows-only; on non-Windows the callback is never OS-invoked
    # (real install is gated by os.name != 'nt' in install_console_ctrl_guard), so
    # CFUNCTYPE is a safe stand-in that lets the fake-kernel32 test path run cross-platform.
    _functype = getattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE)
    _console_ctrl_handler = _functype(ctypes.c_int, ctypes.c_uint)(_handler)
    ok = bool(kernel32.SetConsoleCtrlHandler(_console_ctrl_handler, True))
    if ok:
        _console_guard_installed = True
    return ok


# ──────────────────────────────────────────────────────────────────────────────
#  7. Shared CLI argument parsing
# ──────────────────────────────────────────────────────────────────────────────


def parse_cli_args(argv=None, description='AgentCascade'):
    """Parse common CLI arguments shared across launch scripts.

    Returns a namespace with at least:
        auto_security (bool): Whether to start with Auto-Ask Security mode enabled.
    """
    import argparse

    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        '--auto_security',
        action='store_true',
        default=False,
        help=('Start with Auto-Ask Security mode enabled. The security advisor will '
              'auto-check all tool calls before execution (same as toggling "Auto-Ask '
              'Security" on in the UI). By default, security checks run only when '
              'triggered by agent prompts.'),
    )
    return parser.parse_args(argv)
