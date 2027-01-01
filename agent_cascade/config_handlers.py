"""Configuration update handlers for the AgentCascade API server.

Extracted from ws_handlers.py handle_update_config (Phase 4 refactoring).
Each config key has a dedicated handler function registered via decorator.
The ConfigUpdateRouter dispatches incoming config updates to the correct handler.

Import chain: config_handlers -> tools/mcp_manager, api_server.LLM_CONFIG_KEYS
No circular dependencies — this module imports only from existing modules.
"""

from collections import deque as Deque
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from agent_cascade.constants import MAX_IMAGES_FOR_LLM_DEFAULT
from agent_cascade.settings import (CI_MIN_EXECUTION_TIMEOUT, CI_MIN_STALE_CONTAINER_TTL, CI_MIN_WATCHDOG_TIMEOUT,
                                    CLI_AGENT_MIN_CHILDREN, CLI_AGENT_MIN_TIMEOUT,
                                    DEFAULT_CLI_AGENT_ENABLED, DEFAULT_CLI_AGENT_IMAGES,
                                    DEFAULT_CLI_AGENT_MODELS, DEFAULT_CODE_CHAR_LIMIT,
                                    DEFAULT_GREP_CHAR_LIMIT, DEFAULT_GREP_SPILLOVER,
                                    DEFAULT_LIST_DIR_CHAR_LIMIT, DEFAULT_MEMORY_HINT_COOLDOWN_SECONDS,
                                    DEFAULT_MEMORY_HINT_ENABLED, DEFAULT_MEMORY_HINT_MAX_ENTRIES,
                                    DEFAULT_MEMORY_HINT_QUERY_CHARS, DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_ENABLED,
                                    DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_THRESHOLD, DEFAULT_MEMORY_HINT_SKILL_QUERY_CHARS,
                                    DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_BAND, DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_GATE,
                                    DEFAULT_MEMORY_HINT_SKILL_SUGGESTIONS, DEFAULT_MEMORY_HINT_SKILL_THRESHOLD,
                                    DEFAULT_MEMORY_HINT_THRESHOLD, DEFAULT_READ_FILE_MAX_CHARS,
                                    DEFAULT_SHELL_CHAR_LIMIT, DEFAULT_SKILL_AUTO_INVALIDATE_ENABLED,
                                    DEFAULT_TOOL_RESULT_MAX_CHARS, DEFAULT_WILD_READ_TRUNCATION_CHARS,
                                    SKILL_ACTIVE_MAX_CAP, SKILL_ACTIVE_MIN_CAP, SKILL_ACTIVE_TARGET_K,
                                    SKILL_CACHE_ACTIVE_ENABLED, SKILL_CACHE_COMMIT_ENABLED,
                                    SKILL_ALWAYS_PROTECTED_DEFAULT, SKILL_SCORE_SETTINGS, clamp_skill_setting,
                                    CANDIDATE_GATE_SETTINGS, clamp_candidate_setting,
                                    normalize_candidate_expiry_policy,
                                    format_skill_always_protected, PoolSettings)
from agent_cascade.settings_registry import (  # noqa: F401  (documented re-exports — see note below)
    EXPORT_IMPORT_ALLOWLIST, EXTRA_PERSIST_KEYS, LLM_CFG_KEYS, LLM_CFG_PERSIST_KEYS, POOL_SETTINGS_KEYS,
)

# POOL_SETTINGS_KEYS / EXTRA_PERSIST_KEYS / EXPORT_IMPORT_ALLOWLIST / LLM_CFG_KEYS /
# LLM_CFG_PERSIST_KEYS are registry-derived (single source of truth); re-exported here so
# existing imports (ws_handlers, tests) keep working.

# ── Registry of config key → handler function ────────────────────────────
CONFIG_HANDLERS: Dict[str, Callable] = {}


def register_config_handler(key: str) -> Callable:
    """Decorator to register a handler for a specific config key."""

    def decorator(func: Callable) -> Callable:
        CONFIG_HANDLERS[key] = func
        return func

    return decorator


# ── Individual config handlers (preserving exact original behavior) ───────


