# ============================================================================
# AgentCascade Constants Module
# ============================================================================
# Centralized constants for the agent_cascade package.
# This module provides shared configuration values, tool sets, and other
# constants to avoid duplication across multiple files.
# ============================================================================

from __future__ import annotations

# ────────────────────────────────────────────────────────────────────────────
# Tool Sets (frozensets for immutability and set operations)
# ────────────────────────────────────────────────────────────────────────────

# Tools that require user approval before execution.
# Auto-launched agents should not use these tools to prevent unexpected side effects.
ALL_USER_APPROVAL_TOOLS: frozenset[str] = frozenset({
    'shell_cmd',  # Execute shell commands on the host system
    'code_interpreter',  # Run Python code in a sandboxed environment
    'write_file',  # Create or overwrite files (requires approval if not agent-owned)
    'edit_file',  # Edit existing files (requires approval if not agent-owned)
    'delete_file',  # Delete files (requires approval if not agent-owned)
    'copy_file',  # Copy files or directories
    'call_cli_agent',  # Spawn an external AI coding CLI (Claude Code / opencode / Antigravity) in Docker
})

# ── Agent-class default disabled tools (defense-in-depth) ────────────────────
# Not applied by the resolver any more (Layer 3 removed): the UI (pool_settings.json →
# _ui_disabled_tools) is the single source of truth for per-agent tool restrictions.
# Two LIVE consumers remain, so these constants must NOT be removed:
#   * the one-time config migration in pool/config_persist.py
#     (_migrate_class_defaults_to_ui_config) that seeds pool_settings.json on first run after
#     upgrade (sentinel `_class_defaults_migrated`), and
#   * settings.py, which derives the system advisor toolset floor from
#     DEFAULT_SECURITY_DISABLED_TOOLS below.

# Default disabled tools for Security agent.
# Security agent performs read-only analysis, so it should not use user-approval tools.
DEFAULT_SECURITY_DISABLED_TOOLS: frozenset[str] = frozenset({
    'call_agent',  # Delegate tasks to specialized agent instances
    'code_interpreter',  # Run Python code in a sandboxed environment
    'compress_context',  # Summarize conversation history
    'copy_file',  # Copy files or directories
    'delete_file',  # Delete files
    'dismiss_agent',  # End sub-agent sessions and clear context
    'edit_file',  # Edit existing files
    'forget_last',  # Forget/truncate last tool response
    'load_skill',  # Load registered skill instructions
    'propose_skill',  # Propose new reusable skills
    're_indent',  # Re-indent file blocks
    'scan_skills',  # Scan registered skills
    'shell_cmd',  # Execute shell commands on the host system
    'write_file',  # Create or overwrite files
})

# Default disabled tools for Compressor agent (static class-default fallback baseline).
# Compressor agent needs all tools disabled — it only performs compression internally.
# Best-effort static completion only; the authoritative all-tools union is forced at runtime in
# _configure_compressor_instance (agent_invoker.py).
DEFAULT_COMPRESSOR_DISABLED_TOOLS: frozenset[str] = frozenset({
    'calculate',  # Evaluate mathematical expressions
    'call_agent',  # Delegate tasks to specialized agent instances
    'call_cli_agent',  # Run external AI coding CLI harnesses
    'code_interpreter',  # Run Python code in a sandboxed environment
    'code_map',  # Map code file structure
    'compress_context',  # Summarize conversation history
    'copy_file',  # Copy files or directories
    'delete_file',  # Delete files
    'dismiss_agent',  # End sub-agent sessions and clear context
    'edit_file',  # Edit existing files
    'forget_last',  # Forget/truncate last tool response
    'grep',  # Search for text patterns in files
    'list_agents',  # List available agent classes and active instances
    'list_dir',  # List files and subdirectories
    'load_skill',  # Load registered skill instructions
    'propose_skill',  # Propose new reusable skills
    're_indent',  # Re-indent file blocks
    'read_file',  # Read file contents
    'read_logs',  # Read JSON/JSONL log files
    'scan_skills',  # Scan registered skills
    'send_message',  # Send async message to another agent or user
    'shell_cmd',  # Execute shell commands on the host system
    'syntax_check',  # Check file syntax without executing
    'system_info',  # Retrieve current system information
    'tool_search',  # Discover/unlock deferred MCP tools
    'view_image',  # View image files or capture screen content
    'view_media',  # View image/audio/video with crop/slice/extract
    'web_extractor',  # Get content of a webpage
    'web_search',  # Search for information from the internet
    'write_file',  # Create or overwrite files
    # Sentinel that blocks all dynamically registered MCP tools; not a real tool name.
    '__all_mcp_tools__',
})