@register_config_handler('mcpServers')
def _handle_mcp_servers(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Initialize MCP tools from mcpServers config and register with all agents."""
    from agent_cascade.log import logger as _logger
    mcp_servers = ui_cfg['mcpServers']
    try:
        from agent_cascade.tools.mcp_manager import MCPManager
        mcp_tools = MCPManager().initConfig({'mcpServers': mcp_servers})
        for tool in mcp_tools:
            for agent_inst in agents:
                if tool.name not in agent_inst.function_map:
                    agent_inst.function_map[tool.name] = tool
        _logger.info('[MCP] Eagerly loaded %d tools.', len(mcp_tools))
    except Exception as e:
        _logger.warning('[MCP] Eager initialization failed: %s', e)


def _normalize_paths(paths: list) -> list:
    """Strip and filter paths from a list."""
    return [p.strip() for p in paths if p.strip()]


@register_config_handler('work_access_folders_ro')
def _handle_work_folders(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update read-only and read-write work folders (defense-in-depth: only if changed).

    Only updates when a key is explicitly present AND contains non-empty paths.
    Empty arrays are treated as "no opinion" to prevent stale clients from clearing
    valid config (e.g., multiple browser tabs with different localStorage state).

    To clear all folders, send an explicit 'clear_work_folders' flag or restart server.
    """
    from agent_cascade.log import logger as _logger
    if agent_pool is None or not hasattr(agent_pool, 'operation_manager') or agent_pool.operation_manager is None:
        return

    om = agent_pool.operation_manager

    # Check each key independently — only update if present AND has actual paths.
    ro_changed = False
    rw_changed = False
    ro_new_norm = None
    rw_new_norm = None

    ro_raw = ui_cfg.get('work_access_folders_ro')
    if isinstance(ro_raw, list) and len(ro_raw) > 0:
        ro_new_norm = _normalize_paths(ro_raw)
        if ro_new_norm:
            ro_current = sorted([str(p).lower() for p in om.extra_work_folders_ro])
            ro_new_sorted = sorted([p.lower() for p in ro_new_norm])
            ro_changed = ro_new_sorted != ro_current

    rw_raw = ui_cfg.get('work_access_folders_rw')
    if isinstance(rw_raw, list) and len(rw_raw) > 0:
        rw_new_norm = _normalize_paths(rw_raw)
        if rw_new_norm:
            rw_current = sorted([str(p).lower() for p in om.extra_work_folders_rw])
            rw_new_sorted = sorted([p.lower() for p in rw_new_norm])
            rw_changed = rw_new_sorted != rw_current

    if not ro_changed and not rw_changed:
        _logger.debug('[work_folders] Extra work folders unchanged')
        return

    # Build final lists — use new values only when changed, preserve existing otherwise.
    ro_final = ro_new_norm if ro_changed else [str(p) for p in om.extra_work_folders_ro]
    rw_final = rw_new_norm if rw_changed else [str(p) for p in om.extra_work_folders_rw]

    om.set_extra_work_folders(ro_final, rw_final)


@register_config_handler('work_access_folders_rw')
def _handle_work_folders_rw(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Alias handler — work_access_folders_rw uses the same logic as ro."""
    _handle_work_folders(ui_cfg, agent_pool, agents)


@register_config_handler('default_workspace')
def _handle_default_workspace(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update default workspace base_dir if changed."""
    from agent_cascade.log import logger as _logger
    if agent_pool is None or not hasattr(agent_pool, 'operation_manager') or agent_pool.operation_manager is None:
        return
    new_ws = ui_cfg['default_workspace']
    if new_ws:
        new_ws_path = Path(new_ws).resolve()
        if new_ws_path != agent_pool.operation_manager.base_dir:
            agent_pool.operation_manager.set_base_dir(new_ws)
        else:
            _logger.debug('[update_config] Base workspace unchanged')


def _finite_non_negative(raw) -> float:
    """Coerce a timeout value to a non-negative float, rejecting NaN and +inf.

    Behavior-identical to the inline guard it replaced: NaN is rejected via the
    ``val != val`` self-test, ``float('inf')`` via equality; -inf is NOT rejected
    (it falls through and clamps to 0.0). Raises ValueError on NaN/+inf, and lets
    float() errors on a missing/non-numeric value propagate so the caller's
    try/except can log them exactly as before.
    """
    val = float(raw)
    if val != val or val == float('inf'):  # NaN or +inf check
        raise ValueError(f"Invalid timeout value: {val}")
    return max(0.0, val)


@register_config_handler('idle_timeout_seconds')
def _handle_idle_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update idle timeout setting on the agent pool."""
    from agent_cascade.log import logger as _logger
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        try:
            agent_pool.settings.idle_timeout_seconds = _finite_non_negative(ui_cfg['idle_timeout_seconds'])
        except Exception as e:
            _logger.warning(f"Failed to set idle timeout: {e}")


@register_config_handler('system_agent_idle_timeout_seconds')
def _handle_system_agent_idle_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update idle timeout setting for system agents (Compressor, Security)."""
    from agent_cascade.log import logger as _logger
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        try:
            agent_pool.settings.system_agent_idle_timeout_seconds = _finite_non_negative(
                ui_cfg['system_agent_idle_timeout_seconds'])
        except Exception as e:
            _logger.warning(f"Failed to set system agent idle timeout: {e}")


@register_config_handler('approval_timeout_seconds')
def _handle_approval_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set approval timeout on the operation manager."""
    from agent_cascade.log import logger as _logger
    if agent_pool is not None:
        try:
            agent_pool.operation_manager.set_approval_timeout(int(ui_cfg['approval_timeout_seconds']))
        except Exception as e:
            _logger.warning(f"Failed to set approval timeout: {e}")


@register_config_handler('enable_approval_timeout')
def _handle_enable_approval_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle approval timeout enablement on the operation manager."""
    from agent_cascade.log import logger as _logger
    if agent_pool is not None:
        try:
            agent_pool.operation_manager.set_enable_timeout(bool(ui_cfg['enable_approval_timeout']))
        except Exception as e:
            _logger.warning(f"Failed to set approval timeout toggle: {e}")


@register_config_handler('enable_async_shell_console_window')
def _handle_enable_async_shell_console_window(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update async shell console window toggle state. Set via UI config update."""
    from agent_cascade.log import logger as _logger
    if agent_pool is not None:
        try:
            agent_pool._enable_async_shell_console_window = bool(ui_cfg['enable_async_shell_console_window'])
        except Exception as e:
            _logger.warning(f"Failed to set async shell console window toggle: {e}")


@register_config_handler('enable_async_shell_durable_registry')
def _handle_enable_async_shell_durable_registry(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update durable async-shell registry toggle. Takes effect on next tracker."""
    from agent_cascade.log import logger as _logger
    if agent_pool is not None:
        try:
            agent_pool._enable_async_shell_durable_registry = bool(ui_cfg['enable_async_shell_durable_registry'])
        except Exception as e:
            _logger.warning(f"Failed to set async shell durable registry toggle: {e}")


def _apply_max_workers(agent_pool: Any, raw) -> None:
    """Shared body for max_parallel_agents / max_workers (identical except source key)."""
    from agent_cascade.log import logger as _logger
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(raw)
        agent_pool.settings.max_workers = max(1, val)
        if hasattr(agent_pool, '_async_registry'):
            agent_pool._async_registry.resize_executor(agent_pool.settings.max_workers)
        else:
            _logger.debug('[THREAD_POOL] resize skipped — no _async_registry on pool')


@register_config_handler('max_parallel_agents')
def _handle_max_parallel_agents(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update max parallel agents and resize the thread pool executor."""
    _apply_max_workers(agent_pool, ui_cfg['max_parallel_agents'])


@register_config_handler('max_workers')
def _handle_max_workers(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Alias for max_parallel_agents — update max workers directly (for import compatibility)."""
    _apply_max_workers(agent_pool, ui_cfg['max_workers'])


@register_config_handler('auto_continue')
def _handle_auto_continue(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update auto_continue setting on the agent pool."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.auto_continue = bool(ui_cfg['auto_continue'])


@register_config_handler('completion_classifier_enabled')
def _handle_completion_classifier_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle the completion classifier. Absent key falls back to the PoolSettings default."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.completion_classifier_enabled = bool(
            ui_cfg.get('completion_classifier_enabled', PoolSettings.completion_classifier_enabled))


@register_config_handler('inner_loop_detect_enabled')
def _handle_inner_loop_detect(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle inner-loop detection during streaming (catches LLM generation loops mid-stream)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.inner_loop_detect_enabled = bool(ui_cfg['inner_loop_detect_enabled'])


@register_config_handler('loop_max_chars_enabled')
def _handle_loop_max_chars_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle max chars hard limit guard."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.loop_max_chars_enabled = bool(ui_cfg['loop_max_chars_enabled'])


@register_config_handler('loop_two_phase_enabled')
def _handle_loop_two_phase_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle two-phase semantic loop detection."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.loop_two_phase_enabled = bool(ui_cfg['loop_two_phase_enabled'])


@register_config_handler('loop_suspicion_threshold')
def _handle_loop_suspicion_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update suspicion threshold for two-phase loop detection [5-15]."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg['loop_suspicion_threshold'])
        agent_pool.settings.loop_suspicion_threshold = max(5, min(15, val))


@register_config_handler('loop_confirm_required')
def _handle_loop_confirm_required(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update confirm required for two-phase loop detection [2-6]."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg['loop_confirm_required'])
        agent_pool.settings.loop_confirm_required = max(2, min(6, val))


@register_config_handler('loop_cooldown_feeds')
def _handle_loop_cooldown_feeds(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update cooldown feeds for two-phase loop detection [10-200]."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg['loop_cooldown_feeds'])
        agent_pool.settings.loop_cooldown_feeds = max(10, min(200, val))


@register_config_handler('default_load_skill_mode')
def _handle_default_load_skill_mode(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update default load_skill mode (AUTO or NONE)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = str(ui_cfg.get('default_load_skill_mode', PoolSettings.default_load_skill_mode)).upper()
        if val in ('AUTO', 'NONE'):
            agent_pool.settings.default_load_skill_mode = val
            if val == 'NONE':
                # Clear registry to free memory (under lock for thread safety)
                if hasattr(agent_pool, 'skill_manager'):
                    sm = agent_pool.skill_manager
                    with sm._write_lock:
                        sm._skills_registry.clear()
                        sm._rebuild_index()
                    sm.invalidate_cache()  # force rediscovery on next scan


@register_config_handler('telegram_bridge_enabled')
def _handle_telegram_bridge_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle the AC-owned Telegram bridge in-process daemon thread on/off.

    Sets the persisted PoolSettings field AND drives the supervisor (attached as
    ``agent_pool.telegram_supervisor`` by api_server.main()). The UI sends a full
    settings snapshot on every save, so this handler fires on *every* save — the
    supervisor's set_enabled() is idempotent (no double-start on repeated "on",
    safe no-op on "off" when not running).
    """
    if agent_pool is None or not hasattr(agent_pool, 'settings'):
        return
    enabled = bool(ui_cfg.get('telegram_bridge_enabled', PoolSettings.telegram_bridge_enabled))
    agent_pool.settings.telegram_bridge_enabled = enabled
    supervisor = getattr(agent_pool, 'telegram_supervisor', None)
    if supervisor is not None:
        supervisor.set_enabled(enabled)


@register_config_handler('auto_skill_mode')
def _handle_auto_skill_mode(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update AUTO Skill Helper sub-mode (basic, advanced, or none).

    Only meaningful when default_load_skill_mode == "AUTO". Invalid values fall
    back to the default ("basic") so a bad UI payload can never break skill loading.
    "none" disables system-injected auto-matched skills while preserving
    Self-Augmentation and caller-explicit load_skill lists.
    """
    from agent_cascade.settings import (AUTO_SKILL_MODE_ADVANCED, AUTO_SKILL_MODE_BASIC, AUTO_SKILL_MODE_NONE,
                                        DEFAULT_AUTO_SKILL_MODE)
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = str(ui_cfg.get('auto_skill_mode', DEFAULT_AUTO_SKILL_MODE)).strip().lower()
        if val not in (AUTO_SKILL_MODE_BASIC, AUTO_SKILL_MODE_ADVANCED, AUTO_SKILL_MODE_NONE):
            val = DEFAULT_AUTO_SKILL_MODE
        agent_pool.settings.auto_skill_mode = val


@register_config_handler('skill_selector_mode')
def _handle_skill_selector_mode(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update the skill selector mode (keyword or api).

    Selects which strategy backs SkillManager.match_skills auto-matching. Invalid
    values fall back to the default ("keyword") so a bad UI payload can never break
    skill loading — keyword is always the safe, byte-identical baseline.
    """
    from agent_cascade.settings import (DEFAULT_SKILL_SELECTOR_MODE, SKILL_SELECTOR_MODE_API,
                                        SKILL_SELECTOR_MODE_KEYWORD)
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = str(ui_cfg.get('skill_selector_mode', DEFAULT_SKILL_SELECTOR_MODE)).strip().lower()
        if val not in (SKILL_SELECTOR_MODE_KEYWORD, SKILL_SELECTOR_MODE_API):
            val = DEFAULT_SKILL_SELECTOR_MODE
        agent_pool.settings.skill_selector_mode = val


@register_config_handler('auto_skill_min_turns')
def _handle_auto_skill_min_turns(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update the minimum turns an agent must effectuate before a natural finish triggers auto-skill reflection."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('auto_skill_min_turns', PoolSettings.auto_skill_min_turns))
        agent_pool.settings.auto_skill_min_turns = max(1, min(500, val))


@register_config_handler('auto_skill_extra_turns')
def _handle_auto_skill_extra_turns(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update the fresh turn budget granted for auto-skill reflection at trigger time."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('auto_skill_extra_turns', PoolSettings.auto_skill_extra_turns))
        agent_pool.settings.auto_skill_extra_turns = max(1, min(200, val))


@register_config_handler('loop_min_chars')
def _handle_loop_min_chars(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update minimum characters before activating heavy loop detection."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('loop_min_chars', PoolSettings.loop_min_chars))
        agent_pool.settings.loop_min_chars = max(500, min(20000, val))


@register_config_handler('loop_max_chars')
def _handle_loop_max_chars(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update maximum character limit for inner loop detection."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('loop_max_chars', PoolSettings.loop_max_chars))
        agent_pool.settings.loop_max_chars = max(1000, min(100000, val))


@register_config_handler('loop_char_run_limit')
def _handle_loop_char_run_limit(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update character run limit (consecutive identical chars). Range [10, 500]."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('loop_char_run_limit', PoolSettings.loop_char_run_limit))
        agent_pool.settings.loop_char_run_limit = max(10, min(500, val))


# Retry policy settings handlers (Phase 1 of retry refactoring)


@register_config_handler('retry_max_attempts')
def _handle_retry_max_attempts(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update total outer retry attempts. Range [1, 6]."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('retry_max_attempts', PoolSettings.retry_max_attempts))
        if val < 1 or val > 6:
            raise ValueError(f"retry_max_attempts must be in [1, 6], got {val}")
        agent_pool.settings.retry_max_attempts = val


@register_config_handler('slot_queue_timeout_seconds')
def _handle_slot_queue_timeout_seconds(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update the slot-queue dead-man's-switch activity window. Range [30, 7200].

    This is the WINDOW, not a total wait budget: it resets on every holder sign of life,
    so it is safe to raise. The hard ceiling (6x) is derived at acquire time
    (pool/slots.py::_queue_limits) and is deliberately not configurable.

    NOTE: the ValueError below is swallowed and downgraded to a warning by the dispatch
    loop, so the UI would silently appear to accept an out-of-range value. That is why the
    range check assigns nothing before raising — pool.settings keeps its previous value.
    """
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('slot_queue_timeout_seconds', PoolSettings.slot_queue_timeout_seconds))
        if val < 30 or val > 7200:
            raise ValueError(f"slot_queue_timeout_seconds must be in [30, 7200], got {val}")
        agent_pool.settings.slot_queue_timeout_seconds = val


@register_config_handler('endpoint_max_retries')
def _handle_endpoint_max_retries(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update per-endpoint retries before failover. Range [0, 2]."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('endpoint_max_retries', PoolSettings.endpoint_max_retries))
        if val < 0 or val > 2:
            raise ValueError(f"endpoint_max_retries must be in [0, 2], got {val}")
        agent_pool.settings.endpoint_max_retries = val


@register_config_handler('retry_base_delay')
def _handle_retry_base_delay(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update initial backoff delay in seconds. Must be ≥ 0.1."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg.get('retry_base_delay', PoolSettings.retry_base_delay))
        if val < 0.1:
            raise ValueError(f"retry_base_delay must be ≥ 0.1, got {val}")
        agent_pool.settings.retry_base_delay = val


@register_config_handler('retry_max_delay')
def _handle_retry_max_delay(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update maximum backoff cap in seconds. Must be ≥ 1.0."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg.get('retry_max_delay', PoolSettings.retry_max_delay))
        if val < 1.0:
            raise ValueError(f"retry_max_delay must be ≥ 1.0, got {val}")
        agent_pool.settings.retry_max_delay = val


# ── External CLI coding-agent (call_cli_agent) settings handlers ──
@register_config_handler('cli_agent_timeout')
def _handle_cli_agent_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update the hard wall-clock cap per one-shot call_cli_agent run (seconds)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.cli_agent_timeout = max(CLI_AGENT_MIN_TIMEOUT, int(ui_cfg['cli_agent_timeout']))


@register_config_handler('max_cli_agent_children')
def _handle_max_cli_agent_children(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update the concurrent call_cli_agent one-shot container cap."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.max_cli_agent_children = max(CLI_AGENT_MIN_CHILDREN, int(ui_cfg['max_cli_agent_children']))


@register_config_handler('cli_agent_enabled')
def _handle_cli_agent_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the per-harness enable map (external CLI auto-setup). Full-map replace; non-bool dropped.

    The Web UI always sends the complete merged map (mirrors disabled_tools), so a replace is
    correct; a partial dict would silently drop other harnesses.
    """
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        v = ui_cfg.get('cli_agent_enabled', DEFAULT_CLI_AGENT_ENABLED)
        if isinstance(v, dict):
            agent_pool.settings.cli_agent_enabled = {k: bool(x) for k, x in v.items() if isinstance(x, bool)}


@register_config_handler('cli_agent_images')
def _handle_cli_agent_images(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the per-harness image map. Full-map replace; non-str dropped."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        v = ui_cfg.get('cli_agent_images', DEFAULT_CLI_AGENT_IMAGES)
        if isinstance(v, dict):
            agent_pool.settings.cli_agent_images = {k: str(x) for k, x in v.items() if isinstance(x, str)}


@register_config_handler('cli_agent_models')
def _handle_cli_agent_models(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the per-harness default-model map. Full-map replace; non-str dropped."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        v = ui_cfg.get('cli_agent_models', DEFAULT_CLI_AGENT_MODELS)
        if isinstance(v, dict):
            agent_pool.settings.cli_agent_models = {k: str(x) for k, x in v.items() if isinstance(x, str)}


@register_config_handler('cli_agent_agy_auth_volume')
def _handle_cli_agent_agy_auth_volume(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the Docker volume backing agy's OAuth credential store. '' / '0' = no volume mounted."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        v = ui_cfg.get('cli_agent_agy_auth_volume', PoolSettings.cli_agent_agy_auth_volume)
        agent_pool.settings.cli_agent_agy_auth_volume = (str(v).strip() if v is not None
                                                         else PoolSettings.cli_agent_agy_auth_volume)


@register_config_handler('cli_agent_rate_limit_seconds')
def _handle_cli_agent_rate_limit_seconds(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the minimum spacing between call_cli_agent run starts, per harness (0 = off)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        v = ui_cfg.get('cli_agent_rate_limit_seconds', PoolSettings.cli_agent_rate_limit_seconds)
        try:
            seconds = float(v)
        except (TypeError, ValueError):
            return  # unparsable value: keep the current spacing rather than resetting it
        agent_pool.settings.cli_agent_rate_limit_seconds = max(0.0, seconds)


@register_config_handler('ci_execution_timeout')
def _handle_ci_execution_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update code interpreter execution timeout."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.ci_execution_timeout = max(CI_MIN_EXECUTION_TIMEOUT, int(ui_cfg['ci_execution_timeout']))


@register_config_handler('ci_watchdog_timeout')
def _handle_ci_watchdog_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update code interpreter watchdog timeout."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.ci_watchdog_timeout = max(CI_MIN_WATCHDOG_TIMEOUT, int(ui_cfg['ci_watchdog_timeout']))


@register_config_handler('ci_stale_container_ttl')
def _handle_ci_stale_container_ttl(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update code interpreter stale container TTL."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.ci_stale_container_ttl = max(CI_MIN_STALE_CONTAINER_TTL,
                                                         int(ui_cfg['ci_stale_container_ttl']))


@register_config_handler('stream_max_silence_seconds')
def _handle_stream_max_silence_seconds(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update streaming max silence timeout (seconds between chunks before considering stream stalled)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg.get('stream_max_silence_seconds', PoolSettings.stream_max_silence_seconds))
        agent_pool.settings.stream_max_silence_seconds = max(5.0, val)


@register_config_handler('stream_max_total_seconds')
def _handle_stream_max_total_seconds(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update streaming max total duration timeout (seconds for entire streaming response)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg.get('stream_max_total_seconds', PoolSettings.stream_max_total_seconds))
        agent_pool.settings.stream_max_total_seconds = max(60.0, val)


@register_config_handler('dismiss_thread_join_timeout')
def _handle_dismiss_thread_join_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update dismiss thread join timeout (seconds to wait for agent thread to stop)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg.get('dismiss_thread_join_timeout', PoolSettings.dismiss_thread_join_timeout))
        agent_pool.settings.dismiss_thread_join_timeout = max(0.5, min(val, 10.0))


@register_config_handler('max_turns')
def _handle_max_turns(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update default max turns for new agent instances."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('max_turns', PoolSettings.max_turns))
        agent_pool.settings.max_turns = max(1, val)


@register_config_handler('token_budget')
def _handle_token_budget(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the pool-default token budget (generated tokens). 0 = disabled (default OFF)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('token_budget', PoolSettings.token_budget))
        agent_pool.settings.token_budget = max(0, val)


@register_config_handler('max_auto_rollbacks')
def _handle_max_auto_rollbacks(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update maximum automatic rollback attempts on detected loops.

    -1 means unlimited (∞); all other negatives clamp to 0; positives clamp to [0, 10].
    """
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = int(ui_cfg.get('max_auto_rollbacks', PoolSettings.max_auto_rollbacks))
        if val == -1:
            agent_pool.settings.max_auto_rollbacks = -1
        else:
            # Clamp all other values to [0, 10]
            agent_pool.settings.max_auto_rollbacks = max(0, min(val, 10))


@register_config_handler('tool_result_max_chars')
def _handle_tool_result_max_chars(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update tool result trip threshold.

    Also clamps wild_read_truncation_chars to not exceed the new threshold,
    preventing a misconfiguration where target > trigger.
    """
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        val = int(ui_cfg.get('tool_result_max_chars', DEFAULT_TOOL_RESULT_MAX_CHARS))
        new_threshold = max(1000, val)
        agent_pool.llm_cfg['tool_result_max_chars'] = new_threshold
        # Clamp target to not exceed new threshold
        if 'wild_read_truncation_chars' in agent_pool.llm_cfg:
            agent_pool.llm_cfg['wild_read_truncation_chars'] = min(agent_pool.llm_cfg['wild_read_truncation_chars'],
                                                                   new_threshold)


@register_config_handler('wild_read_truncation_chars')
def _handle_wild_read_truncation_chars(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update the lower truncation cut for wild reads when the trip threshold is exceeded.

    Clamped to [500, tool_result_max_chars] — must never exceed the trip threshold.
    """
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        val = int(ui_cfg.get('wild_read_truncation_chars', DEFAULT_WILD_READ_TRUNCATION_CHARS))
        # Upper bound tracks DEFAULT_TOOL_RESULT_MAX_CHARS (25k global net) so an absent-key
        # clamp path keeps the same trip threshold the rest of the code uses.
        upper = agent_pool.llm_cfg.get('tool_result_max_chars', DEFAULT_TOOL_RESULT_MAX_CHARS)
        agent_pool.llm_cfg['wild_read_truncation_chars'] = min(max(500, val), upper)


# ── Memory-hint feature handlers (plan §7) ────────────────────────────────────
@register_config_handler('memory_hint_threshold')
def _handle_memory_hint_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Override floor for the adaptive hint gate (clamped to [0, 1]).

    The primary gate is self-calibrating (EWMA of per-turn top-1 scores + a
    specificity gap); this setting is an optional override that can only RAISE
    the minimum score floor — it makes hints rarer, never more frequent.
    0 = pure adaptive behavior (the default).
    """
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = float(ui_cfg.get('memory_hint_threshold', DEFAULT_MEMORY_HINT_THRESHOLD))
        except (TypeError, ValueError):
            val = DEFAULT_MEMORY_HINT_THRESHOLD
        agent_pool.llm_cfg['memory_hint_threshold'] = min(max(0.0, val), 1.0)


@register_config_handler('memory_hint_max_entries')
def _handle_memory_hint_max_entries(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Max number of top-scoring entries listed in a hint. Clamped to [1, 4]."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = int(ui_cfg.get('memory_hint_max_entries', DEFAULT_MEMORY_HINT_MAX_ENTRIES))
        except (TypeError, ValueError):
            val = DEFAULT_MEMORY_HINT_MAX_ENTRIES
        agent_pool.llm_cfg['memory_hint_max_entries'] = min(max(1, val), 4)


@register_config_handler('memory_hint_query_chars')
def _handle_memory_hint_query_chars(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Chars of turn text used as the memory hint query key. Clamped to [100, 4000]."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = int(ui_cfg.get('memory_hint_query_chars', DEFAULT_MEMORY_HINT_QUERY_CHARS))
        except (TypeError, ValueError):
            val = DEFAULT_MEMORY_HINT_QUERY_CHARS
        agent_pool.llm_cfg['memory_hint_query_chars'] = min(max(100, val), 4000)


@register_config_handler('memory_hint_skill_query_chars')
def _handle_memory_hint_skill_query_chars(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Chars of turn text used as the skill hint query key (split cap).
    Clamped to [100, 4000]; default 1000 keeps the Σ-IDF-normalized skill scorer
    undiluted while the memory query runs longer."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = int(ui_cfg.get('memory_hint_skill_query_chars', DEFAULT_MEMORY_HINT_SKILL_QUERY_CHARS))
        except (TypeError, ValueError):
            val = DEFAULT_MEMORY_HINT_SKILL_QUERY_CHARS
        agent_pool.llm_cfg['memory_hint_skill_query_chars'] = min(max(100, val), 4000)


@register_config_handler('memory_hint_cooldown_seconds')
def _handle_memory_hint_cooldown_seconds(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Seconds before the same memory may be re-hinted. Clamped to [0, 86400]."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = float(ui_cfg.get('memory_hint_cooldown_seconds', DEFAULT_MEMORY_HINT_COOLDOWN_SECONDS))
        except (TypeError, ValueError):
            val = float(DEFAULT_MEMORY_HINT_COOLDOWN_SECONDS)
        agent_pool.llm_cfg['memory_hint_cooldown_seconds'] = min(max(0.0, val), 86400.0)


@register_config_handler('memory_hint_skill_threshold')
def _handle_memory_hint_skill_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Raise-only override floor for the SKILL sub-pipeline (BUG_0041).

    Deliberately separate from ``memory_hint_threshold`` (memory cosine scale) —
    reusing one setting across two score measures is precisely the bug class
    BUG_0041 is about. Clamped to [0, 1.0]. 0 = pure adaptive behavior.
    """
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = float(ui_cfg.get('memory_hint_skill_threshold', DEFAULT_MEMORY_HINT_SKILL_THRESHOLD))
        except (TypeError, ValueError):
            val = DEFAULT_MEMORY_HINT_SKILL_THRESHOLD
        agent_pool.llm_cfg['memory_hint_skill_threshold'] = min(max(0.0, val), 1.0)


@register_config_handler('memory_hint_skill_autoload_enabled')
def _handle_memory_hint_skill_autoload_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Master toggle for auto-loading a repeatedly-hinted skill (BUG_0263).

    Stored on pool.llm_cfg like the rest of the memory-hint family; the manager reads
    it live each cycle via _settings() — no other wiring needed.
    """
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        agent_pool.llm_cfg['memory_hint_skill_autoload_enabled'] = bool(
            ui_cfg.get('memory_hint_skill_autoload_enabled', DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_ENABLED))


@register_config_handler('memory_hint_skill_autoload_threshold')
def _handle_memory_hint_skill_autoload_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Per-session hint count at which a not-yet-loaded hinted skill auto-loads (BUG_0263).

    Clamped to a minimum of 1: a zero/negative value would mean "auto-load on the first
    hint", which is not what the setting is for.
    """
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = int(ui_cfg.get('memory_hint_skill_autoload_threshold', DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_THRESHOLD))
        except (TypeError, ValueError):
            val = DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_THRESHOLD
        agent_pool.llm_cfg['memory_hint_skill_autoload_threshold'] = max(1, val)


@register_config_handler('memory_hint_skill_relevance_gate')
def _handle_memory_hint_skill_relevance_gate(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """OFF-by-default toggle (BUG_0469) replacing the fixed count-threshold auto-load with a
    per-turn relevance/recency gate (score >= band OR count >= REPEAT_BAR). Stored on
    pool.llm_cfg like the rest of the memory-hint family; read live via _settings()."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        agent_pool.llm_cfg['memory_hint_skill_relevance_gate'] = bool(
            ui_cfg.get('memory_hint_skill_relevance_gate', DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_GATE))


@register_config_handler('memory_hint_skill_relevance_band')
def _handle_memory_hint_skill_relevance_band(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Relevance-score threshold in [0,1] the gate uses to auto-load on FIRST relevant hit
    (BUG_0469). Clamped to [0,1]; default 0.5 (untuned — tune via SKILL_CONVERSION_METRIC)."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = float(ui_cfg.get('memory_hint_skill_relevance_band', DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_BAND))
        except (TypeError, ValueError):
            val = DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_BAND
        agent_pool.llm_cfg['memory_hint_skill_relevance_band'] = max(0.0, min(1.0, val))


@register_config_handler('skill_always_protected')
def _handle_skill_always_protected(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Comma-separated set of meta/process skills that are NEVER evicted by the rebalance pass.

    Normalized to the canonical sorted comma-separated STRING (lowercase; empty/whitespace tokens
    ignored; case-insensitive on both sides) so the value stays JSON-serializable inside the shared
    llm_cfg dict (pool_settings.json / api_endpoints.json). Consumers re-parse it via
    parse_skill_always_protected(). A missing/blank value falls back to the DEFAULT
    protected set, so an old config or a cleared field always keeps them protected. Non-clamped
    STRING setting — modeled on ``skill_auto_invalidate_enabled`` (not the numeric
    SKILL_SCORE_SETTINGS table)."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        raw = ui_cfg.get('skill_always_protected', SKILL_ALWAYS_PROTECTED_DEFAULT)
        agent_pool.llm_cfg['skill_always_protected'] = format_skill_always_protected(raw)


@register_config_handler('skill_active_target_k')
def _handle_skill_active_target_k(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Multiplier K: raw target = round(K × n_valuable), where n_valuable is the count of servable
    skills classified PROTECTED or USEFUL (BUG_0314; was round(K × N_qualified) before). raw is
    clamped to [MIN_CAP, MAX_CAP] for the nominal eviction threshold (never evict below MIN_CAP); the
    eviction budget itself retires non-valuable actives bounded by [MIN_CAP, MAX_CAP] (§3b), and
    re-enable is bounded by the servable corpus. Clamped to [0.1, 5.0]."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = float(ui_cfg.get('skill_active_target_k', SKILL_ACTIVE_TARGET_K))
        except (TypeError, ValueError):
            val = SKILL_ACTIVE_TARGET_K
        agent_pool.llm_cfg['skill_active_target_k'] = min(max(0.1, val), 5.0)


@register_config_handler('skill_active_min_cap')
def _handle_skill_active_min_cap(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Floor on the active-skill target. Clamped to [1, 200]."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = int(ui_cfg.get('skill_active_min_cap', SKILL_ACTIVE_MIN_CAP))
        except (TypeError, ValueError):
            val = SKILL_ACTIVE_MIN_CAP
        agent_pool.llm_cfg['skill_active_min_cap'] = min(max(1, val), 200)


@register_config_handler('skill_active_max_cap')
def _handle_skill_active_max_cap(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Ceiling on the active-skill target. Clamped to [min_cap, 1000]; enforced >= min_cap."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = int(ui_cfg.get('skill_active_max_cap', SKILL_ACTIVE_MAX_CAP))
        except (TypeError, ValueError):
            val = SKILL_ACTIVE_MAX_CAP
        min_cap = int(agent_pool.llm_cfg.get('skill_active_min_cap', SKILL_ACTIVE_MIN_CAP) or 1)
        agent_pool.llm_cfg['skill_active_max_cap'] = min(max(min_cap, val), 1000)


# ── Skill-scoring constant handlers (research §5/§7/§18 + D-SAFE) ────────────
# One handler per setting, all generated from the single source-of-truth table
# settings.SKILL_SCORE_SETTINGS via clamp_skill_setting(). Each clamp is therefore
# BYTE-IDENTICAL to the preview endpoint in api_server.py (score_overrides) and to
# web_ui/app.js getGenerateCfg, so a displayed number always matches what a real
# save+pass would compute. The per-key docstrings live on the table itself.
def _make_skill_score_handler(key: str):
    """Build the config handler for one skill-scoring setting from the shared clamp table."""
    def _handler(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
        if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
            agent_pool.llm_cfg[key] = clamp_skill_setting(key, ui_cfg.get(key))
    _handler.__name__ = f'_handle_{key}'
    return _handler


for _skill_score_key in SKILL_SCORE_SETTINGS:
    register_config_handler(_skill_score_key)(_make_skill_score_handler(_skill_score_key))


# ── Candidate-promotion gate handlers ──────────────────────────────────────
# The 3 numeric knobs are generated from settings.CANDIDATE_GATE_SETTINGS via
# clamp_candidate_setting(), byte-identical to the api_server seed and the
# config_persist restore path. candidate_expiry_policy is a STRING enum handled separately
# (not numeric), modeled on skill_always_protected.
def _make_candidate_handler(key: str):
    """Build the config handler for one numeric candidate-gate setting from the clamp table."""
    def _handler(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
        if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
            agent_pool.llm_cfg[key] = clamp_candidate_setting(key, ui_cfg.get(key))
    _handler.__name__ = f'_handle_{key}'
    return _handler


for _candidate_key in CANDIDATE_GATE_SETTINGS:
    register_config_handler(_candidate_key)(_make_candidate_handler(_candidate_key))


@register_config_handler('candidate_expiry_policy')
def _handle_candidate_expiry_policy(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Policy for unrated candidates on expiry: 'promote' | 'discard'. STRING enum, not
    numeric — normalized via normalize_candidate_expiry_policy() so any value outside
    {promote, discard} falls back to the safe 'promote' default."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        agent_pool.llm_cfg['candidate_expiry_policy'] = normalize_candidate_expiry_policy(
            ui_cfg.get('candidate_expiry_policy'))


def _set_llm_cfg_int(ui_cfg: dict, agent_pool: Optional[Any], key: str, default: int) -> None:
    """Set agent_pool.llm_cfg[key] to int(ui_cfg.get(key, default)), guarding on llm_cfg.

    The shared shape of the char-limit-style handlers: act only when the pool exposes
    ``llm_cfg``, coerce with ``int()`` (a bad value raises so dispatch sees the same
    error as the original inline code), and fall back to ``default`` when the key is
    absent. Behavior-identical to the per-handler inline it replaced.
    """
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        agent_pool.llm_cfg[key] = int(ui_cfg.get(key, default))


# Char-limit INT cluster + llm_cfg BOOL toggles: every member had the identical shape
# (guard on llm_cfg, coerce, default fallback), differing only in key / default /
# coercion, so they now share a primitive + factory exactly like
# _make_skill_score_handler / _make_candidate_handler above. The per-key __name__ is
# preserved so the handler surface is unchanged; only CONFIG_HANDLERS[key] dict entries
# are produced, same as the hand-written handlers.
def _make_llm_cfg_int_handler(key: str, default: int) -> Callable:
    """Build the config handler for one llm_cfg INT setting (e.g. the char limits)."""
    def _handler(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
        _set_llm_cfg_int(ui_cfg, agent_pool, key, default)
    _handler.__name__ = f'_handle_{key}'
    return _handler


def _set_llm_cfg_bool(ui_cfg: dict, agent_pool: Optional[Any], key: str, default: bool) -> None:
    """Set agent_pool.llm_cfg[key] to bool(ui_cfg.get(key, default)), guarding on llm_cfg.

    Behavior-identical to the six per-handler bool one-liners it replaced. Kept separate
    from _set_llm_cfg_int because ``bool`` and ``int`` are different coercion semantics;
    overloading one primitive with a coerce flag would be a semantics-surface change.
    """
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        agent_pool.llm_cfg[key] = bool(ui_cfg.get(key, default))


def _make_llm_cfg_bool_handler(key: str, default: bool) -> Callable:
    """Build the config handler for one llm_cfg BOOL toggle."""
    def _handler(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
        _set_llm_cfg_bool(ui_cfg, agent_pool, key, default)
    _handler.__name__ = f'_handle_{key}'
    return _handler


for _key, _default in (
        ('grep_char_limit', DEFAULT_GREP_CHAR_LIMIT),
        ('shell_char_limit', DEFAULT_SHELL_CHAR_LIMIT),
        ('code_char_limit', DEFAULT_CODE_CHAR_LIMIT),
        ('list_dir_char_limit', DEFAULT_LIST_DIR_CHAR_LIMIT),
        ('read_file_max_chars', DEFAULT_READ_FILE_MAX_CHARS)):
    register_config_handler(_key)(_make_llm_cfg_int_handler(_key, _default))

for _key, _default in (
        ('memory_hint_enabled', DEFAULT_MEMORY_HINT_ENABLED),
        # Sub-toggle of memory_hint_enabled (skill suggestions within memory hints).
        ('memory_hint_skill_suggestions', DEFAULT_MEMORY_HINT_SKILL_SUGGESTIONS),
        ('skill_auto_invalidate_enabled', DEFAULT_SKILL_AUTO_INVALIDATE_ENABLED),
        # UI Skill Cache master toggle writes both keys together.
        ('skill_cache_active_enabled', SKILL_CACHE_ACTIVE_ENABLED),
        ('skill_cache_commit_enabled', SKILL_CACHE_COMMIT_ENABLED),
        ('grep_spillover', DEFAULT_GREP_SPILLOVER)):
    register_config_handler(_key)(_make_llm_cfg_bool_handler(_key, _default))


def _set_settings_bool(ui_cfg: dict, agent_pool: Optional[Any], key: str, default: bool) -> None:
    """Set agent_pool.settings.<key> to bool(ui_cfg.get(key, default)), guarding on settings.

    The shared shape of the plain PoolSettings bool toggles: PoolSettings is a plain
    @dataclass with no __setattr__/properties, so the attribute name equals the config
    key. Act only when the pool exposes ``settings``, coerce with ``bool()``, and fall
    back to ``default`` when the key is absent. Behavior-identical to the per-handler
    one-liners it replaced.
    """
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        setattr(agent_pool.settings, key, bool(ui_cfg.get(key, default)))


def _make_settings_bool_handler(key: str, default: bool) -> Callable:
    """Build the config handler for one plain PoolSettings bool toggle."""
    def _handler(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
        _set_settings_bool(ui_cfg, agent_pool, key, default)
    _handler.__name__ = f'_handle_{key}'
    return _handler


# Plain PoolSettings bool toggles: every member is the identical shape (guard on
# settings, bool() coerce, default fallback, attribute name == key), differing only in
# key / default, so they now share a primitive + factory exactly like the llm_cfg
# family above. The per-key __name__ is preserved so the handler surface is unchanged;
# only CONFIG_HANDLERS[key] dict entries are produced, same as the hand-written handlers.
for _key, _default in (
        ('auto_skill_enabled', PoolSettings.auto_skill_enabled),
        # Pure settings gate — the Agent-Messages JSONL audit-trail writer reads the
        # flag on every call via getattr(..., 'user_message_log_enabled', True), so it
        # takes effect immediately for subsequent messages. Default ON.
        ('user_message_log_enabled', PoolSettings.user_message_log_enabled),
        ('loop_char_run_enabled', PoolSettings.loop_char_run_enabled),
        ('cli_agent_paths_ro', PoolSettings.cli_agent_paths_ro),
        ('soft_turn_limit', PoolSettings.soft_turn_limit),
        # Writes the persisted per-pool setting only; engine/turn_setup.py mirrors it
        # into the runtime settings.UNTRUSTED_TOOL_OUTPUT_WRAPPER global at each turn,
        # so the change takes effect on the next turn without a restart (OWASP LLM01).
        ('untrusted_tool_output_wrapper', PoolSettings.untrusted_tool_output_wrapper),
        ('auto_rollback_on_loop', PoolSettings.auto_rollback_on_loop),
        ('loop_exact_rollback_enabled', PoolSettings.loop_exact_rollback_enabled),
        ('loop_fuzzy_warning_enabled', PoolSettings.loop_fuzzy_warning_enabled),
        # DEPRECATED (2026-08): legacy KILL SWITCH for the fuzzy tier only — can
        # disable Tier 2 but never enable it on its own.
        ('tool_loop_detection_enabled', PoolSettings.tool_loop_detection_enabled),
        # Tier 2 escalation toggle: full rollback when a fuzzy loop persists
        # FUZZY_ESCALATION_TURNS after the warning (default False).
        ('tool_loop_fuzzy_rollback_enabled', PoolSettings.tool_loop_fuzzy_rollback_enabled)):
    register_config_handler(_key)(_make_settings_bool_handler(_key, _default))

# test_cli_agent_auto_setup imports and calls _handle_cli_agent_paths_ro by name, but
# the factory loop only populates CONFIG_HANDLERS and creates no module-level symbol,
# so alias the one test-facing name to keep that import working (same object, not a
# duplicate handler).
_handle_cli_agent_paths_ro = CONFIG_HANDLERS['cli_agent_paths_ro']


@register_config_handler('max_images_for_llm')
def _handle_max_images_for_llm(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update max images with base64 data sent to LLM (-1 = keep all)."""
    if agent_pool is not None and hasattr(agent_pool, 'llm_cfg'):
        try:
            val = int(ui_cfg.get('max_images_for_llm', MAX_IMAGES_FOR_LLM_DEFAULT))
            # Clamp to safe range: -1 (keep all) or 0-50
            if val != -1 and (val < 0 or val > 50):
                val = MAX_IMAGES_FOR_LLM_DEFAULT
            agent_pool.llm_cfg['max_images_for_llm'] = val
        except (ValueError, TypeError):
            pass  # Invalid value — keep existing setting


@register_config_handler('image_caption_mode')
def _handle_image_caption_mode(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update the image caption mode (auto/always/off). Invalid values normalize to 'auto'."""
    if agent_pool is None or not hasattr(agent_pool, 'settings'):
        return
    raw = ui_cfg.get('image_caption_mode', PoolSettings.image_caption_mode)
    if raw in ('auto', 'always', 'off'):
        agent_pool.settings.image_caption_mode = raw
    else:
        agent_pool.settings.image_caption_mode = PoolSettings.image_caption_mode


@register_config_handler('disabled_tools')
def _handle_disabled_tools(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update per-agent-class disabled tools configuration from UI settings panel.

    Validates tool names against the registry and silently ignores unknown tools
    for backwards compatibility (tools may be added/removed over time).
    """
    if agent_pool is None or 'disabled_tools' not in ui_cfg:
        return

    from agent_cascade.log import logger as _logger
    from agent_cascade.tools.base import TOOL_REGISTRY
    from agent_cascade.utils.disabled_tools import normalize_disabled_tools

    raw_dt = ui_cfg['disabled_tools']
    if not raw_dt:
        # Empty value — clear all disabled tools
        agent_pool.set_ui_disabled_tools({})
        return

    from agent_cascade.constants import RUNTIME_REGISTERED_TOOLS
    known_tools = set(TOOL_REGISTRY.keys()) | RUNTIME_REGISTERED_TOOLS

    try:
        if isinstance(raw_dt, dict):
            validated_dict = {}
            for agent_key, agent_tools in raw_dt.items():
                normalized = normalize_disabled_tools(agent_tools)
                # Silently filter out unknown tools (backwards compatibility)
                valid_tools = [t for t in normalized if t in known_tools]
                ignored = set(normalized) - set(valid_tools)
                if ignored:
                    _logger.debug(f"[disabled_tools] Ignoring unknown tools for '{agent_key}': {ignored}")
                if isinstance(agent_tools, (list, tuple)):
                    validated_dict[agent_key] = valid_tools
                else:
                    validated_dict[agent_key] = valid_tools
            agent_pool.set_ui_disabled_tools(validated_dict)
        else:
            normalized = normalize_disabled_tools(raw_dt)
            valid_tools = [t for t in normalized if t in known_tools]
            ignored = set(normalized) - set(valid_tools)
            if ignored:
                _logger.debug(f"[disabled_tools] Ignoring unknown tools (global): {ignored}")
            agent_pool.set_ui_disabled_tools(valid_tools)
    except Exception as e:
        _logger.warning(f"[disabled_tools] Failed to update disabled tools config: {e}")


@register_config_handler('auto_load_skills')
def _handle_auto_load_skills(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update per-agent-class always-load skill lists from the UI settings panel.

    Validates skill names against the live skill registry and silently ignores unknown
    names for robustness (skills may be added/removed over time) — same policy as
    _handle_disabled_tools. The UI rejects typos before posting; this backend filter is
    a safety net that never 500s.
    """
    if agent_pool is None or 'auto_load_skills' not in ui_cfg:
        return

    from agent_cascade.log import logger as _logger

    raw_als = ui_cfg['auto_load_skills']
    if not raw_als:
        # Empty value — clear all per-class overrides (every class falls back to default).
        agent_pool.set_ui_auto_load_skills({})
        return

    if not isinstance(raw_als, dict):
        _logger.warning('[auto_load_skills] Ignoring non-dict value of type %s',
                        type(raw_als).__name__)
        return

    # Single source for the live registry name set. skill_manager may be absent on a stub
    # pool — in that case skip name-filtering (persist as-is) rather than drop everything.
    skill_manager = getattr(agent_pool, 'skill_manager', None)
    known_skills = None
    if skill_manager is not None and hasattr(skill_manager, 'get_skill_names'):
        known_skills = set(skill_manager.get_skill_names())

    try:
        validated_dict = {}
        for agent_key, agent_skills in raw_als.items():
            if isinstance(agent_skills, str):
                agent_skills = [agent_skills]
            normalized = [s for s in (agent_skills or []) if isinstance(s, str)]
            if known_skills is not None:
                valid_skills = [s for s in normalized if s in known_skills]
                ignored = set(normalized) - set(valid_skills)
                if ignored:
                    _logger.debug(f"[auto_load_skills] Ignoring unknown skills for '{agent_key}': {ignored}")
            else:
                valid_skills = normalized
            # Preserve order (dedup, no sort) so the UI's checkbox order round-trips.
            validated_dict[agent_key] = list(dict.fromkeys(valid_skills))
        agent_pool.set_ui_auto_load_skills(validated_dict)
    except Exception as e:
        _logger.warning(f"[auto_load_skills] Failed to update auto_load_skills config: {e}")


@register_config_handler('delegator_workflow')
def _handle_delegator_workflow(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update per-agent-class delegator workflow booleans from the settings panel.

    Coerces values to bool and never 500s on a bad payload. An empty map clears
    all overrides (orchestrator falls back to ON, other classes to OFF).
    """
    if agent_pool is None or 'delegator_workflow' not in ui_cfg:
        return
    from agent_cascade.log import logger as _logger
    raw = ui_cfg['delegator_workflow']
    if not raw:
        agent_pool.set_ui_delegator_workflow({})
        return
    if not isinstance(raw, dict):
        _logger.warning('[delegator_workflow] Ignoring non-dict value of type %s',
                        type(raw).__name__)
        return
    try:
        agent_pool.set_ui_delegator_workflow({str(k): bool(v) for k, v in raw.items()})
    except Exception as e:
        _logger.warning(f"[delegator_workflow] Failed to update config: {e}")


@register_config_handler('media_gen')
def _handle_media_gen(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Persist media_gen backend settings into the shared pool_settings store.

    Accepts the full nested media_gen config object (the exported/importable
    shape). Validation mirrors POST /api/media_gen: a dict body with every
    registered backend block itself a dict. Writes through the shared store so
    the media_gen tool cache is invalidated immediately.
    """
    if 'media_gen' not in ui_cfg:
        return
    from agent_cascade import media_gen_config
    from agent_cascade.log import logger as _logger

    raw = ui_cfg['media_gen']
    error = media_gen_config.validate_media_gen_config(raw)
    if error:
        _logger.warning('[media_gen] Ignoring invalid settings: %s', error)
        return
    try:
        media_gen_config.save_media_gen_config(raw)
    except (OSError, TypeError) as e:
        _logger.warning('[media_gen] Failed to save settings: %s', e)


# ── PoolSettings handlers for fields without special logic ───────────────


@register_config_handler('compression_force_threshold')
def _handle_compression_force_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg['compression_force_threshold'])
        val = min(99.0, max(51.0, val))  # Keep within valid range (must be > warning threshold)
        agent_pool.settings.compression_force_threshold = val


@register_config_handler('compression_warning_threshold')
def _handle_compression_warning_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg['compression_warning_threshold'])
        val = min(99.0, max(50.0, val))  # Keep within valid range
        agent_pool.settings.compression_warning_threshold = val


@register_config_handler('compression_kv_precheckpoint_threshold')
def _handle_compression_kv_precheckpoint_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg['compression_kv_precheckpoint_threshold'])
        val = min(99.0, max(50.0, val))  # Keep within valid range
        agent_pool.settings.compression_kv_precheckpoint_threshold = val


@register_config_handler('compression_timeout')
def _handle_compression_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(1, int(ui_cfg['compression_timeout']))
        agent_pool.settings.compression_timeout = val


@register_config_handler('compression_force_cooldown')
def _handle_compression_force_cooldown(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(0, int(ui_cfg['compression_force_cooldown']))
        agent_pool.settings.compression_force_cooldown = val


@register_config_handler('compression_max_attempts')
def _handle_compression_max_attempts(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(1, int(ui_cfg['compression_max_attempts']))
        agent_pool.settings.compression_max_attempts = val


@register_config_handler('compression_review_max_retries')
def _handle_compression_review_max_retries(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Clamp to 0..5 (0 = reviewer gate fully off) and store the live value on pool.settings.

    Consumers (core.py gate + loop bound, agent_invoker.py review-prompt text) read
    pool.settings.compression_review_max_retries live — no module-global mirror to keep in sync.

    Clamp is 0-tolerant — ``max(0, …)`` NOT ``max(1, …)``: 0 is a legitimate value meaning
    "disable the gate entirely" (locked decision 2).
    """
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(0, min(5, int(ui_cfg['compression_review_max_retries'])))
        agent_pool.settings.compression_review_max_retries = val


@register_config_handler('compression_consolidation_threshold')
def _handle_compression_consolidation_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Clamp to >=3 (the minimum pile an N->2 consolidation can shrink) and store live.

    _should_consolidate reads pool.settings.compression_consolidation_threshold live,
    so a UI save takes effect on the next compression check without a restart.
    """
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.compression_consolidation_threshold = max(3, int(ui_cfg['compression_consolidation_threshold']))


@register_config_handler('compression_size_trigger_enabled')
def _handle_compression_size_trigger_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle the marker-pile token-budget L2 trigger (default OFF = count-only)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.compression_size_trigger_enabled = bool(ui_cfg['compression_size_trigger_enabled'])


@register_config_handler('compression_warning_band_dedup')
def _handle_compression_warning_band_dedup(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle once-per-band context-warning dedup (default OFF = re-fire the banner every turn)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.compression_warning_band_dedup = bool(ui_cfg['compression_warning_band_dedup'])


@register_config_handler('compression_warning_band_size')
def _handle_compression_warning_band_size(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the escalation-band width (pct points) for context-warning dedup; min 1 guards a zero-modulo band."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.compression_warning_band_size = max(1, int(ui_cfg['compression_warning_band_size']))


@register_config_handler('compression_count_trigger_enabled')
def _handle_compression_count_trigger_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle the marker-count L2 consolidation trigger (default ON; OFF = size-trigger-only)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.compression_count_trigger_enabled = bool(ui_cfg['compression_count_trigger_enabled'])


@register_config_handler('compression_marker_pile_min_tokens')
def _handle_compression_marker_pile_min_tokens(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Clamp to >=0 and store the marker-pile token-budget floor live.

    Clamp is 0-tolerant — ``max(0, …)`` NOT ``max(1, …)``: 0 is a legitimate floor meaning
    "no minimum; the budget is purely the window-percentage slice".
    """
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.compression_marker_pile_min_tokens = max(0, int(ui_cfg['compression_marker_pile_min_tokens']))


def apply_skill_bandit_weight(value: float) -> None:
    """Live-patch the skill-hint bandit weight into its consumer namespace.

    memory_hint/manager.py imports ``SKILL_BANDIT_WEIGHT`` via a module-level
    ``from settings import`` and reads it as a module global (NOT ``pool.settings``),
    so a live UI save must patch that module attribute to take effect without a restart.
    Imported lazily to avoid an import cycle. Used by the handler below and the
    api_server boot-sync seam.
    """
    import agent_cascade.memory_hint.manager as _mgr
    _mgr.SKILL_BANDIT_WEIGHT = value


@register_config_handler('skill_bandit_weight')
def _handle_skill_bandit_weight(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Clamp to 0.0..1.0 and live-apply the skill-hint bandit weight.

    Clamp is 0-tolerant — ``max(0.0, …)``: 0.0 is the default meaning "bandit off"
    (byte-identical precision path). Any value >0 enables the rank-only bandit (the
    SKILL_BANDIT_CONTROLLER knob stays OFF ⇒ admit-all / demote-only).
    """
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(0.0, min(1.0, float(ui_cfg.get('skill_bandit_weight', PoolSettings.skill_bandit_weight))))
        agent_pool.settings.skill_bandit_weight = val
        apply_skill_bandit_weight(val)


@register_config_handler('compression_proactive_threshold')
def _handle_compression_proactive_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = float(ui_cfg['compression_proactive_threshold'])
        val = min(96.0, max(50.0, val))  # Keep within valid range (must be below forced threshold)
        agent_pool.settings.compression_proactive_threshold = val


@register_config_handler('compression_context_reserve_tokens')
def _handle_compression_context_reserve_tokens(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(500, int(ui_cfg['compression_context_reserve_tokens']))
        agent_pool.settings.compression_context_reserve_tokens = val


@register_config_handler('compression_fraction')
def _handle_compression_fraction(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Handle compression_fraction setting.

    UI sends a percentage (e.g. 70); the single writer on runtime_state.state handles
    conversion + clamping. BUG_0029 Phase 2 (D-2b/D-2c): no duplicated clamp here.
    """
    from agent_cascade.runtime_state import state as _runtime_state
    _runtime_state.set_compression_fraction(float(ui_cfg['compression_fraction']))


@register_config_handler('auto_security')
def _handle_auto_security(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Auto-Ask Security toggle.

    Single writer is the pool (runtime_state + change-detected persistence); fall back to
    the runtime singleton when no pool is wired in.
    """
    from agent_cascade.runtime_state import state as _runtime_state
    enabled = bool(ui_cfg['auto_security'])
    setter = getattr(agent_pool, 'set_auto_security', None)
    if setter is not None:
        setter(enabled)
    else:
        _runtime_state.set_auto_security(enabled)


@register_config_handler('enable_stack_swap')
def _handle_enable_stack_swap(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Stack swap feature gate toggle."""
    from agent_cascade import settings as _ac_settings
    from agent_cascade.log import logger as _logger
    if _ac_settings.ENABLE_STACK_SWAP_FROM_ENV:
        _logger.info('[STACK_SWAP] enable_stack_swap update ignored: AGENT_CASCADE_ENABLE_STACK_SWAP env var set')
        return
    _ac_settings.ENABLE_STACK_SWAP = bool(ui_cfg['enable_stack_swap'])


@register_config_handler('stack_restore_on_boot')
def _handle_stack_restore_on_boot(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Restore active stack on server boot toggle."""
    from agent_cascade import settings as _ac_settings
    _ac_settings.STACK_RESTORE_ON_BOOT = bool(ui_cfg['stack_restore_on_boot'])


@register_config_handler('compression_min_usage_pct')
def _handle_compression_min_usage_pct(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Refuse agent-triggered compression below this context-usage percentage (0-100)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.compression_min_usage_pct = min(100.0, max(0.0,
                                                                       float(ui_cfg['compression_min_usage_pct'])))


@register_config_handler('tool_loop_sim_threshold')
def _handle_tool_loop_sim_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Tier-2 (fuzzy) similarity floor for near-duplicate tool-call cores (0-1)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.tool_loop_sim_threshold = min(1.0, max(0.0,
                                                                   float(ui_cfg['tool_loop_sim_threshold'])))


@register_config_handler('holder_dms_window_s')
def _handle_holder_dms_window_s(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Holder-side dead-man's-switch activity window (seconds; 0 disables the watchdog)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.holder_dms_window_s = max(0.0, float(ui_cfg['holder_dms_window_s']))


@register_config_handler('holder_dms_max_bound_s')
def _handle_holder_dms_max_bound_s(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Fallback DMS bound for sync tools that declare no finite dms_bound()."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.holder_dms_max_bound_s = max(0.0, float(ui_cfg['holder_dms_max_bound_s']))


@register_config_handler('afk_enabled')
def _handle_afk_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle the server-backed AFK flag (message/mode left untouched)."""
    from agent_cascade.runtime_state import state as _runtime_state
    _runtime_state.set_afk(bool(ui_cfg['afk_enabled']))


@register_config_handler('afk_message')
def _handle_afk_message(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the AFK nudge message without changing the enabled flag."""
    from agent_cascade.runtime_state import state as _runtime_state
    _runtime_state.set_afk(bool(_runtime_state.afk_enabled), str(ui_cfg['afk_message']))


@register_config_handler('afk_mode')
def _handle_afk_mode(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the AFK nudge mode ('basic' | 'admin') without changing the enabled flag."""
    from agent_cascade.runtime_state import state as _runtime_state
    from agent_cascade.settings import normalize_afk_mode
    _runtime_state.set_afk(bool(_runtime_state.afk_enabled), None,
                           normalize_afk_mode(ui_cfg['afk_mode']))


@register_config_handler('enable_agent_budgeting')
def _handle_enable_agent_budgeting(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = bool(ui_cfg['enable_agent_budgeting'])
        agent_pool.settings.enable_agent_budgeting = val


@register_config_handler('enable_log_index')
def _handle_enable_log_index(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle the FTS5 log + knowledge index (default OFF — zero overhead)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.enable_log_index = bool(ui_cfg['enable_log_index'])


@register_config_handler('log_index_prune_dead_files')
def _handle_log_index_prune_dead_files(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle dead-file prune for log_index.db (default ON — drop rows for gone files)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.log_index_prune_dead_files = bool(ui_cfg['log_index_prune_dead_files'])


@register_config_handler('log_index_max_db_mb')
def _handle_log_index_max_db_mb(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """DB size cap for log_index.db in MB (0 = disabled); clamped to >= 0."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.log_index_max_db_mb = max(0, int(ui_cfg['log_index_max_db_mb']))


@register_config_handler('effort_level')
def _handle_effort_level(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the effort preset ('low'|'medium'|'high'|'ultra').

    The preset is read live by the engine (turn/nest/budgeting gates) on each run; it
    does not mutate the persisted max_turns / enable_agent_budgeting values — those keep
    the user's own setting and are combined with the notch at enforcement time."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        from agent_cascade.settings import normalize_effort_level
        agent_pool.settings.effort_level = normalize_effort_level(ui_cfg['effort_level'])


@register_config_handler('auto_effort_enabled')
def _handle_auto_effort_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Master auto-effort switch. When False the estimator is never invoked and every
    child uses the pool effort dial."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.auto_effort_enabled = bool(ui_cfg['auto_effort_enabled'])


@register_config_handler('auto_effort_estimator')
def _handle_auto_effort_estimator(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Set the auto-effort estimator mode: 'classifier' | 'heuristic'. An unknown value
    keeps the current setting (the dial is never left in an invalid mode)."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        value = str(ui_cfg['auto_effort_estimator']).strip().lower()
        if value in ('classifier', 'heuristic'):
            agent_pool.settings.auto_effort_estimator = value


# Tiered model routing (BUG_0503) handlers — all write onto pool.settings, mirroring
# _handle_effort_level. Feature defaults OFF, so at default these never change behavior.
@register_config_handler('tiered_routing_enabled')
def _handle_tiered_routing_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Master tiered-routing switch. When False the router always returns 'strong'."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.tiered_routing_enabled = bool(ui_cfg['tiered_routing_enabled'])


@register_config_handler('weak_model')
def _handle_weak_model(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Model name for the cheap tier (same-endpoint swap). Empty → model-level switch off."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.weak_model = str(ui_cfg['weak_model'] or '')


@register_config_handler('strong_model')
def _handle_strong_model(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Model name for the strong tier (same-endpoint swap). Empty → no override."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.strong_model = str(ui_cfg['strong_model'] or '')


@register_config_handler('weak_endpoint_id')
def _handle_weak_endpoint_id(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Endpoint UUID for the cheap tier (different-endpoint routing). Empty → None."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        v = ui_cfg['weak_endpoint_id']
        agent_pool.settings.weak_endpoint_id = (str(v) if v else None)


@register_config_handler('strong_endpoint_id')
def _handle_strong_endpoint_id(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Endpoint UUID for the strong tier (different-endpoint routing). Empty → None."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        v = ui_cfg['strong_endpoint_id']
        agent_pool.settings.strong_endpoint_id = (str(v) if v else None)


@register_config_handler('tier_threshold')
def _handle_tier_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Turn-difficulty cut-off (weak iff score < this). Coerced to a clamped float."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        try:
            agent_pool.settings.tier_threshold = max(0.0, min(1.0, float(ui_cfg['tier_threshold'])))
        except (TypeError, ValueError):
            pass  # keep the current dial on an unparseable value


@register_config_handler('tier_class_weights')
def _handle_tier_class_weights(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Per-agent-class difficulty weight table ('Class:weight,...'). Stored verbatim."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.tier_class_weights = str(ui_cfg['tier_class_weights'] or '')


@register_config_handler('allow_parallel_agents')
def _handle_allow_parallel_agents(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.allow_parallel_agents = bool(ui_cfg['allow_parallel_agents'])


@register_config_handler('unload_unused_tools_post_compression')
def _handle_unload_unused_tools_post_compression(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    # MCP tool-unload toggle: sets pool.settings so the compression module reads it live
    # (compression/core.py: _maybe_unload_unused_mcp_tools). Persisted via save_trigger.
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.unload_unused_tools_post_compression = bool(ui_cfg['unload_unused_tools_post_compression'])


@register_config_handler('self_compression_enabled')
def _handle_self_compression_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    # BUG_0631 self-compression toggle: sets pool.settings so the compression module reads it live
    # (compression/core.py: _self_compression_enabled). Persisted via save_trigger.
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.self_compression_enabled = bool(ui_cfg['self_compression_enabled'])


@register_config_handler('compression_kv_precheckpoint')
def _handle_compression_kv_precheckpoint(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    # Warm-prefix KV checkpoint toggle: sets pool.settings so compression_exec reads it live
    # (engine/compression_exec.py: _get_pool_setting). Persisted via save_trigger.
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.compression_kv_precheckpoint = bool(ui_cfg['compression_kv_precheckpoint'])


@register_config_handler('state_kv_save_enabled')
def _handle_state_kv_save_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    # Automatic checkpoint toggle only — NOT a global KV master switch. The manual
    # Save/Load buttons gate on per-endpoint capability (is_state_save_capable)
    # and work with this off; see the state_kv_save_enabled field in agent_instance.py.
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.state_kv_save_enabled = bool(ui_cfg['state_kv_save_enabled'])


@register_config_handler('state_save_cooldown_s')
def _handle_state_save_cooldown_s(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        try:
            agent_pool.settings.state_save_cooldown_s = max(0.0, float(ui_cfg['state_save_cooldown_s']))
        except (TypeError, ValueError):
            pass


@register_config_handler('state_save_min_context_tokens')
def _handle_state_save_min_context_tokens(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        try:
            agent_pool.settings.state_save_min_context_tokens = max(0, int(ui_cfg['state_save_min_context_tokens']))
        except (TypeError, ValueError):
            pass


@register_config_handler('safe_mode_auto_ram_floor_mb')
def _handle_safe_mode_auto_ram_floor_mb(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.safe_mode_auto_ram_floor_mb = max(0, int(ui_cfg['safe_mode_auto_ram_floor_mb']))


@register_config_handler('safe_mode_auto_vram_floor_mb')
def _handle_safe_mode_auto_vram_floor_mb(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.safe_mode_auto_vram_floor_mb = max(0, int(ui_cfg['safe_mode_auto_vram_floor_mb']))


@register_config_handler('auto_async_timeout_threshold')
def _handle_auto_async_timeout_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    # shell_cmd auto-async threshold (seconds). 0 disables auto-async (long jobs run blocking
    # sync); read live by tools/custom/shell_cmd.py::_resolve_auto_async_threshold. BUG_0723.
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.auto_async_timeout_threshold = max(0, int(ui_cfg['auto_async_timeout_threshold']))


@register_config_handler('idle_check_interval')
def _handle_idle_check_interval(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(1, int(ui_cfg['idle_check_interval']))
        agent_pool.settings.idle_check_interval = val


@register_config_handler('max_nesting_depth')
def _handle_max_nesting_depth(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(1, int(ui_cfg['max_nesting_depth']))
        agent_pool.settings.max_nesting_depth = val


@register_config_handler('security_check_timeout')
def _handle_security_check_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(1, int(ui_cfg['security_check_timeout']))
        agent_pool.settings.security_check_timeout = val


@register_config_handler('sleeping_timeout')
def _handle_sleeping_timeout(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    # DEPRECATED (2026-08): Kept for backward compatibility only; sleeping_timeout is no longer used.
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(1, int(ui_cfg['sleeping_timeout']))
        agent_pool.settings.sleeping_timeout = val


@register_config_handler('sleeping_wakeup_interval')
def _handle_sleeping_wakeup_interval(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(1, int(ui_cfg['sleeping_wakeup_interval']))
        agent_pool.settings.sleeping_wakeup_interval = val


@register_config_handler('tail_sync_check_enabled')
def _handle_tail_sync_check_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = bool(ui_cfg['tail_sync_check_enabled'])
        agent_pool.settings.tail_sync_check_enabled = val


# LLM config keys — all share one handler (defense-in-depth optimization).
# Registered under each key so any LLM key present triggers the check.


def _handle_llm_config(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update default LLM config if changed (defense-in-depth optimization)."""
    from agent_cascade.log import logger as _logger
    if agent_pool is not None and hasattr(agent_pool, 'api_router'):
        new_llm_cfg = {k: v for k, v in ui_cfg.items() if k in LLM_CFG_KEYS}
        current_llm_cfg = agent_pool.api_router.default_llm_cfg or {}
        if new_llm_cfg != {k: current_llm_cfg.get(k) for k in new_llm_cfg}:
            agent_pool.api_router.update_default_llm_cfg(new_llm_cfg)
        else:
            _logger.debug('[update_config] LLM config unchanged')


# Each key is bound at decoration time (register_config_handler(_llm_key)), so there is
# no late-binding closure issue — every registered handler routes to _handle_llm_config.
for _llm_key in LLM_CFG_KEYS:

    @register_config_handler(_llm_key)
    def _handler(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
        _handle_llm_config(ui_cfg, agent_pool, agents)


# ── Cache pool config handlers ──────────────────────────────────────────


@register_config_handler('cache_pool_enabled')
def _handle_cache_pool_enabled(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Toggle cache pool on/off and propagate to all running instances."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = bool(ui_cfg['cache_pool_enabled'])
        agent_pool.settings.cache_pool_enabled = val
        # Propagate toggle to all existing instance cache pools (thread-safe via lock)
        for inst in agent_pool.instance_conversations.values():
            cp = getattr(inst, 'cache_pool', None)
            if cp is not None:
                with cp._lock:
                    cp.enabled = val


@register_config_handler('cache_pool_size')
def _handle_cache_pool_size(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update rolling buffer size for cache pools and propagate to existing instances."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(5, int(ui_cfg['cache_pool_size']))  # Min 5 entries to prevent useless pools
        agent_pool.settings.cache_pool_size = val
        # Propagate size change to all existing instance cache pools (thread-safe via lock)
        for inst in agent_pool.instance_conversations.values():
            cp = getattr(inst, 'cache_pool', None)
            if cp is not None:
                with cp._lock:
                    # deque.maxlen is immutable; replace the entire deque preserving recent entries
                    preserved = list(cp._entries)[-val:]
                    cp._entries = Deque(preserved, maxlen=val)
                    cp.max_size = val


@register_config_handler('cache_threshold_chars')
def _handle_cache_threshold(ui_cfg: dict, agent_pool: Optional[Any], agents: list) -> None:
    """Update character threshold for output and granular arg caching."""
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        val = max(100, int(ui_cfg['cache_threshold_chars']))  # Min 100 chars
        agent_pool.settings.cache_threshold_chars = val


# ── Router class ─────────────────────────────────────────────────────────


class ConfigUpdateRouter:
    """Routes config key updates to their respective handler functions.

    Each registered handler is called only if its corresponding config key
    is present in the incoming ui_cfg dict (defense-in-depth optimization).

    Usage:
        router = ConfigUpdateRouter(agent_pool, agents)
        await router.apply(ui_cfg)
    """

    def __init__(self, agent_pool: Optional[Any], agents: list):
        self.agent_pool = agent_pool
        self.agents = agents

    async def apply(self, ui_cfg: Dict[str, Any]) -> None:
        """Apply all config keys present in ui_cfg to their registered handlers.

        Iterates over keys actually present in ui_cfg (not all 30+ handlers)
        for O(K) dispatch where K = number of changed keys.
        """
        from agent_cascade.log import logger as _logger
        for key in ui_cfg:
            handler = CONFIG_HANDLERS.get(key)
            if handler is not None:
                try:
                    handler(ui_cfg, self.agent_pool, self.agents)
                except Exception as e:
                    _logger.warning(f"Config update failed for '{key}': {e}")