# Default disabled tools for Generalist agent.
DEFAULT_GENERALIST_DISABLED_TOOLS: frozenset[str] = frozenset({
    'call_agent',  # Delegate tasks to specialized agent instances
    'dismiss_agent',  # End sub-agent sessions and clear context
})

# Default disabled tools for Orchestrator agent.
DEFAULT_ORCHESTRATOR_DISABLED_TOOLS: frozenset[str] = frozenset({
    'forget_last',  # Forget/truncate last tool response
})

# Default disabled tools for Reviewer agent.
DEFAULT_REVIEWER_DISABLED_TOOLS: frozenset[str] = frozenset({
    'call_agent',  # Delegate tasks to specialized agent instances
    'dismiss_agent',  # End sub-agent sessions and clear context
})

# Default disabled tools for Writer agent.
DEFAULT_WRITER_DISABLED_TOOLS: frozenset[str] = frozenset({
    'shell_cmd',  # Execute shell commands on the host system
})

# Default disabled tools for dynamically discovered agents without explicit config.
# Security baseline: newly loaded agents start READ-ONLY until user grants more access.
# Applied ONLY when agent has zero disabled_tools configuration AND is not one of the
# core system agents (orchestrator/security/compressor/generalist/reviewer/writer).
# See resolve_disabled_tools_for_agent() in agent_cascade.utils.disabled_tools.
DEFAULT_NEW_AGENT_DISABLED_TOOLS: frozenset[str] = frozenset({
    # Host/system access
    'shell_cmd',  # Execute shell commands on host system
    'code_interpreter',  # Run Python code in sandbox

    # File mutations (agents start read-only)
    'write_file',  # Create/overwrite files
    'edit_file',  # Modify existing files
    'delete_file',  # Delete files
    'copy_file',  # Copy files/directories
    're_indent',  # Re-indent file blocks (mutates files on disk)

    # Network access
    'web_search',  # External search queries
    'web_extractor',  # Fetch web page content

    # System modification
    'propose_skill',  # Create new reusable skills

    # MCP tools sentinel — disables all dynamically registered MCP tools by default
    '__all_mcp_tools__',  # Sentinel: block ALL MCP tools (e.g., memory-get, filesystem-read)
})

# Default disabled tools for the Admin oversight class (read-only enforcement).
# The Admin role is read-only by soul ("watch, don't work") but declares no tool directive,
# and the call_agent spawn path never sets restricted_shell (that flag is system-agent-spawn
# only) — so an Admin child would otherwise inherit the caller's permissive toolset and could
# edit files / run shell. This set is merged into a call_agent-spawned Admin child's disabled
# tools at child init so the read-only guarantee is enforced at both the offered-schema and the
# use-time denial gates. Host-exec and file-mutation tools are disabled; read tools, web
# research and skill loading stay enabled (the AFK review needs them). Not env-backed on
# purpose: this is a read-only security floor, not a user-tunable.
ADMIN_CLASS_READ_ONLY_DISABLED_TOOLS: frozenset[str] = frozenset({
    'shell_cmd',          # Execute shell commands on host system
    'code_interpreter',   # Run Python code in a sandboxed environment
    'write_file',         # Create/overwrite files
    'edit_file',          # Modify existing files
    'delete_file',        # Delete files
    'copy_file',          # Copy files/directories
    're_indent',          # Re-indent file blocks (mutates files on disk)
    # A read-only oversight (Admin) agent must not spawn sub-agents: children inherit the
    # caller's permissive toolset, so spawning would defeat the read-only guarantee.
    'call_agent',         # Delegate tasks to specialized agent instances
})

# Read-only floor for the Reviewer class: REMOVED (BUG_0448 policy reversal).
# Reviewer now follows its UI/pool settings like any other agent class.
# The constant is retained (empty) for import compatibility with existing
# gate code in helpers.py, system_agent.py, and tool_execution.py.
# Admin read-only floor (ADMIN_CLASS_READ_ONLY_DISABLED_TOOLS) is unchanged.
REVIEWER_CLASS_READ_ONLY_DISABLED_TOOLS: frozenset[str] = frozenset()

# Tools kept ENABLED by default for dynamically loaded agents:
# - call_agent, dismiss_agent — essential for agent coordination
#   (list_agents is deprecated in favor of system_info help="agents")
# - read_file, view_image, list_dir, grep — safe read-only file operations
# - compress_context, forget_last — context management (not security risks)
# - system_info, read_logs, code_map, calculate, syntax_check — info utilities
# - scan_skills, load_skill — skill access (read-only)

# Tools that are registered at runtime via agent_factory.py (not in TOOL_REGISTRY)
# but should be accepted by disabled_tools validation
RUNTIME_REGISTERED_TOOLS: frozenset[str] = frozenset({
    'call_agent',
    'call_cli_agent',
    'dismiss_agent',
    'list_agents',
    '__all_mcp_tools__',  # Sentinel value for MCP tool blocking (not a real tool)
})

# Tools kept registered/callable (in function_map) but never offered to the model
# (deprecated → use the named replacement). Subtracted in order_offered_tool_names().
HIDDEN_OFFERED_TOOLS: frozenset[str] = frozenset({
    'list_agents',  # deprecated → use system_info(help="agents")
})

# ────────────────────────────────────────────────────────────────────────────
# Configuration Keys (tuples for use in membership tests)
# ────────────────────────────────────────────────────────────────────────────

# LLM config keys for update_config optimization (defense-in-depth).
# Single source of truth — imported by both api_server.py and config_handlers.py.
# (Previously duplicated in each module to avoid a circular import; constants.py is
# a leaf module with no agent_cascade imports, so it is safe for both to import.)
LLM_CONFIG_KEYS: frozenset[str] = frozenset({
    'model', 'api_base', 'api_key', 'temperature', 'max_tokens',
    'max_input_tokens', 'max_output_tokens', 'top_p', 'frequency_penalty',
    'presence_penalty', 'stop_sequences', 'timeout', 'model_type',
    # Operational logging toggle: when True the engine logs the raw API POST body.
    # Popped from generate_cfg in llm/oai.py before the LLM call (never sent to the model).
    'log_api_post',
})

# Config keys that should be broadcast from pool.llm_cfg to all agents.
# Used by api_integration.py to propagate tool char limits and image settings.
POOL_SETTINGS_TO_BROADCAST: tuple[str, ...] = (
    'tool_result_max_chars',
    'wild_read_truncation_chars',
    'grep_char_limit',
    'grep_spillover',
    'shell_char_limit',
    'code_char_limit',
    'list_dir_char_limit',
    'read_file_max_chars',
    'max_images_for_llm',
    # Memory-hint feature (plan §7) — propagated to agents so tool-level reads see them.
    'memory_hint_enabled',
    'memory_hint_threshold',
    'memory_hint_max_entries',
    'memory_hint_query_chars',
    'memory_hint_skill_query_chars',
    'memory_hint_cooldown_seconds',
    'memory_hint_skill_suggestions',
        'memory_hint_skill_threshold',
    # Skill auto-load — propagated so tool-level reads see the live toggle/threshold.
    # The manager reads pool.llm_cfg live; added alongside memory_hint_skill_threshold for consistency.
    'memory_hint_skill_autoload_enabled',
    'memory_hint_skill_autoload_threshold',
    'memory_hint_skill_relevance_gate',
    'memory_hint_skill_relevance_band',
    # Skill invalidation (adaptive count-cap) — propagated so tool-level reads see them.
    'skill_auto_invalidate_enabled',
    'skill_active_target_k',
    'skill_active_min_cap',
    'skill_active_max_cap',
    # Task-aware skill cache — master toggle (active) + commit mode, propagated live.
    'skill_cache_active_enabled',
    'skill_cache_commit_enabled',
    # Skill-scoring constants (research §5/§7/§18 + D-SAFE) — propagated so the frontend settings
    # response carries current values (mirrors how SKILL_ACTIVE_* reach the UI).
    'skill_score_q0',
    'skill_score_kq',
    'skill_score_nhalf',
    'skill_score_ghalf',
    'skill_score_rflood',
    'skill_score_tau_turns',
    'skill_score_dq',
    'skill_score_nmin',
    'skill_fair_window_turns',
    'skill_max_evictions_per_pass',
    # Always-protected (unremovable) meta-skill set — STRING setting, propagated to the frontend.
    'skill_always_protected',
    # Candidate-promotion gate — min ratings, eval timer period, pending-days deadline, and the
    # unrated-on-expiry policy. Propagated so the frontend settings response carries current values.
    'candidate_min_ratings',
    'candidate_eval_interval_seconds',
    'candidate_max_pending_days',
    'candidate_expiry_policy',
)

# Default value for max_images_for_llm when not explicitly configured.
# -1 = keep all images, N >= 0 = keep only last N with base64 data.
MAX_IMAGES_FOR_LLM_DEFAULT: int = -1

# Config keys that should NOT be passed to the LLM API.
# These are operational settings used by the execution engine, not model parameters.
# This tuple merges ALL items from api_integration.py, api_server.py, and agent_invoker.py.
NON_LLM_KEYS: tuple[str, ...] = (
    # Execution control settings
    'max_auto_rollbacks',
    'auto_rollback_on_loop',
    'auto_continue',
    'completion_classifier_enabled',
    'max_turns',
    'soft_turn_limit',
    'token_budget',  # Cost/token-budget Slice 2: execution control, must NOT leak to LLM API
    'budget_unit',   # Cost/token-budget Slice 2: 'turns'|'tokens' mode marker, execution control only
    'enable_agent_budgeting',
    'effort_level',  # Coarse turn/nesting/budgeting preset, execution control only, must NOT leak to LLM API
    'auto_effort_enabled',     # Auto-effort master switch, execution control only
    'auto_effort_estimator',   # Auto-effort estimator mode ('classifier'|'heuristic'), execution control only
    'allow_parallel_agents',
    'state_kv_save_enabled',
    'state_save_cooldown_s',
    'state_save_min_context_tokens',
    'untrusted_tool_output_wrapper',  # Trust-boundary wrapper (OWASP LLM01): execution control, must NOT leak to LLM API
    'unload_unused_tools_post_compression',
    'self_compression_enabled',  # BUG_0631: same-agent compression toggle — execution control, must NOT leak to LLM API
    'compression_kv_precheckpoint',  # warm-prefix KV checkpoint toggle — execution control, must NOT leak to LLM API
    'safe_mode_auto_ram_floor_mb',
    'safe_mode_auto_vram_floor_mb',
    'auto_async_timeout_threshold',  # shell_cmd auto-async threshold — execution control, not an LLM API param (BUG_0723)
    'max_parallel_agents',
    'max_input_tokens',  # Execution control (input truncation threshold) — not an LLM API parameter

    # Workspace configuration
    'work_access_folders',

    # Tool result limits
    'tool_result_max_chars',
    'grep_char_limit',
    'grep_spillover',
    'shell_char_limit',
    'code_char_limit',
    'read_file_max_chars',

    # Image base64 management (read from generate_cfg in _preprocess_messages, not sent to LLM API)
    'max_images_for_llm',

    # Tool-specific settings
    'disabled_tools',
    'seed',
    'read_file_limit',

    # Candidate-promotion gate (skill-UI-knobs) — operational candidate eval/promotion settings,
    # NOT model parameters; added per orchestrator decision so they are excluded from LLM API
    # payloads. (The skill_score_* analog is handled in the skill-scoring block below.)
    'candidate_min_ratings',
    'candidate_eval_interval_seconds',
    'candidate_max_pending_days',
    'candidate_expiry_policy',

    # Skill-scoring knobs (skill-UI-knobs) — operational rebalance/scoring settings, NOT model
    # parameters; propagated to the frontend (POOL_SETTINGS_TO_BROADCAST) yet stripped from LLM API
    # payloads. Covers the whole SKILL_SCORE_SETTINGS family incl. the non-prefixed fair-window /
    # evictions knobs (the 'skill_score_rflood' quirk maps to r_floor but keys by this spelling).
    # (Closes BUG_0696; supersedes the deferred-follow-up note in the candidate block above.)
    'skill_score_q0',
    'skill_score_kq',
    'skill_score_nhalf',
    'skill_score_ghalf',
    'skill_score_rflood',
    'skill_score_tau_turns',
    'skill_score_dq',
    'skill_score_nmin',
    'skill_fair_window_turns',
    'skill_max_evictions_per_pass',
    'skill_rebalance_min_interval',

    # Endpoint-identifying keys (exclude to let agents use their own API Router config)
    'model',
    'model_server',
    'api_base',
    'base_url',
    'api_key',
    'model_type',
)
