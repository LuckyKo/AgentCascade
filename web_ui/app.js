/**
 * AgentCascade Console — Frontend Application
 *
 * Connects to the API server via WebSocket for real-time streaming.
 * Renders messages with markdown, handles editing, deletion, and approvals.
 */

// ── Markdown setup ───────────────────────────────────────────────────────────
// Guard against missing libs (e.g. offline / vendor load failure) so a missing
// `marked` or `hljs` degrades to plain text instead of aborting the whole script.
// NOTE: marked >= v5 no longer invokes the `highlight` option from setOptions,
// so this callback is inert under the vendored marked v12 — it's kept only as a
// harmless safety net. Code blocks are emitted with a language class; actual
// highlighting would need a separate post-parse hljs pass (out of scope here).
if (typeof marked !== 'undefined') {
  marked.setOptions({
    breaks: true,
    gfm: true,
    highlight: (code, lang) => {
      if (typeof hljs === 'undefined') return code; // no syntax highlighting available
      if (lang && hljs.getLanguage(lang)) {
        try { return hljs.highlight(code, { language: lang }).value; } catch { }
      }
      return hljs.highlightAuto(code).value;
    },
  });
}

// ── DOMPurify security configuration ─────────────────────────────────────────
// Hardened config: explicitly whitelist allowed tags/attributes for defense-in-depth.
if (typeof DOMPurify !== 'undefined') {
  DOMPurify.setConfig({
    ALLOWED_TAGS: ['b','i','u','em','strong','a','code','pre','blockquote',
                   'p','br','hr','ul','ol','li','table','thead','tbody',
                   'tr','th','td','img','video','audio','source','details','summary','span','h1','h2','h3',
                   'h4','h5','h6','div','section','article','mark','del'],
    ALLOWED_ATTR: ['href','src','title','class','open','style','alt','controls','playsinline','loop','muted','autoplay','poster','preload'],
    ALLOW_DATA_ATTR: true,
  });
}

// ── Constants ────────────────────────────────────────────────────────────────
const USER = 'user';
const ASSISTANT = 'assistant';
const SYSTEM = 'system';
const FUNCTION = 'function';
const DEFAULT_SESSION_NAME = 'Maine'; // Default session/agent name

// Tab ID prefix — all agents (including session primary) use 'sub-' prefix for their tabs.
const TAB_PREFIX = 'sub-';  // e.g., 'sub-Maine'

// ── Throttle configuration (all streaming/render timing constants in one place) ──
const THROTTLE = Object.freeze({
  PUSH_IMMEDIATE_MS: 30,       // ActivityBar push throttle
  RENDER_BASE_MS: 250,         // base streaming render throttle (sub-agent + root; raised to reduce image re-decode pressure during streaming)
  RENDER_ROOT_MAX_MS: 500,     // root agent max render throttle cap (adaptive)
  RENDER_STREAM_SMOOTH_MS: 100, // dedicated smooth cadence for VISIBLE growing stream content (perceived "periodic refresh"); overrides the coarse adaptive throttle only while the on-screen bubble is actively growing
  RENDER_STREAM_MAX_MS: 500,    // ceiling for the adaptive smooth cadence (matches RENDER_ROOT_MAX_MS); prevents a slow render from stalling the visible refresh for seconds
  ACTIVITY_BAR_RENDER_MS: 200, // ActivityBar full render throttle
  GEN_STATS_MS: 500,           // gen stats update throttle (~2Hz)
  CONTROLS_MS: 1000,           // controls update throttle (~1Hz)
  TELEMETRY_MS: 2000,          // telemetry panel update throttle (~2s)
  TELEMETRY_FETCH_MS: 30000,   // periodic REST re-fetch of the full telemetry tables (fingerprint A/B + agent-class usage) during generation; no need for fast telemetry
  RENDER_DIAG_THRESHOLD_MS: 100, // render duration diagnostic warning threshold
  AUTO_SECURITY_SYNC_DEBOUNCE: 100, // Debounce window for server→client auto-security state sync (ms)
  AUTO_SECURITY_TOGGLE_GUARD: 150,  // Guard window blocking toggle clicks during incoming server sync (ms)
});

// D2: number of raw reasoning deltas before forcing a full re-render that re-parses the thinking
// markdown. Mirrors fast path 2's content drift-correction counter so streamed reasoning doesn't
// stay unformatted indefinitely on long thinking phases.
const REASONING_DRIFT_INTERVAL = 8;

const AUTO_SCROLL_THRESHOLD = 50; // Distance from bottom (px) to consider user "at bottom" for auto-scroll

// Notification sound cooldown to prevent rapid repeated sounds
let lastNotificationSoundTime = 0;
const NOTIFICATION_COOLDOWN_MS = 500;

// Telemetry polling guard: ensures the periodic full-tables setInterval is created exactly once.
let _telemetryPollStarted = false;

// ── Import retry configuration ──
const IMPORT_RETRY_MAX_ATTEMPTS = 10;
const IMPORT_RETRY_INTERVAL_MS = 100;
const IMPORT_RETRY_INITIAL_DELAY_MS = 50;

// Pre-compiled regexes for thinking blocks (consistent with backend)
const _TAG_THINK = 'think';
const _TAG_THOUGHT = 'thought';
const _THINK_BLOCK_ANCHORED_RE = new RegExp('^\\s*<(' + _TAG_THINK + '|' + _TAG_THOUGHT + ')>([\\s\\S]*?)(</\\1>|$)', 'i');
const _THINK_BLOCK_BRACKET_ANCHORED_RE = new RegExp('^\\s*\\[(' + _TAG_THINK.toUpperCase() + '|' + _TAG_THOUGHT.toUpperCase() + ')\\]([\\s\\S]*?)(\\[/\\1\\]|$)', 'i');
const _GEMMA_THOUGHT_ANCHORED_RE = /^\s*<\|channel>thought([\s\S]*?)(<channel\|>|$)/i;

// Matches a drained <system-notification>…</system-notification> fence emitted by the
// backend (_SYSTEM_NOTE_OPEN / _SYSTEM_NOTE_CLOSE in compression/handler.py). Used to pull
// system notes out of raw tool-result text (renderToolResult) and to rewrite them to a
// whitelisted <section> before markdown sanitization (renderMarkdown).
const _SYS_NOTE_RE = /<system-notification>\n?([\s\S]*?)\n?<\/system-notification>/g;

// ── State ────────────────────────────────────────────────────────────────────
const state = {
  // Root agent messages stored in subAgents under session name (e.g., 'Maine')
  // — same structure as all other agents, no special treatment.
  subAgents: {},
  // Ephemeral "ghost" replies to UI commands (/help, /models). MUST stay separate
  // from subAgents[name].messages — state/done frames do `state.subAgents[name] = sa`
  // (wholesale replace) which would wipe ghosts if they lived there. Held only in
  // browser memory, so a page refresh re-initializes this to {} and ghosts vanish.
  // Keyed by instance name -> array of {content, ts}. See case 'ghost_message' and
  // paintGhostMessages. (BUG_0437)
  ghostMessages: {},
  activeStack: [],
  approvals: [],
  generating: false,
  agents: [],
  agentIndex: 0,
  viewingAgentIndex: 0,
  sessionName: DEFAULT_SESSION_NAME,
  rootInstanceName: null,  // Canonical identity of the primary agent (may carry a birth stamp)
  connected: false,
  editingIndex: null,  // Which message index is being edited
  activeSubTab: null,
  genStats: {
    startTime: 0,
    firstTokenTime: 0,
    tokenCount: 0,
    lastContentLength: 0,
    active: false,
    // Throttle timestamps for streaming performance
    lastGenStatsUpdate: 0,       // For updateGenStats throttling (~2Hz)
        lastSubAgentRender: 0,      // For renderSubAgents throttling (~150ms during streaming)
        lastSubAgentRenderDuration: 0, // Track render duration for adaptive throttling
    lastContextBarUpdate: 0,    // For updateContextBar throttling (~1Hz during streaming)
    lastControlsUpdate: 0,      // For updateControls throttling (~1Hz)
  lastTelemetryUpdate: 0,     // updateTelemetryPanel throttling (~2s)
  },
  totalTokens: 0,
  totalWords: 0,
  maxTokens: 32768,
  autoSecurity: false,
  activeSecurityChecks: new Set(),
  securityResponses: {},
  // Race-condition guards for Auto-Ask toggle sync (see .agent_lessons/auto_ask_toggle_fixes.md)
  lastServerSyncTime: 0,       // Timestamp of the most recent server state broadcast
  autoSecuritySyncTimeout: null, // Debounce timer for incoming state syncs
  summary: "", // Active compression summary
  lastMemoryEditTime: 0, // Timestamp of last manual memory edit to prevent race condition reverts
  _lastIsGenerating: undefined, // For change detection in updateControls()
  closedTabs: new Set(JSON.parse(localStorage.getItem('agent-cascade-closed-tabs') || '[]')),
  agentMessages: [], // Populated via loadAgentMessages() on init
};

let ws = null;
let reconnectTimer = null;
// Root agent rendering state is now managed per-panel via panel.dataset.lastRenderedCount (same as sub-agents)

// Modern browsers optimize painting for hidden tabs automatically — no explicit check needed.
// The early-return check in stream_update was also removed to avoid render delays when switching back.

/** Clear auto-security debounce timer to prevent stale UI updates after disconnect or page unload */
function clearAutoSecurityTimers() {
  if (state.autoSecuritySyncTimeout) {
    clearTimeout(state.autoSecuritySyncTimeout);
    state.autoSecuritySyncTimeout = null;
  }
}

/** Mapping of pool settings to UI elements for syncPoolSettings loop-based sync (m7 fix).
 * Each entry: { id, prop, transform? } — prop is 'checked' or 'value'.
 * transform(value) is called to convert the server value before assignment. */
const POOL_SETTINGS_MAP = [
  // Core agent settings
  { id: '#setting-max-turns', prop: 'value', key: 'max_turns' },
  { id: '#setting-soft-turn-limit', prop: 'checked', key: 'soft_turn_limit' },
  { id: '#setting-untrusted-tool-output-wrapper', prop: 'checked', key: 'untrusted_tool_output_wrapper' },
  { id: '#setting-max-rollbacks', prop: 'value', key: 'max_auto_rollbacks' },
  { id: '#setting-auto-rollback', prop: 'checked', key: 'auto_rollback_on_loop' },
  { id: '#setting-agent-budgeting', prop: 'checked', key: 'enable_agent_budgeting' },
  // Effort preset: a single <select> whose value IS the notch string (low|medium|high|ultra),
  // so prop:'value' round-trips cleanly with no transform/index mapping.
  { id: '#effort-slider', prop: 'value', key: 'effort_level' },
  { id: '#setting-allow-parallel', prop: 'checked', key: 'allow_parallel_agents' },
  { id: '#setting-unload-unused-mcp', prop: 'checked', key: 'unload_unused_tools_post_compression' },
  { id: '#setting-self-compression', prop: 'checked', key: 'self_compression_enabled' },
  { id: '#setting-precompression-kv', prop: 'checked', key: 'compression_kv_precheckpoint' },
  // state_kv_save_enabled = automatic checkpoint toggle only (Security/compression saves);
  // it does NOT gate the manual Save/Load KV buttons — see index.html tooltip.
  { id: '#setting-state-kv-save', prop: 'checked', key: 'state_kv_save_enabled' },
  { id: '#setting-completion-classifier', prop: 'checked', key: 'completion_classifier_enabled' },
  { id: '#setting-auto-effort-enabled', prop: 'checked', key: 'auto_effort_enabled' },
  { id: '#setting-auto-effort-estimator', prop: 'value', key: 'auto_effort_estimator' },
  // Inner-loop detection (master toggle)
  { id: '#setting-inner-loop-detect', prop: 'checked', key: 'inner_loop_detect_enabled' },
  // Inner-loop thresholds
  { id: '#setting-loop-min-chars', prop: 'value', key: 'loop_min_chars' },
  { id: '#setting-loop-max-chars', prop: 'value', key: 'loop_max_chars' },
  { id: '#setting-loop-max-chars-enabled', prop: 'checked', key: 'loop_max_chars_enabled' },
  // Inner-loop detection modes
  { id: '#setting-loop-char-run', prop: 'checked', key: 'loop_char_run_enabled' },
  { id: '#setting-loop-char-run-limit', prop: 'value', key: 'loop_char_run_limit' },
  { id: '#setting-loop-two-phase', prop: 'checked', key: 'loop_two_phase_enabled' },
  // Inner-loop semantic parameters
  { id: '#setting-loop-suspicion-threshold', prop: 'value', key: 'loop_suspicion_threshold' },
  { id: '#setting-loop-confirm-required', prop: 'value', key: 'loop_confirm_required' },
  { id: '#setting-loop-cooldown-feeds', prop: 'value', key: 'loop_cooldown_feeds' },
  // Skills system
  { id: '#setting-enable-skills', prop: 'checked', key: 'default_load_skill_mode',
    transform: (v) => v === 'AUTO' },
  { id: '#setting-auto-skill-mode', prop: 'value', key: 'auto_skill_mode' },
  { id: '#setting-skill-selector-mode', prop: 'value', key: 'skill_selector_mode' },
  { id: '#setting-auto-skill-gen', prop: 'checked', key: 'auto_skill_enabled' },
  { id: '#setting-auto-skill-min-turns', prop: 'value', key: 'auto_skill_min_turns' },
  { id: '#setting-auto-skill-extra-turns', prop: 'value', key: 'auto_skill_extra_turns' },
  // Telegram bridge (Phase 3) — underscore key via getGenerateCfg().
  { id: '#setting-telegram-bridge-enabled', prop: 'checked', key: 'telegram_bridge_enabled' },
  // Retry policy settings (Phase 6)
  { id: '#setting-retry-max-attempts', prop: 'value', key: 'retry_max_attempts' },
  { id: '#setting-endpoint-max-retries', prop: 'value', key: 'endpoint_max_retries' },
  { id: '#setting-retry-base-delay', prop: 'value', key: 'retry_base_delay' },
  { id: '#setting-retry-max-delay', prop: 'value', key: 'retry_max_delay' },
      // Slot pool dead-man's switch — ONE knob. The hard cap is derived as 6x this value
      // server-side (pool/slots.py::_queue_limits); it is deliberately not a second setting.
      { id: '#setting-slot-queue-timeout', prop: 'value', key: 'slot_queue_timeout_seconds' },
  // Cache pool
  { id: '#setting-cache-pool-enabled', prop: 'checked', key: 'cache_pool_enabled' },
  { id: '#setting-cache-pool-size', prop: 'value', key: 'cache_pool_size' },
  { id: '#setting-cache-threshold-chars', prop: 'value', key: 'cache_threshold_chars' },
  // Tool char limits
  { id: '#setting-tool-result-max-chars', prop: 'value', key: 'tool_result_max_chars' },
  { id: '#setting-grep-char-limit', prop: 'value', key: 'grep_char_limit' },
  { id: '#setting-grep-spillover', prop: 'checked', key: 'grep_spillover' },
  { id: '#setting-shell-char-limit', prop: 'value', key: 'shell_char_limit' },
  { id: '#setting-auto-async-timeout', prop: 'value', key: 'auto_async_timeout_threshold' },
  { id: '#setting-code-char-limit', prop: 'value', key: 'code_char_limit' },
  { id: '#setting-list-dir-char-limit', prop: 'value', key: 'list_dir_char_limit' },
  { id: '#setting-read-file-max-chars', prop: 'value', key: 'read_file_max_chars' },
  { id: '#setting-wild-read-truncation-chars', prop: 'value', key: 'wild_read_truncation_chars' },
  // Memory-hint feature (plan §7) — underscore keys via getGenerateCfg(), like the tool-char family.
  { id: '#setting-memory-hint-enabled', prop: 'checked', key: 'memory_hint_enabled' },
  { id: '#setting-memory-hint-threshold', prop: 'value', key: 'memory_hint_threshold' },
  { id: '#setting-memory-hint-max-entries', prop: 'value', key: 'memory_hint_max_entries' },
  { id: '#setting-memory-hint-query-chars', prop: 'value', key: 'memory_hint_query_chars' },
  { id: '#setting-memory-hint-cooldown', prop: 'value', key: 'memory_hint_cooldown_seconds' },
  // Skill invalidation (adaptive count-cap) — underscore keys via getGenerateCfg().
  { id: '#setting-skill-invalidate-enabled', prop: 'checked', key: 'skill_auto_invalidate_enabled' },
  // Task-aware skill cache master toggle — single control; hydrates from active (commit mirrors it).
  { id: '#setting-skill-cache-enabled', prop: 'checked', key: 'skill_cache_active_enabled' },
  { id: '#setting-skill-target-k', prop: 'value', key: 'skill_active_target_k' },
  { id: '#setting-skill-min-cap', prop: 'value', key: 'skill_active_min_cap' },
  { id: '#setting-skill-max-cap', prop: 'value', key: 'skill_active_max_cap' },
  // Skill auto-load (BUG_0263) — underscore keys via getGenerateCfg().
  { id: '#setting-skill-autoload-enabled', prop: 'checked', key: 'memory_hint_skill_autoload_enabled' },
  { id: '#setting-skill-autoload-threshold', prop: 'value', key: 'memory_hint_skill_autoload_threshold' },
  // Skill relevance/recency auto-load gate (BUG_0469) — underscore keys via getGenerateCfg().
  { id: '#setting-skill-relevance-gate', prop: 'checked', key: 'memory_hint_skill_relevance_gate' },
  { id: '#setting-skill-relevance-band', prop: 'value', key: 'memory_hint_skill_relevance_band' },
  // Skill-scoring constants (research §5/§7/§18 + D-SAFE) — underscore keys via getGenerateCfg().
  { id: '#setting-skill-score-q0', prop: 'value', key: 'skill_score_q0' },
  { id: '#setting-skill-score-kq', prop: 'value', key: 'skill_score_kq' },
  { id: '#setting-skill-score-nhalf', prop: 'value', key: 'skill_score_nhalf' },
  { id: '#setting-skill-score-ghalf', prop: 'value', key: 'skill_score_ghalf' },
  { id: '#setting-skill-score-rflood', prop: 'value', key: 'skill_score_rflood' },
  { id: '#setting-skill-score-tau-turns', prop: 'value', key: 'skill_score_tau_turns' },
  { id: '#setting-skill-score-dq', prop: 'value', key: 'skill_score_dq' },
  { id: '#setting-skill-score-nmin', prop: 'value', key: 'skill_score_nmin' },
  { id: '#setting-skill-fair-window-turns', prop: 'value', key: 'skill_fair_window_turns' },
  { id: '#setting-skill-max-evictions-per-pass', prop: 'value', key: 'skill_max_evictions_per_pass' },
  { id: '#setting-candidate-min-ratings', prop: 'value', key: 'candidate_min_ratings' },
  { id: '#setting-candidate-eval-interval-seconds', prop: 'value', key: 'candidate_eval_interval_seconds' },
  { id: '#setting-candidate-max-pending-days', prop: 'value', key: 'candidate_max_pending_days' },
  { id: '#setting-candidate-expiry-policy', prop: 'value', key: 'candidate_expiry_policy' },
  // Approval timeout settings
  { id: '#settingApprovalTimeoutEnabled', prop: 'checked', key: 'enable_approval_timeout' },
  { id: '#settingApprovalTimeoutSeconds', prop: 'value', key: 'approval_timeout_seconds' },
  // Async shell console window toggle
  { id: '#settingAsyncShellConsoleWindow', prop: 'checked', key: 'enable_async_shell_console_window' },
  // Compression settings
  { id: '#setting-compression-warning-threshold', prop: 'value', key: 'compression_warning_threshold' },
  { id: '#setting-compression-force-threshold', prop: 'value', key: 'compression_force_threshold' },
  { id: '#setting-compression-precheckpoint-threshold', prop: 'value', key: 'compression_kv_precheckpoint_threshold' },
  { id: '#setting-compression-proactive-threshold', prop: 'value', key: 'compression_proactive_threshold' },
  { id: '#setting-compression-context-reserve-tokens', prop: 'value', key: 'compression_context_reserve_tokens' },
  { id: '#setting-compression-review-max-retries', prop: 'value', key: 'compression_review_max_retries' },
  { id: '#setting-compression-size-trigger-enabled', prop: 'checked', key: 'compression_size_trigger_enabled' },
  { id: '#setting-compression-consolidation-threshold', prop: 'value', key: 'compression_consolidation_threshold' },
  { id: '#setting-compression-count-trigger-enabled', prop: 'checked', key: 'compression_count_trigger_enabled' },
  { id: '#setting-compression-marker-pile-min-tokens', prop: 'value', key: 'compression_marker_pile_min_tokens' },
  { id: '#setting-compression-warning-band-dedup', prop: 'checked', key: 'compression_warning_band_dedup' },
  { id: '#setting-compression-warning-band-size', prop: 'value', key: 'compression_warning_band_size' },
  { id: '#setting-skill-bandit-weight', prop: 'value', key: 'skill_bandit_weight' },
  { id: '#setting-compression-fraction', prop: 'value', key: 'compression_fraction' },
  // Image caption mode (auto/always/off) — stored under the underscore key written by saveSettings()/getGenerateCfg()
  { id: '#setting-image-caption-mode', prop: 'value', key: 'image_caption_mode' },
  // Work folders (server-backed, Batch A round-trip incl. empty-list clear): the server
  // snapshot carries them as newline-free arrays; the textareas render them joined by
  // newlines. They were previously absent from this map, so syncPoolSettings() never
  // hydrated the textareas from the authoritative snapshot and the saved folders "reset"
  // to the empty HTML default on every page refresh.
  { id: '#workAccessFoldersRW', prop: 'value', key: 'work_access_folders_rw',
    transform: (v) => Array.isArray(v) ? v.join('\n') : (v ?? '') },
  { id: '#workAccessFoldersRO', prop: 'value', key: 'work_access_folders_ro',
    transform: (v) => Array.isArray(v) ? v.join('\n') : (v ?? '') },
  // Same hydration-gap family as work folders (diagnose-settings-control-resets-on-refresh):
  // server-backed, broadcast in the pool_settings snapshot, but previously absent from this
  // map, so these controls fell back to their HTML defaults (3 / checked / 2) on refresh.
  // All scalar — no transform needed. max_parallel_agents is the broadcast alias of
  // max_workers (registry §alias); auto_continue and max_images_for_llm are plain pool keys.
  { id: '#setting-max-parallel', prop: 'value', key: 'max_parallel_agents' },
  { id: '#setting-auto-continue', prop: 'checked', key: 'auto_continue' },
  { id: '#setting-max-images-for-llm', prop: 'value', key: 'max_images_for_llm' },
  // Same hydration-gap family: the idle-timeout pair is server-backed (persisted to
  // pool_settings.json) but was absent from this map, so the inputs kept the HTML
  // default 900 after refresh and the next saveSettings() stomped the persisted value.
  { id: '#setting-idle-timeout', prop: 'value', key: 'idle_timeout_seconds' },
  { id: '#setting-system-idle-timeout', prop: 'value', key: 'system_agent_idle_timeout_seconds' },
  // General-tab API Endpoint + Model — server-backed in default_llm_cfg
  // (api_endpoints.json), broadcast by _add_pool_runtime_settings; previously absent so
  // #setting-endpoint/#setting-model stayed blank after every restart (BUG_0252).
  { id: '#setting-endpoint', prop: 'value', key: 'api_base' },
  { id: '#setting-model', prop: 'value', key: 'model' },
  // Remaining General-tab LLM config (sampling, token limits) plus the Agent & Tools
  // debug-POST toggle — same default_llm_cfg bucket, broadcast by
  // _add_pool_runtime_settings. Previously absent from this map, so after a refresh the
  // controls kept their HTML defaults and the next saveSettings() re-sent those defaults,
  // overwriting the persisted values. `output` names the range-readout element:
  // assigning .value programmatically does not fire the 'input' handler that updates it.
  { id: '#setting-temperature', prop: 'value', key: 'temperature', output: '#val-temperature' },
  { id: '#setting-top-p', prop: 'value', key: 'top_p', output: '#val-top-p' },
  { id: '#setting-top-k', prop: 'value', key: 'top_k', output: '#val-top-k' },
  { id: '#setting-min-p', prop: 'value', key: 'min_p', output: '#val-min-p' },
  { id: '#setting-repeat-penalty', prop: 'value', key: 'repeat_penalty', output: '#val-repeat-penalty' },
  { id: '#setting-presence-penalty', prop: 'value', key: 'presence_penalty', output: '#val-presence-penalty' },
  { id: '#setting-frequency-penalty', prop: 'value', key: 'frequency_penalty', output: '#val-frequency-penalty' },
  { id: '#setting-max-tokens', prop: 'value', key: 'max_tokens' },
  { id: '#setting-max-context', prop: 'value', key: 'max_input_tokens' },
  { id: '#setting-log-api-post', prop: 'checked', key: 'log_api_post' },
  // Global default endpoint capability: False makes llm/base.py caption images to text
  // before the call instead of sending them inline.
  { id: '#setting-vision-enabled', prop: 'checked', key: 'vision_enabled' },
  // CLI Agents: read-only extra-paths mount (bool) + per-harness minimum spacing between run
  // starts (seconds; 0 = off). Dict-valued fields are hydrated manually in syncPoolSettings (after
  // the POOL_SETTINGS_MAP loop) because they need per-harness DOM updates.
  { id: '#setting-cli-paths-ro', prop: 'checked', key: 'cli_agent_paths_ro' },
  { id: '#setting-cli-rate-limit', prop: 'value', key: 'cli_agent_rate_limit_seconds' },
  // Stack swap / sessions (BUG_0345)
  { id: '#setting-enable-stack-swap', prop: 'checked', key: 'enable_stack_swap' },
  { id: '#setting-stack-restore-on-boot', prop: 'checked', key: 'stack_restore_on_boot' },
];

// CLI Agents (call_cli_agent): dict-valued pool maps hydrated from the server snapshot.
// Server is authoritative (no localStorage). The enable map is {harness: bool}; the model
// map is {harness: string}. Key values live ONLY in secrets.json server-side and never appear here.
const CLI_HARNESSES = ['claude_code', 'opencode', 'antigravity', 'copilot'];
let cliAgentEnabledMap = {};
let cliAgentModelsMap = {};

/** Push the per-harness enable checkboxes + model inputs from the in-memory maps. */
function renderCliAgentControls() {
  for (const h of CLI_HARNESSES) {
    const cb = document.getElementById('setting-cli-agent-enabled-' + h);
    if (cb) cb.checked = !!cliAgentEnabledMap[h];
    const mi = document.querySelector('.cli-agent-model[data-harness="' + h + '"]');
    if (mi && document.activeElement !== mi) mi.value = cliAgentModelsMap[h] || '';
  }
}

// ── UI preferences store (Phase 4, plan §4.1 class D) ──────────────────────────
// Presentation-only state that stays in the browser. Never sent to the server.
// `vision_enabled` is a behaviour gate (decides what the browser sends to the model), so
// it is server-backed via POOL_SETTINGS_MAP, not stored here.
const UI_PREFS_KEY = 'agent-cascade-ui-prefs';
const UI_PREFS_ALLOWLIST = new Set([
  'setting-lines-enabled', 'setting-msg-meta',
  'setting-sound-intervention', 'setting-sound-completed', 'setting-sound-notification',
  'setting-user-color', 'setting-assistant-color', 'setting-raw-edit-color',
  'setting-font-size', 'truncate-tools', 'auto-tab-focus',
  'setting-message-streaming',
  'setting-image-detail', 'setting-max-image-size',
]);

/** Load class-D UI preferences from the browser-local store. */
function loadUiPrefs() {
  try {
    const raw = localStorage.getItem(UI_PREFS_KEY);
    if (!raw) return {};
    const all = JSON.parse(raw);
    // Allowlist filter: only class-D keys are valid in this store.
    const out = {};
    for (const k of Object.keys(all)) {
      if (UI_PREFS_ALLOWLIST.has(k)) out[k] = all[k];
    }
    return out;
  } catch { return {}; }
}

/** Save class-D UI preferences to the browser-local store. */
function saveUiPrefs(prefs) {
  const filtered = {};
  for (const k of Object.keys(prefs)) {
    if (UI_PREFS_ALLOWLIST.has(k)) filtered[k] = prefs[k];
  }
  localStorage.setItem(UI_PREFS_KEY, JSON.stringify(filtered));
}

/** Sync pool settings from the server's pool_settings snapshot into the UI controls.
 * Called on every state/stream_update frame so the UI matches server truth.
 * Server value always wins for server-backed controls (Batch B): hydration is
 * unconditional except for the element the user is actively focused on, so a live
 * keystroke is never stomped mid-edit.
 * @param {Object} ps - Pool settings object from the server state frame */
function syncPoolSettings(ps) {
  if (!ps) return;

  for (const { id, prop, key, transform, output } of POOL_SETTINGS_MAP) {
    const el = $(id);
    if (el && ps[key] !== undefined) {
      // Server value always wins for server-backed controls (Batch B): no local-preference guard.
      // Only skip a control the user is actively editing (prevents stale-tick stomps mid-edit).
      if (el === document.activeElement) continue;
      const newVal = transform ? transform(ps[key]) : ps[key];
      // No-op filter: skip if value already matches.
      if (prop === 'checked') { if (el[prop] === !!newVal) continue; }
      else { if (String(el[prop]) === String(newVal)) continue; }
      el[prop] = newVal;
      // Range readouts (e.g. "Temperature 0.8") only refresh from the 'input' handler;
      // a programmatic hydration must update them too or they keep the stale HTML default.
      if (output && prop === 'value') {
        const outEl = $(output);
        const n = parseFloat(el.value);
        if (outEl && Number.isFinite(n)) {
          const step = el.step || '';
          outEl.textContent = step.includes('.') ? n.toFixed(step.split('.')[1].length) : String(n);
        }
      }
    }
  }

  // Sync disabled_tools from server if available and we have agent data to apply it to.
  // Server value always wins (Batch B): the in-memory agentDisabledTools map is the sole
  // source for tool checkbox rendering; no localStorage write (server is authoritative).
  if (ps.disabled_tools && typeof ps.disabled_tools === 'object' && state.agents?.length > 0) {
    Object.assign(agentDisabledTools, ps.disabled_tools);
    if (settingToolsList && settingAgentSelect) {
      renderToolsForSelectedAgent();
    }
  }

  // Sync auto_load_skills (per-class always-load list) from the server snapshot. Server
  // value wins; hydrates the in-memory map so checkboxes render the persisted state even
  // after a reload (the silent hydration gap: persists on disk but never reaches the UI).
  if (ps.auto_load_skills && typeof ps.auto_load_skills === 'object') {
    Object.assign(agentAutoLoadSkills, ps.auto_load_skills);
    if (settingSkillsList && settingAgentSelect) {
      renderSkillsForSelectedAgent();
    }
  }

  if (ps.delegator_workflow && typeof ps.delegator_workflow === 'object') {
    Object.assign(agentDelegatorWorkflow, ps.delegator_workflow);
    renderDelegatorWorkflowForSelectedAgent();
  }

  // Server's default always-load list (what an ABSENT class actually loads). Hydrate it so
  // the checkboxes for unset classes show the default checked (e.g. Self-Augmentation),
  // matching the server. Re-render only when it actually changes to avoid flicker on every
  // broadcast; the map itself is never default-stamped (no-default-stamping invariant holds).
  if (Array.isArray(ps.auto_load_skills_default)) {
    const nextDefault = [...ps.auto_load_skills_default];
    if (JSON.stringify(nextDefault) !== JSON.stringify(autoLoadSkillsDefault)) {
      autoLoadSkillsDefault = nextDefault;
      if (settingSkillsList && settingAgentSelect) {
        renderSkillsForSelectedAgent();
      }
    }
  }

  // CLI Agents (call_cli_agent): hydrate the per-harness enable + model maps from the
  // server snapshot (server wins; no localStorage). Key values are never in pool_settings.
  if (ps.cli_agent_enabled && typeof ps.cli_agent_enabled === 'object') {
    cliAgentEnabledMap = { ...ps.cli_agent_enabled };
  }
  if (ps.cli_agent_models && typeof ps.cli_agent_models === 'object') {
    cliAgentModelsMap = { ...ps.cli_agent_models };
  }
  renderCliAgentControls();

  // AFK is server-backed (state_builder _add_pool_runtime_settings): the server is
  // authoritative, so the controls are hydrated from the snapshot — a control the
  // user is actively editing is skipped to avoid stomping a live keystroke.
  if (ps.afk_enabled !== undefined && afkToggle) {
    afkToggle.checked = !!ps.afk_enabled;
  }
  if (ps.afk_message !== undefined && settingAfkMessage && document.activeElement !== settingAfkMessage) {
    settingAfkMessage.value = ps.afk_message;
  }
  if (ps.afk_mode !== undefined && afkModeSelect && document.activeElement !== afkModeSelect) {
    afkModeSelect.value = ps.afk_mode;
  }

  // Update two-phase input enabled state after server settings sync
  updateTwoPhaseInputsEnabled();

  // Stack swap / sessions (BUG_0345): re-render sessions panel when the gate changes.
  if (ps.enable_stack_swap !== undefined) {
    const wasEnabled = state.stackSwapEnabled;
    state.stackSwapEnabled = !!ps.enable_stack_swap;
    if (state.stackSwapEnabled !== wasEnabled) {
      if (state.stackSwapEnabled) requestSessionPanel();
      renderSessionPanel();
    }
  }

  // Effort sidebar: the select shows the synthetic "auto" option while auto-effort is
  // ON (the concrete effort_level stays the ceiling), then refresh its description.
  syncEffortSelectMode(ps);
  renderEffortInfo(ps);
}

// ── Effort sidebar: visible per-notch description ────────────────────────────────
// Built-in fallbacks used only when the server snapshot predates these keys. The
// nested caps match the real EFFORT_NESTED_CAPS in settings.py (low1/med3/high7).
const EFFORT_DEFAULT_TURN_CAPS = { low: 30, medium: 50, high: 100, ultra: null };
const EFFORT_DEFAULT_NESTED_CAPS = { low: 1, medium: 3, high: 7, ultra: null };
const EFFORT_LABELS = { low: 'Low', medium: 'Med', high: 'High', ultra: 'Ultra' };

/** Reflect the auto-effort mode in the Effort select. Auto ON shows the synthetic
 *  "auto" option; the server's stored effort_level is then the CEILING (any concrete
 *  notch picked turns auto OFF). Auto OFF shows the concrete dial value. */
function syncEffortSelectMode(ps) {
  const sel = $('#effort-slider');
  if (!sel || !ps || ps.effort_level === undefined) return;
  if (sel === document.activeElement) return;   // never stomp a control being edited
  const want = ps.auto_effort_enabled ? 'auto' : ps.effort_level;
  if (sel.value !== want && want !== undefined) sel.value = want;
}

/** Fill #effort-slider-info with the description of the CURRENTLY-SELECTED notch only,
 *  read from the pool-settings snapshot (effort_turn_caps / effort_nested_caps; fall back
 *  to defaults if absent). Budgeting on/off is intrinsic to the notch: ultra forces it
 *  off (always max turns); low/med/high honor the Enable Agent Budgeting toggle.
 *  "auto" describes the cap (the stored effort_level) + the per-task estimate. */
function renderEffortInfo(ps) {
  const el = $('#effort-slider-info');
  if (!el) return;
  const sel = $('#effort-slider');
  const lvl = (sel && sel.value) || 'ultra';
  const tc = (ps && ps.effort_turn_caps) || EFFORT_DEFAULT_TURN_CAPS;
  const nc = (ps && ps.effort_nested_caps) || EFFORT_DEFAULT_NESTED_CAPS;
  if (lvl === 'auto') {
    const cap = (ps && ps.effort_level) || 'ultra';
    const turn = tc[cap] == null ? 'no cap' : `${tc[cap]} turns`;
    const capParts = [turn];
    if (nc[cap] != null) capParts.push(`${nc[cap]} sub`);
    el.textContent = `Auto ≤ ${EFFORT_LABELS[cap] || cap}: ${capParts.join(' · ')} · per-task estimate`;
    return;
  }
  const label = EFFORT_LABELS[lvl] || 'Ultra';
  const turn = tc[lvl] == null ? 'no cap' : `${tc[lvl]} turns`;
  const parts = [turn];
  if (nc[lvl] != null) parts.push(`${nc[lvl]} sub`);
  parts.push(`budgeting ${lvl === 'ultra' ? 'off' : 'on'}`);
  el.textContent = `${label}: ${parts.join(' · ')}`;
}

// ── Backend-authoritative settings (Batch B, Phase 2) ──────────────────────────
// The server is the single source of truth for every server-backed setting. The client
// keeps `pendingSettings` (the optimistic diff baseline, seeded from the last full
// pool_settings snapshot) and sends per-key
// deltas via `update_settings` — never the legacy full-push `update_config`.
let pendingSettings = null;   // optimistic working copy (diffs for queued deltas)
let serverSettingsSnapshot = null; // AUTHORITATIVE server value — updated ONLY from state frames,
                                   // stream_update frames, settings_changed broadcasts, and import_settings
                                   // (load-saved-settings) broadcasts; the revertControl source
let settingsRevision = 0;        // last settings_revision seen from the server
let endpointsRevision = 0;       // last endpoints_revision seen from the server (stale-tab guard)
const _pendingSettingChanges = {};
let _settingFlushTimer = null;

/** Record a user change to a server-backed setting; coalesced into a debounced delta send. */
function queueSettingChange(key, value) {
  // No delta before the first authoritative snapshot: until then the controls still hold
  // their HTML defaults, so sending them would overwrite persisted values the UI has not
  // been hydrated with yet.
  if (!pendingSettings) return;
  if (pendingSettings[key] === value) return; // no effective change
  _pendingSettingChanges[key] = value;
  if (_settingFlushTimer) clearTimeout(_settingFlushTimer);
  _settingFlushTimer = setTimeout(_flushSettingChanges, 250);
}

function _flushSettingChanges() {
  _settingFlushTimer = null;
  if (!state.connected) return;
  const changes = Object.assign({}, _pendingSettingChanges);
  for (const k of Object.keys(changes)) delete _pendingSettingChanges[k];
  if (Object.keys(changes).length === 0) return;
  if (!pendingSettings) pendingSettings = {};
  Object.assign(pendingSettings, changes); // optimistic baseline for the next diff
  send({ type: 'update_settings', base_revision: settingsRevision, changes });
}

/** Revert a single control to the last server value after a per-key rejection (no new modal). */
function revertControl(key) {
  const entry = POOL_SETTINGS_MAP.find(e => e.key === key);
  if (!entry || !serverSettingsSnapshot) return;
  const el = $(entry.id);
  if (!el) return;
  const v = serverSettingsSnapshot[key];
  if (entry.prop === 'checked') el.checked = entry.transform ? !!entry.transform(v) : !!v;
  else {
    // Apply the map's transform for collection-valued keys (e.g. work folders are
    // newline-free arrays in the snapshot, rendered as a newline-joined string);
    // scalar keys keep the historical String() coercion.
    el.value = (v === undefined || v === null) ? '' : (entry.transform ? entry.transform(v) : String(v));
  }
  if (typeof showInSystemToastBar === 'function') showInSystemToastBar(`↩ ${key} reverted to server value`);
}

// Per-panel scroll lock state for ALL panels including root (managed via subAgentScrollLocks)
const subAgentScrollLocks = {};

/** Initialize scroll lock state and attach scroll listener for a panel.
 * @param {string} name - The panel/agent name
 * @param {HTMLElement} [scrollContainer] - Optional: the scroll container element (if already available)
 */
function initSubAgentScrollLock(name, scrollContainer = null) {
  if (subAgentScrollLocks[name] && subAgentScrollLocks[name].listenerAdded) return;

  // Initialize state if not present
  if (!subAgentScrollLocks[name]) {
    subAgentScrollLocks[name] = {
      locked: true,
      listenerAdded: false,
      scrollDebounceTimer: null,
      programmaticScrollCount: 0,
      lastKnownScrollTop: 0
    };
  }

  // Attach listener only once
  if (!subAgentScrollLocks[name].listenerAdded) {
    // If no container provided, try to find it by ID
    if (!scrollContainer) {
      scrollContainer = document.querySelector(`#panelSub-${name} .messages`);
    }
    if (scrollContainer) {
      scrollContainer.addEventListener('scroll', () => {
        const lock = subAgentScrollLocks[name];
        if (!lock) return; // entry removed on agent teardown — nothing to update
        const currentScrollTop = scrollContainer.scrollTop;

        // Upward-scroll detection: if user scrolls up (scrollTop decreases), unlock immediately
        // regardless of distance from bottom. This fixes the race condition where streaming
        // outruns user scroll speed and they never reach AUTO_SCROLL_THRESHOLD.
        if (currentScrollTop < lock.lastKnownScrollTop) {
          lock.locked = false;
        }

        // Always debounce to detect if user scrolled away from bottom, even during programmatic scrolls.
        // The counter tracks programmatic scrolls but we must not block user scroll detection.
        if (lock.programmaticScrollCount > 0) {
          lock.programmaticScrollCount--;
        }

        // Immediate unlock: if user scrolls up (not at bottom) and this isn't a programmatic scroll, break the lock right away.
        const distFromBottom = scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight;
        if (distFromBottom > AUTO_SCROLL_THRESHOLD && lock.programmaticScrollCount === 0) {
          lock.locked = false;
        }

        // Debounce: during rapid content changes/streaming, only respond after scroll settles.
        if (lock.scrollDebounceTimer) clearTimeout(lock.scrollDebounceTimer);
        lock.scrollDebounceTimer = setTimeout(() => {
          const distFromBottom = scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight;
          lock.locked = (distFromBottom < AUTO_SCROLL_THRESHOLD);
        }, 50);

        // Update last known scroll position for upward-scroll detection on next event
        lock.lastKnownScrollTop = currentScrollTop;
      });
      subAgentScrollLocks[name].listenerAdded = true;
    }
  }
}

// ─── Agent Messages State Management ──────────────────────────────────────

const AGENT_MESSAGES_TAB_NAME = 'agent-messages'; // Static UI tab — not a real agent instance
const AGENT_MESSAGES_STORAGE_KEY = 'agent-cascade-agent-messages';
const MAX_AGENT_MESSAGES = 200; // Cap to prevent unbounded growth
const AGENT_MESSAGES_SEEN_IDS = new Set();

// ─── MCP Config Tab State ───────────────────────────────────────────────
const MCP_CONFIG_TAB_NAME = 'mcp-config'; // Static UI tab — config/mcp_servers.json editor
// Clobber guard: while true the MCP Config Save button is disabled so a stale textarea
// can never overwrite a config that was just fetched (or about to be fetched).
let _mcpConfigFetchInFlight = false;
// Latest /api/mcp-status result, cached for server-list rendering.
let _mcpStatusCache = [];

// ─── Scheduled Jobs Tab State ───────────────────────────────────────────
// Static UI tab — job schedule CRUD via /api/jobs/schedule. Persisting schedules is all
// it does: saving an enabled schedule makes the server run the scheduler (no boot flag
// needed), and removing or disabling the last enabled one stops it. ENABLE_JOB_SCHEDULER
// only force-starts the scheduler when no schedules exist; this panel never edits that flag.
const SCHEDULED_JOBS_TAB_NAME = 'scheduled-jobs';
// Single clobber guard shared by list refresh, save, delete and enable/disable so no
// action can fire while a fetch is in flight (mirrors _mcpConfigFetchInFlight).
let _schedFetchInFlight = false;
// Latest GET /api/jobs/schedule result ({job_id: schedule,...}) — the ONLY source the
// editor uses as the full-replacement base (there is no GET-by-id route).
let _schedListCache = {};
// Enabled job ids from GET /api/jobs for the editor selector.
let _schedJobIds = [];
// Registered agent classes (verbatim, case-preserved) from GET /api/state.agents for the
// per-schedule soul <select>. Empty on a fetch failure — the control still works with the
// "(default)" sentinel plus any value carried by the row being edited.
let _schedAgentClasses = [];
// While non-null the editor is REPLACING this existing schedule: {jobId, schedule} with a
// private copy of the stored schedule object, so fields the form does not render
// (skip_on_overlap, engine history last_fire_at/last_status, ...) round-trip verbatim.
let _schedEditing = null;
// Client-side UX set only — presence/format checks, never schedule evaluation. The
// backend is authoritative for validity and its 400 message is shown verbatim.
const SCHEDULE_TYPES = ['interval', 'once', 'cron'];
// settings.EFFORT_LEVELS: low/medium/high/ultra. The sidebar's synthetic 'auto' is not
// a stored backend effort level; the editor adds a "(none)" sentinel separately.
const EFFORT_LEVELS_UI = Object.keys(EFFORT_LABELS);

// Load messages from localStorage
function loadAgentMessages() {
  try {
    const raw = localStorage.getItem(AGENT_MESSAGES_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        state.agentMessages = parsed.slice(-MAX_AGENT_MESSAGES);
        // Populate seen IDs set from loaded messages
        state.agentMessages.forEach(m => { if (m.id) AGENT_MESSAGES_SEEN_IDS.add(m.id); });
        return;
      }
    }
  } catch (e) {
    console.warn('[AgentMessages] Failed to load from localStorage:', e);
  }
  state.agentMessages = [];
}

// Save messages to localStorage
function saveAgentMessages() {
  try {
    // Trim to max before saving, sync seen IDs set when trimming
    if (state.agentMessages.length > MAX_AGENT_MESSAGES) {
      const removed = state.agentMessages.slice(0, state.agentMessages.length - MAX_AGENT_MESSAGES);
      removed.forEach(m => AGENT_MESSAGES_SEEN_IDS.delete(m.id));
      state.agentMessages = state.agentMessages.slice(-MAX_AGENT_MESSAGES);
    }
    localStorage.setItem(AGENT_MESSAGES_STORAGE_KEY, JSON.stringify(state.agentMessages));
  } catch (e) {
    console.warn('[AgentMessages] Failed to save to localStorage:', e);
  }
}

// Get all messages (sorted by timestamp ascending)
function getAgentMessages() {
  return state.agentMessages || [];
}

// Add a new message — uses crypto.randomUUID() for ID
function addAgentMessage(msg) {
  if (!state.agentMessages) state.agentMessages = [];

  // Validate required fields
  if (!msg.id || !msg.sender || !msg.message) {
    console.warn('[AgentMessages] Invalid message skipped:', msg);
    return false;
  }

  // Check for duplicate ID
  if (AGENT_MESSAGES_SEEN_IDS.has(msg.id)) {
    console.warn('[AgentMessages] Duplicate message skipped:', msg.id);
    return false;
  }
  AGENT_MESSAGES_SEEN_IDS.add(msg.id);

  state.agentMessages.push(msg);
  saveAgentMessages();
  return true;
}

// Mark a specific message as read
function markMessageRead(id) {
  const msg = state.agentMessages?.find(m => m.id === id);
  if (msg && !msg.read) {
    msg.read = true;
    saveAgentMessages();
    updateAgentMessagesBadge();
  }
}

// Mark all messages as read
function markAllMessagesRead() {
  if (!state.agentMessages?.length) return;
  const hadUnread = state.agentMessages.some(m => !m.read);
  state.agentMessages.forEach(m => m.read = true);
  if (hadUnread) {
    saveAgentMessages();
    updateAgentMessagesBadge();
  }
}

// Clear all agent messages: reset state, dedup set and persistence, then re-render.
// Safe to call when empty or when the DOM is not ready (render guards on null container).
function clearAgentMessages() {
  state.agentMessages = [];
  AGENT_MESSAGES_SEEN_IDS.clear();
  try {
    localStorage.removeItem(AGENT_MESSAGES_STORAGE_KEY);
  } catch (e) {
    console.warn('[AgentMessages] Failed to clear from localStorage:', e);
  }
  renderAgentMessages();
  updateAgentMessagesBadge();
}

// Update the unread badge on the Agent Messages tab
function updateAgentMessagesBadge() {
  const badge = document.getElementById('agentMessagesBadge');
  if (!badge) return;

  const unreadCount = (state.agentMessages || []).filter(m => !m.read).length;

  if (unreadCount > 0) {
    badge.style.display = 'inline-flex';
    badge.textContent = unreadCount > 99 ? '99+' : unreadCount;
  } else {
    badge.style.display = 'none';
  }
}

/** Scroll a panel to bottom, using lock system if available.
 * @param {HTMLElement} panel - The panel element
 * @param {string} name - The panel/agent name (for lock lookup)
 * @param {boolean} force - If true, always scroll regardless of current position
 */
function scrollPanelToBottom(panel, name, force = false) {
  const scroll = panel.querySelector('.messages');
  if (!scroll) return;

  const distFromBottom = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight;
  const atBottom = distFromBottom < AUTO_SCROLL_THRESHOLD;

  // Only scroll if explicitly forced (auto-scroll locked), or user is at bottom
  // This respects user's intent when they scroll up during streaming
  if (force || atBottom) {
    const lock = subAgentScrollLocks[name];
    if (lock) {
      lock.locked = true;
      lock.programmaticScrollCount++;
      scroll.scrollTo({ top: scroll.scrollHeight, behavior: 'instant' });
    } else {
      // Fallback for panels without lock
      scroll.scrollTo({ top: scroll.scrollHeight, behavior: 'instant' });
    }
  }
}

// ── DOM refs ─────────────────────────────────────────────────────────────────
const $ = (sel) => document.querySelector(sel);
// Root panel scroll container is now created dynamically (same as sub-agents)
const chatInput = $('#chatInput');
const sendBtn = $('#sendBtn');
const continueBtn = $('#continueBtn');
const stopBtn = $('#stopBtn');
const terminateToolBtn = $('#terminateToolBtn');
const pauseBtn = $('#pauseBtn');
const saveKvBtn = $('#saveKvBtn');
const loadKvBtn = $('#loadKvBtn');
const parkBtn = $('#parkBtn');        // BUG_0461: durable park-to-disk (capability-gated)
const resumeBtn = $('#resumeBtn');    // BUG_0461: in-process un-park of a parked stack
// Shared KV in-flight flag — declared HERE (module scope, before every use in
// Steps 8/9/10). `let` is TDZ-bound: declaring it later (e.g. at the handler
// block ~:5720) would throw when updateControls (~:4922) reads it first.
let kvOpInFlight = false;
// BUG_0461 park/resume are one-shot session ops sharing one in-flight guard, declared at
// module scope for the same TDZ reason as kvOpInFlight (updateControls reads it).
let parkOpInFlight = false;
const resetBtn = $('#resetBtn');
const agentSelect = $('#agentSelect');
const sessionNameInput = $('#sessionName');
const statusText = $('#statusText');
const connectionDot = $('#connectionDot');
const approvalBar = $('#approvalBar');
const mainTabBar = $('#mainTabBar');
// Root tab is now created dynamically — no static reference needed
const mainTabPanels = document.querySelector('.main-tab-panels');

// Invalidate all panel caches to force full re-render (used after state-changing actions)
function invalidateAllPanelCaches() {
  if (!mainTabPanels) return;
  mainTabPanels.querySelectorAll('.main-tab-panel').forEach(p => {
    p.dataset.contentKey = '';
    p.dataset.lastRenderedCount = '999999999';
  });
}

// ── Active Agent Concept ──────────────────────────────────────────────────────
// All agents are equal — "root" is just the session's primary agent.
// The active agent is whichever agent the user is currently viewing,
// or the session's primary agent if no tab is selected.

// Canonical identity of the session's primary agent. This is the key used by
// agent_instances / tabs / routing; sessionName is the user-facing display name.
function getSessionPrimaryInstanceName() {
  return state.rootInstanceName || state.sessionName;
}

// Get the name of the currently active (viewed) agent — the one whose tab is selected.
// Falls back to the session's primary agent when no tab is selected.
function getActiveAgentName() {
    if (!state.activeSubTab) return getSessionPrimaryInstanceName();
    const prefix = 'sub-';
    if (!state.activeSubTab.startsWith(prefix)) return getSessionPrimaryInstanceName();
    const name = state.activeSubTab.slice(prefix.length);
    // Guard: static UI tabs are not agents
    if (name === AGENT_MESSAGES_TAB_NAME) return getSessionPrimaryInstanceName();
    if (name === SCHEDULED_JOBS_TAB_NAME) return getSessionPrimaryInstanceName();
    if (name === MCP_CONFIG_TAB_NAME) return getSessionPrimaryInstanceName();
    return name;
}

// Get the tab ID for a given agent name.
function getAgentTabId(name) { return 'sub-' + name; }

// Check if an instance name matches the session's primary agent (was "root").
// Still needed for legitimate distinctions like supervisor display, session management.
function isSessionPrimaryAgent(name) {
  return name === getSessionPrimaryInstanceName();
}

// Legacy alias — kept for backward compat during transition.
// Prefer isSessionPrimaryAgent() in new code.
function isRootAgentName(name) {
  return isSessionPrimaryAgent(name);
}

// Alias — kept for readability at call sites that refer to "instance"
function getActiveInstanceName() { return getActiveAgentName(); }

/** Remove stale sub-agent entries after merging server state.
 *  Also resets activeSubTab to null if it points to a dismissed agent, preventing blank panel rendering. */
function cleanupStaleSubAgents(data, state) {
  // Remove agents that no longer exist on the server (e.g., dismissed agents)
  for (const name of Object.keys(state.subAgents)) {
    if (!(name in data.agent_instances)) {
      delete state.subAgents[name];
    }
  }
  // Reset active tab if it points to a now-dismissed agent — prevents blank panel rendering
  // Guard: skip static UI tabs (e.g., Agent Messages, Scheduled Jobs, MCP Config) that aren't real agents
  const _tabName = state.activeSubTab?.startsWith('sub-') ? state.activeSubTab.slice(4) : null;
  const _staticTabs = [AGENT_MESSAGES_TAB_NAME, SCHEDULED_JOBS_TAB_NAME, MCP_CONFIG_TAB_NAME];
  const activeAgentName = (_tabName && !_staticTabs.includes(_tabName)) ? _tabName : null;
  if (activeAgentName && !(activeAgentName in data.agent_instances)) {
    state.activeSubTab = null;
  }
}

const ActivityBar = {
  el: null,          // DOM ref to #globalActivityBar
  fifoEl: null,      // DOM ref to .activity-fifo
  queuedEl: null,    // DOM ref to .activity-queued
  lastRenderTime: 0, // Throttle timer for render()
  _lastPushTime: 0,      // Throttle timer for pushImmediate()
  _initialized: false,   // Guard against duplicate init calls

  // Queue banner refs
  queueBanner: null,       // DOM ref to #queueBanner
  queueMessageList: null,  // DOM ref to #queueMessageList
  _queueSig: null,         // Signature of the last rendered queue (dirty check)

  // Cached values for pushImmediate dedup (avoids JSON.stringify overhead)
  _dedupInstance: null,
  _dedupPreview: '',
  _dedupWaiting: false,
  _dedupTokens: 0,

  init() {
    if (this._initialized) return;
    this._initialized = true;
    this.el = document.getElementById('globalActivityBar');
    if (!this.el) console.warn('ActivityBar.init(): #globalActivityBar not found in DOM');
    if (this.el) {
      this.fifoEl = this.el.querySelector('.activity-fifo');
      this.queuedEl = this.el.querySelector('.activity-queued');
    }

    // Queue banner initialization
    this.queueBanner = document.getElementById('queueBanner');
    this.queueMessageList = document.getElementById('queueMessageList');
    if (this.queueMessageList) {
      this.queueMessageList.addEventListener('click', (e) => {
        const dismissBtn = e.target.closest('.queue-message-dismiss');
        if (dismissBtn) {
          const item = dismissBtn.closest('.queue-message-item');
          if (item) {
            const index = Array.from(this.queueMessageList.children).indexOf(item);
            send({ type: 'dismiss_queue', instance_name: getActiveInstanceName(), message_index: index });
          }
        }
      });
    }

    const clearAllBtn = document.getElementById('clearAllQueueBtn');
    if (clearAllBtn) {
      clearAllBtn.addEventListener('click', () => {
        // Send dismiss all via WebSocket (index -1 clears entire queue)
        send({ type: 'dismiss_queue', instance_name: getActiveInstanceName(), message_index: -1 });
      });
    }
  },

  /** Build the status string for an agent from agentData and optional streaming text.
   * Shared by pushImmediate() and render() to eliminate duplicated status logic (C2 fix).
   * @param {Object} agentData - subAgents entry for the instance
   * @param {Object} opts - { preview, isWaiting, tokenCount, streamingText }
   * @returns {string} status text
   */
  _buildActivityStatus(agentData, opts = {}) {
    const { preview, isWaiting, tokenCount, streamingText } = opts;
    const instName = this.getFilterInstance();
    let status = '';

    if (!isSessionPrimaryAgent(instName) && isWaiting) {
      status = 'Waiting for API slot...';
    } else if (preview !== undefined && preview != null) {
      status = (preview === '' || !preview.trim()) ? 'Streaming...' : preview;
    } else if (streamingText !== undefined) {
      status = (streamingText === '' || !streamingText.trim()) ? 'Streaming...' : streamingText;
    } else {
      const msgs = agentData?.messages || [];
      status = getActivityPreview(msgs[msgs.length - 1]) || 'Agent Idle';
    }

    // Append token/word counts if available
    const tokCount = (tokenCount > 0 ? tokenCount
      : agentData?.total_tokens ?? state.totalTokens);
    if (tokCount > 0) {
      const wordCount = agentData?.total_words ?? state.totalWords;
      status += ` (${wordCount} words, ${tokCount} tokens)`;
    }
    return status || 'Agent Idle';
  },

  pushImmediate(instanceName, preview, isWaiting, tokenCount) {
    if (instanceName !== this.getFilterInstance()) return;
    if (!this.el || !this.fifoEl) return;

    // Fast dedup: skip if content hasn't changed since last call
    if (this._dedupInstance === instanceName &&
    this._dedupPreview === preview &&
    this._dedupWaiting === isWaiting &&
    this._dedupTokens === tokenCount) return;

    if (performance.now() - this._lastPushTime < THROTTLE.PUSH_IMMEDIATE_MS) return;
    this._lastPushTime = performance.now();

    this._dedupInstance = instanceName;
    this._dedupPreview = preview;
    this._dedupWaiting = isWaiting;
    this._dedupTokens = tokenCount;

    const agentData = state.subAgents[instanceName];
    const isActive = agentData?.active ?? false;

    this.el.classList.toggle('active', isActive);
    this.fifoEl.textContent = isActive
      ? this._buildActivityStatus(agentData, { preview, isWaiting, tokenCount })
      : 'Agent Idle';

    if (this.queuedEl) {
      this.queuedEl.style.display = agentData?.has_queued_messages ? 'block' : 'none';
    }

    this.renderQueueBanner(agentData?.queued_messages);
  },

  getFilterInstance() {
    return getActiveInstanceName();
  },

  setActiveTab() {
    this.render();
  },

render(streamingText) {
    const now = performance.now();
    if (now - this.lastRenderTime < THROTTLE.ACTIVITY_BAR_RENDER_MS) return;
    this.lastRenderTime = now;

    if (!this.el || !this.fifoEl) return;

    const agentData = state.subAgents[this.getFilterInstance()];
    const isActive = agentData?.active ?? false;

    this.el.classList.toggle('active', isActive);
    this.fifoEl.textContent = isActive
      ? this._buildActivityStatus(agentData, { streamingText, isWaiting: agentData?.is_waiting })
      : 'Agent Idle';

    if (this.queuedEl) {
      this.queuedEl.style.display = agentData?.has_queued_messages ? 'block' : 'none';
    }

    this.renderQueueBanner(agentData?.queued_messages);
  },

  /** Render the queue banner showing queued messages with dismiss buttons */
  renderQueueBanner(queuedMessages) {
    if (!this.queueBanner || !this.queueMessageList) return;

    // Hide banner if no queued messages
    if (!queuedMessages || queuedMessages.length === 0) {
      this.queueBanner.style.display = 'none';
      this._queueSig = null;
      return;
    }

    // Dirty check: skip teardown/rebuild when the queue is unchanged and the banner is already shown.
    const sig = queuedMessages.join('\n');
    if (sig === this._queueSig && this.queueBanner.style.display !== 'none') return;
    this._queueSig = sig;

    this.queueBanner.style.display = 'flex';
    this.queueMessageList.innerHTML = '';

    queuedMessages.forEach((msg) => {
      const item = document.createElement('div');
      item.className = 'queue-message-item';

      const textSpan = document.createElement('span');
      textSpan.className = 'queue-message-text';
      textSpan.textContent = msg;
      textSpan.title = msg; // Full message on hover

      const dismissBtn = document.createElement('button');
      dismissBtn.className = 'queue-message-dismiss';
      dismissBtn.textContent = '✕';
      dismissBtn.title = 'Dismiss this queued message';

      item.appendChild(textSpan);
      item.appendChild(dismissBtn);
      this.queueMessageList.appendChild(item);
    });
  }
};

// New CWrite-style DOM refs
const btnToggleSettings = $('#btn-toggle-settings');

// Sticky auto-scroll: per-panel scroll lock state in subAgentScrollLocks (used for ALL panels including root)
const sidePanel = $('#side-panel');
const statusWords = $('#status-words');
const statusTokens = $('#status-tokens');
const statusTokensSec = $('#status-tokens-sec');
const statusGenInfo = $('#status-gen-info');
const statusModel = $('#status-model');
const statusSave = $('#status-save');
const settingFontSize = $('#setting-font-size');
const valFontSize = $('#val-font-size');
const settingLinesEnabled = $('#setting-lines-enabled');
const settingMsgMeta = $('#setting-msg-meta');
const settingMessageStreaming = $('#setting-message-streaming');
const settingMaxContext = $('#setting-max-context');
const settingMaxTokens = $('#setting-max-tokens');
const settingSoundIntervention = $('#setting-sound-intervention');
const settingSoundCompleted = $('#setting-sound-completed');
const settingSoundNotification = $('#setting-sound-notification');
const settingReadFileLimit = $('#setting-read-file-limit');
const valReadFileLimit = $('#val-read-file-limit');

const settingUserColor = $('#setting-user-color');
const settingAssistantColor = $('#setting-assistant-color');
const settingRawEditColor = $('#setting-raw-edit-color');
const settingTruncateTools = $('#setting-truncate-tools');
// Auto Agent Tab Focus toggle - controls whether tabs auto-switch when agent stack changes
const settingAutoTabFocus = $('#setting-auto-tab-focus');

const workAccessFoldersRW = $('#workAccessFoldersRW');
const workAccessFoldersRO = $('#workAccessFoldersRO');
const defaultWorkspace = $('#defaultWorkspace');

const settingImageDetail = $('#setting-image-detail');
const settingMaxImageSize = $('#setting-max-image-size');
const settingMaxImagesForLlm = $('#setting-max-images-for-llm');
const settingImageCaptionMode = $('#setting-image-caption-mode');
const settingVisionEnabled = $('#setting-vision-enabled');
const attachBtn = $('#attachBtn');
const attachInput = $('#attachInput');

const afkToggle = $('#afkToggle');
const autoSecurityToggle = $('#autoSecurityToggle');
const settingAfkMessage = $('#setting-afk-message');
const afkModeSelect = $('#setting-afk-mode');

// Approval timeout settings
const approvalTimeoutEnabled = $('#settingApprovalTimeoutEnabled');
const approvalTimeoutSeconds = $('#settingApprovalTimeoutSeconds');

// Async shell console window toggle
const settingAsyncShellConsoleWindow = $('#settingAsyncShellConsoleWindow');

// Range outputs
const ranges = [
  { input: $('#setting-temperature'), output: $('#val-temperature') },
  { input: $('#setting-top-p'), output: $('#val-top-p') },
  { input: $('#setting-top-k'), output: $('#val-top-k') },
  { input: $('#setting-min-p'), output: $('#val-min-p') },
  { input: $('#setting-repeat-penalty'), output: $('#val-repeat-penalty') },
  { input: $('#setting-presence-penalty'), output: $('#val-presence-penalty') },
  { input: $('#setting-frequency-penalty'), output: $('#val-frequency-penalty') },
  ];

// ── Initialization ───────────────────────────────────────────────────────────

// Side panel toggle
if (btnToggleSettings && sidePanel) {
  btnToggleSettings.addEventListener('click', () => {
    sidePanel.classList.toggle('collapsed');
  });
}

// Resizer for Right Panel
const sidePanelResizer = $('#side-panel-resizer');
if (sidePanelResizer && sidePanel) {
  let isResizing = false;
  const appContainer = $('.app');

  sidePanelResizer.addEventListener('mousedown', (e) => {
    isResizing = true;
    if (appContainer) appContainer.classList.add('resizing');
    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', stopResizing);
    e.preventDefault(); // Prevent text selection
  });

  function handleMouseMove(e) {
    if (!isResizing) return;
    const width = window.innerWidth - e.clientX;
    // Enforce limits (also defined in CSS but JS helps smooth it)
    if (width > 150 && width < window.innerWidth * 0.8) {
      sidePanel.style.width = `${width}px`;
    }
  }

  function stopResizing() {
    isResizing = false;
    if (appContainer) appContainer.classList.remove('resizing');
    document.removeEventListener('mousemove', handleMouseMove);
    document.removeEventListener('mouseup', stopResizing);
    localStorage.setItem('side-panel-width', sidePanel.style.width);
  }

  // Restore width
  const savedWidth = localStorage.getItem('side-panel-width');
  if (savedWidth) {
    sidePanel.style.width = savedWidth;
  }
}

// Sidebar toggle (Left)
const btnToggleSidebar = $('#btn-toggle-sidebar');
const appSidebar = $('#app-sidebar');
if (btnToggleSidebar && appSidebar) {
  btnToggleSidebar.addEventListener('click', () => {
    appSidebar.classList.toggle('collapsed');
  });
}

// Resizer for Left Sidebar
const sidebarResizer = $('#sidebar-resizer');
if (sidebarResizer && appSidebar) {
  let isResizing = false;
  const appContainer = $('.app');

  sidebarResizer.addEventListener('mousedown', (e) => {
    isResizing = true;
    appSidebar.classList.remove('collapsed');
    if (appContainer) appContainer.classList.add('resizing');
    document.addEventListener('mousemove', handleSidebarMouseMove);
    document.addEventListener('mouseup', stopSidebarResizing);
    e.preventDefault(); // Prevent text selection
  });

  function handleSidebarMouseMove(e) {
    if (!isResizing) return;
    const width = e.clientX;
    // Enforce limits: min 180px, max 50% of viewport
    if (width > 180 && width < window.innerWidth * 0.5) {
      appSidebar.style.width = `${width}px`;
    }
  }

  function stopSidebarResizing() {
    isResizing = false;
    if (appContainer) appContainer.classList.remove('resizing');
    document.removeEventListener('mousemove', handleSidebarMouseMove);
    document.removeEventListener('mouseup', stopSidebarResizing);
    localStorage.setItem('sidebar-width', appSidebar.style.width);
  }

  // Restore saved width and ensure sidebar is visible
  const savedSidebarWidth = localStorage.getItem('sidebar-width');
  if (savedSidebarWidth) {
    let width = parseInt(savedSidebarWidth);
    const minW = 180;
    const maxW = window.innerWidth * 0.5;
    if (isNaN(width)) width = 260; // fallback default
    width = Math.max(minW, Math.min(width, maxW));
    appSidebar.style.width = `${width}px`;
    appSidebar.classList.remove('collapsed');
  }
}

// Collapsible sub-sections
document.querySelectorAll('.sidebar-label, .settings-section-title').forEach(el => {
  el.addEventListener('click', (e) => {
    // Native <details>/<summary> groups manage their own open/close state. Their
    // <summary> also carries the settings-section-title class, so without this guard a
    // single click would toggle BOTH the native details AND the .collapsed class — and
    // the CSS `.settings-section.collapsed .settings-section-body { display:none !important }`
    // rule would hide the body even when <details> is open. Skip them here.
    if (el.closest('details')) return;
    const section = e.target.closest('.sidebar-section') ||
      e.target.closest('.sessions-section') ||
      e.target.closest('.settings-section');
    if (section) {
      section.classList.toggle('collapsed');
    }
  });
});

// Session Manager DOM refs
const refreshSessionsBtn = $('#refreshSessionsBtn');
const sessionSearch = $('#sessionSearch');
const sessionsList = $('#sessionsList');

// ── Import logs (legacy sessions listing retargeted to import modal) ────────
let importLogs = [];

async function fetchImportLogs() {
  const importList = $('#importList');
  try {
    if (importList) importList.innerHTML = '<div class="sessions-loading">Loading...</div>';
    const res = await fetch('/api/sessions');
    const data = await res.json();
    importLogs = data.sessions || [];
    renderImportLogs();
  } catch (err) {
    console.error('Failed to fetch import logs:', err);
    if (importList) importList.innerHTML = '<div class="sessions-placeholder">Error loading sessions.</div>';
  }
}

function renderImportLogs() {
  const importList = $('#importList');
  if (!importList) return;
  const importFilter = $('#importFilter');
  const query = importFilter ? importFilter.value.toLowerCase() : '';
  const filtered = importLogs.filter(s =>
    s.name.toLowerCase().includes(query) ||
    s.agent.toLowerCase().includes(query) ||
    (s.caption || '').toLowerCase().includes(query)
  );

  if (filtered.length === 0) {
    importList.innerHTML = `<div class="sessions-placeholder">${query ? 'No matching logs.' : 'No logs found.'}</div>`;
    return;
  }

  importList.innerHTML = filtered.map(s => {
    const captionRow = s.caption
      ? `<div class="session-item-caption" title="${escapeHtml(s.caption)}">${escapeHtml(s.caption)}</div>`
      : '';
    // Compare separator-insensitively so a typed Windows path still highlights its row.
    const itemPath = s.path.replace(/\\/g, '/');
    const sel = (state.selectedImportPath || '').replace(/\\/g, '/') === itemPath ? ' is-selected' : '';
    return `
    <div class="session-item${sel}" data-path="${escapeHtml(itemPath)}">
      <div class="session-item-header">
        <span class="session-item-name">${escapeHtml(s.name)}</span>
        <span class="session-item-agent">${escapeHtml(s.agent)}</span>
      </div>
      ${captionRow}
      <div class="session-item-meta">
        <span>${formatDate(s.mtime * 1000)}</span>
        <span>${formatSize(s.size)}</span>
      </div>
    </div>
  `;
  }).join('');

  importList.querySelectorAll('.session-item').forEach(item => {
    item.addEventListener('click', () => setImportPath(item.dataset.path));
  });
}

// ── Import a log from an arbitrary path (BUG_0477) ─────────────────────────
// The server already accepts any readable path; the old UI only offered the
// /api/sessions listing. Keep ONE selected path for both entry points: typing a
// path (or clicking "Use path") writes it into the input and mirrors it into the
// list highlight; clicking a listed row writes it back into the input.
function setImportPath(path) {
  state.selectedImportPath = (path || '').trim();
  const input = $('#importPathInput');
  if (input) input.value = state.selectedImportPath;
  renderImportPathStatus();
  renderImportLogs();
}

function renderImportPathStatus() {
  const el = $('#importPathStatus');
  if (!el) return;
  const path = state.selectedImportPath;
  el.textContent = path ? `Selected: ${path}` : '';
  el.style.display = path ? 'block' : 'none';
}

function applyImportPathInput() {
  const input = $('#importPathInput');
  const value = (input ? input.value : '').trim();
  if (!value) {
    if (input) input.focus();
    return;
  }
  setImportPath(value);
}

/** True when an import path is selected; otherwise focus the input and say why not. */
function requireImportPath() {
  if (state.selectedImportPath) return true;
  const input = $('#importPathInput');
  if (input) input.focus();
  showInSystemToastBar('⚠️ Pick a log from the list or enter a file path first.');
  return false;
}

// ── Sessions Panel (stack-swap, BUG_0345) ───────────────────────────────────
state.sessions = null;
state.sessionBusy = false;
state.stackSwapEnabled = false;
state._lastActiveStackId = null;   // BUG_0643: track active stack so telemetry reloads on session switch
state.selectedImportPath = '';

function requestSessionPanel() { send({ type: 'stacks_list' }); }

function renderSessionPanel() {
  const list = sessionsList;
  const activeCard = $('#activeSessionCard');
  if (!list) return;
  if (!state.stackSwapEnabled) {
    if (activeCard) activeCard.innerHTML = '';
    list.innerHTML = `<div class="sessions-placeholder">Stack swap is off — enable it in
      Settings → Recovery &amp; Continuity.</div>`;
    return;
  }
  if (!state.sessions) { list.innerHTML = '<div class="sessions-loading">Loading...</div>'; return; }

  const { active_stack_id: activeId, details = {} } = state.sessions;
  const d = details[activeId] || {};
  if (activeCard) {
    activeCard.innerHTML = activeId ? `
      <div class="stack-active-card-inner">
        <div class="stack-active-title">● ACTIVE ${escapeHtml(d.display_name || activeId)}</div>
        <div class="stack-meta">${d.instance_count || 0} instances · saved ${d.latest_snapshot_at ? formatDate(d.latest_snapshot_at * 1000) : 'never'}</div>
        ${d.snapshots?.[d.snapshots.length - 1]?.caption
          ? `<div class="session-item-caption">${escapeHtml(d.snapshots[d.snapshots.length - 1].caption)}</div>` : ''}
        <div class="stack-actions">
          <button class="btn btn-secondary btn-xs" data-session-action="save-now">Save now</button>
        </div>
      </div>` : '<div class="sessions-placeholder">No active session.</div>';
  }

  const q = (sessionSearch?.value || '').toLowerCase();
  const rows = [];
  for (const sid of Object.keys(state.sessions.stacks || {})) {
    if (sid === activeId) continue;                       // ACTIVE card is separate — untouched
    const snaps = details[sid]?.snapshots || [];
    if (!snaps.length) continue;
    // One card per logical session (stack_id): keep only the most-recent snapshot.
    let latest = snaps[0];
    for (const s of snaps) { if ((s.created_at || 0) > (latest.created_at || 0)) latest = s; }
    const name = details[sid]?.display_name || sid;
    if (q && !(name.toLowerCase().includes(q) || (latest.caption || '').toLowerCase().includes(q))) continue;
    rows.push({ sid, snap: latest, name, inst: details[sid]?.instance_count || 0 });
  }
  rows.sort((a, b) => (b.snap.created_at || 0) - (a.snap.created_at || 0));

  list.innerHTML = rows.length ? rows.map(({ sid, snap, name, inst }) => `
    <div class="session-item" title="${escapeHtml(sid)}">
      <div class="session-item-header">
        <span class="session-item-name">${escapeHtml(name)}</span>
        <span class="session-item-agent">${escapeHtml(snap.trigger || 'save')}</span>
      </div>
      ${snap.caption ? `<div class="session-item-caption" title="${escapeHtml(snap.caption)}">${escapeHtml(snap.caption)}</div>` : ''}
      <div class="session-item-meta">
        <span class="session-item-identity">${escapeHtml(sid)}</span>
        <span>${formatDate((snap.created_at || 0) * 1000)}</span>
        <span>${inst} inst</span>
      </div>
      <div class="stack-actions">
        <button class="btn btn-secondary btn-xs" data-session-action="open"
                data-stack-id="${escapeHtml(sid)}" data-snapshot-id="${escapeHtml(snap.snapshot_id)}">Open</button>
        <button class="btn btn-secondary btn-xs btn-danger" data-session-action="delete"
                data-stack-id="${escapeHtml(sid)}" data-snapshot-id="${escapeHtml(snap.snapshot_id)}">Delete</button>
      </div>
    </div>`).join('') : '<div class="sessions-placeholder">No saved sessions yet.</div>';

  list.querySelectorAll('[data-session-action]').forEach(btn => {
    btn.addEventListener('click', () => onSessionAction(btn.dataset.sessionAction,
      btn.dataset.stackId, btn.dataset.snapshotId));
  });
  const saveBtn = activeCard ? activeCard.querySelector('[data-session-action="save-now"]') : null;
  if (saveBtn) saveBtn.addEventListener('click', () => onSessionAction('save-now', activeId));
}

function onSessionAction(action, stackId, snapshotId) {
  if (state.sessionBusy) return;
  if (action === 'open') {
    if (!confirm('Save the current session and open this one?')) return;
    state.sessionBusy = true;
    state.closedTabs.clear();
    localStorage.removeItem('agent-cascade-closed-tabs');
    clearAgentMessages();
    invalidateAllPanelCaches();
    send({ type: 'stacks_swap', target_stack_id: stackId, target_snapshot_id: snapshotId });
  } else if (action === 'save-now') {
    state.sessionBusy = true;
    send({ type: 'stacks_snapshot', stack_id: stackId });
  } else if (action === 'delete') {
    if (!confirm('Delete this saved session? This cannot be undone.')) return;
    state.sessionBusy = true;
    send({ type: 'stacks_delete', stack_id: stackId });
  }
}

// Save settings when connection inputs change
if ($('#setting-endpoint')) $('#setting-endpoint').addEventListener('change', saveSettings);
if ($('#setting-api-key')) $('#setting-api-key').addEventListener('change', saveSettings);
if ($('#setting-model')) $('#setting-model').addEventListener('change', saveSettings);

function loadSession(path, mode) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    state.sessionJustLoaded = true;
    state.closedTabs.clear();
    localStorage.removeItem('agent-cascade-closed-tabs');
    clearAgentMessages();
    invalidateAllPanelCaches();
    ws.send(JSON.stringify({
      type: 'load_session',
      path: path,
      mode: mode || 'replace'
    }));
  }
}

function formatDate(timestamp) {
  const date = new Date(timestamp);
  return date.toLocaleDateString() + ' ' + date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function formatSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

// Search and Refresh — wired to the sessions panel (stack-swap) or import modal
if (sessionSearch) {
  sessionSearch.addEventListener('input', renderSessionPanel);
}
if (refreshSessionsBtn) {
  refreshSessionsBtn.addEventListener('click', requestSessionPanel);
}

// Import modal wiring
if ($('#importFilter')) {
  $('#importFilter').addEventListener('input', renderImportLogs);
}
if ($('#importPathUseBtn')) {
  $('#importPathUseBtn').addEventListener('click', applyImportPathInput);
}
if ($('#importPathInput')) {
  $('#importPathInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      applyImportPathInput();
    }
  });
}
if ($('#openImportBtn')) {
  $('#openImportBtn').addEventListener('click', () => {
    // Keep the last selected path (list row OR typed path) so a failed import can be
    // corrected and retried without retyping it.
    const pathInput = $('#importPathInput');
    if (pathInput) pathInput.value = state.selectedImportPath || '';
    renderImportPathStatus();
    fetchImportLogs();
    $('#import-modal').style.display = 'block';
  });
}
if ($('#import-modal-close')) {
  $('#import-modal-close').addEventListener('click', () => {
    $('#import-modal').style.display = 'none';
  });
}
if ($('#importAddBtn')) {
  $('#importAddBtn').addEventListener('click', () => {
    if (!requireImportPath()) return;
    $('#import-modal').style.display = 'none';
    loadSession(state.selectedImportPath, 'add');
  });
}
if ($('#importNewBtn')) {
  $('#importNewBtn').addEventListener('click', () => {
    if (!requireImportPath()) return;
    if (!confirm('Park the current session and open this log as a new session?')) return;
    $('#import-modal').style.display = 'none';
    loadSession(state.selectedImportPath, state.stackSwapEnabled ? 'new_stack' : 'replace');
  });
}

// Appearance settings
if (settingFontSize && valFontSize) {
  settingFontSize.addEventListener('input', (e) => {
    const val = e.target.value;
    valFontSize.textContent = val;
    document.documentElement.style.setProperty('--font-size-base', `${val}px`);
  });
}

if (settingLinesEnabled) {
  settingLinesEnabled.addEventListener('change', (e) => {
    const show = e.target.checked;
    document.documentElement.style.setProperty('--show-line-numbers', show ? 'block' : 'none');
  });
}

// Per-message char count & timestamp toggle — force a full re-render so existing bubbles update immediately
if (settingMsgMeta) {
  settingMsgMeta.addEventListener('change', () => {
    saveSettings();
    invalidateAllPanelCaches();
    renderSubAgents();
  });
}

if (settingMaxContext) {
  settingMaxContext.addEventListener('change', () => {
    updateAllContextBars();
  });
}

// Skills toggles: unchecking "Enable Skills" also disables auto-skill generation
if ($('#setting-enable-skills')) {
  $('#setting-enable-skills').addEventListener('change', (e) => {
    const autoSkillGen = $('#setting-auto-skill-gen');
    if (autoSkillGen && !e.target.checked) {
      autoSkillGen.checked = false;
      saveSettings();
    }
  });
}

// Appearance colors
if (settingUserColor) {
  settingUserColor.addEventListener('input', (e) => {
    document.documentElement.style.setProperty('--user-bg', e.target.value);
  });
}
if (settingAssistantColor) {
  settingAssistantColor.addEventListener('input', (e) => {
    document.documentElement.style.setProperty('--assistant-bg', e.target.value);
  });
}
if (settingRawEditColor) {
  settingRawEditColor.addEventListener('input', (e) => {
    document.documentElement.style.setProperty('--raw-edit-bg', e.target.value);
  });
}

// Ranges
ranges.forEach(r => {
  if (r.input && r.output) {
    r.input.addEventListener('input', (e) => {
      let val = parseFloat(e.target.value);
      if (e.target.step && e.target.step.includes('.')) {
        const decimals = e.target.step.split('.')[1].length;
        r.output.textContent = val.toFixed(decimals);
      } else {
        r.output.textContent = val;
      }
    });
  }
});

// ── Settings Persistence ─────────────────────────────────────────────────────

// sendToServer defaults to true for backward compatibility; pass false to skip server broadcast (e.g. from syncPoolSettings)
function saveSettings(sendToServer) {
  if (sendToServer === undefined) sendToServer = true;
  const s = getGenerateCfg();
  if (settingLinesEnabled) s['setting-lines-enabled'] = settingLinesEnabled.checked;
  if (settingMsgMeta) s['setting-msg-meta'] = settingMsgMeta.checked;
  if (settingMessageStreaming) s['setting-message-streaming'] = settingMessageStreaming.checked;
  if (settingSoundIntervention) s['setting-sound-intervention'] = settingSoundIntervention.checked;
  if (settingSoundCompleted) s['setting-sound-completed'] = settingSoundCompleted.checked;
  if (settingSoundNotification) s['setting-sound-notification'] = settingSoundNotification.checked;
  if (settingUserColor) s['setting-user-color'] = settingUserColor.value;
  if (settingAssistantColor) s['setting-assistant-color'] = settingAssistantColor.value;
  if (settingRawEditColor) s['setting-raw-edit-color'] = settingRawEditColor.value;
  if (settingFontSize) s['setting-font-size'] = settingFontSize.value;
  if (settingMaxContext) s['setting-max-context'] = settingMaxContext.value;
  if (settingTruncateTools) s['truncate-tools'] = settingTruncateTools.checked;
  // Save Auto Agent Tab Focus toggle state
  if (settingAutoTabFocus) s['auto-tab-focus'] = settingAutoTabFocus.checked;

  if (settingImageDetail) s['setting-image-detail'] = settingImageDetail.value;
  if (settingMaxImageSize) s['setting-max-image-size'] = settingMaxImageSize.value;
  if (settingMaxImagesForLlm) s['max_images_for_llm'] = parseInt(settingMaxImagesForLlm.value) || 2;
  if (settingImageCaptionMode) s['image_caption_mode'] = settingImageCaptionMode.value || 'auto';

  // Work folders are server-backed (hydrated via POOL_SETTINGS_MAP) — not class-D ui-prefs.

  ranges.forEach(r => {
    if (r.input) s[r.input.id] = r.input.value;
  });

  if ($('#setting-max-turns')) s['max-turns'] = $('#setting-max-turns').value;
  if ($('#setting-soft-turn-limit')) s['soft_turn_limit'] = $('#setting-soft-turn-limit').checked;
  if ($('#setting-untrusted-tool-output-wrapper')) s['untrusted_tool_output_wrapper'] = $('#setting-untrusted-tool-output-wrapper').checked;
  if ($('#setting-auto-continue')) s['auto-continue'] = $('#setting-auto-continue').checked;
  if ($('#setting-completion-classifier')) s['completion-classifier'] = $('#setting-completion-classifier').checked;
  if ($('#setting-enable-skills')) s['enable-skills'] = $('#setting-enable-skills').checked;
  if ($('#setting-auto-skill-mode')) s['auto-skill-mode'] = $('#setting-auto-skill-mode').value;
  if ($('#setting-skill-selector-mode')) s['skill-selector-mode'] = $('#setting-skill-selector-mode').value;
  if ($('#setting-auto-skill-gen')) s['auto-skill-gen'] = $('#setting-auto-skill-gen').checked;
  if ($('#setting-auto-skill-min-turns')) s['auto-skill-min-turns'] = $('#setting-auto-skill-min-turns').value;
  if ($('#setting-auto-skill-extra-turns')) s['auto-skill-extra-turns'] = $('#setting-auto-skill-extra-turns').value;
  // Telegram bridge (Phase 3) — underscore key mirrors the server-side config key; it is
  // dropped by the ui-prefs allowlist (server-backed keys never reach localStorage).
  if ($('#setting-telegram-bridge-enabled')) s['telegram_bridge_enabled'] = $('#setting-telegram-bridge-enabled').checked;
  if ($('#setting-inner-loop-detect')) s['inner-loop-detect'] = $('#setting-inner-loop-detect').checked;
  // Save Agent Budgeting toggle state
  if ($('#setting-agent-budgeting')) s['enable_agent_budgeting'] = $('#setting-agent-budgeting').checked;
  // Save Allow Parallel Agents toggle state
  if ($('#setting-allow-parallel')) s['allow_parallel_agents'] = $('#setting-allow-parallel').checked;
  // Save Unload Unused MCP After Compression toggle state
  if ($('#setting-unload-unused-mcp')) s['unload_unused_tools_post_compression'] = $('#setting-unload-unused-mcp').checked;
  if ($('#setting-self-compression')) s['self_compression_enabled'] = $('#setting-self-compression').checked;
  if ($('#setting-precompression-kv')) s['compression_kv_precheckpoint'] = $('#setting-precompression-kv').checked;
  // Save Slot Queue Timeout (seconds)
  if ($('#setting-slot-queue-timeout')) s['slot_queue_timeout_seconds'] = parseInt($('#setting-slot-queue-timeout').value, 10) || 300;
  // Save State KV Save/Restore toggle state
  if ($('#setting-state-kv-save')) s['state_kv_save_enabled'] = $('#setting-state-kv-save').checked;
  if ($('#setting-tool-result-max-chars')) s['tool-result-max-chars'] = $('#setting-tool-result-max-chars').value;
  // wild_read_truncation_chars is persisted via getGenerateCfg() as the underscore key (like grep_char_limit) — no hyphenated duplicate needed here.
  // Memory-hint feature (plan §7): persist the toggle + 3 numeric settings under underscore keys.
  if ($('#setting-memory-hint-enabled')) s['memory_hint_enabled'] = $('#setting-memory-hint-enabled').checked;
  if ($('#setting-memory-hint-threshold')) s['memory_hint_threshold'] = $('#setting-memory-hint-threshold').value;
  if ($('#setting-memory-hint-max-entries')) s['memory_hint_max_entries'] = $('#setting-memory-hint-max-entries').value;
  if ($('#setting-memory-hint-query-chars')) s['memory_hint_query_chars'] = $('#setting-memory-hint-query-chars').value;
  if ($('#setting-memory-hint-cooldown')) s['memory_hint_cooldown_seconds'] = $('#setting-memory-hint-cooldown').value;
  // Skill invalidation (adaptive count-cap): persist toggle + 3 numeric settings under underscore keys.
  if ($('#setting-skill-invalidate-enabled')) s['skill_auto_invalidate_enabled'] = $('#setting-skill-invalidate-enabled').checked;
  // Task-aware skill cache: one master toggle writes BOTH keys together (full mode).
  if ($('#setting-skill-cache-enabled')) { const _sc = $('#setting-skill-cache-enabled').checked; s['skill_cache_active_enabled'] = _sc; s['skill_cache_commit_enabled'] = _sc; }
  if ($('#setting-skill-target-k')) s['skill_active_target_k'] = $('#setting-skill-target-k').value;
  if ($('#setting-skill-min-cap')) s['skill_active_min_cap'] = $('#setting-skill-min-cap').value;
  if ($('#setting-skill-max-cap')) s['skill_active_max_cap'] = $('#setting-skill-max-cap').value;
  // Skill auto-load (BUG_0263): persist toggle + threshold under underscore keys.
  if ($('#setting-skill-autoload-enabled')) s['memory_hint_skill_autoload_enabled'] = $('#setting-skill-autoload-enabled').checked;
  if ($('#setting-skill-autoload-threshold')) s['memory_hint_skill_autoload_threshold'] = $('#setting-skill-autoload-threshold').value;
  // Skill relevance/recency auto-load gate (BUG_0469): persist under underscore keys.
  if ($('#setting-skill-relevance-gate')) s['memory_hint_skill_relevance_gate'] = $('#setting-skill-relevance-gate').checked;
  if ($('#setting-skill-relevance-band')) s['memory_hint_skill_relevance_band'] = $('#setting-skill-relevance-band').value;
  // Skill-scoring constants (research §5/§7/§18 + D-SAFE): persist under underscore keys.
  if ($('#setting-skill-score-q0')) s['skill_score_q0'] = $('#setting-skill-score-q0').value;
  if ($('#setting-skill-score-kq')) s['skill_score_kq'] = $('#setting-skill-score-kq').value;
  if ($('#setting-skill-score-nhalf')) s['skill_score_nhalf'] = $('#setting-skill-score-nhalf').value;
  if ($('#setting-skill-score-ghalf')) s['skill_score_ghalf'] = $('#setting-skill-score-ghalf').value;
  if ($('#setting-skill-score-rflood')) s['skill_score_rflood'] = $('#setting-skill-score-rflood').value;
  if ($('#setting-skill-score-tau-turns')) s['skill_score_tau_turns'] = $('#setting-skill-score-tau-turns').value;
  if ($('#setting-skill-score-dq')) s['skill_score_dq'] = $('#setting-skill-score-dq').value;
  if ($('#setting-skill-score-nmin')) s['skill_score_nmin'] = $('#setting-skill-score-nmin').value;
  if ($('#setting-skill-fair-window-turns')) s['skill_fair_window_turns'] = $('#setting-skill-fair-window-turns').value;
  if ($('#setting-skill-max-evictions-per-pass')) s['skill_max_evictions_per_pass'] = $('#setting-skill-max-evictions-per-pass').value;
  if ($('#setting-candidate-min-ratings')) s['candidate_min_ratings'] = $('#setting-candidate-min-ratings').value;
  if ($('#setting-candidate-eval-interval-seconds')) s['candidate_eval_interval_seconds'] = $('#setting-candidate-eval-interval-seconds').value;
  if ($('#setting-candidate-max-pending-days')) s['candidate_max_pending_days'] = $('#setting-candidate-max-pending-days').value;
  if ($('#setting-candidate-expiry-policy')) s['candidate_expiry_policy'] = $('#setting-candidate-expiry-policy').value;
  // `vision_enabled` is server-backed (getGenerateCfg + POOL_SETTINGS_MAP) — no local write.
  // AFK is server-backed now — the server state (pool_settings afk_enabled/afk_message) is the
  // single source of truth; localStorage no longer holds afk-enabled/afk-message.
  if (autoSecurityToggle) s['auto-security'] = autoSecurityToggle.checked;

  // Stack swap / sessions (BUG_0345)
  if ($('#setting-enable-stack-swap')) s['enable_stack_swap'] = $('#setting-enable-stack-swap').checked;
  if ($('#setting-stack-restore-on-boot')) s['stack_restore_on_boot'] = $('#setting-stack-restore-on-boot').checked;

  // Approval timeout settings
  if (approvalTimeoutEnabled) s['approval-timeout-enabled'] = approvalTimeoutEnabled.checked;
  if (approvalTimeoutSeconds) s['approval-timeout-seconds'] = approvalTimeoutSeconds.value;

  // Async shell console window toggle
  if (settingAsyncShellConsoleWindow) s['async-shell-console-window'] = settingAsyncShellConsoleWindow.checked;

  // Loop detection tuning settings
  if ($('#setting-loop-min-chars')) s['loop-min-chars'] = $('#setting-loop-min-chars').value;
  if ($('#setting-loop-max-chars')) s['loop-max-chars'] = $('#setting-loop-max-chars').value;
  if ($('#setting-loop-char-run')) s['loop-char-run-enabled'] = $('#setting-loop-char-run').checked;
  if ($('#setting-loop-char-run-limit')) s['loop-char-run-limit'] = $('#setting-loop-char-run-limit').value;
  if ($('#setting-loop-max-chars-enabled')) s['loop-max-chars-enabled'] = $('#setting-loop-max-chars-enabled').checked;
  if ($('#setting-loop-two-phase')) s['loop-two-phase-enabled'] = $('#setting-loop-two-phase').checked;
  if ($('#setting-loop-suspicion-threshold')) s['loop-suspicion-threshold'] = $('#setting-loop-suspicion-threshold').value;
  if ($('#setting-loop-confirm-required')) s['loop-confirm-required'] = $('#setting-loop-confirm-required').value;
  if ($('#setting-loop-cooldown-feeds')) s['loop-cooldown-feeds'] = $('#setting-loop-cooldown-feeds').value;
  // Cache pool settings
  if ($('#setting-cache-pool-enabled')) s['cache-pool-enabled'] = $('#setting-cache-pool-enabled').checked;
  if ($('#setting-cache-pool-size')) s['cache-pool-size'] = $('#setting-cache-pool-size').value;
  if ($('#setting-cache-threshold-chars')) s['cache-threshold-chars'] = $('#setting-cache-threshold-chars').value;

  // Retry policy settings (Phase 6) — store as validated numbers, not raw strings
  if ($('#setting-retry-max-attempts')) s['retry-max-attempts'] = Math.min(6, Math.max(1, parseInt($('#setting-retry-max-attempts').value) || 3));
  if ($('#setting-endpoint-max-retries')) s['endpoint-max-retries'] = Math.min(2, Math.max(0, parseInt($('#setting-endpoint-max-retries').value) || 1));
  if ($('#setting-retry-base-delay')) s['retry-base-delay'] = Math.max(0.1, parseFloat($('#setting-retry-base-delay').value) || 1.0);
  if ($('#setting-retry-max-delay')) s['retry-max-delay'] = Math.max(1.0, parseFloat($('#setting-retry-max-delay').value) || 8.0);

  // Compression threshold settings — store as validated numbers, not raw strings
  if ($('#setting-compression-warning-threshold')) s['compression-warning-threshold'] = Math.min(99, Math.max(50, parseInt($('#setting-compression-warning-threshold').value) || 90));
  if ($('#setting-compression-force-threshold')) s['compression-force-threshold'] = Math.min(99, Math.max(51, parseInt($('#setting-compression-force-threshold').value) || 95));
  if ($('#setting-compression-proactive-threshold')) s['compression-proactive-threshold'] = Math.min(96, Math.max(50, parseInt($('#setting-compression-proactive-threshold').value) || 88));
  if ($('#setting-compression-context-reserve-tokens')) s['compression-context-reserve-tokens'] = Math.min(10000, Math.max(500, parseInt($('#setting-compression-context-reserve-tokens').value) || 3000));
  if ($('#setting-compression-fraction')) s['compression-fraction'] = Math.min(90, Math.max(10, parseInt($('#setting-compression-fraction').value) || 70));

  // Legacy hyphenated mirror of the `log_api_post` toggle; the server-backed key is the
  // underscore form (getGenerateCfg + POOL_SETTINGS_MAP). This hyphenated copy is dropped
  // by the ui-prefs allowlist, so it never reaches localStorage.
  if ($('#setting-log-api-post')) s['log-api-post'] = $('#setting-log-api-post').checked;

  // Grep settings saved via getGenerateCfg() as grep_char_limit / grep_spillover — no duplicate hyphenated keys needed here.

  // Shell, code, and list_dir char limits also saved via getGenerateCfg() as underscore keys — no duplicate hyphenated keys needed.

  // Phase 4: only class-D presentation keys are written to browser storage (ui-prefs store).
  // Server-backed keys are sent via queueSettingChange below — never to localStorage.
  saveUiPrefs(s);

  if (sendToServer && state.connected) {
    // Backend-authoritative (Batch B): the single write path is queueSettingChange — it diffs
    // each key against the server value, coalesces into a debounced delta, and sends ONLY the
    // changed keys via update_settings (never the legacy full update_config push). Untouched
    // keys no-op inside queueSettingChange, so the server's outer-scope fallbacks keep applying.
    const cfg = getGenerateCfg();
    for (const k of Object.keys(cfg)) queueSettingChange(k, cfg[k]);
  }

  // Update inputs with validated/clamped values so UI reflects actual stored values
  applyRetryValidation();

  // Re-render to apply setting changes immediately (like context bar max value)
  updateAllContextBars();
}

function loadSettings() {
  try {
    // Phase 4: class-D presentation keys come from the dedicated ui-prefs store.
    // Server-backed keys are hydrated by syncPoolSettings() from the server snapshot.
    const s = loadUiPrefs();
    if (!Object.keys(s).length) {
      // No saved prefs — mark loaded and return (HTML defaults apply).
      settingsLoaded = true;
      return;
    }

    const _isFiniteRestore = (v) =>
      (typeof v === 'number' && Number.isFinite(v)) ||
      (typeof v === 'string' && v.trim() !== '' && Number.isFinite(Number(v)));
    const _present = (v) => v !== null && v !== undefined;

    // Class-D: font size
    if (settingFontSize && _isFiniteRestore(s['setting-font-size'])) {
      settingFontSize.value = s['setting-font-size'];
      settingFontSize.dispatchEvent(new Event('input'));
    }

    // Class-D: line numbers / message metadata toggles
    if (settingLinesEnabled && _present(s['setting-lines-enabled'])) {
      settingLinesEnabled.checked = s['setting-lines-enabled'];
      settingLinesEnabled.dispatchEvent(new Event('change'));
    }
    if (settingMsgMeta && _present(s['setting-msg-meta'])) {
      settingMsgMeta.checked = !!s['setting-msg-meta'];
    }

    // Class-D: sound toggles
    if (settingSoundIntervention && _present(s['setting-sound-intervention'])) {
      settingSoundIntervention.checked = s['setting-sound-intervention'];
    }
    if (settingSoundCompleted && _present(s['setting-sound-completed'])) {
      settingSoundCompleted.checked = s['setting-sound-completed'];
    }
    if (settingSoundNotification && _present(s['setting-sound-notification'])) {
      settingSoundNotification.checked = s['setting-sound-notification'];
    }

    // Class-D: truncate-tools (default ON when absent)
    if (settingTruncateTools) {
      settingTruncateTools.checked = _present(s['truncate-tools']) ? !!s['truncate-tools'] : true;
      settingTruncateTools.dispatchEvent(new Event('change'));
    }
    // Class-D: message streaming (default ON when absent; read live at render gate, no change dispatch)
    if (settingMessageStreaming) {
      settingMessageStreaming.checked = _present(s['setting-message-streaming']) ? !!s['setting-message-streaming'] : true;
    }

    // Class-D: auto-tab-focus
    if (settingAutoTabFocus && _present(s['auto-tab-focus'])) {
      settingAutoTabFocus.checked = s['auto-tab-focus'];
    }

    // Class-D: colors
    if (settingUserColor && _present(s['setting-user-color'])) {
      settingUserColor.value = s['setting-user-color'];
      settingUserColor.dispatchEvent(new Event('input'));
    }
    if (settingAssistantColor && _present(s['setting-assistant-color'])) {
      settingAssistantColor.value = s['setting-assistant-color'];
      settingAssistantColor.dispatchEvent(new Event('input'));
    }
    if (settingRawEditColor && _present(s['setting-raw-edit-color'])) {
      settingRawEditColor.value = s['setting-raw-edit-color'];
      settingRawEditColor.dispatchEvent(new Event('input'));
    }

    // Class-D: image detail / max image size
    if (settingImageDetail && _present(s['setting-image-detail'])) {
      settingImageDetail.value = s['setting-image-detail'];
    }
    if (settingMaxImageSize && _isFiniteRestore(s['setting-max-image-size'])) {
      settingMaxImageSize.value = s['setting-max-image-size'];
    }

    // Mark settings as loaded so beforeunload won't save HTML defaults
    settingsLoaded = true;
  } catch (e) {
    console.error('Failed to load settings', e);
  }
}

// Auto-save settings on any change in the panel (debounced for sliders/typing)
let _saveSettingsTimer;
let settingsLoaded = false; // Guard: only save in beforeunload if loadSettings has run
function debouncedSaveSettings() {
  clearTimeout(_saveSettingsTimer);
  _saveSettingsTimer = setTimeout(saveSettings, 300);
}

if (sidePanel) {
  sidePanel.addEventListener('change', saveSettings);
  sidePanel.addEventListener('input', debouncedSaveSettings);
}

// Re-render all agent panels when the truncate toggle flips, so already-rendered tool
// results reflect the new setting immediately (renderToolResult reads the checkbox live).
// Reuses the existing force-rerender mechanism (invalidateAllPanelCaches + renderSubAgents),
// the same path used on WS 'state' messages (line ~2236). Both are safe no-ops when no
// panels exist yet (loadSettings dispatch fires before panels are created).
if (settingTruncateTools) {
  settingTruncateTools.addEventListener('change', () => {
    invalidateAllPanelCaches();
    renderSubAgents();
  });
}

// ── Skill Invalidation: read-only "current threshold" preview ──────────────
// Fetches the server-computed rebalance threshold and renders it as muted text.
// Passes the current input-box values as query params so typing updates live;
// the endpoint clamps them exactly like a real save, so the number always matches.
let _skillThresholdTimer = null;
function refreshSkillThreshold() {
  const el = $('#skill-threshold-status');
  if (!el) return;
  // Build query string from the current (possibly unsaved) input boxes.
  const params = new URLSearchParams();
  const kEl = $('#setting-skill-target-k'), minEl = $('#setting-skill-min-cap'), maxEl = $('#setting-skill-max-cap');
  if (kEl && kEl.value !== '') params.set('k', kEl.value);
  if (minEl && minEl.value !== '') params.set('min_cap', minEl.value);
  if (maxEl && maxEl.value !== '') params.set('max_cap', maxEl.value);
  const qs = params.toString();
  fetch(qs ? `/api/skills/threshold?${qs}` : '/api/skills/threshold')
    .then(res => res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`)))
    .then(data => {
      if (data && data.ok) {
        el.textContent = `Threshold: evict-above ${data.evict_threshold} · ${data.active_count} active / ${data.n_valuable} valuable`;
      } else {
        el.textContent = 'Threshold: n/a';
      }
    })
    .catch(err => {
      console.warn('Failed to fetch skill threshold:', err);
      el.textContent = 'Threshold: n/a';
    });
}
function debouncedRefreshSkillThreshold() {
  clearTimeout(_skillThresholdTimer);
  _skillThresholdTimer = setTimeout(refreshSkillThreshold, 300);
}
// Initial load + live update as the user types in any of the three numeric settings.
refreshSkillThreshold();
['#setting-skill-target-k', '#setting-skill-min-cap', '#setting-skill-max-cap'].forEach(sel => {
  const el = $(sel);
  if (el) el.addEventListener('input', debouncedRefreshSkillThreshold);
});

// ── Read-only skill-scoring preview row (research §18 / Phase E) ────────────
// Shows the class distribution + projected evictions from compute_rebalance_preview.
// Display-only: no input/button, never throws, muted "n/a" on any failure/503. Passes the
// current scoring input boxes as query params so typing updates live; the endpoint clamps them
// exactly like a real save, so the numbers always match what a save+pass would compute.
let _skillScorePreviewTimer = null;
function refreshSkillScorePreview() {
  const el = $('#skill-score-preview');
  if (!el) return;
  const params = new URLSearchParams();
  // Map input-box id → query-param key (same keys the preview endpoint accepts).
  const fields = [
    ['#setting-skill-target-k', 'k'],
    ['#setting-skill-min-cap', 'min_cap'],
    ['#setting-skill-max-cap', 'max_cap'],
    ['#setting-skill-score-q0', 'q0'],
    ['#setting-skill-score-kq', 'kq'],
    ['#setting-skill-score-nhalf', 'nhalf'],
    ['#setting-skill-score-ghalf', 'ghalf'],
    ['#setting-skill-score-rflood', 'rflood'],
    ['#setting-skill-score-tau-turns', 'tau_turns'],
    ['#setting-skill-score-dq', 'dq'],
    ['#setting-skill-score-nmin', 'nmin'],
    ['#setting-skill-fair-window-turns', 'fair_window_turns'],
    ['#setting-skill-max-evictions-per-pass', 'max_evictions_per_pass'],
  ];
  for (const [sel, key] of fields) {
    const box = $(sel);
    if (box && box.value !== '') params.set(key, box.value);
  }
  const qs = params.toString();
  fetch(qs ? `/api/skills/threshold?${qs}` : '/api/skills/threshold')
    .then(res => res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`)))
    .then(data => {
      if (data && data.ok) {
        const cc = data.class_counts || {};
        const classes = `BAD ${cc.BAD ?? 0} · USELESS ${cc.USELESS ?? 0} · UNPROVEN ${cc.UNPROVEN ?? 0} · USEFUL ${cc.USEFUL ?? 0} · PROTECTED ${cc.PROTECTED ?? 0}`;
        el.textContent = `Preview: ${classes} · would-evict ${(data.would_evict || []).length} (cap-only ${(data.would_evict_cap_only || []).length})`;
      } else {
        el.textContent = 'Preview: n/a';
      }
    })
    .catch(err => {
      console.warn('Failed to fetch skill score preview:', err);
      el.textContent = 'Preview: n/a';
    });
}
function debouncedRefreshSkillScorePreview() {
  clearTimeout(_skillScorePreviewTimer);
  _skillScorePreviewTimer = setTimeout(refreshSkillScorePreview, 300);
}
// Initial load + live update as the user types in any scoring / cap setting.
refreshSkillScorePreview();
['#setting-skill-target-k', '#setting-skill-min-cap', '#setting-skill-max-cap',
 '#setting-skill-score-q0', '#setting-skill-score-kq', '#setting-skill-score-nhalf',
 '#setting-skill-score-ghalf', '#setting-skill-score-rflood', '#setting-skill-score-tau-turns',
 '#setting-skill-score-dq', '#setting-skill-score-nmin', '#setting-skill-fair-window-turns',
 '#setting-skill-max-evictions-per-pass'].forEach(sel => {
  const el = $(sel);
  if (el) el.addEventListener('input', debouncedRefreshSkillScorePreview);
});

// Work folder textareas use explicit save button instead of auto-sync
const saveWorkFoldersBtn = $('#saveWorkFolders');

// Stop input events from bubbling to sidePanel's debouncedSaveSettings listener
if (workAccessFoldersRW) workAccessFoldersRW.addEventListener('input', e => e.stopPropagation());
if (workAccessFoldersRO) workAccessFoldersRO.addEventListener('input', e => e.stopPropagation());

function saveWorkFolders() {
  if (!workAccessFoldersRW || !workAccessFoldersRO || !saveWorkFoldersBtn) return;

  const rwValue = workAccessFoldersRW.value.trim();
  const roValue = workAccessFoldersRO.value.trim();

  // Server is authoritative for work folders (Batch B) — no localStorage write.

  // Send explicit set_work_folders message with both types (distinguishes from stale tab sync via update_config)
  if (state.connected) {
    send({
      type: 'set_work_folders',
      work_access_folders_rw: rwValue ? rwValue.split('\n').map(s => s.trim()).filter(s => s) : [],
      work_access_folders_ro: roValue ? roValue.split('\n').map(s => s.trim()).filter(s => s) : []
    });
  }

  // Brief visual feedback
  const originalText = saveWorkFoldersBtn.textContent;
  saveWorkFoldersBtn.textContent = 'Saved!';
  setTimeout(() => { saveWorkFoldersBtn.textContent = originalText; }, 1200);
}

if (saveWorkFoldersBtn) saveWorkFoldersBtn.addEventListener('click', () => saveWorkFolders());

// ── Default Workspace Editor ──────────────────────────────────────────────────
// #editDefaultWS (pencil): prompt for a new base path and persist it through the
// backend-authoritative delta path (queueSettingChange → update_settings →
// _handle_default_workspace → operation_manager.set_base_dir; the server creates
// missing dirs). Server stays authoritative — the next state frame re-hydrates the
// display, so an invalid value self-corrects instead of sticking in the UI.
const editDefaultWSBtn = $('#editDefaultWS');
if (editDefaultWSBtn && defaultWorkspace) {
  editDefaultWSBtn.addEventListener('click', () => {
    const current = defaultWorkspace.textContent.replace(' (Pending restart)', '').trim();
    const seed = (current && current !== 'Loading...') ? current : '';
    const next = prompt('Default workspace path:', seed);
    if (next === null) return;   // user cancelled
    const path = next.trim();
    if (!path) return;           // empty path is not a valid workspace
    defaultWorkspace.textContent = path;
    defaultWorkspace.title = path;
    defaultWorkspace.style.color = '';
    queueSettingChange('default_workspace', path);
  });
}

// ── Export/Import Settings Buttons ────────────────────────────────────────────

const exportSettingsBtn = $('#exportSettingsBtn');
const importSettingsBtn = $('#importSettingsBtn');
const importSettingsInput = $('#importSettingsInput');

if (exportSettingsBtn) {
  exportSettingsBtn.addEventListener('click', async () => {
    try {
      // Request export from server via WebSocket
      send({ type: 'export_settings' });
    } catch (e) {
      console.error('[Export] Failed to request export:', e);
      alert('Failed to export settings: ' + e.message);
    }
  });
}

if (importSettingsBtn && importSettingsInput) {
  importSettingsBtn.addEventListener('click', () => {
    importSettingsInput.click();
  });

  importSettingsInput.addEventListener('change', async (e) => {
    const file = e.target.files[0];
    if (!file) return;

    try {
      const text = await file.text();
      const settings = JSON.parse(text);

      if (typeof settings !== 'object' || settings === null) {
        alert('Invalid settings file: expected a JSON object');
        importSettingsInput.value = '';
        return;
      }

      // Send to server for validation and application
      send({ type: 'import_settings', settings });
    } catch (err) {
      console.error('[Import] Failed to parse/import settings:', err);
      alert('Failed to import settings: ' + err.message);
    } finally {
      importSettingsInput.value = '';  // Reset so same file can be selected again
    }
  });
}

if (afkToggle) {
  afkToggle.addEventListener('change', () => {
    saveSettings();
    // The server owns AFK behavior now; the _broadcast() echoes the authoritative value back.
    send({ type: 'set_afk', enabled: afkToggle.checked });
  });
}

if (settingAfkMessage) {
  settingAfkMessage.addEventListener('input', () => {
    debouncedSaveSettings();
    // Push the custom nudge text to the server on the debounce.
    send({ type: 'set_afk', enabled: !!(afkToggle && afkToggle.checked), message: settingAfkMessage.value });
  });
}

if (afkModeSelect) {
  afkModeSelect.addEventListener('change', () => {
    saveSettings();
    // Push the nudge mode to the server; the server owns the AFK behavior.
    send({ type: 'set_afk', enabled: !!(afkToggle && afkToggle.checked), mode: afkModeSelect.value });
  });
}

if (autoSecurityToggle) {
  autoSecurityToggle.addEventListener('change', () => {
    // Skip if a server sync arrived within the guard window to avoid fighting incoming broadcasts
    const now = Date.now();
    if (now - state.lastServerSyncTime < THROTTLE.AUTO_SECURITY_TOGGLE_GUARD) return;

    state.autoSecurity = autoSecurityToggle.checked;
    saveSettings();
    // Notify backend of toggle change and re-render approvals
    send({ type: 'set_auto_security', enabled: state.autoSecurity });
    if (!state.autoSecurity) {
      // Turning OFF: clear active checks and security responses to prevent stale data
      state.activeSecurityChecks.clear();
      state.securityResponses = {};
    }
    renderApprovals();
  });
}

// ── CLI Agents (call_cli_agent) event wiring ───────────────────────────────
for (const h of CLI_HARNESSES) {
  const cb = document.getElementById('setting-cli-agent-enabled-' + h);
  if (cb) {
    cb.addEventListener('change', () => {
      cliAgentEnabledMap[h] = cb.checked;
      queueSettingChange('cli_agent_enabled', { ...cliAgentEnabledMap });
    });
  }
  const mi = document.querySelector('.cli-agent-model[data-harness="' + h + '"]');
  if (mi) {
    mi.addEventListener('change', () => {
      const v = mi.value.trim();
      if (v) cliAgentModelsMap[h] = v; else delete cliAgentModelsMap[h];
      queueSettingChange('cli_agent_models', { ...cliAgentModelsMap });
    });
  }
}
// "Enter Key" buttons: prompt for the key, send it via the dedicated ws message
// (secrets_loader.set_secret on the server; the value NEVER traverses pool_settings).
for (const btn of document.querySelectorAll('.cli-agent-key-btn')) {
  const harness = btn.getAttribute('data-harness');
  if (!harness) continue;
  btn.addEventListener('click', () => {
    const key = prompt('API key for ' + harness + ' (leave blank to clear):');
    if (key === null) return;  // user cancelled
    send({ type: 'set_cli_agent_key', harness, key });
    btn.textContent = key.trim() ? 'Key saved' : 'Cleared';
    setTimeout(() => { btn.textContent = 'Enter Key'; }, 2500);
  });
}

// Manual OAuth login (antigravity): agy's sign-in URL is TTY-bound, so the user runs a one-time
// `docker run -it` command in a real terminal; the token lands in the shared auth volume and later
// one-shot runs are zero-touch. "Log in" asks the server for that copyable command; "Re-check auth"
// refreshes the auth state afterward (a recheck also fires on tab-open, see ws.onopen).
const cliOauthBtn = document.querySelector('.cli-agent-oauth-btn[data-harness="antigravity"]');
const cliOauthRecheckBtn = document.querySelector('.cli-agent-oauth-recheck-btn[data-harness="antigravity"]');
const cliOauthModal = document.getElementById('cli-agent-oauth-modal');
const cliOauthCmd = document.getElementById('cli-agent-oauth-cmd');
const cliOauthStatus = document.getElementById('cli-agent-oauth-status');
const cliOauthHarnessLabel = document.getElementById('cli-agent-oauth-harness');
let cliOauthHarness = 'antigravity';

function setCliAgentAuthState(harness, authenticated) {
  const el = document.querySelector('.cli-agent-auth-state[data-harness="' + harness + '"]');
  if (el) el.textContent = authenticated ? 'authenticated ✓' : '';
}

function openCliOauthModal(command) {
  if (!cliOauthModal) return;
  if (cliOauthHarnessLabel) cliOauthHarnessLabel.textContent = cliOauthHarness;
  if (cliOauthCmd) cliOauthCmd.value = command || '';
  if (cliOauthStatus) cliOauthStatus.textContent = '';
  cliOauthModal.style.display = 'block';
  if (cliOauthCmd) { cliOauthCmd.focus(); cliOauthCmd.select(); }
}

function closeCliOauthModal() {
  if (cliOauthModal) cliOauthModal.style.display = 'none';
}

function recheckCliAgentAuth(harness) {
  send({ type: 'cli_agent_oauth_recheck', harness: harness || 'antigravity' });
}

if (cliOauthBtn) {
  cliOauthBtn.addEventListener('click', () => {
    cliOauthHarness = cliOauthBtn.getAttribute('data-harness') || 'antigravity';
    send({ type: 'cli_agent_oauth_manual_cmd', harness: cliOauthHarness });
  });
}

if (cliOauthRecheckBtn) {
  cliOauthRecheckBtn.addEventListener('click', () => {
    recheckCliAgentAuth(cliOauthRecheckBtn.getAttribute('data-harness') || 'antigravity');
  });
}

if (document.getElementById('cli-agent-oauth-copy')) {
  document.getElementById('cli-agent-oauth-copy').addEventListener('click', () => {
    if (!cliOauthCmd || !cliOauthCmd.value) return;
    const done = () => {
      if (cliOauthStatus) cliOauthStatus.textContent = 'Copied — paste it into a terminal on this machine.';
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(cliOauthCmd.value).then(done, () => {
        cliOauthCmd.select(); document.execCommand('copy'); done();
      });
    } else {
      cliOauthCmd.select(); document.execCommand('copy'); done();
    }
  });
}

if (document.getElementById('cli-agent-oauth-close')) {
  document.getElementById('cli-agent-oauth-close').addEventListener('click', closeCliOauthModal);
}

// Two-phase loop detection UI: disable dependent inputs when feature is off
function updateTwoPhaseInputsEnabled() {
    const enabled = document.getElementById('setting-loop-two-phase');
    const suspicion = document.getElementById('setting-loop-suspicion-threshold');
    const confirm = document.getElementById('setting-loop-confirm-required');
    const cooldown = document.getElementById('setting-loop-cooldown-feeds');
    if (enabled) {
        const isOn = enabled.checked;
        [suspicion, confirm, cooldown].forEach(el => {
            if (el) el.disabled = !isOn;
        });
    }
}

if (document.getElementById('setting-loop-two-phase')) {
    document.getElementById('setting-loop-two-phase').addEventListener('change', () => {
        updateTwoPhaseInputsEnabled();
        saveSettings();
    });
}

loadSettings();

// ── WebSocket ────────────────────────────────────────────────────────────────

function connect() {
  if (ws && ws.readyState <= 1) return;

  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const url = `${proto}//${location.host}/ws/chat`;
  ws = new WebSocket(url);

  ws.onopen = () => {
    state.connected = true;
    connectionDot.classList.add('connected');
    connectionDot.title = 'Connected';
    statusText.textContent = '';
    if (statusSave) statusSave.textContent = 'Connected';
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    // Backend-authoritative (Batch B): the server is the source of truth for settings and the
    // session name. On connect we no longer push update_config or set_session_name — the initial
    // state frame (pool_settings + settings_revision + session_name) re-hydrates the UI, and only
    // an explicit user rename sends set_session_name (see the session-name input handler).

    // Phase 5: one-time migration from the legacy localStorage blob.
    // Read the old agent-cascade-settings (or qwen-settings) blob and send any keys the
    // server does not already have. The server applies them through the delta pipeline and
    // marks _settings_migrated_v1 so this only happens once.
    if (!localStorage.getItem('_settings_migrated_v1')) {
      const oldRaw = localStorage.getItem('agent-cascade-settings') || localStorage.getItem('qwen-settings');
      if (oldRaw) {
        try {
          const oldBlob = JSON.parse(oldRaw);
          if (Object.keys(oldBlob).length) {
            send({ type: 'migrate_settings_local', settings: oldBlob });
            // Local sentinel so we don't re-send on every reconnect within this release.
            localStorage.setItem('_settings_migrated_v1', '1');
          }
        } catch { /* malformed blob — skip migration */ }
      } else {
        // No old blob — nothing to migrate.
        localStorage.setItem('_settings_migrated_v1', '1');
      }
    }

    // Re-check OAuth auth on connect so the CLI-agents panel shows the current "authenticated ✓"
    // state on load, without the user having to click "Re-check auth" first.
    send({ type: 'cli_agent_oauth_recheck', harness: 'antigravity' });

    // Sessions panel: request stacks list on connect so the panel renders immediately.
    requestSessionPanel();
  };

  ws.onclose = () => {
    state.connected = false;
    clearAutoSecurityTimers();
    connectionDot.classList.remove('connected');
    connectionDot.title = 'Disconnected';
    if (statusSave) statusSave.textContent = 'Disconnected';
    statusText.textContent = 'Disconnected — reconnecting...';
    scheduleReconnect();
  };

  ws.onerror = () => {
    state.connected = false;
    clearAutoSecurityTimers();
    connectionDot.classList.remove('connected');
  };

  ws.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data);
      handleServerMessage(data);
    } catch (err) {
      console.error('[WS] Failed to process server message:', err.message);
    }
  };
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connect();
  }, 2000);
}

function send(obj) {
  if (ws && ws.readyState === 1) {
    ws.send(JSON.stringify(obj));
  }
}

// ── Audio Context ────────────────────────────────────────────────────────────

let audioCtx = null;

function playSound(type) {
  try {
    if (!audioCtx) {
      const AudioContext = window.AudioContext || window.webkitAudioContext;
      if (!AudioContext) return;
      audioCtx = new AudioContext();
    }

    if (audioCtx.state === 'suspended') {
      audioCtx.resume();
    }

    const oscillator = audioCtx.createOscillator();
    const gainNode = audioCtx.createGain();

    oscillator.connect(gainNode);
    gainNode.connect(audioCtx.destination);

    if (type === 'intervention' && settingSoundIntervention && settingSoundIntervention.checked) {
      // Alert sound: two short high pitched beeps
      oscillator.type = 'square';
      oscillator.frequency.setValueAtTime(800, audioCtx.currentTime);
      oscillator.frequency.setValueAtTime(1200, audioCtx.currentTime + 0.1);
      gainNode.gain.setValueAtTime(0.05, audioCtx.currentTime);
      gainNode.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.2);
      oscillator.start(audioCtx.currentTime);
      oscillator.stop(audioCtx.currentTime + 0.2);
    } else if (type === 'completed' && settingSoundCompleted && settingSoundCompleted.checked) {
      // Success sound: low to high
      oscillator.type = 'sine';
      oscillator.frequency.setValueAtTime(440, audioCtx.currentTime);
      oscillator.frequency.exponentialRampToValueAtTime(880, audioCtx.currentTime + 0.15);
      gainNode.gain.setValueAtTime(0.05, audioCtx.currentTime);
      gainNode.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.15);
      oscillator.start(audioCtx.currentTime);
      oscillator.stop(audioCtx.currentTime + 0.15);
    } else if (type === 'notification' && settingSoundNotification && settingSoundNotification.checked) {
      // Subtle notification: soft sine tone, lower volume than intervention
      oscillator.type = 'sine';
      oscillator.frequency.setValueAtTime(660, audioCtx.currentTime);
      gainNode.gain.setValueAtTime(0.03, audioCtx.currentTime);
      gainNode.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.12);
      oscillator.start(audioCtx.currentTime);
      oscillator.stop(audioCtx.currentTime + 0.12);
    }
  } catch (e) {
    console.warn("Could not play sound:", e);
  }
}

// ── Server message handlers ──────────────────────────────────────────────────

/**
 * Retry helper for deferred DOM operations during settings import.
 * Retries conditionFn until it returns true or maxAttempts exhausted, then calls actionFn.
 */
function withRetry(conditionFn, actionFn) {
  let attempts = 0;
  const execute = () => {
    if (conditionFn()) {
      actionFn();
    } else if (attempts < IMPORT_RETRY_MAX_ATTEMPTS) {
      attempts++;
      setTimeout(execute, IMPORT_RETRY_INTERVAL_MS);
    } else {
      showInSystemToastBar('⚠️ Some imported settings could not be applied — UI elements not ready');
    }
  };
  setTimeout(execute, IMPORT_RETRY_INITIAL_DELAY_MS);
}

/**
 * Apply a lightweight `status` heartbeat frame from the server (BUG_0142).
 *
 * The server pushes this frame only when the WebSocket has been quiet for a while
 * (api_server._idle_status_loop). Its job is to repair the `state.generating` latch: the
 * flag normally goes true on a stream_update for an active run, but a frame can now also
 * lower it (`stream_update`/`state`/`done`/`status` all carry a session-level `generating`
 * value). This frame is the safety net for a lost closing `done`: if nothing is active it
 * re-states generating=false so the UI does not stay stuck on "Generating..." until a refresh.
 *
 * Safety rules:
 *  - Per-instance flags from the frame are always applied — they are authoritative and cheap.
 *  - `generating` is only LOWERED, and only when the frame also proves nothing is active
 *    (`generating === false` and no `instances[*].active`). It is never raised here: a
 *    stream_update does that, so a stale heartbeat can never fake or kill a live run.
 */
function applyServerStatus(data) {
  const instances = (data && data.instances && typeof data.instances === 'object')
    ? data.instances
    : null;

  let instanceFlagsChanged = false;
  if (instances) {
    for (const [name, flags] of Object.entries(instances)) {
      const sa = state.subAgents[name];
      if (!sa || !flags) continue;
      if (typeof flags.active === 'boolean' && sa.active !== flags.active) {
        sa.active = flags.active;
        instanceFlagsChanged = true;
      }
      if (flags.agent_state && sa.agent_state !== flags.agent_state) {
        sa.agent_state = flags.agent_state;
        instanceFlagsChanged = true;
      }
      if (typeof flags.is_halted === 'boolean' && sa.is_halted !== flags.is_halted) {
        sa.is_halted = flags.is_halted;
        instanceFlagsChanged = true;
      }
    }
  }

  // Treat "no instance map" as "cannot prove idle" — never heal on incomplete evidence.
  const anyActive = instances ? Object.values(instances).some(f => f && f.active) : true;
  const heal = Boolean(data) && data.generating === false && state.generating && !anyActive;
  if (heal) {
    console.warn('[WS] Server reports idle while the UI still shows generation — '
      + 'clearing stale flag (missed done frame?)');
    state.generating = false;
    renderAndResetThrottle();
    updateControls();
    finalizeGeneration();
    return;
  }
  if (instanceFlagsChanged) {
    renderAndResetThrottle();
    updateControls();
  }
}

/**
 * BUG_0142: shared turn-end finalization. Both the done-frame path (handleServerMessage)
 * and the idle-status recovery path (applyServerStatus) must run the SAME sequence when a
 * run ends, so the two cannot drift apart. Order is load-bearing: updateGenStats early-returns
 * unless state.genStats.active, so it must run BEFORE that flag is cleared.
 */
function finalizeGeneration() {
  const activeMsgs = state.subAgents[getActiveAgentName()]?.messages || [];
  updateGenStats(activeMsgs, true);
  state.genStats.active = false;
  // Invalidate activity preview cache so the next turn computes a fresh preview.
  delete state._lastActivityPreviewKey;
  delete state._lastActivityPreview;
  // Refresh telemetry config comparison after the turn ends.
  fetchTelemetry();
}

/**
 * Render all agents through the standard path, then reset the render-throttle timer so the
 * next stream_update is not throttled behind a full render. The done path already set the
 * timer immediately after renderSubAgents; both call sites must stay paired, so this is
 * shared (BUG_0142) rather than duplicated.
 */
function renderAndResetThrottle() {
  renderSubAgents();
  state.genStats.lastSubAgentRender = performance.now();
  state.genStats.lastSubAgentRenderDuration = 0;
}

function handleServerMessage(data) {
  const wasGenerating = state.generating;
  const prevApprovalsCount = (state.approvals || []).length;

  // Capture root agent state transition for 'done' event sound trigger
  let rootCompleted = false;
  if (data.type === 'done' && data.agent_instances) {
    const rootInstanceName = data.instance_name || getSessionPrimaryInstanceName();
    const rootAgentData = data.agent_instances[rootInstanceName];
    const prevRootState = state.subAgents[rootInstanceName]?.agent_state;
    if (rootAgentData && prevRootState === 'RUNNING' && rootAgentData.agent_state === 'IDLE') {
      rootCompleted = true;
    }
  }

  switch (data.type) {
    case 'state':
    case 'done':
      // Full state update — ALL agents flow through agent_instances, root included

      // When paused mid-stream, preserve the last streamed message for EACH halted agent
      // in case it wasn't committed yet. Collect partials before merging server data.
      const partialContents = {};
      if (state.generating && data.instance_halted) {
        for (const [name, agentData] of Object.entries(state.subAgents)) {
          if (agentData?.is_halted && agentData?.messages?.length > 0) {
            partialContents[name] = String(agentData.messages[agentData.messages.length - 1]?.content || '');
          }
        }
      }

      // BUG_0142: apply the authoritative generating flag BEFORE the (fallible) instance
      // merge below. It must stay after the paused-partial capture above, which needs the
      // PRE-frame value. Hoisting it here means a throw inside the merge/cleanup can no
      // longer strand the flag at `true` forever — ws.onmessage only console.errors the
      // frame, so the UI would otherwise stay on "Generating..." until a page refresh.
      state.generating = data.generating ?? false;

      // Merge ALL agent_instances including root — single source of truth, no legacy fallbacks
      if (data.agent_instances) {
        try {
          for (const [name, sa] of Object.entries(data.agent_instances)) {
            sa._lastHistoryCount = sa.history_count || 0;   // R2: anchor staleness gate on full frames
            state.subAgents[name] = sa;
          }
          // Remove agents that no longer exist on the server (e.g., dismissed agents)
          cleanupStaleSubAgents(data, state);
        } catch (err) {
          // Keep the frame's already-applied scalar state; a bad instance entry must not
          // abort the rest of the handler (generating/controls/render all run below).
          console.error(`[WS] Failed to merge agent_instances from '${data.type}' frame:`, err);
        }
      }
      // Restore partial content for each halted agent if server didn't already include it
      for (const [name, partialContent] of Object.entries(partialContents)) {
        const msgs = state.subAgents[name]?.messages || [];
        const lastServerContent = String(msgs[msgs.length - 1]?.content || '');
        if (!lastServerContent.startsWith(partialContent)) {
          msgs.push({ role: 'assistant', content: partialContent });
        }
      }
      // Normalize active_stack: backend sends tuples [name, depth], extract just name
      state.activeStack = (data.active_stack || []).map(e => Array.isArray(e) ? e[0] : e);
      if (data.agents) {
        const firstLoad = state.agents.length === 0;
        state.agents = data.agents;
        if (firstLoad) state.viewingAgentIndex = state.agentIndex;
        // Defer renderAgentSelect until after syncPoolSettings applies server's disabled_tools on first load.
        // On subsequent loads, render immediately since disabled_tools are already synced.
        if (!firstLoad) {
          renderAgentSelect();
        } else {
          state._firstAgentLoad = true;
        }
      }
      if (data.instance_name) state.rootInstanceName = data.instance_name;
      if (data.session_name && state.sessionName !== data.session_name) { state.sessionName = data.session_name; }
      if (data.agent_index !== undefined) state.agentIndex = data.agent_index;
      // FIX: Use Array.isArray check to update approvals (including empty array to clear all)
      if ('approvals' in data && Array.isArray(data.approvals)) {
        state.approvals = data.approvals;
      }
      renderApprovals(); // Always call to keep bar in sync, even when approvals field is missing

      if (data.total_tokens !== undefined) state.totalTokens = data.total_tokens;
      if (data.total_words !== undefined) state.totalWords = data.total_words;
      if (data.max_tokens !== undefined) state.maxTokens = data.max_tokens;
      if (data.summary !== undefined) state.summary = data.summary;
      if (data.instance_halted !== undefined) { state.instance_halted = data.instance_halted; state._serverHaltConfirmed = true; }
      // Global tool-boundary hold (distinct from per-instance is_halted). Drives the
      // "⏸ Paused" status indicator and the pause/resume button label.
      if (data.paused !== undefined) state.paused = data.paused;

      // Sync auto-security mode from server state (set via --auto_security CLI flag or WS toggle)
      if ('auto-security' in data && autoSecurityToggle) {
        // Debounce: The user clicks the toggle → sends 'set_auto_security' to backend → backend broadcasts new state back.
        // Without debouncing, rapid state messages could overwrite the UI before the user's click registers, causing
        // the toggle to appear to "fight" itself (flipping back and forth). The debounce delays applying the server
        // value until after a quiet period; setting lastServerSyncTime immediately signals the toggle handler to ignore clicks during this window.
        if (state.autoSecuritySyncTimeout) clearTimeout(state.autoSecuritySyncTimeout);
        state.lastServerSyncTime = Date.now();
        state.autoSecuritySyncTimeout = setTimeout(() => {
          const newMode = Boolean(data['auto-security']);
          if (state.autoSecurity !== newMode) {
            state.autoSecurity = newMode;
            autoSecurityToggle.checked = newMode;
          }
        }, THROTTLE.AUTO_SECURITY_SYNC_DEBOUNCE);
      }

      // Telemetry: update panel with session telemetry from server
      if (data.telemetry) {
        updateTelemetryPanel(data.telemetry);
      }

      if (data.api_router) {
        if (!state.api_router) state.api_router = { endpoints: [], agent_priorities: {} };

        // Prevent overwriting local state and stealing focus if the user is actively editing
        const epList = document.getElementById('api-endpoints-list');
        const assignList = document.getElementById('agent-api-assignments');

        const isEditingEndpoints = epList && epList.contains(document.activeElement);
        const isEditingAssignments = assignList && assignList.contains(document.activeElement);

        if (!isEditingEndpoints) {
          state.api_router.endpoints = data.api_router.endpoints || [];
          renderApiEndpoints();
        }

        if (!isEditingAssignments) {
          // Client-side deduplication: normalize agent_priorities to prevent duplicate keys
          // from case mismatches between frontend (PascalCase) and backend (lowercase)
          const rawPriorities = data.api_router.agent_priorities || {};
          const normalizedPriorities = {};
          const seenLower = new Set();

          for (const [key, value] of Object.entries(rawPriorities)) {
            if (!key) continue;
            const keyLower = key.toLowerCase();
            const incoming = Array.isArray(value) ? value : [];
            if (!seenLower.has(keyLower)) {
              // Store under the LOWERCASE key so lowercase lookups resolve. The render
              // path builds type via agent_type.toLowerCase() and reads block.dataset.type
              // (both lowercase), but the server can store PascalCase keys (e.g. 'Generalist').
              // Copying via slice() keeps this from aliasing the incoming WS payload.
              normalizedPriorities[keyLower] = incoming.slice();
              seenLower.add(keyLower);
            } else {
              // Case-collision (e.g. 'Generalist' + 'generalist'): merge value arrays,
              // dedup-preserving, so no endpoint assignment is lost.
              const merged = normalizedPriorities[keyLower];
              for (const eid of incoming) {
                if (!merged.includes(eid)) merged.push(eid);
              }
            }
          }

          // Only update if we actually removed duplicates
          if (Object.keys(normalizedPriorities).length !== Object.keys(rawPriorities).length) {
            console.log('[WebSocket] Normalized agent_priorities:',
              Object.keys(rawPriorities).length, '→',
              Object.keys(normalizedPriorities).length, 'keys');
          }

          state.api_router.agent_priorities = normalizedPriorities;
          renderAgentApiAssignments();
        }
      }

      // Backend-authoritative (Batch B): the state frame's pool_settings is the source of truth.
      // Store it as pendingSettings (and track the revision) so the UI can re-hydrate and
      // diff deltas against it; a reconnect after a settings_conflict re-delivers a fresh snapshot.
      if (data.pool_settings) {
        pendingSettings = Object.assign({}, data.pool_settings);
        serverSettingsSnapshot = data.pool_settings;
        if (typeof data.settings_revision === 'number') settingsRevision = data.settings_revision;
        if (typeof data.endpoints_revision === 'number') endpointsRevision = data.endpoints_revision;
      }
      // Sync pool settings from server state to UI elements (unconditional — server wins).
      syncPoolSettings(data.pool_settings);

      // After syncing pool settings, render agent select if this was the first load
      // (so server's disabled_tools are applied before initializing UI)
      if (state._firstAgentLoad) {
        state._firstAgentLoad = false;
        renderAgentSelect();
      }

      if (data.current_model && statusModel) {
        statusModel.textContent = data.current_model;
      }

      if (data.default_workspace && defaultWorkspace) {
        // Server is authoritative for default workspace (Batch B) — always hydrate from server.
        defaultWorkspace.textContent = data.default_workspace;
        defaultWorkspace.title = data.default_workspace;
        defaultWorkspace.style.color = '';
      }

      // FIX B (turn-end full-rebuild): only invalidate panel caches on genuine 'state'
      // frames (initial load / explicit full-state reset). A routine turn-end 'done' frame
      // carries a snapshot already rendered incrementally by the preceding commit frame, so
      // stamping the 999999999 sentinel here forced a full innerHTML='' rebuild of every
      // visible panel on each sub-agent turn end (expensive for reasoning-heavy turns).
      // Resync/recovery uses force_full stream_update frames (unaffected); the skip-gate
      // (contentKey) + incremental-append path still handle any residual change.
      if (data.type === 'state') {
        invalidateAllPanelCaches();
      }

      // Render all agents through the same path — no root/sub distinction.
      // BUG_0142: render + throttle-reset are always paired; shared with the idle-status
      // recovery path via renderAndResetThrottle() so the two cannot drift.
      renderAndResetThrottle();

      // Ensure API endpoints and assignments are rendered after full state update.
      // Only re-render here if api_router wasn't in this message (already handled above).
      // This covers the case where api_router arrived in a prior message but agents arrived later.
      if (!data.api_router) {
        renderApiEndpoints();
        renderAgentApiAssignments();
      }
      updateControls();

      // Update stats if generating — pass active agent messages
      if (state.generating) {
        const activeMsgs = state.subAgents[getActiveAgentName()]?.messages || [];
        updateGenStats(activeMsgs);
      } else if (wasGenerating) {
        // BUG_0142: shared turn-end finalization (also used by the idle-status recovery
        // path) — kept in one place so the two paths cannot drift.
        finalizeGeneration();
      }


      break;

    case 'stream_update': {
      const activeName = getActiveAgentName();
      // Only block stream updates when the ACTIVE agent itself is halted.
      // BUG_0482: a halted active agent must STILL be able to observe is_halted=false.
      // Dropping the entire frame here latches the client on is_halted=true forever:
      // the quick-job resume frame and the request_state force_full both arrive while
      // still halted and are discarded, so only a full page refresh (fresh `state`
      // frame, wholesale subAgents replace) recovers. Sync the cheap metadata-only
      // fields (mirrors the stale-frame metadata sync at ~2835) so one frame can heal
      // is_halted/active/agent_state; the expensive MESSAGE-ARRAY merge stays gated —
      // we break right after the metadata sync, so the original reason for the break
      // (do not splice/truncate while halted) is preserved.
      if (state.subAgents[activeName]?.is_halted) {
        // Scalar flags drive repaints: copy all of them and repaint ONLY when one
        // actually flips (e.g. is_halted true->false). queued_messages is copied too but
        // it is a FRESH array on every stream_update, so it must never set the repaint
        // flag (otherwise we'd repaint on every halted frame, like the pre-fix behavior).
        const haltedScalarFields = ['active', 'is_halted', 'agent_state', 'agent_class',
                                    'has_queued_messages', 'is_waiting'];
        let haltedFlagsChanged = false;
        if (data.agent_instances) {
          for (const [name, sa] of Object.entries(data.agent_instances)) {
            const existing = state.subAgents[name];
            if (!existing) continue;
            for (const f of haltedScalarFields) {
              if (sa[f] !== undefined && existing[f] !== sa[f]) {
                existing[f] = sa[f];
                haltedFlagsChanged = true;
              }
            }
            // Keep the array current without triggering a repaint (identity always differs).
            if (sa.queued_messages !== undefined) {
              existing.queued_messages = sa.queued_messages;
            }
          }
        }
        // Repaint only when a flag actually flipped, so the halt banner/dot clears
        // without waiting for the first non-halted frame to arrive.
        if (haltedFlagsChanged) {
          renderAndResetThrottle();
          updateControls();
        }
        break;
      }

      let completionDetected = false;

      const oldStackStr = (state.activeStack || []).join(',');
      // Track changes to decide render urgency:
      //   subAgentNewVisibleMessage — a new bubble was added to a VISIBLE panel (force immediate render).
      //     All agents (including root) contribute via the unified agent_instances loop.

      let subAgentNewVisibleMessage = false;
      // D1: true when the LAST message of the VISIBLE agent grew in this frame. Drives a
      // dedicated smooth render cadence (RENDER_STREAM_SMOOTH_MS) so on-screen streaming content
      // paints at a predictable ~100ms rhythm instead of the coarse adaptive throttle.
      let visibleContentGrowing = false;

            // All agents (including root) flow through agent_instances — no special root path
      if (data.agent_instances) {
        for (const [name, sa] of Object.entries(data.agent_instances)) {
          const existing = state.subAgents[name];
          const prevMsgCount = existing ? existing.messages.length : 0;
          const wasActive = existing ? Boolean(existing.active) : false;
          const isNowActive = Boolean(sa.active);

          // D1: capture the pre-frame length of the VISIBLE agent's last message so we can tell
          // whether it grew in this frame (drives the smooth render cadence). Only the visible
          // agent matters — hidden panels stay on the coarse adaptive throttle.
          let prevLastMsgLen = 0;
          if (state.activeSubTab === 'sub-' + name && existing && existing.messages.length > 0) {
            const _prevLast = existing.messages[existing.messages.length - 1];
            prevLastMsgLen = (_prevLast.content || '').length + (_prevLast.reasoning_content || '').length;
          }

                         // Completion detected when agent goes inactive AND is not on the active execution stack
                         // This prevents premature completion during race conditions or tool handoffs
                         if (wasActive && !isNowActive && state.activeStack.indexOf(name) === -1) {
            completionDetected = true;
          }

          if (sa.is_partial) {
            if (existing && existing.messages) {
              const hCount = sa.history_count || 0;

               // If we're in resync-pending state (a delta splice was skipped), skip this agent.
               // Delta splices are unsafe until a force_full snapshot re-establishes the baseline.
               // Full frames (non-partial) replace the entire object below, clearing _needsResync.
                if (existing._needsResync) {
                  // Widen the gate: also let FULL-SNAPSHOT partial frames through. A frame is a
                  // full snapshot when startIdx <= 0 (its messages array starts at index 0 = complete
                  // history, not a tail). During active streaming even force_full recovery frames are
                  // still is_partial=True (force_full only disables the tail cut, not the partial flag),
                  // so gating on "non-partial" alone would freeze the panel for the whole turn after a
                  // single dropped frame. A full snapshot safely replaces the entire list (no prefix
                  // truncation risk), so it's safe to clear the gate and splice below. True tail frames
                  // (startIdx > 0) remain gated — they must still wait for a real baseline resync.
                  const _resyncStartIdx = hCount - sa.messages.length;
                  if (_resyncStartIdx > 0) {
                    continue; // skip true tail deltas until a full snapshot / force_full arrives
                  }
                  existing._needsResync = false; // full snapshot re-establishes the baseline
                  existing._resyncRequestedAt = null; // clear resync timer
                }
               // Skip stale updates that would truncate newer messages.
               // Use strict < so that updates with the same history_count are still processed —
               // during content streaming, history_count stays constant while message content grows.
               if (hCount < (existing._lastHistoryCount || 0)) {
                 // Stale: only sync metadata fields explicitly, don't touch message array.
                 const metaFields = ['active', 'is_halted', 'agent_class', 'has_queued_messages', 'queued_messages', 'is_waiting'];
                 for (const f of metaFields) {
                   if (sa[f] !== undefined) existing[f] = sa[f];
                 }
                 // Anchor is NOT updated here — hCount < _lastHistoryCount in this branch,
                 // so updating would downgrade it. The anchor only moves forward on newer frames.
              } else {
                const startIdx = hCount - sa.messages.length;
                if (startIdx >= 0) {
                // Avoid holes: replace entirely if server is ahead, otherwise splice in
                  if (startIdx > existing.messages.length) {
                    // Server is ahead — we missed frames. Don't truncate our prefix.
                    // Wait for next force_full to resync. Mark so we skip delta splices.
                    existing._needsResync = true;
                    _maybeRequestState(name, existing);
                    continue;
                  } else {
                    // Verify splice point using backend-provided absolute index
                    if (sa.messages.length > 0 && sa.messages[0].index !== undefined) {
                      if (sa.messages[0].index !== startIdx) {
                        console.error(`[stream] Index mismatch at ${startIdx}, got ${sa.messages[0].index} — resync`);
                        existing._needsResync = true;
                        _maybeRequestState(name, existing);
                        continue;
                      }
                    }
                    existing.messages.length = startIdx;
                    existing.messages.push(...sa.messages);
                  }
                } else {
                // Server rolled back (fewer messages than client). Replace entirely.
                  existing.messages = [...sa.messages];
                }
                // Sync other metadata fields — but NOT messages (we just merged those above).
                // Object.assign would overwrite our merged array with the partial sa.messages.
                const saCopy = { ...sa };
                delete saCopy.messages;
                Object.assign(existing, saCopy);
                // Defensive fallback: existing.messages is always set by the merge above,
                // but guard against malformed server data where Object.assign overwrites it.
                existing.messages = existing.messages || sa.messages || [];
                existing._lastHistoryCount = hCount;
                // NOTE: Do NOT delete is_partial here — it indicates the last message is still streaming.
                // It gets correctly set by Object.assign(existing, saCopy) above from the server's is_partial field.
              }
            } else {
              // Fallback: if we don't have existing state, we can't merge partials.
              // R1 guard: a delta frame (startIdx > 0) adopted here would become the ENTIRE
              // message list and lose the prefix. The connect-time `state` frame is sent first
              // so this shouldn't happen — but drop such frames anyway.
              // Self-heal: full frames arrive every ~60s, or immediately via request_state
              // if the frontend detects a stuck resync (>5s). Tab switches also trigger request_state.
              const startIdx = (sa.history_count || 0) - (sa.messages?.length || 0);
              if (startIdx > 0) {
                console.error(`[WS] ${name}: delta without prefix (startIdx=${startIdx}) — protocol violation, dropping frame`);
                // A (re)attached client has no baseline for this agent, so it can't
                // splice the delta. Request a full snapshot now (rate-limited to 5s)
                // so the panel resyncs in ~1 round-trip instead of waiting up to ~60s
                // for the periodic force_full.
                const _now = Date.now();
                if (!_noBaselineResyncAt[name] || _now - _noBaselineResyncAt[name] > 5000) {
                  _noBaselineResyncAt[name] = _now;
                  _sendRequestState(name);
                }
              } else {
                state.subAgents[name] = sa;
                sa._lastHistoryCount = sa.history_count || 0;
                delete _noBaselineResyncAt[name]; // baseline established — stop tracking
              }
            }
          } else {
          // Non-partial: replace entire agent state. Read from the updated state,
          // NOT from `existing` which still points to the OLD object after replacement.
            state.subAgents[name] = { ...sa, _lastHistoryCount: sa.history_count || 0 };
          }

          // Detect changes to decide render urgency:
          //   - New messages (message count grew or brand new agent) → force immediate render if visible
          //   - Any state change (including streaming content growth with same message count) → use flat ~200ms throttle
          const newMsgCount = state.subAgents[name]?.messages?.length ?? (sa.messages ? sa.messages.length : 0);
          const hasNewMessage = newMsgCount > prevMsgCount || !prevMsgCount;

          if (hasNewMessage) {
            // Only force-render new bubbles for panels that are actually visible —
            // avoid wasting DOM work on hidden panels.
            if (state.activeSubTab === 'sub-' + name) {
              subAgentNewVisibleMessage = true;
            }
          }

          // D1: the visible agent's last message grew in this frame → request a smooth-cadence render.
          if (state.activeSubTab === 'sub-' + name && !hasNewMessage) {
            const _msgs = state.subAgents[name]?.messages;
            const _curLast = _msgs && _msgs.length > 0 ? _msgs[_msgs.length - 1] : null;
            if (_curLast) {
              const curLastMsgLen = (_curLast.content || '').length + (_curLast.reasoning_content || '').length;
              if (curLastMsgLen > prevLastMsgLen) visibleContentGrowing = true;
            }
          }
      }
      // Remove agents that no longer exist on the server (e.g., dismissed agents)
      cleanupStaleSubAgents(data, state);
      }  // end if (data.agent_instances)

      // Feed activity bar — happens on EVERY stream_update tick, before throttling
      const activeInstance = ActivityBar.getFilterInstance();
      const instanceData = state.subAgents[activeInstance];
      if (instanceData && instanceData.messages && instanceData.messages.length > 0) {
        const lastMsg = instanceData.messages[instanceData.messages.length - 1];
        ActivityBar.pushImmediate(activeInstance, getActivityPreview(lastMsg), instanceData.is_waiting ?? false, instanceData.total_tokens ?? 0);
      } else {
        ActivityBar.pushImmediate(activeInstance, '', instanceData?.is_waiting ?? false, instanceData?.total_tokens ?? 0);
      }

      // Normalize active_stack: backend sends tuples [name, depth], extract just name
      if (data.active_stack) state.activeStack = data.active_stack.map(e => Array.isArray(e) ? e[0] : e);
      // Reset throttle state if generation just started (was idle before this tick).
      // Server can initiate generation via stream_update without calling resetGenStats().
      if (!state.generating) {
        // Invalidate ALL panel caches to force re-render on fresh generation
        invalidateAllPanelCaches();
        // Reset throttle timers so first render happens immediately, not delayed by 250ms+
        state.genStats.lastSubAgentRender = 0;
        state.genStats.lastSubAgentRenderDuration = 0;
      }
      // Respect the server-reported generating state. The stream_update frame now carries
      // 'generating' = bool(instance.is_running), so a snapshot of a stopped/idle instance
      // (request_state on a blank tab click, periodic force_full) lowers the latch instead
      // of re-locking it. `?? true` preserves backward-compat for legacy frames that omit
      // the field, and for real streaming (instance RUNNING → true → stays latched).
      state.generating = data.generating ?? true;
      const newStackStr = (state.activeStack || []).join(',');
      const stackChanged = oldStackStr !== newStackStr;

      // Sync pool settings from server state to UI elements. Keep the authoritative snapshot
      // + revisions in sync from the stream_update payload too (MINOR-8c: avoid drift between
      // the state-frame and stream_update paths).
      if (data.pool_settings) {
        pendingSettings = Object.assign({}, data.pool_settings);
        serverSettingsSnapshot = data.pool_settings;
        if (typeof data.settings_revision === 'number') settingsRevision = data.settings_revision;
        if (typeof data.endpoints_revision === 'number') endpointsRevision = data.endpoints_revision;
      }
      syncPoolSettings(data.pool_settings);

      // Update scalar stats (always lightweight — no DOM work)
      if (data.total_tokens !== undefined) state.totalTokens = data.total_tokens;
      if (data.total_words !== undefined) state.totalWords = data.total_words;
      if (data.max_tokens !== undefined) state.maxTokens = data.max_tokens;
      // Global tool-boundary hold — the backend sends `paused` on every stream_update, so keep
      // state.paused fresh here too (not just in the full-state handler). Drives the pause/resume
      // button label and "⏸ Paused" status without waiting for the next full-state refresh.
      if (data.paused !== undefined) state.paused = data.paused;
      if (data.current_model && statusModel) statusModel.textContent = data.current_model;
      const telemNow = performance.now();
      if (data.telemetry) {
        state.pendingTelemetry = data.telemetry;
        if (telemNow - state.genStats.lastTelemetryUpdate > THROTTLE.TELEMETRY_MS) {
          updateTelemetryPanel(data.telemetry);
          state.genStats.lastTelemetryUpdate = telemNow;
        }
      }

      // NOTE: the periodic full-tables re-fetch (Config Fingerprint A/B + Agent Class
      // Usage) is driven by a module-level 30s setInterval (see startTelemetryPoll below),
      // independent of WS frame arrival — so it keeps ticking even while a long tool call
      // blocks the engine and no stream_update frames flow.

             const now = performance.now();

      // Approvals require immediate rendering (user must see these promptly)
      // FIX: Use Array.isArray check to update approvals (including empty array to clear all)
      if ('approvals' in data && Array.isArray(data.approvals)) {
        state.approvals = data.approvals;
      }
      renderApprovals(); // Always call to ensure bar stays in sync with current state

      // Throttle control updates to ~1Hz during streaming; always update when generating state changes.
      // Uses wasGenerating captured at function scope (line 770), before state.generating was updated above.
      if (wasGenerating !== state.generating || now - state.genStats.lastControlsUpdate > THROTTLE.CONTROLS_MS) {
        updateControls();
        state.genStats.lastControlsUpdate = now;
      }

      // Throttle sub-agent rendering during streaming to reduce markdown re-parsing load.
      if (!state.genStats.lastSubAgentRender) state.genStats.lastSubAgentRender = 0;
      const isSubAgentActive = state.activeStack && state.activeStack.length > 0;
      // Adaptive: if last render took long, increase throttle to avoid stacking renders.
      const lastRenderDur = Math.max(0, state.genStats.lastSubAgentRenderDuration || 0);
      const subThrottleContent = Math.min(THROTTLE.RENDER_ROOT_MAX_MS, THROTTLE.RENDER_BASE_MS + Math.round(lastRenderDur * 0.5));

      // Force render on: completion detected, stack change, new visible message bubble,
      // or when the rendering throttle interval has elapsed. Content streaming within an existing
      // bubble is governed by subThrottleContent to prevent DOM/markdown parsing overload — EXCEPT
      // for VISIBLE growing content, which uses a dedicated smooth cadence (RENDER_STREAM_SMOOTH_MS)
      // so on-screen streaming paints at a predictable ~100ms rhythm (the "periodic refresh" the
      // user perceives). Hidden agents and non-growing frames keep the coarse adaptive throttle.
      // Adaptive: use measured render duration to avoid re-triggering a slow render at the fixed 100ms cadence,
      // capped at RENDER_STREAM_MAX_MS so the visible refresh never stalls past the repo's render-throttle ceiling.
      // BUG_0577: presentation-only pref (class D). Default ON — reads the live checkbox,
      // missing element defaults to ON (same pattern as settingAutoTabFocus).
      const streamingEnabled = !settingMessageStreaming || settingMessageStreaming.checked;
      const smoothCadence = Math.min(THROTTLE.RENDER_STREAM_MAX_MS, Math.max(THROTTLE.RENDER_STREAM_SMOOTH_MS, state.genStats.lastSubAgentRenderDuration || 0));
      const renderThrottle = visibleContentGrowing ? smoothCadence : subThrottleContent;
      const shouldRender = completionDetected ||
                           stackChanged ||
                           subAgentNewVisibleMessage ||
                           (streamingEnabled && (now - state.genStats.lastSubAgentRender > renderThrottle));
      if (shouldRender) {
              // Measure render duration for adaptive throttling; reset timer AFTER to avoid stacking
              const renderStart = now;

        // Check if Auto Agent Tab Focus is enabled (default: true if setting not found or checked)
        const autoTabFocusEnabled = !settingAutoTabFocus || settingAutoTabFocus.checked;

        // Only call renderSubAgents if we're NOT about to call switchMainTab,
        // since switchMainTab calls renderSubAgents internally at the end.
        // This avoids redundant rendering when stackChanged triggers a tab switch.
        const willSwitchTab = autoTabFocusEnabled && stackChanged && (
          (state.activeStack.length > 0 && state.subAgents?.[state.activeStack[state.activeStack.length - 1]] &&
           state.activeSubTab !== 'sub-' + state.activeStack[state.activeStack.length - 1]) ||
          (state.activeStack.length === 0 && state.activeSubTab !== getAgentTabId(getSessionPrimaryInstanceName()))
        );

        if (!willSwitchTab) {
          renderSubAgents();
          // Reset timer to ACTUAL post-render time so elapsed calculation includes render duration.
          // Using `now` (pre-render capture at line 1327) made the effective throttle window shorter than intended,
          // causing renders to stack during heavy markdown parsing and skip during tool pauses.
          const tEnd = performance.now();
          state.genStats.lastSubAgentRender = tEnd;
          state.genStats.lastSubAgentRenderDuration = tEnd - renderStart;
        } else {
          // switchMainTab will call renderSubAgents internally, but we still need to reset the throttle timer.
          // Set a sentinel so that after switchMainTab's internal renderSubAgents() completes,
          // the next stream_update tick won't immediately re-render (the tab just switched).
          state.genStats.lastSubAgentRender = performance.now();
          state.genStats.lastSubAgentRenderDuration = 0;
        }

        // Auto-switch tabs only when enabled and stack changed
        if (autoTabFocusEnabled && stackChanged) {
            if (state.activeStack.length > 0) {
              const topAgent = state.activeStack[state.activeStack.length - 1];
              // Only auto-switch if the sub-agent panel has actually been created
              if (state.subAgents && state.subAgents[topAgent] && state.activeSubTab !== 'sub-' + topAgent) {
                switchMainTab('sub-' + topAgent);
              }
            } else {
              // Auto-switch back to session primary agent when stack empties (if user isn't already on it)
              const primaryTab = getAgentTabId(getSessionPrimaryInstanceName());
              if (state.activeSubTab !== primaryTab) {
                switchMainTab(primaryTab);
              }
            }
          }
      }

      // Throttle gen stats to ~2Hz instead of ~6.5Hz. The token/sec display is
      // approximate anyway, so updating twice per second is visually indistinguishable
      // from the original frequency.
      if (!state.genStats.lastGenStatsUpdate) state.genStats.lastGenStatsUpdate = 0;
      if (now - state.genStats.lastGenStatsUpdate > THROTTLE.GEN_STATS_MS) {
        const activeMsgs = state.subAgents[getActiveAgentName()]?.messages || [];
        updateGenStats(activeMsgs);
        state.genStats.lastGenStatsUpdate = now;
      }
    }
    break;

    case 'status':
      // BUG_0142: authoritative quiet-period heartbeat (see applyServerStatus).
      applyServerStatus(data);
      break;

    case 'settings_applied': {
      // settings_applied arrives on every tab (broadcast_fn, not a per-client send): advance
      // the revision, clear the applied keys from the pending queue, and revert ONLY the
      // per-key rejected controls (inline status, no modal).
      if (typeof data.revision === 'number') settingsRevision = data.revision;
      if (Array.isArray(data.applied)) for (const k of data.applied) delete _pendingSettingChanges[k];
      if (data.rejected && typeof data.rejected === 'object') {
        for (const k of Object.keys(data.rejected)) {
          // Roll the optimistic diff baseline back to the authoritative value; otherwise
          // pendingSettings keeps the rejected value and every later diff is computed against
          // a phantom state (queueSettingChange would then treat a real change as a no-op).
          if (pendingSettings && serverSettingsSnapshot) pendingSettings[k] = serverSettingsSnapshot[k];
          delete _pendingSettingChanges[k];
          revertControl(k);
        }
      }
      break;
    }

    case 'settings_changed': {
      // Broadcast to all clients after any tab's update_settings: merge the changed keys into the
      // local snapshot and re-hydrate the affected controls (server value wins across tabs).
      if (typeof data.revision === 'number') settingsRevision = data.revision;
      if (data.changes && typeof data.changes === 'object' && Object.keys(data.changes).length) {
        if (serverSettingsSnapshot) Object.assign(serverSettingsSnapshot, data.changes);
        if (!pendingSettings) pendingSettings = {};
        Object.assign(pendingSettings, data.changes);
        syncPoolSettings(pendingSettings);
      }
      break;
    }

    case 'approvals':
    // FIX: Use Array.isArray check to update approvals (including empty array to clear all)
    if ('approvals' in data && Array.isArray(data.approvals)) {
        state.approvals = data.approvals;
      }
      renderApprovals();
      break;

    case 'security_response': {
      const { request_id, response, verdict, reason } = data;

      // Check if this approval still exists in state.approvals. If not, it was already
      // processed/approved (e.g., user toggled Auto-Security off during processing and
      // manually approved). Skip storing stale security response data.
      const approvalStillExists = state.approvals.some(a => a.request_id === request_id);
      if (!approvalStillExists) {
          state.activeSecurityChecks.delete(request_id);
          // Remove any leftover card for this request_id from the DOM to prevent re-rendering
          const staleCard = document.querySelector(`.approval-card[data-request-id="${request_id}"]`);
          if (staleCard) staleCard.remove();
          break;
      }

      state.activeSecurityChecks.delete(request_id);
      state.securityResponses[request_id] = { response, verdict, reason };

      // QoL: Auto-fill rejection field if security advisor said NO or timed out
      // (rendered via renderApprovals() triggered by state change broadcast)
      if (verdict === 'NO' || verdict === 'TIMEOUT') {
          const card = document.querySelector(`.approval-card[data-request-id="${request_id}"]`);
          if (card) {
              const rejectBtn = card.querySelector('.btn-danger');
              if (rejectBtn && !card.querySelector('.reject-input-area')) {
                  showRejectInput(request_id, rejectBtn);
              }
              const input = card.querySelector('.reject-reason-input');
              if (input) {
                  input.value = verdict === 'NO' && reason
                      ? reason
                      : 'Security advisor timed out after 180s. Please resubmit with clearer justification.';
              }
          }
      } else if (verdict === 'YES') {
          // For YES verdicts, trigger UI update to display security response box
          renderApprovals();
      }
      break;
    }

    case 'kv_state_result': {
      // Manual KV save/load outcome — statusText is recomputed on every state frame
      // (app.js:5013) so transient results go to the persistent toast bar instead.
      kvOpInFlight = false;
      if (saveKvBtn) { saveKvBtn.disabled = false; if (saveKvBtn.textContent.startsWith('⏳')) saveKvBtn.textContent = saveKvBtn.dataset.kvLabel; }
      if (loadKvBtn) { loadKvBtn.disabled = false; if (loadKvBtn.textContent.startsWith('⏳')) loadKvBtn.textContent = loadKvBtn.dataset.kvLabel; }
      if (data.status === 'ok') {
        showInSystemToastBar(`✅ ${data.message} (${data.instance_name})`);
      } else {
        showInSystemToastBar(`⚠️ KV ${data.action}: ${data.message}`);
      }
      break;
    }

    case 'park_session_result':
    case 'resume_session_result': {
      // BUG_0461 durable park / in-process resume outcome. The two buttons share one
      // in-flight guard; restore whichever shows ⏳ and re-enable both. Render BOTH ok
      // and failed (${data.action}: ${data.message}) so a rejected op is never a
      // silently dead button. Backend broadcasts fresh state + stacks on success.
      parkOpInFlight = false;
      for (const b of [parkBtn, resumeBtn]) {
        if (b && b.textContent.startsWith('⏳')) b.textContent = b.dataset.parkLabel;
        if (b) b.disabled = false;
      }
      if (data.status === 'ok') {
        showInSystemToastBar(`✅ ${data.action}: ${data.message}`);
      } else {
        showInSystemToastBar(`⚠️ ${data.action}: ${data.message} (${data.reason || 'failed'})`);
      }
      break;
    }

    case 'cli_agent_oauth_manual_cmd': {
      cliOauthHarness = data.harness || 'antigravity';
      openCliOauthModal(data.command);
      break;
    }

    case 'cli_agent_oauth_status': {
      const statusHarness = data.harness || 'antigravity';
      setCliAgentAuthState(statusHarness, !!data.authenticated);
      // Reflect the result inside the login dialog only when it is open (tab-open recheck has no dialog).
      if (cliOauthStatus && cliOauthModal && cliOauthModal.style.display !== 'none') {
        cliOauthStatus.textContent = data.authenticated
          ? '✅ Authenticated — you can close this dialog.'
          : '⚠️ Not authenticated yet. Finish the login in the terminal, then Re-check auth.';
      }
      break;
    }

    case 'cli_agent_oauth_failed': {
      const oauthHarness = data.harness || 'antigravity';
      const oauthReason = data.reason || 'login unavailable';
      showInSystemToastBar(`⚠️ ${oauthHarness} login: ${oauthReason}`);
      if (cliOauthStatus) cliOauthStatus.textContent = '⚠️ ' + oauthReason;
      break;
    }

    // ── Sessions / stack-swap (BUG_0345) ────────────────────────────────────
    case 'stacks_result': {
      state.sessionBusy = false;
      if (data.enabled !== undefined) {
        state.stackSwapEnabled = !!data.enabled;
      }
      if (data.stacks !== undefined) {
        state.sessions = data;
        renderSessionPanel();
        // BUG_0643: reload telemetry when the active session (stack) changed — the
        // backend collector is already re-keyed to the active stack's file, so a
        // re-fetch returns the open session's numbers (not the previous one's).
        const newActiveId = data.active_stack_id;
        if (newActiveId !== state._lastActiveStackId) {
          state._lastActiveStackId = newActiveId;
          fetchTelemetry();
        }
      }
      if (data.status === 'failed') {
        showInSystemToastBar(`⚠️ Sessions: ${data.message || data.reason || 'operation failed'}`);
        requestSessionPanel();
      } else if (data.status === 'ok' && data.stacks === undefined) {
        // Successful mutation (delete/snapshot) — refresh the panel
        requestSessionPanel();
      }
      break;
    }

    case 'ghost_message': {
      // Ephemeral reply to a UI command (/help, /models). Pushed into the browser-only
      // state.ghostMessages store (never state.subAgents, which state/done frames replace
      // wholesale), so it survives normal streaming and vanishes on page reload. Painted
      // as a faded bubble by paintGhostMessages via renderSubAgents -> renderSubAgentPanel.
      const name = data.instance_name || state.rootInstanceName;
      if (name && typeof data.message === 'string') {
        (state.ghostMessages[name] || (state.ghostMessages[name] = [])).push({
          content: data.message,
          ts: Date.now() / 1000,
        });
        renderSubAgents();
      }
      break;
    }

    case 'warning': {
      if (typeof data.message === 'string' && data.message.includes('stack swap disabled')) {
        state.stackSwapEnabled = false;
        renderSessionPanel();
      }
      showInSystemToastBar(`⚠️ ${data.message || 'Warning'}`);
      break;
    }

    case 'error':
      state.generating = false;
      showInSystemToastBar(`⚠️ Error: ${data.message}`);
      delete state._lastActivityPreviewKey;
      delete state._lastActivityPreview;
      updateControls();
      break;

    case 'delete_result': {
      // BUG_0496: a delete that could not fully apply (mid-generation, not found on disk,
      // or out-of-range) arrives here. Surface it loudly so a bubble reappearing is
      // explained instead of reading as a silent no-op.
      if (data.refused) {
        showInSystemToastBar(`⚠️ Could not delete ${data.refused} message(s): ${data.reason || 'not deletable here'}`);
      }
      break;
    }

    case 'edit_result': {
      // BUG_0501: an edit that could not be persisted (in-flight / not found on disk) arrives
      // here. Surface it so a bubble reverting is explained instead of reading as a silent
      // no-op. A successful edit is already reflected by the state broadcast, so toast only on failure.
      if (data.applied === false) {
        showInSystemToastBar(`⚠️ Could not edit message: ${data.reason || 'not found on disk'}`);
      }
      break;
    }

    case 'export_settings': {
      if (data.settings) {
        const blob = new Blob([JSON.stringify(data.settings, null, 2)], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        const timestamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
        a.download = `agent-cascade-settings-${timestamp}.json`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
      } else {
        showInSystemToastBar('⚠️ Export returned no settings data');
      }
      break;
    }

    case 'import_settings': {
      if (data.status === 'success') {
        showInSystemToastBar(`✅ Settings imported successfully (${data.applied_keys?.length || 0} keys applied)`);

        // Remove only pool settings from localStorage so syncPoolSettings will apply server values.
        // Server is authoritative (Batch B) — no localStorage cleanup needed for pool settings.
        // The server-side import handler applies the new values and broadcasts the update.

        // Apply imported settings directly to UI controls (no need to wait for state message).
        if (data.settings) {
          for (const { id, prop, key, transform } of POOL_SETTINGS_MAP) {
            const el = $(id);
            if (el && data.settings[key] !== undefined) {
              el[prop] = transform ? transform(data.settings[key]) : data.settings[key];
            }
          }
          // Keep the in-memory authoritative baseline consistent with the imported values
          // (mirrors the settings_changed handler) so later per-key deltas / reverts compute
          // against the post-import state, not the pre-import snapshot.
          if (serverSettingsSnapshot) Object.assign(serverSettingsSnapshot, data.settings);
          if (!pendingSettings) pendingSettings = {};
          Object.assign(pendingSettings, data.settings);
          // The generic loop above wrote the concrete effort_level into the select; if the
          // imported settings have auto-effort ON, show the "auto" option instead.
          syncEffortSelectMode(data.settings);
          renderEffortInfo(data.settings);

           // Apply imported disabled_tools to agentDisabledTools and re-render checkboxes.
           if (data.settings.disabled_tools && typeof agentDisabledTools !== 'undefined') {
             Object.assign(agentDisabledTools, data.settings.disabled_tools);

            withRetry(
              () => settingToolsList && settingAgentSelect,
              () => renderToolsForSelectedAgent()
            );
          }

          // Apply imported auto_security to toggle UI immediately (with retry if DOM not ready)
          if (data.settings && data.settings.auto_security !== undefined) {
            withRetry(
              () => autoSecurityToggle,
              () => {
                const newMode = Boolean(data.settings.auto_security);
                state.autoSecurity = newMode;
                autoSecurityToggle.checked = newMode;
                // Server is authoritative for auto-security (Batch B) — no localStorage write.
              }
            );
          }
        }
      } else {
        showInSystemToastBar(`⚠️ Import failed: ${data.message || 'Unknown error'}`);
      }
      break;
    }

    case 'agent_message_to_user': {
      const { sender, message, timestamp } = data;
      if (!sender || !message) break;

      // Add to persisted store
      const newMsg = {
        id: crypto.randomUUID(),
        sender: sender,
        message: message,
        timestamp: timestamp || Date.now() / 1000,
        read: false
      };
      addAgentMessage(newMsg);

      // If user is currently viewing the Agent Messages tab, render immediately and mark as read
      if (state.activeSubTab === 'sub-agent-messages') {
        appendAgentMessageToVisible(newMsg);
        markAllMessagesRead();
      } else {
        // Update unread badge and play notification sound (with cooldown, if not viewing the tab)
        updateAgentMessagesBadge();
        const now = Date.now();
        if (now - lastNotificationSoundTime > NOTIFICATION_COOLDOWN_MS) {
          lastNotificationSoundTime = now;
          playSound('notification');
        }
      }

      break;
    }
  }

  // Trigger sounds based on state changes
  const newApprovalsCount = (state.approvals || []).length;
  if (newApprovalsCount > prevApprovalsCount && !state.autoSecurity) {
    playSound('intervention');
  } else if (wasGenerating && !state.generating) {
    // Only play "completed" sound when the ROOT agent transitions RUNNING → IDLE
    // (sub-agent completions, pauses, and errors are excluded via rootCompleted check)
    if (data.type === 'done' && rootCompleted) {
      playSound('completed');
    }
  }
}

// ── Rendering ────────────────────────────────────────────────────────────────

// ── Unification Helper Functions ──────────────────────────────────────────────
// These helpers abstract the root vs sub-agent distinction for CSS classes and labels.
// All messages now use the same base CSS classes — differentiation is via data-agent-type attribute.

/** Return the combined CSS class string for a message element */
function msgClass(role) {
    return `message msg-${role}`;  // CSS class-based role differentiation (user, assistant, function, system, tool)
}

/** Return the CSS class for a message header element */
function headerClass() {
    return 'msg-header';
}

/** Return the CSS class for a message content element */
function contentClass() {
    return 'msg-content';
}

/** Return the CSS class for the role name/label element */
function nameLabelClass() {
    return 'msg-name';
}

/** Return the display label for a role — same logic for all agents including root */
function roleName(role, msg, instanceName) {
    // Unified labels: "You" for user everywhere, agent name for assistant, "Tool Result" everywhere
    if (role === 'user') return 'You';
    if (role === 'tool' || role === 'function') return 'Tool Result';

    // Assistant: show agent name from msg.name if available, then instanceName, then fallback
    if (msg.name) return msg.name;
    if (instanceName) return instanceName;  // Root also gets its instance name displayed now
    return 'Assistant';
}

/** Get config object for any agent rendering — all agents use the same path */
function getAgentConfig(name) {
    return { instanceName: name };
}

/**
 * Render a complete agent conversation as a DOM document fragment.
 * This is the unified rendering entry point — all agents (including root) go through this.
 *
 * @param {string} instanceName - agent name (e.g., "Maine" for root, "coder" for sub-agent)
 * @param {Array}  messages     - array of message objects
 * @param {number} depth        - nesting level (0=root, 1=direct sub-agent, etc.)
 * @param {Array}  [indexMap]   - optional mapping from filtered-index → original-index
 *                                (needed when messages have been pre-filtered, e.g., system msgs removed)
 * @param {Object} [renderOpts] - optional render options (isGenerating flag for streaming state)
 * @returns {DocumentFragment}  fragment containing all rendered message elements
 */
function renderAgentConversation(instanceName, messages, depth, indexMap, renderOpts) {
    if (!messages || messages.length === 0) return document.createDocumentFragment();

    // All agents use the same config path — no special handling needed
    let config = getAgentConfig(instanceName);

    // Merge any render options (e.g., isGenerating from agentData.active)
    if (renderOpts) {
        config = Object.assign({}, config, renderOpts);
    }

    const fragment = document.createDocumentFragment();

    for (let i = 0; i < messages.length; i++) {
        const msg = messages[i];
        // Handle hole entries from sync gaps with a placeholder
        if (!msg) {
            const placeholderEl = document.createElement('div');
            placeholderEl.className = 'sub-msg sub-msg-unknown missed-msg';
            placeholderEl.dataset.index = i;
            const content = document.createElement('div');
            content.className = 'sub-msg-content';
            content.style = "font-style:italic;color:var(--text-muted);";
            content.textContent = '[... missed messages ...]';
            placeholderEl.appendChild(content);
            fragment.appendChild(placeholderEl);
            continue;
        }

        // Use original index from indexMap if provided, otherwise use the loop index
        const origIndex = indexMap ? indexMap[i] : i;
        const el = createMessageEl(msg, origIndex, config);

        fragment.appendChild(el);
    }

    return fragment;
}

// ── Per-message meta line (char count + timestamp), gated by "Show char count & timestamp" ──

/** Is the per-message meta line enabled? */
function isMsgMetaEnabled() {
  return !!(settingMsgMeta && settingMsgMeta.checked);
}

/** Length of the text part(s) of a message content value (string or multimodal array). */
function contentTextLen(content) {
  if (typeof content === 'string') return content.length;
  if (Array.isArray(content)) {
    // Multimodal parts: count only text parts, skip images etc.
    return content.filter(p => p && typeof p.text === 'string').reduce((n, p) => n + p.text.length, 0);
  }
  // Unexpected shape (number/object/etc.): don't fabricate a plausible-but-wrong count
  // (String(obj) would report "[object Object]" = 15). Return 0 instead.
  return 0;
}

/**
 * Return the displayed text for a message's main body, applying the same
 * think-block dedup the renderers use: if msg.content starts with a thinking block
 * that matches msg.reasoning_content, that prefix is stripped (it's rendered once as
 * the separate thinking panel). Shared by createMessageEl / updateBubbleContent and
 * getMessageTextLength so the char count always matches what is actually shown.
 */
function getDisplayedText(msg) {
  let text = typeof msg.content === 'string' ? msg.content : (msg.content || '');
  if (msg.reasoning_content && text) {
    const thinkMatch = text.match(_THINK_BLOCK_ANCHORED_RE) || text.match(_THINK_BLOCK_BRACKET_ANCHORED_RE);
    if (thinkMatch) {
      const embedded = thinkMatch[2].trim();
      const reasoning = msg.reasoning_content.trim();
      if (reasoning.includes(embedded) || embedded.includes(reasoning)) {
        text = text.substring(thinkMatch[0].length).trim();
      }
    }
  }
  return text;
}

/**
 * Extract the displayed text length from a message, mirroring what createMessageEl /
 * updateBubbleContent actually render:
 *   - tool call (msg.function_call): the JSON arguments string lives in function_call.arguments,
 *     NOT msg.content — counting content alone would wrongly report 0.
 *   - tool result (role === 'function'): rendered from msg.content.
 *   - regular text: the deduplicated body (see getDisplayedText) plus any reasoning block.
 */
function getMessageTextLength(msg) {
  let len = 0;
  if (msg.function_call) {
    // Tool call: its payload is the arguments string.
    len += typeof msg.function_call.arguments === 'string' ? msg.function_call.arguments.length : 0;
  } else if (msg.role !== 'function') {
    // Regular text (user/assistant): deduplicated body + reasoning block rendered above it.
    len += contentTextLen(getDisplayedText(msg));
    if (typeof msg.reasoning_content === 'string') len += msg.reasoning_content.length;
  } else {
    // Tool result: rendered straight from msg.content (no reasoning block).
    len += contentTextLen(msg.content || '');
  }
  return len;
}

/** Local time HH:MM:SS from a unix-seconds timestamp (matches formatTimestamp's input unit). */
function formatClockTime(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const pad = n => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/**
 * Create or update the inline .msg-meta span in a message header so it always reflects the
 * current toggle state and message content. Rendered right after the agent name as
 * "Name (NNNN chars · HH:MM:SS)". Called from createMessageEl (creation) and
 * updateBubbleContent (streaming deltas + edits), so the char count never goes stale.
 */
function applyMsgMeta(bubble, msg) {
  const header = bubble.querySelector('.' + headerClass());
  if (!header) return;
  // Meta lives inside the left .msg-name-group so it hugs the name on the left edge.
  const nameGroup = header.querySelector('.msg-name-group');
  const nameSpan = header.querySelector('.' + nameLabelClass());
  const meta = header.querySelector('.msg-meta');
  if (!isMsgMetaEnabled()) {
    if (meta) meta.remove();
    return;
  }
  // Real per-message completion timestamp, filled by the backend at message commit and
  // surfaced as top-level msg.ts (unix seconds). The meta ELEMENT is always created; only
  // the time TEXT is conditional on ts. Messages without a ts (still streaming / not yet
  // committed, or very old history) show just the char count — no fake clock.
  const ts = msg.ts;
  const text = ts != null
    ? `(${getMessageTextLength(msg).toLocaleString()} chars · ${formatClockTime(ts)})`
    : `(${getMessageTextLength(msg).toLocaleString()} chars)`;
  if (meta) {
    if (meta.textContent !== text) meta.textContent = text;
  } else {
    const el = document.createElement('span');
    el.className = 'msg-meta';
    el.textContent = text;
    // Insert right after the name inside the left group so it reads "Name (meta)" and stays on the left.
    if (nameGroup && nameSpan) {
      nameGroup.insertBefore(el, nameSpan.nextSibling);
    } else if (nameGroup) {
      nameGroup.appendChild(el);
    } else {
      // Fallback: no group present — append to header root (shouldn't happen).
      header.appendChild(el);
    }
  }
}

function createMessageEl(msg, index, config) {
  // Default to session primary agent config if not provided (backward compatible)
  if (!config) config = getAgentConfig(getSessionPrimaryInstanceName());

  const div = document.createElement('div');
  div.className = msgClass(msg.role || 'unknown');
  div.dataset.index = index;

  // All agents get data-instance-name for per-agent accent color styling
  if (config.instanceName) {
      div.dataset.instanceName = config.instanceName;
  }

  const isEditable = !msg.function_call && msg.role !== 'function' && msg.role !== 'system';

  // Extract instanceName from config for edit/delete operations (all agents now have one)
  const instName = config.instanceName || null;

  // Header
  const header = document.createElement('div');
  header.className = headerClass();

  // Left group: name + inline meta stay together on the left; actions are pushed right by the flex header.
  const nameGroup = document.createElement('span');
  nameGroup.className = 'msg-name-group';

  const nameSpan = document.createElement('span');
  nameSpan.className = nameLabelClass();
  nameSpan.textContent = roleName(msg.role || 'unknown', msg, instName);
  nameGroup.appendChild(nameSpan);
  header.appendChild(nameGroup);

  // Actions
  const actions = document.createElement('div');
  actions.className = 'msg-actions';

  if (isEditable) {
    const editBtn = document.createElement('button');
    editBtn.className = 'msg-action-btn';
    editBtn.textContent = '✏️';
    editBtn.title = 'Edit message';
    editBtn.onclick = (e) => { e.stopPropagation(); startEdit(index, '', 0, instName); };
    actions.appendChild(editBtn);
  }

  const delBtn = document.createElement('button');
  delBtn.className = 'msg-action-btn msg-action-delete';
  delBtn.textContent = '🗑️';
  delBtn.title = 'Delete message';
  delBtn.onclick = (e) => { e.stopPropagation(); deleteMessage(index, instName); };
  actions.appendChild(delBtn);

  header.appendChild(actions);

  div.appendChild(header);

  // Double click edit
  div.addEventListener('dblclick', (e) => {
    const isAgentGenerating = instName
      ? (state.subAgents[instName]?.active ?? state.generating)
      : state.generating;
    if (isAgentGenerating || !isEditable) return;
    const sel = window.getSelection();
    if (!sel || sel.rangeCount === 0) return;

    let selectedText = sel.toString().trim();
    if (!selectedText) return;

    if (e.target.closest('.' + headerClass())) return;

    const contentDiv = div.querySelector('.' + contentClass());
    if (!contentDiv) return;

    const range = sel.getRangeAt(0);
    const preCaretRange = range.cloneRange();
    preCaretRange.selectNodeContents(contentDiv);
    preCaretRange.setEnd(range.startContainer, range.startOffset);
    const renderedOffset = preCaretRange.toString().length;
    const renderedLength = contentDiv.textContent.length;

    const proportion = renderedLength > 0 ? renderedOffset / renderedLength : 0;

    startEdit(index, selectedText, proportion, instName);
  });

  // Content
  const contentDiv = document.createElement('div');
  contentDiv.className = contentClass();

  let html = '';
  // Check config.isGenerating first (per-panel), then fall back to agent-specific active state
  const isGenerating = (config.isGenerating !== undefined)
    ? config.isGenerating
    : (state.subAgents[config.instanceName]?.active ?? false);

  // Handle reasoning/thinking content first (always shown if present)
  if (msg.reasoning_content) {
    html += renderThinkingBlock(msg.reasoning_content, isGenerating);
  }

  if (msg.function_call) {
    // Tool call bubble
    html += renderToolCall(msg);
  } else if (msg.role === 'function') {
    // Tool result bubble
    html += renderToolResult(msg);
  } else {
    // Regular text (user or assistant) — getDisplayedText() applies the think-block dedup.
    html += renderMarkdown(getDisplayedText(msg), false); // Initial render is final
  }

  contentDiv.innerHTML = html;

  // FIX 3: Apply decoding="async" to all images to avoid blocking main thread during decode
  contentDiv.querySelectorAll('img').forEach(img => {
      if (!img.decoding || img.decoding === 'sync') img.decoding = 'async';
  });

  // Initialize streaming optimization properties
  // lastFlushTime ensures the 100ms flush window starts from bubble creation
  div.dataset.lastFlushTime = String(performance.now());
  div._prevContent = msg.content || '';
  div._prevReasoning = msg.reasoning_content || '';
  if (msg.reasoning_content) {
    div._cachedReasoning = msg.reasoning_content;
    const tc = contentDiv.querySelector('.thinking-content');
    if (tc) div._cachedThinkingContentHtml = tc.innerHTML;
  }

  div.appendChild(contentDiv);

  // Per-message meta line (char count + real completion timestamp). Called unconditionally
  // so every bubble has the meta slot from birth: the element is always created, and the
  // clock text stays blank until msg.ts exists (filled by the backend at message commit).
  applyMsgMeta(div, msg);

  return div;
}

// ── Bubble content updater ─────────────────────────────────────────────

/**
 * Extract a stable hash key from a data URI by using the last 80 chars of the base64 portion only.
 */
function extractSrcHash(src) {
    const commaIdx = src.indexOf(',');
    const base64Part = commaIdx > 0 ? src.slice(commaIdx + 1) : src;
    return base64Part.length > 80 ? base64Part.slice(-80) : base64Part;
}

/**
 * Cache existing img nodes from contentDiv by src hash, then restore them after innerHTML replacement.
 * This preserves decoded bitmaps and avoids expensive re-decode on every streaming tick.
 * Returns a function to call after setting innerHTML that restores cached images.
 */
function createImagePreserver(contentDiv) {
    const imgCache = new Map(); // srcHash -> [img1, img2, ...]

    // Collect existing image nodes before DOM replacement (handles duplicates)
    contentDiv.querySelectorAll('img[src^="data:image"]').forEach(img => {
        const srcHash = extractSrcHash(img.src);
        if (!imgCache.has(srcHash)) imgCache.set(srcHash, []);
        imgCache.get(srcHash).push(img);
    });

    if (imgCache.size === 0) return null; // No images to preserve

    // Return restore function to call after innerHTML is set
    return function restoreCachedImages(newContentDiv) {
        if (!newContentDiv || !newContentDiv.querySelectorAll('img').length) return;

        newContentDiv.querySelectorAll('img[src^="data:image"]').forEach(img => {
            const srcHash = extractSrcHash(img.src);
            const cachedList = imgCache.get(srcHash);
            if (cachedList && cachedList.length > 0 && img.parentNode) {
                // Use the first available cached node, clone if needed for future uses
                const cached = cachedList.shift();
                if (cachedList.length === 0) imgCache.delete(srcHash); // Clean up empty entries
                img.parentNode.replaceChild(cached, img);
            }
        });

        // Apply decoding="async" to all images to avoid blocking main thread
        newContentDiv.querySelectorAll('img').forEach(img => {
            if (!img.decoding || img.decoding === 'sync') img.decoding = 'async';
        });

        // Clear remaining cache to prevent memory leaks
        imgCache.clear();
    };
}

// ─── Agent Messages Rendering ──────────────────────────────────────────────

// Render agent messages into the Agent Messages panel
function renderAgentMessages() {
  const container = document.getElementById('agentMessagesList');
  if (!container) return;

  const messages = getAgentMessages();

  if (messages.length === 0) {
    container.innerHTML = `
      <div class="agent-messages-empty">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5">
          <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
        </svg>
        <div>No agent messages yet</div>
        <div style="font-size:calc(var(--font-size-base, 14px) * 0.79);margin-top:4px;">When agents send you notifications, they'll appear here.</div>
      </div>
    `;
    return;
  }

  // Use a document fragment for efficient DOM update
  const fragment = document.createDocumentFragment();

  messages.forEach((msg) => {
    const el = createAgentMessageEl(msg);
    fragment.appendChild(el);
  });

  container.innerHTML = '';
  container.appendChild(fragment);

  // Scroll to bottom on initial render only (not on new message arrival while viewing)
  if (!container.dataset.initialRendered) {
    container.dataset.initialRendered = 'true';
    scrollPanelToBottom(container, 'sub-agent-messages', false);
  }
}

// Append a single message to the visible list (incremental update)
function appendAgentMessageToVisible(msg) {
  const container = document.getElementById('agentMessagesList');
  if (!container) return;

  // Remove empty state if present
  const emptyEl = container.querySelector('.agent-messages-empty');
  if (emptyEl) emptyEl.remove();

  const el = createAgentMessageEl(msg);
  container.appendChild(el);
  scrollPanelToBottom(container, 'sub-agent-messages', false);
}

// Create a single agent message element — styled to match regular chat messages
function createAgentMessageEl(msg) {
  const div = document.createElement('div');
  const isUserMsg = msg.role === 'user' || msg.sender === 'You';
  div.className = `message ${isUserMsg ? 'msg-user' : 'msg-assistant'} agent-message`;
  if (!msg.read && !isUserMsg) {
    div.classList.add('unread');
  }

  // Click to reply: insert @sender into chat input (only for agent messages, not user's own)
  if (!isUserMsg) {
    div.onclick = () => {
      insertAgentMention(msg.sender);
      markMessageRead(msg.id);
    };
  }

  // Header row with sender name and time (same structure as regular messages)
  const header = document.createElement('div');
  header.className = 'msg-header';

  const nameSpan = document.createElement('span');
  nameSpan.className = 'msg-name';
  nameSpan.textContent = msg.sender;
  header.appendChild(nameSpan);

  // Time on the right side of header (no action buttons for agent messages)
  const time = document.createElement('span');
  time.className = 'agent-message-time';
  time.textContent = formatTimestamp(msg.timestamp);
  header.appendChild(time);

  div.appendChild(header);

  // Content area using same markdown rendering as regular messages
  const contentDiv = document.createElement('div');
  contentDiv.className = 'msg-content';
  contentDiv.innerHTML = renderMarkdown(msg.message || '', false);

  // Apply decoding="async" to all images (same optimization as regular messages)
  contentDiv.querySelectorAll('img').forEach(img => {
    if (!img.decoding || img.decoding === 'sync') img.decoding = 'async';
  });

  div.appendChild(contentDiv);

  return div;
}

function formatTimestamp(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000); // backend sends unix timestamp in seconds
  const now = new Date();
  const diffMs = now - d;
  const diffMin = Math.floor(diffMs / 60000);

  if (diffMin < 1) return 'just now';
  if (diffMin < 60) return `${diffMin}m ago`;
  if (diffMin < 1440) return `${Math.floor(diffMin / 60)}h ago`;

  // Full date for older messages
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/**
 * Updates the content of a message bubble with INCREMENTAL rendering support.
 *
 * PERFORMANCE: During streaming, only renders the delta (new text appended)
 * instead of re-rendering the entire message. This avoids O(N) marked.parse()
 * on every tick when N is large (thousands of words).
 *
 * Strategy:
 * - If curContent.startsWith(prevContent): content grew incrementally → render only delta and append
 * - Otherwise: full re-render (edit, delete, or structural change)
 */

/**
 * Attempt to append delta text into the last leaf element of a .msg-content div,
 * using insertAdjacentText (main branch approach - O(1) raw text append).
 *
 * @param {HTMLElement} container - The .msg-content or .sub-msg-content div
 * @param {string} newText - The delta text to append
 * @returns {boolean} true if appended successfully, false if caller should fall back to full re-render
 */
function appendStreamingDelta(container, newText) {
    if (!newText || typeof newText !== 'string') return false;

    let target = container.lastElementChild;
    while (target && target.lastElementChild) {
        const child = target.lastElementChild;
        // Don't descend into inline formatting elements — they could trap raw text.
        // Also skip if target itself is inside a <pre> block, or child is/will be inside one.
        if (target.closest('pre') || ['code', 'strong', 'em', 'a'].includes(child.tagName.toLowerCase()) || child.closest('pre')) {
            break;
        }
        target = child;
    }
    if (!target) return false; // Edge case: empty container → caller falls through to full re-render
    try {
        target.insertAdjacentText('beforeend', newText);
        return true;
    } catch (e) {
        // Fallback: append as a text node directly to the container (safe, preserves existing content)
        container.appendChild(document.createTextNode(newText));
        return true;
    }
}

function updateBubbleContent(bubble, msg, config) {
    if (!config) config = getAgentConfig(getSessionPrimaryInstanceName());

    if (!msg) return;

    const contentDiv = bubble.querySelector('.' + contentClass());
    if (!contentDiv) return;

    // Performance: Check if content actually changed before re-rendering.
    // We still re-render the whole bubble to ensure correct Markdown formatting
    // (O(1) append breaks formatting), but we skip it if nothing changed.
    const prevContent = bubble._prevContent !== undefined ? bubble._prevContent : bubble.dataset.prevContent;
    const curContent = msg.content || '';
    const prevReasoning = bubble._prevReasoning !== undefined ? bubble._prevReasoning : bubble.dataset.prevReasoning;
    const curReasoning = msg.reasoning_content || '';
    const isGenerating = (config.isGenerating !== undefined) ? config.isGenerating : state.generating;

    // Reset incremental append counter when streaming is done or for fresh messages
    if (!isGenerating) {
        bubble._incrementCount = 0;
    }

    // D2: track whether the live thinkingDiv has received a raw insertAdjacentText append since
    // its last full re-render. When set, _cachedThinkingContentHtml / thinkingDiv.innerHTML hold
    // RAW (unformatted) text and must NOT be reused as "markdown" — they must be re-parsed via
    // renderMarkdown. Cleared by the full re-render path below (it replaces innerHTML with parsed HTML).
    if (!isGenerating) {
        bubble._thinkingRawAppended = false;
    }

    if (prevContent === curContent && prevReasoning === curReasoning && bubble._wasGenerating === isGenerating) {
        // Content unchanged, but the meta line may need to appear/disappear when the toggle flips
        applyMsgMeta(bubble, msg);
        return; // Nothing changed
    }

    bubble._prevContent = curContent;
    bubble._prevReasoning = curReasoning;
    bubble._wasGenerating = isGenerating;

    // Fast path 1: incremental append for in-flight reasoning deltas during thinking phase
    // Avoids running full renderMarkdown() on massive 20k+ token reasoning blocks on every tick.
    if (isGenerating && prevReasoning !== undefined && msg.reasoning_content && !msg.function_call && msg.role !== 'function' && curContent === (prevContent || '')) {
        const newReasoning = curReasoning.slice(prevReasoning.length);
        if (newReasoning) {
            // Cache the .thinking-content node on the bubble to avoid a per-tick DOM query.
            // Invalidated after any full innerHTML re-render (see below).
            if (!bubble._thinkingDiv) bubble._thinkingDiv = contentDiv.querySelector('.thinking-content');
            const thinkingDiv = bubble._thinkingDiv;
            if (thinkingDiv) {
                try {
                    // D2 drift correction: the raw insertAdjacentText append leaves streamed markdown
                    // unformatted. Mirror fast path 2's counter and force a full re-render every N
                    // reasoning ticks so long thinking phases periodically re-parse via renderMarkdown.
                    const reasonIncrement = bubble._reasoningIncrementCount !== undefined ? bubble._reasoningIncrementCount : 0;
                    if (reasonIncrement + 1 >= REASONING_DRIFT_INTERVAL) {
                        bubble._reasoningIncrementCount = 0; // reset; fall through to full re-render below
                    } else {
                        thinkingDiv.insertAdjacentText('beforeend', newReasoning);
                        bubble._reasoningIncrementCount = reasonIncrement + 1;
                        // Keep cache in sync so transition to content never has a cache miss. The cached
                        // HTML is RAW (raw-appended) — flagged via _thinkingRawAppended so the full re-render
                        // path re-parses it instead of reusing innerHTML as markdown.
                        bubble._cachedReasoning = curReasoning;
                        bubble._cachedThinkingContentHtml = thinkingDiv.innerHTML;
                        bubble._thinkingRawAppended = true;
                        return; // Success - O(1) text append
                    }
                } catch(e) {
                    console.warn('Incremental reasoning append failed, falling back to full render:', e);
                }
            }
        }
    }

    // Fast path 2: Restore incremental path for plain-text content streaming (after thinking or without thinking).
    // This O(1) append avoids full renderMarkdown() re-parsing on every ~100ms tick for text streams.
    const reasoningActive = isGenerating && msg.reasoning_content && (curReasoning !== (prevReasoning || ''));
    if (isGenerating && prevContent !== undefined && !msg.function_call && msg.role !== 'function' && !reasoningActive) {
        const newText = curContent.slice(prevContent.length);
        if (newText) {
            let lastEl = contentDiv.lastElementChild;
            // If container only has thinking-block, create a content container for streaming text
            if (!lastEl || lastEl.classList.contains('thinking-block') || lastEl.classList.contains('thinking-content')) {
                const p = document.createElement('p');
                contentDiv.appendChild(p);
                lastEl = p;
            }

            if (lastEl && !lastEl.classList.contains('thinking-block') && !lastEl.classList.contains('thinking-content')) {
                // Cache image detection on the bubble; invalidated after full re-render (see below).
                if (bubble._hasImages === undefined) bubble._hasImages = !!contentDiv.querySelector('img[src^="data:image"]');
                const hasImages = bubble._hasImages;
                const incrementCount = bubble._incrementCount !== undefined ? bubble._incrementCount : 0;
                const msgLen = curContent.length;
                let forceInterval = 8; // default for plain text
                if (hasImages) {
                    // Base interval: 24 ticks (~6s at 250ms throttle), reduced for very long messages (>10k chars)
                    forceInterval = msgLen > 10000 ? 16 : 24;
                }

                try {
                    appendStreamingDelta(contentDiv, newText);
                    bubble._incrementCount = incrementCount + 1;
                    if (incrementCount + 1 >= forceInterval) {
                        bubble._incrementCount = 0; // Reset counter after drift correction
                    } else {
                        return;  // Success - skip full re-render (critical for image-bearing bubbles!)
                        // NOTE: meta line is intentionally NOT refreshed on incremental ticks — it is
                        // computed at bubble end (see applyMsgMeta call below, gated on !isGenerating).
                    }
                } catch(e) {
                    // If incremental fails for any reason, fall through to full re-render below
                    console.warn('Incremental streaming append failed, falling back to full render:', e);
                }
            }
        }
    }

    let html = '';
    if (msg.reasoning_content) {
        // D3: label reflects completion state — "Thinking…" while generating/open, "Thought" when done.
        const thinkingLabel = isGenerating ? '💭 Thinking…' : '💭 Thought';
        const isOpen = isGenerating;
        // D2a/D2c: the cached HTML may hold RAW (raw-appended) text if fast path 1 appended to the live
        // thinkingDiv. It is only safe to reuse when it came from renderMarkdown output AND the message
        // is still generating (a perf win mid-stream). When !isGenerating (message complete) we ALWAYS
        // re-run renderMarkdown so completed reasoning is guaranteed properly formatted — never reuse a
        // possibly-raw cache at turn end. Same rule for a live thinkingDiv that has received raw appends.
        const cacheIsClean = bubble._cachedReasoning === msg.reasoning_content && !!bubble._cachedThinkingContentHtml;
        const canReuseCache = isGenerating && cacheIsClean && !bubble._thinkingRawAppended;
        let thinkingContentHtml;
        if (canReuseCache) {
            thinkingContentHtml = bubble._cachedThinkingContentHtml;
        } else {
            // Re-parse from the raw source text so the output is always markdown-formatted.
            thinkingContentHtml = renderMarkdown(msg.reasoning_content);
        }
        bubble._cachedReasoning = msg.reasoning_content;
        bubble._cachedThinkingContentHtml = thinkingContentHtml;
        html += `<details class="thinking-block" ${isOpen ? 'open' : ''}><summary>${thinkingLabel}</summary><div class="thinking-content">${thinkingContentHtml}</div></details>`;
    }

    if (msg.function_call) {
        html += renderToolCall(msg);
    } else if (msg.role === 'function') {
        html += renderToolResult(msg);
    } else {
        // getDisplayedText() applies the same think-block dedup as createMessageEl.
        // Use lightweight markdown during streaming to skip expensive thinking-block regex parsing.
        // Full parsing (allowThinking=true) is only needed on final renders when streaming stops.
        html += renderMarkdown(getDisplayedText(msg), false);
    }

    // Preserve <details> open/close state and code block scroll positions during innerHTML replacement
    const details = contentDiv.querySelectorAll('details');
    const detailStates = Array.from(details).map(d => d.open);
    const codeScrollPositions = [];
    const codeBlocks = contentDiv.querySelectorAll('pre:not(.mermaid-container)');
    codeBlocks.forEach(cb => {
        codeScrollPositions.push({ element: cb, scrollTop: cb.scrollTop });
    });

    // FIX 1: Cache existing image nodes before innerHTML replacement to preserve decoded bitmaps.
    const restoreImages = createImagePreserver(contentDiv);

    contentDiv.innerHTML = html;

    // Full re-render replaced the DOM subtree: invalidate cached node refs so they are
    // re-queried on the next fast-path tick (stale references would point at detached nodes).
    bubble._thinkingDiv = null;
    bubble._hasImages = undefined;
    // D2: the new .thinking-content was built from renderMarkdown output (or a clean cache), so it
    // no longer holds raw-appended text. Reset the drift counter too — this re-render just reformatted.
    bubble._thinkingRawAppended = false;
    bubble._reasoningIncrementCount = 0;

    // Restore cached images (preserves decoded bitmaps) and apply decoding="async"
    if (restoreImages) restoreImages(contentDiv);

    const newDetails = contentDiv.querySelectorAll('details');
    newDetails.forEach((d, i) => {
        if (i < detailStates.length) d.open = detailStates[i];
    });

    const newCodeBlocks = contentDiv.querySelectorAll('pre:not(.mermaid-container)');
    newCodeBlocks.forEach((cb, i) => {
        if (i < codeScrollPositions.length) cb.scrollTop = codeScrollPositions[i].scrollTop;
    });

    // D4: the meta line (char count / timestamp) is COMPLETION-ONLY BY DESIGN. It is refreshed here
    // only when the message is complete (!isGenerating). During streaming it is intentionally NOT
    // updated on incremental ticks — the char count stays at its birth value until the bubble commits,
    // so we avoid recomputing getMessageTextLength() every stream tick. The meta element already exists
    // from creation (createMessageEl calls applyMsgMeta unconditionally), so a blank slot shows until then.
    if (!isGenerating) {
        applyMsgMeta(bubble, msg);
    }
}

function renderMarkdown(text, allowThinking = true) {
  if (!text || !text.trim()) return '';

  // Rewrite drained <system-notification> fences to a whitelisted <section> so the note
  // renders as its own visual section. Without this, DOMPurify would strip the unknown tag
  // and render the warning as ordinary prose ('section'/'class' are already in ALLOWED_TAGS/ATTR).
  text = text.replace(_SYS_NOTE_RE, (_, inner) => `<section class="system-notification">${inner.trim()}</section>`);

  // PERFORMANCE OPTIMIZATION: Only perform expensive thinking-block parsing
  // on final messages or if specifically requested. During streaming, we skip
  // O(N^2) regex work to keep the UI responsive.
  if (!allowThinking) {
    try {
      // Rewrite local file paths to use /api/file proxy so browser can load them
      text = proxyLocalMediaPaths(text);
      // Sanitize HTML output from marked to prevent XSS from LLM-generated content
      return DOMPurify.sanitize(marked.parse(text));
    } catch {
      return `<p>${escapeHtml(text)}</p>`;
    }
  }

  // Handle <think> tags or bracket [THINK] tags in content
  let thought = null;
  let isOpen = false;
  let before = '';
  let after = '';

  const thinkMatch = text.match(_THINK_BLOCK_ANCHORED_RE);
  const bracketMatch = !thinkMatch ? text.match(_THINK_BLOCK_BRACKET_ANCHORED_RE) : null;
  const gemmaMatch = (!thinkMatch && !bracketMatch) ? text.match(_GEMMA_THOUGHT_ANCHORED_RE) : null;

  if (thinkMatch) {
    thought = thinkMatch[2];
    const tag = thinkMatch[1];
    isOpen = !text.toLowerCase().includes('</' + tag.toLowerCase() + '>');
    // Since it's anchored to start, 'before' is just the leading whitespace if any
    before = text.substring(0, thinkMatch.index);
    after = text.substring(thinkMatch.index + thinkMatch[0].length);
  } else if (bracketMatch) {
    thought = bracketMatch[2];
    const tag = bracketMatch[1];
    isOpen = !text.toLowerCase().includes('[/' + tag.toLowerCase() + ']');
    before = text.substring(0, bracketMatch.index);
    after = text.substring(bracketMatch.index + bracketMatch[0].length);
  } else if (gemmaMatch) {
    thought = gemmaMatch[1];
    isOpen = !text.toLowerCase().includes('<channel|>');
    const startIdx = text.toLowerCase().indexOf('<|channel>thought');
    before = text.substring(0, startIdx);
    const endIdx = text.toLowerCase().indexOf('<channel|>');
    after = endIdx !== -1 ? text.substring(endIdx + 11) : '';
  }

  if (thought !== null) {
    let html = '';
    if (before.trim()) html += renderMarkdown(before, true);
    html += renderThinkingBlock(thought, isOpen);
    if (after.trim()) html += renderMarkdown(after, true);
    return html;
  }

  try {
    // Rewrite local file paths to use /api/file proxy so browser can load them
    text = proxyLocalMediaPaths(text);
    // Sanitize HTML output from marked to prevent XSS from LLM-generated content
    return DOMPurify.sanitize(marked.parse(text));
  } catch {
    return `<p>${escapeHtml(text)}</p>`;
  }
}

function renderToolCall(msg) {
  const fc = msg.function_call;

  // Special rendering for call_agent — show a human-readable delegation summary
  if (fc.name === 'call_agent') {
    let parsed;
    try {
      parsed = JSON.parse(fc.arguments);
    } catch {
      parsed = null;
    }
    const agentClass = parsed ? (parsed.agent_class || 'unknown') : 'unknown';
    const instanceName = parsed ? (parsed.instance_name || '') : '';
    const task = parsed ? (parsed.task || '') : '';

    let summaryLabel;
    if (task) {
      // Truncate long tasks for the summary line
      const shortTask = task.length > 120 ? task.substring(0, 120) + '…' : task;
      summaryLabel = `🤖 Delegated to <strong>${escapeHtml(agentClass)}</strong>: ${escapeHtml(shortTask)}`;
    } else {
      summaryLabel = `🤖 Delegated to <strong>${escapeHtml(agentClass)}</strong>`;
    }

    const argsHtml = parsed ? escapeHtml(JSON.stringify(parsed, null, 2)) : escapeHtml(fc.arguments || '');
    return `
      <details class="tool-call" open>
        <summary>${summaryLabel}</summary>
        <pre><code>${argsHtml}</code></pre>
      </details>
    `;
  }

  // Generic rendering for all other tool calls
  let argsHtml;
  try {
    const parsed = JSON.parse(fc.arguments);
    argsHtml = escapeHtml(JSON.stringify(parsed, null, 2));
  } catch {
    argsHtml = escapeHtml(fc.arguments || '');
  }
  return `
    <details class="tool-call" open>
      <summary>🛠️ <strong>${escapeHtml(fc.name)}</strong></summary>
      <pre><code>${argsHtml}</code></pre>
    </details>
  `;
}

function isToolFailure(msg) {
  if (msg.role !== 'function') return false;
  // Fast path: use the backend-provided tool_success flag.
  // This avoids any string scanning entirely for modern messages.
  if (typeof msg.tool_success === 'boolean') {
    return !msg.tool_success;
  }
  // Fallback for older log entries that lack the field:
  // Only check the first NON-EMPTY line of content — error markers always appear at the start.
  let firstLine = '';
  for (const line of (msg.content || '').split('\n')) {
    const stripped = line.trim();
    if (stripped) { firstLine = stripped.toLowerCase(); break; }
  }
  return firstLine.startsWith('error:') ||
         firstLine.startsWith('failed:') ||
         firstLine.startsWith('invalid:') ||
         firstLine.startsWith('permission denied:') ||
         firstLine.includes('rejected by user:') ||
         firstLine.includes('an error occurred') ||
         firstLine.includes('does not exist') ||
         firstLine.includes('failed to');
}

function renderToolResult(msg) {
  const content = msg.content || '';
  const isFail = isToolFailure(msg);
  const icon = isFail ? '❌' : '📋';
  const shouldTruncate = settingTruncateTools ? settingTruncateTools.checked : true;

  // Rendering strategy: media results render through markdown (image/video/audio players);
  // everything else is machine text — escaped plain text in <pre><code>, never markdown.

  let contentHtml;
  if (msg.name === 'view_image' ||
      content.match(_MEDIA_LINK_RE) ||
      content.match(/!\[.*?\]\(.*?\)/)) {
    // Image content: process through markdown to render images, rewriting local paths via backend proxy
    let truncatedForImage = content;
    const TOOL_TRUNCATE_AT = 2000;   // base truncation threshold for tool results (chars)
    const TOOL_TRUNCATE_MAX = 4000;  // hard cap when extending past an unclosed media link
    if (shouldTruncate && content.length > TOOL_TRUNCATE_AT) {
      let cut = TOOL_TRUNCATE_AT;
      // If the cut lands inside an unclosed markdown link, extend past its closing ')' (cap TOOL_TRUNCATE_MAX).
      const lastOpen = content.lastIndexOf('![', cut);
      if (lastOpen !== -1 && !content.slice(lastOpen, cut).includes(')')) {
        const closeParen = content.indexOf(')', lastOpen);
        if (closeParen !== -1 && closeParen + 1 <= TOOL_TRUNCATE_MAX) {
          cut = closeParen + 1;
        } else {
          // Link too long or unterminated — back up to the last newline before 2000.
          const nl = content.lastIndexOf('\n', cut);
          cut = (nl > 0) ? nl : cut;
        }
      }
      truncatedForImage = content.substring(0, cut) + '\n\n... (truncated)';
    }
    contentHtml = `<div class="tool-image-wrapper" style="padding-top: 8px;">${renderMarkdown(proxyLocalMediaPaths(truncatedForImage), false)}</div>`;
  } else {
    // Tool results are machine text, not prose — render as escaped plain text so
    // markdown-like syntax in outputs ([verse], <tags>, JSON) is never mangled.
    // Truncate before escaping to keep <pre><code> from bloating.
    const truncated = (shouldTruncate && content.length > 2000) ? content.substring(0, 2000) + '\n\n... (truncated)' : content;
    // Pull <system-notification> fences out so a drained system note reads as its own styled
    // section instead of literal escaped tags. Split the RAW text first, then escape each
    // segment once — escaping the whole string up front turns '<' into '&lt;' and the fence
    // no longer matches (and its body would double-escape). Empty body segments are skipped
    // so a pure-note result emits no empty <pre> boxes.
    _SYS_NOTE_RE.lastIndex = 0;
    let sysNoteHtml = '', sysLast = 0, snMatch;
    while ((snMatch = _SYS_NOTE_RE.exec(truncated))) {
      const body = truncated.slice(sysLast, snMatch.index);
      if (body.trim()) sysNoteHtml += `<pre class="tool-plain-text"><code>${escapeHtml(body)}</code></pre>`;
      sysNoteHtml += `<div class="system-notification"><span class="sys-note-label">System</span>${escapeHtml(snMatch[1].trim())}</div>`;
      sysLast = _SYS_NOTE_RE.lastIndex;
    }
    const tail = truncated.slice(sysLast);
    if (tail.trim()) sysNoteHtml += `<pre class="tool-plain-text"><code>${escapeHtml(tail)}</code></pre>`;
    contentHtml = sysNoteHtml;
  }

  return `
    <details class="tool-result">
      <summary>${icon} Result from <strong>${escapeHtml(msg.name || 'tool')}</strong>${shouldTruncate && content.length > 2000 ? ` <span class="truncation-hint">(${content.length.toLocaleString()} chars)</span>` : ''}</summary>
      ${contentHtml}
    </details>
  `;
}

function renderThinkingBlock(thought, isOpen) {
  // D3: label reflects completion state — "Thinking…" while generating/open, "Thought" when done.
  const label = isOpen ? '💭 Thinking…' : '💭 Thought';
  return `
    <details class="thinking-block" ${isOpen ? 'open' : ''}>
      <summary>${label}</summary>
      <div class="thinking-content">${renderMarkdown(thought)}</div>
    </details>
  `;
}

    /**
     * Show a message in the system toast bar at the top of the chat area.
     * Used for errors, warnings, and notifications that don't belong in the main conversation flow.
     *
     * @param {string} text - The message text to display (supports markdown via renderMarkdown)
     */
    function showInSystemToastBar(text) {
      const bar = document.getElementById('systemToastBar');
      if (!bar) return;

      // Enforce max capacity of 3 toasts — remove the oldest one first
      const existingToasts = bar.querySelectorAll('.system-toast-item');
      if (existingToasts.length >= 3 && existingToasts[0]) {
        existingToasts[0].remove();
      }

      const toast = document.createElement('div');
      toast.className = 'system-toast-item';
      toast.innerHTML = `
        <div class="msg-content">${renderMarkdown(text)}</div>
        <button class="toast-dismiss">×</button>
      `;
      const dismissBtn = toast.querySelector('.toast-dismiss');
      let autoDismissTimer = null;
      if (dismissBtn) {
        dismissBtn.onclick = () => {
          clearTimeout(autoDismissTimer); // Cancel pending auto-dismiss to avoid wasted timer
          toast.remove();
          if (!bar.querySelector('.system-toast-item')) bar.style.display = 'none';
        };
      }
      bar.appendChild(toast);
      bar.style.display = 'block';

      // Auto-dismiss after 15 seconds
      autoDismissTimer = setTimeout(() => {
        if (toast.parentNode) {
          toast.remove();
          if (!bar.querySelector('.system-toast-item')) bar.style.display = 'none';
        }
      }, 15000);
    }

// ── Message editing ──────────────────────────────────────────────────────────

let editClone = null;
function getEditClone(textarea) {
  if (!editClone) {
    editClone = document.createElement('div');
    editClone.className = 'edit-textarea message-edit-clone';
    document.body.appendChild(editClone);
  }
  const style = window.getComputedStyle(textarea);
  editClone.style.width = style.width;
  editClone.style.fontFamily = style.fontFamily;
  editClone.style.fontSize = style.fontSize;
  editClone.style.lineHeight = style.lineHeight;
  editClone.style.paddingLeft = style.paddingLeft;
  editClone.style.paddingRight = style.paddingRight;
  editClone.style.whiteSpace = 'pre-wrap';
  editClone.style.wordWrap = 'break-word';
  editClone.style.paddingTop = '0px';
  editClone.style.paddingBottom = '0px';
  editClone.style.minHeight = '0px';
  return editClone;
}

function startEdit(index, selectedText = '', proportion = 0, instanceName = null) {
  // All agents (including root) now have an instanceName and live in subAgents
  const msgs = state.subAgents[instanceName] ? state.subAgents[instanceName].messages : [];
  const msg = msgs[index];
  // Check if the specific agent is generating, not just the global root state
  const isAgentGenerating = instanceName
    ? (state.subAgents[instanceName]?.active ?? state.generating)
    : state.generating;
  if (!msg || msg.function_call || msg.role === 'function' || isAgentGenerating) return;

  state.editingIndex = index;
  state.editingInstance = instanceName;

  const containerSelector = `#panelSub-${instanceName} .messages-scroll`;
  const scrollContainer = document.querySelector(containerSelector);
  if (!scrollContainer) return;

  const bubbleSelector = '.message';
  const bubbles = scrollContainer.querySelectorAll(bubbleSelector);
  const bubble = Array.from(bubbles).find(b => b.dataset.index === String(index));
  if (!bubble) return;


  const contentDiv = bubble.querySelector('.msg-content');
  const originalContent = msg.content || '';

  contentDiv.innerHTML = '';
  contentDiv.classList.add('editing');

  const textarea = document.createElement('textarea');
  textarea.className = 'edit-textarea';
  textarea.value = originalContent;
  textarea.dataset.index = index;

  const container = document.createElement('div');
  container.className = 'message-edit-container';

  const gutter = document.createElement('div');
  gutter.className = 'line-numbers-gutter';

  container.appendChild(gutter);
  container.appendChild(textarea);

  const toolbar = document.createElement('div');
  toolbar.className = 'edit-toolbar';

  const saveBtn = document.createElement('button');
  saveBtn.className = 'btn btn-primary btn-sm';
  saveBtn.textContent = 'Save';
  saveBtn.onclick = () => finishEdit(index, textarea.value, instanceName);

  const cancelBtn = document.createElement('button');
  cancelBtn.className = 'btn btn-secondary btn-sm';
  cancelBtn.textContent = 'Cancel';
  cancelBtn.onclick = () => cancelEdit(index, instanceName);

  toolbar.appendChild(saveBtn);
  toolbar.appendChild(cancelBtn);

  contentDiv.appendChild(container);
  contentDiv.appendChild(toolbar);

  const updateGutter = () => {
    const clone = getEditClone(textarea);
    const lines = textarea.value.split('\n');
    let html = '';
    for (let i = 0; i < lines.length; i++) {
      clone.textContent = lines[i] || ' ';
      const height = clone.getBoundingClientRect().height;
      html += `<div style="height: ${height}px">${i + 1}</div>`;
    }
    gutter.innerHTML = html;
  };

  const autoResize = () => {
    textarea.style.height = 'auto';
    textarea.style.height = textarea.scrollHeight + 'px';
    updateGutter();
  };

  textarea.addEventListener('input', autoResize);

  textarea.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.ctrlKey) {
      e.preventDefault();
      finishEdit(index, textarea.value, instanceName);
    } else if (e.key === 'Escape') {
      cancelEdit(index, instanceName);
    }
  });

  // Calculate cursor
  let bestIdx = -1;
  if (selectedText) {
    const targetRawOffset = proportion * originalContent.length;
    let minDiff = Infinity;
    const safeText = selectedText.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

    let regex = new RegExp(`\\b${safeText}\\b`, 'gi');
    let wordMatchFound = false;
    let match;
    while ((match = regex.exec(originalContent)) !== null) {
      wordMatchFound = true;
      const diff = Math.abs(match.index - targetRawOffset);
      if (diff < minDiff) {
        minDiff = diff;
        bestIdx = match.index;
      }
    }

    if (!wordMatchFound) {
      regex = new RegExp(safeText, 'gi');
      while ((match = regex.exec(originalContent)) !== null) {
        const diff = Math.abs(match.index - targetRawOffset);
        if (diff < minDiff) {
          minDiff = diff;
          bestIdx = match.index;
        }
      }
    }
  }

  requestAnimationFrame(() => {
    autoResize();
    textarea.focus();
    if (bestIdx !== -1) {
      textarea.setSelectionRange(bestIdx, bestIdx + selectedText.length);
    }
  });
}

function finishEdit(index, newContent, instanceName = null) {
  if (state.editingIndex === index && state.editingInstance === instanceName) {
    state.editingIndex = null;
    state.editingInstance = null;
  }

  const msgs = state.subAgents[instanceName] ? state.subAgents[instanceName].messages : [];
  if (msgs[index]) msgs[index].content = newContent; // Optimistic update

  send({ type: 'edit_message', index, content: newContent, instance_name: instanceName });

  // Localized re-render — all agents use panelSub-{name} now
  const containerSelector = `#panelSub-${instanceName} .messages-scroll`;
  const scrollContainer = document.querySelector(containerSelector);
  if (!scrollContainer) return;

  const bubbleSelector = '.message';
  const bubbles = scrollContainer.querySelectorAll(bubbleSelector);
  const bubble = Array.from(bubbles).find(b => b.dataset.index === String(index));
  if (!bubble) return;

  // All agents use the same config now — no special handling needed
  const config = getAgentConfig(instanceName);
  bubble.querySelector('.' + contentClass()).classList.remove('editing');
  updateBubbleContent(bubble, msgs[index], config);
}

function cancelEdit(index, instanceName = null) {
  if (state.editingIndex === index && state.editingInstance === instanceName) {
    state.editingIndex = null;
    state.editingInstance = null;
  }

  // Localized re-render — all agents use panelSub-{name} now
  const containerSelector = `#panelSub-${instanceName} .messages-scroll`;
  const scrollContainer = document.querySelector(containerSelector);
  if (!scrollContainer) return;

  const bubbleSelector = '.message';
  const bubbles = scrollContainer.querySelectorAll(bubbleSelector);
  const bubble = Array.from(bubbles).find(b => b.dataset.index === String(index));
  if (!bubble) return;

  // Invalidate bookkeeping so updateBubbleContent's early-exit guard cannot
  // short-circuit: startEdit() clobbered the DOM but left _prevContent holding
  // the original content, which would make prevContent === curContent and skip
  // the re-render that restores the rendered content over the textarea.
  // Use `undefined` (not null): fast path 2 at ~L3257 gates on
  // `prevContent !== undefined` before reading `prevContent.length`, so a null
  // sentinel would slip past the guard and throw a TypeError if isGenerating
  // is true at cancel time.
  bubble._prevContent = undefined;
  bubble._wasGenerating = undefined;

  // All agents use the same config now — no special handling needed
  const config = getAgentConfig(instanceName);
  bubble.querySelector('.' + contentClass()).classList.remove('editing');
  const msgs = state.subAgents[instanceName] ? state.subAgents[instanceName].messages : [];
  updateBubbleContent(bubble, msgs[index], config);
}


function deleteMessage(index, instanceName = null) {
  // All agents (including root) now have an instanceName and live in subAgents
  const msgs = state.subAgents[instanceName] ? state.subAgents[instanceName].messages : [];
  const msg = msgs[index];
  if (!msg) return;

  // If deleting an assistant message with a function_call, also delete the function result
  const indicesToDelete = [index];
  if (msg.function_call && index + 1 < msgs.length && msgs[index + 1].role === 'function') {
    indicesToDelete.push(index + 1);
  }
  // If deleting a function result, also delete the preceding function call
  if (msg.role === 'function' && index - 1 >= 0 && msgs[index - 1].function_call) {
    indicesToDelete.push(index - 1);
  }

  send({ type: 'delete_messages', indices: [...new Set(indicesToDelete)], instance_name: instanceName });
}


// ── Approvals ────────────────────────────────────────────────────────

function renderApprovals() {
  const bar = approvalBar;

  // ── Always clean up first (before any early returns) ──
  // Clean up activeSecurityChecks and securityResponses for any IDs that are no longer in state.approvals
  const approvalIds = new Set((state.approvals || []).map(ap => ap.request_id));
  for (const rid of state.activeSecurityChecks) {
    if (!approvalIds.has(rid)) {
      state.activeSecurityChecks.delete(rid);
    }
  }
  for (const rid in state.securityResponses) {
    if (!approvalIds.has(rid)) {
      delete state.securityResponses[rid];
    }
  }

  if (!state.approvals || state.approvals.length === 0) {
    // Approvals are empty: either (a) no pending approvals, or (b) all were auto-applied,
    // or (c) user toggled Auto-Ask off after backend already processed the response
    bar.style.display = 'none';
    bar.innerHTML = ''; // Clean up orphaned cards to prevent DOM bloat
    bar._approvalSnapshotKey = ''; // Reset snapshot so next non-empty render rebuilds
    return;
  }

  // Snapshot helper: produces a stable key for comparing approval state across render calls.
  function approvalSnapshotKey() {
    const ids = (state.approvals || []).map(a => a.request_id);
    const checks = [...state.activeSecurityChecks].sort();
    const respKeys = Object.keys(state.securityResponses).sort();
    // Include response content snippet to detect text updates behind the same key
    let respHash = '';
    for (const rid of respKeys) {
      try { respHash += rid + ':' + (state.securityResponses[rid]?.response || '').slice(0, 30); } catch(e) {}
    }
    return JSON.stringify({ ids, checks, respKeys, respHash });
  }

  // Auto-security check (Auto-Ask) is driven by the SERVER _approval_loop (BUG_0211), not the
  // browser: the server's _runtime_state._active_checks is the single gate, so a double-start is
  // impossible. The browser no longer sends ask_security (auto_apply) itself — it only hides the
  // bar and keeps the approvals in state until the server broadcasts the auto-applied result
  // (approvals / security_response frames).
  if (state.autoSecurity) {
    bar.style.display = 'none';
    return;
  }

  // AFK auto-reject is now server-side (OperationManager rejects at registration) —
  // the browser no longer sends automated rejects.

  // Snapshot-based render skipping: prevent redundant DOM rebuilds that cause flashing.
  if (bar.children.length > 0) {
    const key = approvalSnapshotKey();
    if (key === bar._approvalSnapshotKey) {
      bar.style.display = 'block';
      return;
    }
  }

  bar.style.display = 'block';
  bar.innerHTML = '';

  // Scroll approval bar into view if it's off-screen (happens with many agent tabs)
  requestAnimationFrame(() => {
    bar.scrollIntoView({ behavior: 'instant', block: 'start' });
  });

  for (const ap of state.approvals) {
    const card = document.createElement('div');
    card.className = 'approval-card';
    card.dataset.requestId = ap.request_id;

    let argsHtml = '';
    try {
      argsHtml = escapeHtml(JSON.stringify(ap.tool_args, null, 2));
    } catch {
      argsHtml = escapeHtml(String(ap.tool_args));
    }

    const isChecking = state.activeSecurityChecks.has(ap.request_id);
    const checkBtnText = isChecking ? '⏳ Checking...' : '🛡️ Ask Security';
    const checkBtnDisabled = isChecking ? 'disabled' : '';

    const secResp = state.securityResponses[ap.request_id];
    let securityHtml = '';
    if (secResp) {
       securityHtml = `<div class="security-response-box">
         <strong>🛡️ Security Expert:</strong><div style="margin-top:4px;">${renderMarkdown(secResp.response)}</div>
       </div>`;
    }

    // Extract justification from the dedicated field. The fallback to tool_args is for
    // backward compat with pre-change approval objects still in-flight during deployment.
    let justification = '';
    if (ap.justification && ap.justification.trim()) {
      justification = escapeHtml(ap.justification.trim());
    } else if (ap.tool_args && ap.tool_args.justification && ap.tool_args.justification.trim()) {
      justification = escapeHtml(ap.tool_args.justification.trim());
    }

    // Build the justification block — most prominent info in the card
    let justificationHtml = '';
    if (justification) {
      justificationHtml = `<div class="approval-justification">${justification}</div>`;
    }

    // BUG_0425 preview-before-commit: render the concrete effect (unified diff / affected
    // files / command-echo) under the justification when present. Reuses .approval-args-block
    // styling (monospace + scroll) since a preview is read-only pre-formatted text. Only
    // populated when a preview flag is ON, so the default card is unchanged.
    let previewHtml = '';
    if (ap.preview && ap.preview.trim()) {
      previewHtml = `<pre class="approval-args-block">${escapeHtml(ap.preview.trim())}</pre>`;
    }

    // Tool icon based on tool name for visual clarity
    const toolIconMap = {
      'write_file': '📝', 'read_file': '📄', 'edit_file': '✏️',
      'shell_cmd': '⚙️', 'call_agent': '🤖', 'delete_file': '🗑️',
      'copy_file': '📋', 'move_file': '🔀', 'grep': '🔍', 'list_dir': '📁',
      'view_image': '🖼️', 'code_map': '🗺️', 'syntax_check': '✅',
      'web_extractor': '🌐', 'ddg_search': '🔎', 'code_interpreter': '🐍',
    };
    const toolIcon = toolIconMap[ap.tool_name] || '🛠️';

    card.innerHTML = `
      <div class="approval-header">
        <span class="approval-icon">${toolIcon}</span>
        <strong>${escapeHtml(ap.tool_name)}</strong>
        <span class="approval-agent-label">by ${escapeHtml(ap.agent_name)}</span>
      </div>
      ${justificationHtml}
      ${previewHtml}
      <pre class="approval-args-block">${argsHtml}</pre>
      ${securityHtml}
      <div class="approval-actions">
        <button class="btn btn-primary btn-sm" data-request-id="${escapeHtml(ap.request_id)}" onclick="approveRequest(this.dataset.requestId)">✅ Approve</button>
        <button class="btn btn-warning btn-sm ask-security-btn" ${checkBtnDisabled} data-request-id="${escapeHtml(ap.request_id)}" onclick="askSecurity(this.dataset.requestId, this)">${checkBtnText}</button>
        <button class="btn btn-danger btn-sm" data-request-id="${escapeHtml(ap.request_id)}" onclick="showRejectInput(this.dataset.requestId, this)">❌ Reject</button>
      </div>
    `;
    bar.appendChild(card);
  }

  // Update snapshot so next renderApprovals() call can detect if state actually changed.
  bar._approvalSnapshotKey = approvalSnapshotKey();
}

// Global functions for inline onclick handlers
window.approveRequest = function (requestId) {
  send({ type: 'approve', request_id: requestId });
  // Immediately remove from approvals for instant feedback before backend responds
  state.approvals = state.approvals.filter(a => a.request_id !== requestId);
  delete state.securityResponses[requestId];
  state.activeSecurityChecks.delete(requestId);
};

window.askSecurity = function (requestId, btn) {
  state.activeSecurityChecks.add(requestId);
  delete state.securityResponses[requestId];
  const originalHtml = btn.innerHTML;
  btn.innerHTML = '⏳ Checking...';
  btn.disabled = true;
  send({ type: 'ask_security', request_id: requestId, auto_apply: false });
};

window.showRejectInput = function (requestId, btn) {
  const card = btn.closest('.approval-card');
  const existing = card.querySelector('.reject-input-area');
  if (existing) { existing.remove(); return; }

  const area = document.createElement('div');
  area.className = 'reject-input-area';
  area.innerHTML = `
    <input type="text" placeholder="Rejection reason..." class="reject-reason-input" id="reject-${escapeHtml(requestId)}">
    <button class="btn btn-danger btn-sm" data-request-id="${escapeHtml(requestId)}" onclick="rejectRequest(this.dataset.requestId)">Confirm Reject</button>
  `;
  card.appendChild(area);
  area.querySelector('input').focus();
};

window.rejectRequest = function (requestId) {
  const input = document.getElementById(`reject-${requestId}`);
  const reason = input ? input.value.trim() : 'Rejected by user';
  send({ type: 'reject', request_id: requestId, reason: reason || 'Rejected by user' });
  // Immediately remove from approvals for instant feedback before backend responds
  state.approvals = state.approvals.filter(a => a.request_id !== requestId);
  delete state.securityResponses[requestId];
  state.activeSecurityChecks.delete(requestId);
};

// ── Agent Messages Tab Initialization ──────────────────────────────────────

// Initialize Agent Messages tab (static, always present)
function initAgentMessagesTab() {
  if (!mainTabBar || !mainTabPanels) {
    console.error('[AgentMessages] DOM elements not ready: mainTabBar=', !!mainTabBar, 'mainTabPanels=', !!mainTabPanels);
    return;
  }
  // Create tab button — use 'sub-' prefix for consistency with all other tabs
  const tabBtn = document.createElement('button');
  tabBtn.className = 'main-tab';
  tabBtn.dataset.tab = 'sub-agent-messages';
  tabBtn.onclick = () => switchMainTab('sub-agent-messages');

  const iconSpan = document.createElement('span');
  iconSpan.className = 'tab-icon-container';
  iconSpan.innerHTML = '<span class="main-tab-icon">💬</span>';
  tabBtn.appendChild(iconSpan);

  const labelSpan = document.createElement('span');
  labelSpan.className = 'tab-label';
  labelSpan.textContent = ' Agent Messages';
  tabBtn.appendChild(labelSpan);

  // Unread badge (hidden by default)
  const badge = document.createElement('span');
  badge.className = 'agent-messages-badge';
  badge.id = 'agentMessagesBadge';
  badge.style.display = 'none';
  tabBtn.appendChild(badge);

  mainTabBar.appendChild(tabBtn);

  // Create panel — use consistent naming pattern: panelSub-{name}
  const panel = document.createElement('div');
  panel.className = 'main-tab-panel agent-messages-panel';
  panel.id = 'panelSub-agent-messages';

  // Header/action row with a "Clear" button (right-aligned; no title, unlike the queue banner)
  const headerRow = document.createElement('div');
  headerRow.className = 'agent-messages-header';

  const clearBtn = document.createElement('button');
  clearBtn.className = 'btn btn-secondary btn-sm';
  clearBtn.id = 'agentMessagesClearBtn';
  clearBtn.title = 'Clear all agent messages';
  clearBtn.setAttribute('aria-label', 'Clear all agent messages');
  clearBtn.textContent = 'Clear';
  clearBtn.onclick = () => clearAgentMessages();
  headerRow.appendChild(clearBtn);
  panel.appendChild(headerRow);

  const messagesContainer = document.createElement('div');
  messagesContainer.className = 'messages';
  messagesContainer.id = 'agentMessagesList';
  panel.appendChild(messagesContainer);

  mainTabPanels.appendChild(panel);

  // Load persisted messages and render
  loadAgentMessages();
  renderAgentMessages();
}

// ── MCP Config Tab (config/mcp_servers.json editor) ─────────────────────────
// Static tab mirroring the Agent Messages tab. Provides the JSON textarea, Save button, and per-server toggle list.

function _mcpSetStatus(msg, type) {
  const el = document.getElementById('mcp-config-status');
  if (!el) return;
  const colors = { ok: 'var(--accent)', error: 'var(--danger)', info: 'var(--text-muted)' };
  el.style.color = colors[type] || colors.info;
  el.textContent = msg || '';
}

function _mcpShowSaved() {
  _mcpSetStatus('✓ Saved', 'ok');
  clearTimeout(_mcpShowSaved._t);
  _mcpShowSaved._t = setTimeout(() => _mcpSetStatus('', 'info'), 2500);
}

// Disable the Save button while a config fetch is in flight (clobber prevention).
// .btn:disabled in styles.css handles the visual; we only toggle the native attribute.
function _mcpSetSaveEnabled(enabled) {
  const btn = document.getElementById('mcp-config-save');
  if (btn) btn.disabled = !enabled;
}

function initMcpConfigTab() {
  if (!mainTabBar || !mainTabPanels) {
    console.error('[MCPConfig] DOM elements not ready: mainTabBar=', !!mainTabBar, 'mainTabPanels=', !!mainTabPanels);
    return;
  }

  const tabId = 'sub-' + MCP_CONFIG_TAB_NAME;

  // Tab button
  const tabBtn = document.createElement('button');
  tabBtn.className = 'main-tab';
  tabBtn.dataset.tab = tabId;
  tabBtn.onclick = () => switchMainTab(tabId);

  const iconSpan = document.createElement('span');
  iconSpan.className = 'tab-icon-container';
  iconSpan.innerHTML = '<span class="main-tab-icon">🔌</span>';
  tabBtn.appendChild(iconSpan);

  const labelSpan = document.createElement('span');
  labelSpan.className = 'tab-label';
  labelSpan.textContent = ' MCP Config';
  tabBtn.appendChild(labelSpan);

  // Panel
  const panel = document.createElement('div');
  panel.className = 'main-tab-panel mcp-config-panel';
  panel.id = 'panelSub-' + MCP_CONFIG_TAB_NAME;

  // Server list container — rendered by renderMcpServerList().
  const serverList = document.createElement('div');
  serverList.className = 'mcp-server-list';
  serverList.id = 'mcp-server-list';
  panel.appendChild(serverList);

  // JSON editor for config/mcp_servers.json
  const editor = document.createElement('textarea');
  editor.id = 'mcp-config-editor';
  editor.setAttribute('rows', '12');
  editor.setAttribute('placeholder', '{\n  "server_name": {\n    "command": "uvx",\n    "args": ["..."],\n    "enabled": true\n  }\n}');
  panel.appendChild(editor);

  // Action row: Save button + status line
  const actionRow = document.createElement('div');
  actionRow.className = 'mcp-config-actions';

  const saveBtn = document.createElement('button');
  saveBtn.className = 'btn btn-secondary';
  saveBtn.id = 'mcp-config-save';
  saveBtn.textContent = 'Save';
  saveBtn.onclick = () => saveMcpConfig();
  actionRow.appendChild(saveBtn);

  const statusEl = document.createElement('span');
  statusEl.className = 'mcp-config-status';
  statusEl.id = 'mcp-config-status';
  actionRow.appendChild(statusEl);

  panel.appendChild(actionRow);
  mainTabPanels.appendChild(panel);

  // Close button (matches agent tab close pattern). Created after the panel exists
  // so its handler can reference panel.
  const closeBtn = document.createElement('span');
  closeBtn.className = 'close-tab';
  closeBtn.title = 'Close MCP Config tab';
  closeBtn.textContent = '\u00d7';
  closeBtn.onclick = (e) => {
    e.stopPropagation();
    tabBtn.remove();
    panel.remove();
    const remaining = mainTabBar.querySelectorAll('.main-tab');
    if (remaining.length > 0) {
      switchMainTab(remaining[0].dataset.tab);
    }
  };
  tabBtn.appendChild(closeBtn);

  mainTabBar.appendChild(tabBtn);
}

// Fetch config → textarea and status → cache. Guarded so a stale textarea can never
// overwrite on-disk config mid-refresh (clobber prevention).
async function refreshMcpConfigPanel() {
  if (_mcpConfigFetchInFlight) return; // a save/refresh is already in flight; don't clobber

  const editor = document.getElementById('mcp-config-editor');
  if (!editor) return;

  _mcpConfigFetchInFlight = true;
  _mcpSetSaveEnabled(false);
  try {
    const res = await fetch('/api/mcp-config');
    if (res.ok) {
      const cfg = await res.json();
      editor.value = JSON.stringify(cfg, null, 2);
    } else {
      _mcpSetStatus('⚠ MCP config unavailable (' + res.status + ')', 'error');
    }
  } catch (e) {
    console.warn('[mcp-config] fetch failed:', e);
    _mcpSetStatus('⚠ Could not load MCP config', 'error');
  } finally {
    _mcpConfigFetchInFlight = false;
    _mcpSetSaveEnabled(true);
  }

  // Status is independent of the textarea; cache it and render the server list.
  try {
    const res = await fetch('/api/mcp-status');
    _mcpStatusCache = res.ok ? await res.json() : [];
  } catch (e) {
    console.warn('[mcp-status] fetch failed:', e);
    _mcpStatusCache = [];
  }
  renderMcpServerList();
}

async function saveMcpConfig() {
  if (_mcpConfigFetchInFlight) return; // a refresh is in progress; don't clobber

  const editor = document.getElementById('mcp-config-editor');
  if (!editor) return;
  const raw = (editor.value || '').trim();

  let cfg;
  try {
    cfg = raw ? JSON.parse(raw) : {};
  } catch (e) {
    _mcpSetStatus('✕ Invalid JSON: ' + e.message, 'error');
    return;
  }

  _mcpConfigFetchInFlight = true;
  _mcpSetSaveEnabled(false);
  try {
    const res = await fetch('/api/mcp-config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg)
    });
    let data = {};
    try { data = await res.json(); } catch (e) { /* non-JSON error body */ }

    if (res.ok) {
      // Re-sync the textarea to the canonical on-disk form (server-formatted).
      editor.value = JSON.stringify(data, null, 2);
      _mcpShowSaved();
    } else {
      const msg = data.message || data.error || ('Save failed (' + res.status + ')');
      _mcpSetStatus('✕ ' + msg, 'error');
    }
  } catch (e) {
    _mcpSetStatus('✕ Save failed: ' + e.message, 'error');
  } finally {
    _mcpConfigFetchInFlight = false;
    _mcpSetSaveEnabled(true);
  }
}

// Render the per-server list from the cached status data.
// Each row: server name + toggle checkbox + status indicator.
function renderMcpServerList() {
  const container = document.getElementById('mcp-server-list');
  if (!container) return;
  container.innerHTML = '';

  if (!_mcpStatusCache.length) {
    const empty = document.createElement('div');
    empty.className = 'mcp-server-empty';
    empty.textContent = 'No MCP servers configured.';
    container.appendChild(empty);
    return;
  }

  for (const srv of _mcpStatusCache) {
    const row = document.createElement('div');
    row.className = 'mcp-server-row';

    const nameSpan = document.createElement('span');
    nameSpan.className = 'mcp-server-name';
    nameSpan.textContent = srv.name;
    row.appendChild(nameSpan);

    const toggle = document.createElement('label');
    toggle.className = 'mcp-toggle';
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = srv.enabled;
    checkbox.dataset.serverName = srv.name;
    checkbox.addEventListener('change', () => onMcpToggleChange(checkbox, checkbox.checked));
    const toggleText = document.createElement('span');
    toggleText.textContent = 'Enabled';
    toggle.appendChild(checkbox);
    toggle.appendChild(toggleText);
    row.appendChild(toggle);

    const statusDot = document.createElement('span');
    statusDot.className = 'mcp-status-dot';
    if (!srv.enabled) {
      statusDot.classList.add('mcp-status-off');
    } else if (srv.connected) {
      statusDot.classList.add('mcp-status-on');
    } else {
      statusDot.classList.add('mcp-status-disconnected');
    }
    row.appendChild(statusDot);

    container.appendChild(row);
  }
}

async function onMcpToggleChange(checkbox, enabled) {
  if (_mcpConfigFetchInFlight) return; // a save/refresh is in flight

  _mcpConfigFetchInFlight = true;
  _mcpSetSaveEnabled(false);

  const serverName = checkbox.dataset.serverName;

  // Disable the toggle to prevent double-click.
  checkbox.disabled = true;

  let toggleSuccess = false;
  try {
    const res = await fetch('/api/mcp-toggle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ server_name: serverName, enabled })
    });

    if (res.ok) {
      toggleSuccess = true;
    } else {
      let msg = 'Toggle failed (' + res.status + ')';
      try {
        const data = await res.json();
        msg = data.message || data.error || msg;
      } catch (e) { /* non-JSON body */ }
      _mcpSetStatus('✕ ' + msg, 'error');
    }
  } catch (e) {
    _mcpSetStatus('✕ Toggle failed: ' + e.message, 'error');
  }

  // Clear the guard BEFORE refreshing so refreshMcpConfigPanel is not blocked.
  _mcpConfigFetchInFlight = false;
  _mcpSetSaveEnabled(true);
  checkbox.disabled = false;

  if (toggleSuccess) {
    // Re-fetch status and config so the UI reflects the new state.
    refreshMcpConfigPanel();
  } else {
    // Revert the checkbox to its previous state.
    checkbox.checked = !enabled;
  }
}

// ── Scheduled Jobs Tab (job schedule CRUD via /api/jobs/schedule) ─────────────
// Static tab mirroring the MCP Config tab, opened on demand from the settings modal.
// It PERSISTS schedules only: saving an enabled one makes the server run the scheduler
// (no ENABLE_JOB_SCHEDULER needed), and removing or disabling the last enabled one stops
// it; the flag only force-starts it when no schedules exist. Nothing here edits that flag.
// It talks to exactly these routes: GET /api/jobs, POST /api/jobs (ensure-create for a
// free-text id absent from the enabled list), GET/POST /api/jobs/schedule, DELETE
// /api/jobs/schedule/{id}.
//
// POST /api/jobs/schedule is a FULL REPLACEMENT — there is no merge and no GET-by-id.
// Every write therefore resends a copy of the fetched row spread with the edited fields,
// so fields the form does not render (skip_on_overlap, engine history last_fire_at /
// last_status) survive an edit. That carry-over is the single most important invariant
// in this tab; the pure builders below are pinned by test_bug0659_schedule_panel.js.

// Pure (no DOM): spread `base` ({} on create) with the edited fields and normalise the
// optional keys. Also drops the other schedule types' fields so switching type in the
// editor cannot leave a stale interval_seconds / run_at / cron behind.
function _schedBuildScheduleBody(jobId, base, fields) {
  const schedule = Object.assign({}, base || {}, fields);
  const typeFields = { interval: ['interval_seconds'], once: ['run_at'], cron: ['cron'] };
  for (const t in typeFields) {
    if (t !== schedule.type) typeFields[t].forEach((k) => { delete schedule[k]; });
  }
  // "(none)" effort and an empty payload both mean "use the job default" → omit the key
  // entirely rather than send an empty value the backend would reject.
  if (schedule.effort == null || schedule.effort === '') delete schedule.effort;
  if (schedule.agent_class == null || schedule.agent_class === '') delete schedule.agent_class;
  if (schedule.payload == null || schedule.payload === '') delete schedule.payload;
  return { job_id: jobId, schedule: schedule };
}

// Enable/disable has no dedicated route: flip `enabled` and resend the stored schedule.
function _schedBuildToggleBody(jobId, base, enabled) {
  return _schedBuildScheduleBody(jobId, base, { enabled: !!enabled });
}

/**
 * Pure (no DOM): validate raw editor values and build the POST body.
 * Checks are presence/format only — a UX guard. We never evaluate cron or compute fire
 * times; the backend re-validates everything and renders its 400 message verbatim.
 * @param {string} jobId
 * @param {object|null} base  stored schedule being replaced (null on create)
 * @param {object} values  raw input strings: {type, enabled, interval_seconds, run_at,
 *   cron, effort, payload}
 * @returns {{error:string}|{job_id:string, schedule:object}}
 */
function _schedValidateAndBuild(jobId, base, values) {
  if (!jobId) return { error: 'Enter a job_id first' };
  const type = values.type;
  if (SCHEDULE_TYPES.indexOf(type) === -1) return { error: 'Unknown schedule type: ' + type };

  const fields = { type: type, enabled: !!values.enabled };

  if (type === 'interval') {
    const n = Number(values.interval_seconds);
    if (!Number.isFinite(n) || n <= 0) return { error: 'interval_seconds must be a number greater than 0' };
    fields.interval_seconds = n;
  } else if (type === 'once') {
    // A datetime-local value carries no timezone, so Date.parse reads it as LOCAL — the
    // same interpretation the backend applies to an epoch number for `once`.
    const ms = Date.parse(values.run_at || '');
    if (!values.run_at || isNaN(ms)) return { error: 'run_at must be a valid local date/time' };
    fields.run_at = Math.floor(ms / 1000);
  } else { // cron
    const parts = String(values.cron || '').trim().split(/\s+/).filter(Boolean);
    if (parts.length !== 5) return { error: 'cron needs exactly 5 whitespace-separated fields (min hour dom mon dow)' };
    fields.cron = parts.join(' ');
  }

  // The editor is authoritative for these two optional keys: choosing "(none)" effort or
  // clearing the payload box on an EXISTING schedule must remove the stored value, not
  // inherit it from the base spread. They are therefore always present in `fields`
  // (empty = delete), so the override below beats the base value in the merge.
  if (values.effort) {
    if (EFFORT_LEVELS_UI.indexOf(values.effort) === -1) return { error: 'Unknown effort level: ' + values.effort };
    fields.effort = values.effort;
  } else {
    fields.effort = '';
  }

  // Same always-present treatment as effort/payload: "(default)" must clear a stored
  // class. A value carried unchanged from the edit base is accepted even when the live
  // class list failed to load (deleted-soul / fetch-failure round trip); only a NEW
  // selection the live list does not confirm is rejected.
  if (values.agent_class) {
    const baseAgent = (base && base.agent_class) || '';
    if (values.agent_class !== baseAgent && _schedAgentClasses.indexOf(values.agent_class) === -1)
      return { error: 'Unknown agent class: ' + values.agent_class };
    fields.agent_class = values.agent_class;
  } else {
    fields.agent_class = '';
  }

  const payloadRaw = String(values.payload || '').trim();
  if (payloadRaw) {
    // Payload is deliberately permissive: parse as JSON when possible (object/array/scalar),
    // otherwise fall back to the raw trimmed text as a plain-string payload. The backend
    // renders a string payload verbatim (template.format(payload=payload)), so plain text
    // like `say moo` is a first-class payload — not a validation error.
    try {
      fields.payload = JSON.parse(payloadRaw);
    } catch (e) {
      fields.payload = payloadRaw;
    }
  } else {
    fields.payload = '';
  }

  return _schedBuildScheduleBody(jobId, base, fields);
}

// Epoch seconds → <input type="datetime-local"> value. Absent/null/invalid → ''.
// The backend stores `once.run_at` as an epoch number OR accepts an ISO string, so both
// forms are handled here: an externally-created row must still come back editable rather
// than render as an empty control.
function _schedEpochToLocalInput(v) {
  if (v == null || v === '') return '';
  const num = Number(v);
  const ms = Number.isFinite(num) ? num * 1000 : Date.parse(v);
  if (!Number.isFinite(ms)) return '';
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + 'T' + p(d.getHours()) + ':' + p(d.getMinutes());
}

// ── Display formatters. last_fire_at / last_status are keys ABSENT (undefined, not null)
// on a schedule that has never fired — only the engine's mark_fire writes them — so every
// formatter must tolerate undefined as well as null and never print "undefined".
function _schedFmtEpoch(v) {
  if (v == null || v === '') return '—';
  // The backend stores run_at verbatim and accepts epoch numbers OR ISO strings, so resolve
  // both here (same rule as _schedEpochToLocalInput) — otherwise an externally-created `once`
  // row shows 'once —', which reads as "never set".
  const num = Number(v);
  const ms = Number.isFinite(num) ? num * 1000 : Date.parse(v);
  if (!Number.isFinite(ms)) return '—';
  return new Date(ms).toLocaleString();
}
function _schedFmtNextFire(sch) {
  if (!sch || !('next_fire_at' in sch) || sch.next_fire_at === undefined) return '—';
  if (sch.next_fire_at === null) return '— (exhausted/disabled)';
  return _schedFmtEpoch(sch.next_fire_at);
}
function _schedFmtLastFire(v) {
  return (v == null) ? 'never' : _schedFmtEpoch(v);
}
function _schedFmtLastStatus(v) {
  return (v == null || v === '') ? '—' : String(v);
}
function _schedTypeSummary(sch) {
  const t = (sch && sch.type) || '?';
  if (t === 'interval') return 'interval ' + (sch.interval_seconds != null ? sch.interval_seconds + 's' : '?');
  if (t === 'once') return 'once ' + _schedFmtEpoch(sch.run_at);
  if (t === 'cron') return 'cron `' + (sch.cron || '?') + '`';
  return t;
}

function _schedSetStatus(msg, type) {
  const el = document.getElementById('sched-status');
  if (!el) return;
  // A newer message must never be wiped by the pending "✓ Saved" auto-clear.
  clearTimeout(_schedShowSaved._t);
  const colors = { ok: 'var(--accent)', error: 'var(--danger)', info: 'var(--text-muted)' };
  el.style.color = colors[type] || colors.info;
  el.textContent = msg || '';
}

function _schedShowSaved() {
  _schedSetStatus('✓ Saved', 'ok');
  _schedShowSaved._t = setTimeout(() => { _schedSetStatus('', 'info'); _schedShowSaved._t = null; }, 2500);
}

// Disable Save / Refresh while a request is in flight (clobber prevention). Row actions
// (Edit / Delete / enable-disable) stay clickable; their handlers early-return on the
// shared _schedFetchInFlight guard, which is what actually prevents a concurrent POST/DELETE.
function _schedSetControlsEnabled(enabled) {
  ['sched-save', 'sched-refresh-btn'].forEach((id) => {
    const b = document.getElementById(id);
    if (b) b.disabled = !enabled;
  });
}

function _schedSetVisible(id, show) {
  const el = document.getElementById(id);
  if (el) el.style.display = show ? '' : 'none';
}

// Show only the field(s) belonging to the selected schedule type.
function _schedApplyTypeVisibility() {
  const sel = document.getElementById('sched-type');
  const t = sel ? sel.value : '';
  _schedSetVisible('sched-interval-field', t === 'interval');
  _schedSetVisible('sched-runat-field', t === 'once');
  _schedSetVisible('sched-cron-field', t === 'cron');
}

// Snapshot the editor into plain raw strings so _schedValidateAndBuild can be tested
// without a DOM. Missing elements read as '' rather than throwing.
function _schedReadFormValues() {
  const val = (id, prop) => {
    const el = document.getElementById(id);
    return el ? el[prop] : '';
  };
  return {
    type: val('sched-type', 'value') || '',
    enabled: !!val('sched-enabled', 'checked'),
    interval_seconds: val('sched-interval', 'value') || '',
    run_at: val('sched-runat', 'value') || '',
    cron: val('sched-cron', 'value') || '',
    effort: val('sched-effort', 'value') || '',
    agent_class: val('sched-agent', 'value') || '',
    payload: val('sched-payload', 'value') || '',
  };
}

// Fill the job_id <datalist> suggestions from GET /api/jobs, enabled jobs only — POST
// /schedule 404s on a disabled job, so offering one would only produce errors. The input is
// free-text, so a user-typed id absent from the list is allowed (saveScheduledJob creates it
// first). While editing, job_id is the immutable record key: show it and lock the input readonly.
function _schedPopulateJobSelect() {
  const input = document.getElementById('sched-job-select');
  if (!input) return;
  const list = document.getElementById('sched-job-datalist');
  const keep = _schedEditing ? _schedEditing.jobId : null;
  const ids = _schedJobIds.slice();
  if (keep && ids.indexOf(keep) === -1) ids.unshift(keep);

  if (list) {
    list.innerHTML = '';
    for (const jid of ids) {
      const opt = document.createElement('option');
      opt.value = jid;
      list.appendChild(opt);
    }
  }
  input.value = keep || '';
  input.readOnly = !!keep;
}

// Create-mode preselection: orchestrator when the live list has it, else the first listed
// class, else '' (the "(default)" sentinel). Never invents a name the server would reject.
function _schedDefaultAgentClass() {
  if (_schedAgentClasses.indexOf('orchestrator') !== -1) return 'orchestrator';
  return _schedAgentClasses.length ? _schedAgentClasses[0] : '';
}

// Populate the agent_class <select>: "(default)" sentinel, then each registered class
// verbatim. Mirrors _schedPopulateJobSelect — while editing, the row's stored class is
// re-added even if the live list no longer has it (deleted soul), so a full-replacement
// save round-trips the value instead of silently dropping it to the sentinel.
function _schedPopulateAgentSelect() {
  const sel = document.getElementById('sched-agent');
  if (!sel) return;
  const keep = _schedEditing ? (_schedEditing.schedule.agent_class || '') : '';
  const names = _schedAgentClasses.slice();
  if (keep && names.indexOf(keep) === -1) names.unshift(keep);

  sel.innerHTML = '';
  const defOpt = document.createElement('option');
  defOpt.value = '';
  defOpt.textContent = '(default)';
  sel.appendChild(defOpt);
  for (const name of names) {
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    sel.appendChild(opt);
  }
  // While editing, restore the stored value (the sentinel when none); on create use the
  // smart default so a new schedule mints a concrete soul rather than the backend default.
  sel.value = _schedEditing ? keep : _schedDefaultAgentClass();
}

// Load the editor from the editing base (replace mode) or create-mode defaults.
function _schedFillForm() {
  const base = _schedEditing ? _schedEditing.schedule : {};
  const type = (base.type && SCHEDULE_TYPES.indexOf(base.type) !== -1) ? base.type : 'interval';
  const set = (id, prop, v) => {
    const el = document.getElementById(id);
    if (el) el[prop] = v;
  };
  // enabled defaults to true on create; an explicit false is preserved on edit.
  set('sched-enabled', 'checked', base.enabled !== false);
  set('sched-type', 'value', type);
  set('sched-interval', 'value', base.interval_seconds != null ? base.interval_seconds : '');
  set('sched-runat', 'value', _schedEpochToLocalInput(base.run_at));
  set('sched-cron', 'value', base.cron || '');
  set('sched-effort', 'value', base.effort || '');
  // Round-trip ANY non-null payload. Strings are shown RAW (JSON.stringify would wrap them in
  // quotes the user never typed, and the plain-text save path would then store the quoted form);
  // objects/arrays/numbers/booleans are pretty-printed as JSON so they re-parse to themselves on
  // save. null/absent → '' (empty box means delete via the empty-delete sentinel).
  // Known, accepted non-round-trip: a stored payload that is a string whose TEXT is itself
  // valid JSON (e.g. "42", "true", "null") prefills raw and re-parses to the non-string scalar
  // on save — a pathological create ("42" quoted → string '42') that is cosmetic downstream
  // (`{payload}` renders 42/'42'/'null' identically, and a 'null' payload is treated as empty).
  set('sched-payload', 'value', base.payload == null ? ''
    : (typeof base.payload === 'string' ? base.payload : JSON.stringify(base.payload, null, 2)));
  _schedApplyTypeVisibility();
  _schedPopulateJobSelect();
  _schedPopulateAgentSelect();
}

// Edit an existing row: snapshot the fetched schedule as the full-replacement base.
function schedEditSchedule(jobId) {
  if (_schedFetchInFlight) return;
  const sch = _schedListCache[jobId];
  if (!sch) {
    _schedSetStatus('✕ Schedule for "' + jobId + '" is not loaded — Refresh first', 'error');
    return;
  }
  // Deep copy: editing must never mutate the cached row (it is also the toggle base).
  _schedEditing = { jobId: jobId, schedule: JSON.parse(JSON.stringify(sch)) };
  _schedFillForm();
  _schedSetStatus('Editing "' + jobId + '" — Save replaces it, New returns to create mode', 'info');
  const ed = document.getElementById('sched-editor');
  if (ed && ed.scrollIntoView) ed.scrollIntoView({ block: 'nearest' });
}

// Leave edit mode and reset the editor to create defaults.
function schedNewSchedule() {
  _schedEditing = null;
  _schedFillForm();
  _schedSetStatus('', 'info');
}

async function saveScheduledJob() {
  if (_schedFetchInFlight) return;

  const editing = _schedEditing;
  const input = document.getElementById('sched-job-select');
  const jobId = editing ? editing.jobId : ((input && input.value) || '').trim();
  const base = editing ? editing.schedule : null;
  const built = _schedValidateAndBuild(jobId, base, _schedReadFormValues());
  if (built.error) {
    _schedSetStatus('✕ ' + built.error, 'error');
    return;
  }

  _schedFetchInFlight = true;
  _schedSetControlsEnabled(false);
  let ok = false;
  try {
    // job_id is free-text now: POST /schedule 404s on an unknown/disabled job, so a brand-new
    // name must exist as an enabled job first. Ensure it (minimal def — _normalize_job_def fills
    // prompt_template '{payload}', effort/agent_class defaults) before writing the schedule; if
    // that write fails, surface its message and abort without touching any schedule. A known
    // enabled id, or an edit (id already exists), skips the write — no redundant job POST.
    // Edge: a typed id that matches a pre-existing DISABLED job is not in the enabled-only
    // _schedJobIds, so it takes this path and the full-replacement upsert re-enables it and
    // resets its other fields to defaults. Intentional — there is no disabled-job writer in the
    // UI, so the only way to name such an id is to want a fresh enabled job of that name.
    if (!editing && _schedJobIds.indexOf(jobId) === -1) {
      const jobRes = await fetch('/api/jobs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ job_id: jobId, enabled: true }),
      });
      let jobData = {};
      try { jobData = await jobRes.json(); } catch (e) { /* non-JSON error body */ }
      if (!jobRes.ok) {
        // Backend is authoritative (bad agent_class / upsert fault) — surface and stop.
        _schedSetStatus('✕ ' + (jobData.message || jobData.error
          || ('Could not create job (' + jobRes.status + ')')), 'error');
        return;  // finally still clears the guard and re-enables controls
      }
    }

    const res = await fetch('/api/jobs/schedule', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(built),
    });
    let data = {};
    try { data = await res.json(); } catch (e) { /* non-JSON error body */ }

    if (res.ok) {
      ok = true;
      _schedEditing = null;  // replaced → back to create mode
    } else {
      // Backend is authoritative (bad effort / no future fire / unknown or disabled job).
      const msg = data.message || data.error || ('Save failed (' + res.status + ')');
      _schedSetStatus('✕ ' + msg, 'error');
    }
  } catch (e) {
    _schedSetStatus('✕ Save failed: ' + e.message, 'error');
  } finally {
    // Clear the guard BEFORE refreshing so the refresh is not blocked (MCP toggle pattern).
    _schedFetchInFlight = false;
    _schedSetControlsEnabled(true);
  }

  if (ok) _schedShowSaved();
  refreshScheduledJobsPanel();  // re-sync the list and next_fire_at to server truth
}

// Enable/disable = full-replacement upsert with `enabled` flipped in the stored base
// (no dedicated route). A past/exhausted `once` cannot be revived without a new run_at;
// the backend's 400 is surfaced, the local flip reverted, and the list re-synced.
async function onSchedToggleEnabled(jobId, checkbox, enabled) {
  if (_schedFetchInFlight) return;

  const base = _schedListCache[jobId];
  if (!base) {
    _schedSetStatus('✕ Schedule for "' + jobId + '" is not loaded — Refresh first', 'error');
    checkbox.checked = !enabled;
    return;
  }

  // Disable the toggle to prevent double-click.
  _schedFetchInFlight = true;
  checkbox.disabled = true;
  _schedSetControlsEnabled(false);

  let ok = false;
  try {
    const res = await fetch('/api/jobs/schedule', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(_schedBuildToggleBody(jobId, base, enabled)),
    });
    if (res.ok) {
      ok = true;
    } else {
      let msg = 'Toggle failed (' + res.status + ')';
      try {
        const data = await res.json();
        msg = data.message || data.error || msg;
      } catch (e) { /* non-JSON body */ }
      _schedSetStatus('✕ ' + msg, 'error');
    }
  } catch (e) {
    _schedSetStatus('✕ Toggle failed: ' + e.message, 'error');
  } finally {
    // Clear the guard BEFORE refreshing so the refresh is not blocked.
    _schedFetchInFlight = false;
    _schedSetControlsEnabled(true);
    checkbox.disabled = false;
    if (!ok) checkbox.checked = !enabled;  // revert the local flip on rejection
  }

  refreshScheduledJobsPanel();  // always re-sync — a rejected flip must not look applied
}

async function deleteScheduledJob(jobId) {
  if (_schedFetchInFlight) return;
  if (!confirm('Delete the schedule for "' + jobId + '"? This cannot be undone.')) return;

  _schedFetchInFlight = true;
  _schedSetControlsEnabled(false);
  try {
    const res = await fetch('/api/jobs/schedule/' + encodeURIComponent(jobId), { method: 'DELETE' });
    let data = {};
    try { data = await res.json(); } catch (e) { /* non-JSON body */ }

    if (res.ok) {
      if (_schedEditing && _schedEditing.jobId === jobId) _schedEditing = null;
      _schedSetStatus('Deleted "' + jobId + '"', 'ok');
    } else {
      const msg = data.message || data.error || ('Delete failed (' + res.status + ')');
      _schedSetStatus('✕ ' + msg, 'error');
    }
  } catch (e) {
    _schedSetStatus('✕ Delete failed: ' + e.message, 'error');
  } finally {
    // Clear the guard BEFORE refreshing so the refresh is not blocked.
    _schedFetchInFlight = false;
    _schedSetControlsEnabled(true);
  }

  refreshScheduledJobsPanel();
}

// Pull both sources: stored schedules (the only full-replacement base, there is no
// GET-by-id) and the enabled-job list for the selector. Both are pool-only endpoints
// (swap-independent). A /api/jobs failure degrades the selector only — existing rows
// still render, edit, toggle and delete.
async function refreshScheduledJobsPanel() {
  if (_schedFetchInFlight) return;
  if (!document.getElementById('sched-list')) return; // tab not created yet

  _schedFetchInFlight = true;
  _schedSetControlsEnabled(false);
  try {
    try {
      const res = await fetch('/api/jobs/schedule');
      if (res.ok) {
        _schedListCache = (await res.json()) || {};
      } else {
        _schedSetStatus('⚠ Schedules unavailable (' + res.status + ')', 'error');
      }
    } catch (e) {
      console.warn('[sched] schedule list fetch failed:', e);
      _schedSetStatus('⚠ Could not load schedules', 'error');
    }

    try {
      const res = await fetch('/api/jobs');
      if (res.ok) {
        const jobs = (await res.json()) || {};
        _schedJobIds = Object.keys(jobs).filter((jid) => jobs[jid] && jobs[jid].enabled !== false);
      } else {
        _schedJobIds = [];
        _schedSetStatus('⚠ Job list unavailable (' + res.status + ') — existing rows still work', 'info');
      }
    } catch (e) {
      console.warn('[sched] /api/jobs fetch failed:', e);
      _schedJobIds = [];
      _schedSetStatus('⚠ Job list unavailable — existing rows still work', 'info');
    }

    try {
      const res = await fetch('/api/state');
      if (res.ok) {
        const st = (await res.json()) || {};
        // agent_classes = verbatim registry keys (strings), NOT st.agents (metadata dicts
        // whose .name is the display name). Must match the case-sensitive validator exactly.
        _schedAgentClasses = Array.isArray(st.agent_classes) ? st.agent_classes : [];
      }
      // On failure keep the previous class list (may already be populated from an
      // earlier open) rather than blanking a working editor's options.
    } catch (e) {
      console.warn('[sched] /api/state (agent list) fetch failed:', e);
    }
  } finally {
    _schedFetchInFlight = false;
    _schedSetControlsEnabled(true);
  }

  renderScheduledJobsList();
  _schedPopulateJobSelect();
  _schedPopulateAgentSelect();
}

// One "label: value" cell inside a schedule row.
function _schedMeta(label, value) {
  const el = document.createElement('span');
  el.className = 'sched-meta';
  const l = document.createElement('span');
  l.className = 'sched-meta-label';
  l.textContent = label;
  const v = document.createElement('span');
  v.className = 'sched-meta-value';
  v.textContent = value;
  el.appendChild(l);
  el.appendChild(v);
  return el;
}

// Label wrapper for an editor field; `forId` ties the label to the control.
function _schedFieldWrap(labelText, forId) {
  const wrap = document.createElement('div');
  wrap.className = 'sched-field';
  const lab = document.createElement('label');
  lab.className = 'sched-field-label';
  lab.textContent = labelText;
  if (forId) lab.setAttribute('for', forId);
  wrap.appendChild(lab);
  return wrap;
}

// Render the stored-schedule list: job_id, type summary, enabled toggle, next fire,
// last fire, last status, Edit / Delete.
function renderScheduledJobsList() {
  const container = document.getElementById('sched-list');
  if (!container) return;
  container.innerHTML = '';

  const ids = Object.keys(_schedListCache).sort();
  if (!ids.length) {
    const empty = document.createElement('div');
    empty.className = 'sched-empty';
    empty.textContent = 'No schedules yet.';
    container.appendChild(empty);
    return;
  }

  for (const jobId of ids) {
    const sch = _schedListCache[jobId] || {};
    const row = document.createElement('div');
    row.className = 'sched-row' + (sch.enabled === false ? ' sched-row-off' : '');

    const nameSpan = document.createElement('span');
    nameSpan.className = 'sched-job-name';
    nameSpan.textContent = jobId;
    row.appendChild(nameSpan);

    const typeSpan = document.createElement('span');
    typeSpan.className = 'sched-summary';
    typeSpan.textContent = _schedTypeSummary(sch);
    row.appendChild(typeSpan);

    const toggle = document.createElement('label');
    toggle.className = 'mcp-toggle';
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = sch.enabled !== false;
    checkbox.title = 'Enable / disable this schedule';
    checkbox.addEventListener('change', () => onSchedToggleEnabled(jobId, checkbox, checkbox.checked));
    const toggleText = document.createElement('span');
    toggleText.textContent = 'Enabled';
    toggle.appendChild(checkbox);
    toggle.appendChild(toggleText);
    row.appendChild(toggle);

    row.appendChild(_schedMeta('next', _schedFmtNextFire(sch)));
    row.appendChild(_schedMeta('last fire', _schedFmtLastFire(sch.last_fire_at)));
    row.appendChild(_schedMeta('status', _schedFmtLastStatus(sch.last_status)));

    const actions = document.createElement('span');
    actions.className = 'sched-row-actions';

    const editBtn = document.createElement('button');
    editBtn.className = 'btn btn-secondary sched-edit';
    editBtn.textContent = 'Edit';
    editBtn.onclick = () => schedEditSchedule(jobId);
    actions.appendChild(editBtn);

    const delBtn = document.createElement('button');
    delBtn.className = 'btn btn-danger sched-delete';
    delBtn.textContent = 'Delete';
    delBtn.onclick = () => deleteScheduledJob(jobId);
    actions.appendChild(delBtn);

    row.appendChild(actions);
    container.appendChild(row);
  }
}

function initScheduledJobsTab() {
  if (!mainTabBar || !mainTabPanels) {
    console.error('[ScheduledJobs] DOM elements not ready: mainTabBar=', !!mainTabBar, 'mainTabPanels=', !!mainTabPanels);
    return;
  }

  const tabId = 'sub-' + SCHEDULED_JOBS_TAB_NAME;

  // Tab button
  const tabBtn = document.createElement('button');
  tabBtn.className = 'main-tab';
  tabBtn.dataset.tab = tabId;
  tabBtn.onclick = () => switchMainTab(tabId);

  const iconSpan = document.createElement('span');
  iconSpan.className = 'tab-icon-container';
  iconSpan.innerHTML = '<span class="main-tab-icon">⏰</span>';
  tabBtn.appendChild(iconSpan);

  const labelSpan = document.createElement('span');
  labelSpan.className = 'tab-label';
  labelSpan.textContent = ' Scheduled Jobs';
  tabBtn.appendChild(labelSpan);

  // Panel
  const panel = document.createElement('div');
  panel.className = 'main-tab-panel sched-panel';
  panel.id = 'panelSub-' + SCHEDULED_JOBS_TAB_NAME;

  // Static banner: saving an enabled schedule makes the server run the scheduler;
  // removing or disabling the last enabled one stops it. The panel has no control of its own.
  const banner = document.createElement('div');
  banner.className = 'sched-banner';
  banner.innerHTML = 'Schedules are stored here. Saving an enabled schedule keeps the scheduler running '
    + 'on its own; removing or disabling the last enabled one stops it. '
    + '<code>ENABLE_JOB_SCHEDULER=true</code> only force-starts it when no schedules exist. '
    + 'This panel has no start/stop control of its own.';
  panel.appendChild(banner);

  // Stored-schedules header row with the manual Refresh control.
  const listHeader = document.createElement('div');
  listHeader.className = 'sched-list-header';
  const listTitle = document.createElement('span');
  listTitle.className = 'sched-list-title';
  listTitle.textContent = 'Stored schedules';
  listHeader.appendChild(listTitle);
  const refreshBtn = document.createElement('button');
  refreshBtn.className = 'btn btn-secondary sched-refresh';
  refreshBtn.id = 'sched-refresh-btn';
  refreshBtn.textContent = 'Refresh';
  refreshBtn.onclick = () => refreshScheduledJobsPanel();
  listHeader.appendChild(refreshBtn);
  panel.appendChild(listHeader);

  // List container — populated by renderScheduledJobsList().
  const list = document.createElement('div');
  list.className = 'sched-list';
  list.id = 'sched-list';
  panel.appendChild(list);

  // Editor form — creates a schedule, or replaces the row last clicked with Edit.
  const editor = document.createElement('div');
  editor.className = 'sched-editor';
  editor.id = 'sched-editor';

  // job_id — free-text: name any job (existing or brand-new). A <datalist> suggests the
  // registered ids; an id not in the list is created on save. Readonly while editing, since
  // job_id is the record key and immutable.
  const jobIdWrap = _schedFieldWrap('job_id', 'sched-job-select');
  const jobInput = document.createElement('input');
  jobInput.type = 'text';
  jobInput.id = 'sched-job-select';   // id unchanged so read/save paths keep working
  jobInput.className = 'sched-input';
  jobInput.setAttribute('list', 'sched-job-datalist');
  jobIdWrap.appendChild(jobInput);
  const jobDatalist = document.createElement('datalist');
  jobDatalist.id = 'sched-job-datalist';
  jobIdWrap.appendChild(jobDatalist);
  editor.appendChild(jobIdWrap);

  // enabled — defaults to true on create.
  const enabledWrap = _schedFieldWrap('enabled', 'sched-enabled');
  enabledWrap.className = 'sched-field sched-field-inline';
  const enabledInput = document.createElement('input');
  enabledInput.type = 'checkbox';
  enabledInput.id = 'sched-enabled';
  enabledInput.checked = true;
  enabledWrap.appendChild(enabledInput);
  editor.appendChild(enabledWrap);

  // type
  const typeWrap = _schedFieldWrap('type', 'sched-type');
  const typeSelect = document.createElement('select');
  typeSelect.id = 'sched-type';
  typeSelect.className = 'sched-input';
  for (const t of SCHEDULE_TYPES) {
    const opt = document.createElement('option');
    opt.value = t;
    opt.textContent = t;
    typeSelect.appendChild(opt);
  }
  typeSelect.addEventListener('change', _schedApplyTypeVisibility);
  typeWrap.appendChild(typeSelect);
  editor.appendChild(typeWrap);

  // interval_seconds — shown for interval only.
  const intervalWrap = _schedFieldWrap('interval_seconds', 'sched-interval');
  intervalWrap.id = 'sched-interval-field';
  const intervalInput = document.createElement('input');
  intervalInput.type = 'number';
  intervalInput.id = 'sched-interval';
  intervalInput.className = 'sched-input';
  intervalInput.min = '1';
  intervalInput.step = '1';
  intervalInput.placeholder = 'seconds, e.g. 3600';
  intervalWrap.appendChild(intervalInput);
  editor.appendChild(intervalWrap);

  // run_at — shown for once only; the datetime-local value becomes epoch seconds on save.
  const runAtWrap = _schedFieldWrap('run_at (local time)', 'sched-runat');
  runAtWrap.id = 'sched-runat-field';
  const runAtInput = document.createElement('input');
  runAtInput.type = 'datetime-local';
  runAtInput.id = 'sched-runat';
  runAtInput.className = 'sched-input';
  runAtWrap.appendChild(runAtInput);
  editor.appendChild(runAtWrap);

  // cron — shown for cron only; presence of 5 fields is checked, nothing is evaluated.
  const cronWrap = _schedFieldWrap('cron', 'sched-cron');
  cronWrap.id = 'sched-cron-field';
  const cronInput = document.createElement('input');
  cronInput.type = 'text';
  cronInput.id = 'sched-cron';
  cronInput.className = 'sched-input';
  cronInput.placeholder = 'min hour dom mon dow';
  cronWrap.appendChild(cronInput);
  editor.appendChild(cronWrap);

  // effort — backend EFFORT_LEVELS only; no 'auto' (the backend rejects it).
  const effortWrap = _schedFieldWrap('effort', 'sched-effort');
  const effortSelect = document.createElement('select');
  effortSelect.id = 'sched-effort';
  effortSelect.className = 'sched-input';
  const noneOpt = document.createElement('option');
  noneOpt.value = '';
  noneOpt.textContent = '(none)';
  effortSelect.appendChild(noneOpt);
  for (const lvl of EFFORT_LEVELS_UI) {
    const opt = document.createElement('option');
    opt.value = lvl;
    opt.textContent = lvl;
    effortSelect.appendChild(opt);
  }
  effortWrap.appendChild(effortSelect);
  editor.appendChild(effortWrap);

  // agent_class — which soul the fired schedule runs as. Options are populated at runtime
  // from GET /api/state.agents by _schedPopulateAgentSelect(); only the "(default)" sentinel
  // is static here so the control exists before the class list resolves.
  const agentWrap = _schedFieldWrap('agent_class', 'sched-agent');
  const agentSelect = document.createElement('select');
  agentSelect.id = 'sched-agent';
  agentSelect.className = 'sched-input';
  const agentDefaultOpt = document.createElement('option');
  agentDefaultOpt.value = '';
  agentDefaultOpt.textContent = '(default)';
  agentSelect.appendChild(agentDefaultOpt);
  agentWrap.appendChild(agentSelect);
  editor.appendChild(agentWrap);

  // payload — optional, plain text or JSON, handed to the job.
  const payloadWrap = _schedFieldWrap('payload (plain text or JSON)', 'sched-payload');
  payloadWrap.className = 'sched-field sched-field-wide';
  const payloadInput = document.createElement('textarea');
  payloadInput.id = 'sched-payload';
  payloadInput.rows = 4;
  payloadInput.setAttribute('placeholder', 'say moo  — or JSON: {"message": "…"}');
  payloadWrap.appendChild(payloadInput);
  editor.appendChild(payloadWrap);

  // Action row: Save + New + status line.
  const actionRow = document.createElement('div');
  actionRow.className = 'sched-actions-row';
  const saveBtn = document.createElement('button');
  saveBtn.className = 'btn btn-primary';
  saveBtn.id = 'sched-save';
  saveBtn.textContent = 'Save';
  saveBtn.onclick = () => saveScheduledJob();
  actionRow.appendChild(saveBtn);
  const newBtn = document.createElement('button');
  newBtn.className = 'btn btn-secondary';
  newBtn.id = 'sched-new-btn';
  newBtn.textContent = 'New';
  newBtn.onclick = () => schedNewSchedule();
  actionRow.appendChild(newBtn);
  const statusEl = document.createElement('span');
  statusEl.className = 'sched-status';
  statusEl.id = 'sched-status';
  actionRow.appendChild(statusEl);
  editor.appendChild(actionRow);

  panel.appendChild(editor);
  mainTabPanels.appendChild(panel);

  // Close button (matches the agent/MCP tab close pattern). Created after the panel
  // exists so its handler can reference panel.
  const closeBtn = document.createElement('span');
  closeBtn.className = 'close-tab';
  closeBtn.title = 'Close Scheduled Jobs tab';
  closeBtn.textContent = '\u00d7';
  closeBtn.onclick = (e) => {
    e.stopPropagation();
    _schedEditing = null; // drop any in-progress edit with the panel
    tabBtn.remove();
    panel.remove();
    const remaining = mainTabBar.querySelectorAll('.main-tab');
    if (remaining.length > 0) {
      switchMainTab(remaining[0].dataset.tab);
    }
  };
  tabBtn.appendChild(closeBtn);

  mainTabBar.appendChild(tabBtn);
  _schedApplyTypeVisibility(); // interval shown, once/cron hidden
}

// ── Sub-agents ───────────────────────────────────────────────────────────────

function renderSubAgents() {
  const t0 = performance.now();

  // BUG_0389: consume the session-just-loaded flag into a local and clear it
  // immediately, so re-entry (switchMainTab -> renderSubAgents) and the
  // empty-agents early return can never re-apply or strand the flag.
  const sessionJustLoaded = state.sessionJustLoaded;
  state.sessionJustLoaded = false;

  // Preserve chat input focus and cursor position during DOM manipulation.
  // renderSubAgents rebuilds message panels which can steal focus from #chatInput,
  // causing the caret to jump while typing or during streaming.
  const wasFocused = document.activeElement === chatInput;
  let savedSelStart = null;
  let savedSelEnd = null;
  if (wasFocused) {
    savedSelStart = chatInput.selectionStart;
    savedSelEnd = chatInput.selectionEnd;
  }

  const sa = state.subAgents;

  // Build agent list from subAgents, filtered by closedTabs.
  // All agents are equal — no root-first sorting needed.
  const namesArr = Object.keys(sa).filter(name => !state.closedTabs.has('sub-' + name));

  // Remove stale sub-agent tabs and panels for agents that no longer exist
  // Exclude static UI tabs like "sub-agent-messages" and "sub-mcp-config" from cleanup
  mainTabBar.querySelectorAll('.main-tab[data-tab^="sub-"]').forEach(tab => {
    const agentName = tab.dataset.tab.substring(4);
    if (agentName === AGENT_MESSAGES_TAB_NAME) return; // skip static UI tab
    if (agentName === MCP_CONFIG_TAB_NAME) return; // skip static UI tab
    if (agentName === SCHEDULED_JOBS_TAB_NAME) return; // skip static UI tab
    if (!namesArr.includes(agentName)) {
      tab.remove();
      const panel = document.getElementById('panelSub-' + agentName);
      if (panel) panel.remove();
      // Clean up per-panel state when agent is removed
      if (subAgentScrollLocks[agentName]) {
        clearTimeout(subAgentScrollLocks[agentName].scrollDebounceTimer);
        delete subAgentScrollLocks[agentName];
      }
    }
  });

  if (namesArr.length === 0) return;

  // Auto-select active tab from stack
  const activeTop = state.activeStack.length > 0 ? state.activeStack[state.activeStack.length - 1] : null;

  for (const name of namesArr) {
    const tabId = 'sub-' + name;
    // Check if this is the session primary agent (was "root")
    const isSessionPrimary = isSessionPrimaryAgent(name);
    const agentData = sa[name];
    // Agent-specific active state only — no global fallback (prevents cross-agent pulsing)
    const isActive = agentData?.active ?? false;

    // Create tab button if it doesn't exist
    let tabBtn = mainTabBar.querySelector(`.main-tab[data-tab="${tabId}"]`);
    if (!tabBtn) {
      tabBtn = document.createElement('button');
      tabBtn.className = 'main-tab';
      tabBtn.dataset.tab = tabId;
      tabBtn.onclick = () => switchMainTab(tabId);

      const iconSpan = document.createElement('span');
      iconSpan.className = 'tab-icon-container';
      tabBtn.appendChild(iconSpan);

      const labelSpan = document.createElement('span');
      labelSpan.className = 'tab-label';
      tabBtn.appendChild(labelSpan);

      if (!isSessionPrimary) {
        const closeBtn = document.createElement('span');
        closeBtn.className = 'close-tab';
        closeBtn.title = 'Close Agent';
        closeBtn.textContent = '\u00d7';
        closeBtn.onclick = (e) => {
          e.stopPropagation();
          send({ type: 'terminate_agent_instance', instance_name: name });
          switchMainTab(getAgentTabId(getSessionPrimaryInstanceName()));
        };
        tabBtn.appendChild(closeBtn);
      }

      mainTabBar.appendChild(tabBtn);
    }

    // Update tab content safely (preserves handlers on closeBtn)
    const iconSpan = tabBtn.querySelector('.tab-icon-container');
    if (iconSpan) {
      // Show dot for active agents, pulse only when streaming. A held agent (per-instance halt or
      // global pause) is parked at a boundary — suppress the pulse so it doesn't fake "generating".
      const isStreaming = agentData?.is_partial ?? false;
      const agentState = (agentData?.agent_state || 'idle').toLowerCase();
      const shouldShowDot = !['idle', 'terminated'].includes(agentState) && !(agentData?.is_halted ?? false) && !state.paused;

      // Only update icon innerHTML when active state or streaming status actually changes to avoid GPU churn
      const prevActive = tabBtn.dataset.isActive === 'true';
      const prevStreaming = tabBtn.dataset.isStreaming === 'true';
      if (prevActive !== shouldShowDot || (shouldShowDot && prevStreaming !== isStreaming)) {
        const icon = agentData?.agent_class === 'orchestrator' ? '💬' : '🤖';
        if (shouldShowDot) {
          const pulseClass = isStreaming ? 'sub-tab-pulse' : 'sub-tab-pulse static';
          iconSpan.innerHTML = '<span class="' + pulseClass + '"></span> ' + `<span class="main-tab-icon">${icon}</span>`;
        } else {
          iconSpan.innerHTML = `<span class="main-tab-icon">${icon}</span>`;
        }
      }
      tabBtn.dataset.isActive = String(shouldShowDot);
      tabBtn.dataset.isStreaming = String(isStreaming);
    }

    // Update agent state class for colored activity indicator (needed for CSS selectors)
    const agentStateForClass = agentData?.agent_state || 'idle';
    const prevStateClass = tabBtn.dataset.agentState;
    if (prevStateClass !== agentStateForClass) {
      // Remove old state classes
      tabBtn.classList.remove('state-running', 'state-sleeping', 'state-idle', 'state-completing', 'state-terminated');
      // Add new state class
      const stateClass = 'state-' + agentStateForClass.toLowerCase();
      tabBtn.classList.add(stateClass);
      tabBtn.dataset.agentState = agentStateForClass;
    }

    const labelSpan = tabBtn.querySelector('.tab-label');
    const tabLabel = agentData?.display_name || name;
    if (labelSpan && labelSpan.textContent !== ` ${tabLabel}`) {
      labelSpan.textContent = ` ${tabLabel}`;
    }

    // Highlight the active sub-agent's tab
    if (isActive) {
      tabBtn.classList.add('agent-active');
      if (activeTop === name) {
        tabBtn.classList.add('has-activity');
      } else {
        tabBtn.classList.remove('has-activity');
      }
    } else {
      tabBtn.classList.remove('agent-active');
      tabBtn.classList.remove('has-activity');
    }

    // Create or update panel
    let panel = document.getElementById('panelSub-' + name);
    if (!panel) {
      panel = document.createElement('div');
      panel.className = 'main-tab-panel sub-agent-panel';
      panel.id = 'panelSub-' + name;

      const contextBar = document.createElement('div');
      contextBar.className = 'context-bar';
      contextBar.title = 'Context Usage';
      const contextFill = document.createElement('div');
      contextFill.className = 'context-bar-fill';
      contextFill.id = 'subContextFill-' + name;
      contextBar.appendChild(contextFill);
      panel.appendChild(contextBar);

      mainTabPanels.appendChild(panel);
    }

    // Render sub-agent messages into the panel
    renderSubAgentPanel(panel, sa[name], name);
  }

  // Restore chat input focus and cursor position if user was typing during render
  if (wasFocused && savedSelStart !== null) {
    chatInput.selectionStart = savedSelStart;
    chatInput.selectionEnd = savedSelEnd;
    if (document.activeElement !== chatInput) {
      chatInput.focus();
    }
  }

  // Ensure a tab is active: if no tab is selected yet (e.g., after session load,
  // refresh, or cleanupStaleSubAgents reset), activate the session primary agent.
  // Use direct DOM activation here instead of switchMainTab() to avoid a second
  // full render of all sub-agent tabs.
  let didAutoActivate = false;
  if (!state.activeSubTab && namesArr.length > 0) {
    didAutoActivate = true;
    const primaryName = getSessionPrimaryInstanceName();
    const tabName = namesArr.includes(primaryName) ? primaryName : namesArr[0];
    const tabId = 'sub-' + tabName;
    state.activeSubTab = tabId;

    // Activate tab button
    const tabBtn = mainTabBar.querySelector(`.main-tab[data-tab="${tabId}"]`);
    if (tabBtn) tabBtn.classList.add('active');

    // Activate panel
    const panel = document.getElementById('panelSub-' + tabName);
    if (panel) {
      panel.classList.add('active');
      scrollPanelToBottom(panel, tabName, false);
    }

    ActivityBar.setActiveTab();
  }

  // BUG_0389: a freshly-loaded session's active tab was auto-activated via
  // direct DOM (no render pass painted it) — force the canonical refresh now.
  // Gated on didAutoActivate so a same-name-surviving (already-painted) tab is
  // NOT re-rendered. Reuses the click-refresh path (switchMainTab).
  if (sessionJustLoaded && didAutoActivate && state.activeSubTab) {
    switchMainTab(state.activeSubTab);
  }

  // Diagnostic: warn on slow renders
  const renderMs = performance.now() - t0;
  if (renderMs > THROTTLE.RENDER_DIAG_THRESHOLD_MS) {
    console.warn(`[renderSubAgents] took ${renderMs.toFixed(1)}ms for ${namesArr.length} agents`);
  }
}

/** Pending ephemeral ghost-bubble count for *name* — a cheap change signature.
 *  Ghosts are append-only within a session (they only vanish on page reload), so
 *  the array length is a valid monotonic version used to force a re-paint past
 *  renderSubAgentPanel's content-key fast-path. */
function ghostVersion(name) {
  const g = state.ghostMessages[name];
  return g ? g.length : 0;
}

/** Return the last child of *container* that is NOT a ghost-layer. The ghost layer
 *  is appended AFTER the persisted bubbles, so renderSubAgentPanel's finalize path
 *  must locate the last *message* element with this instead of lastElementChild —
 *  otherwise, once a ghost is on screen, lastElementChild is the layer and
 *  updateBubbleContent would write message content into it. (BUG_0437) */
function lastMessageChild(container) {
  for (let i = container.children.length - 1; i >= 0; i--) {
    const c = container.children[i];
    if (!c.classList.contains('ghost-layer')) return c;
  }
  return null;
}

/** (Re)paint the ephemeral ghost layer at the end of *scrollContainer*, from
 *  state.ghostMessages[name*. Idempotent: clears the existing .ghost-layer and
 *  rebuilds it, so repeated re-renders never duplicate. Ghosts render as plain
 *  text via textContent (XSS-safe; multi-line replies preserved by white-space:
 *  pre-wrap in CSS) with no edit/delete actions, matching their non-persisted
 *  nature. Called only from renderSubAgentPanel so the layer always sits after the
 *  persisted bubbles. See case 'ghost_message'. (BUG_0437) */
function paintGhostMessages(scrollContainer, name) {
  const ghosts = state.ghostMessages[name];
  let layer = scrollContainer.querySelector('.ghost-layer');
  if (!ghosts || ghosts.length === 0) {
    if (layer) layer.remove();
    return;
  }
  if (!layer) {
    layer = document.createElement('div');
    layer.className = 'ghost-layer';
  }
  // Always (re)append so the ghost sits at the newest position and the DOM invariant
  // [msgs…, ghost] holds every render — keeping renderSubAgentPanel's lastMessageChild
  // and ghost-excluded child count trivially correct. Appending an existing node moves
  // it to the end (DOM move semantics). (BUG_0437)
  scrollContainer.appendChild(layer);
  layer.innerHTML = '';
  for (const g of ghosts) {
    const el = document.createElement('div');
    el.className = 'message ghost-message msg-assistant';
    const header = document.createElement('div');
    header.className = headerClass();
    const nameGroup = document.createElement('span');
    nameGroup.className = 'msg-name-group';
    const nameSpan = document.createElement('span');
    nameSpan.className = nameLabelClass();
    nameSpan.textContent = 'System';
    nameGroup.appendChild(nameSpan);
    header.appendChild(nameGroup);
    el.appendChild(header);
    const content = document.createElement('div');
    content.className = contentClass();
    content.textContent = g.content;
    el.appendChild(content);
    layer.appendChild(el);
  }
}

function renderSubAgentPanel(panel, agentData, name) {
  const isVisible = state.activeSubTab === 'sub-' + name;
  const msgs = (agentData && agentData.messages) ? agentData.messages : [];

  // Agent-specific active state only — no global fallback (prevents cross-agent pulsing)
  const isActive = agentData?.active ?? false;

  // Unified token/word counts: use agent-level stats if available, fall back to global
  const tokCount = agentData?.total_tokens ?? state.totalTokens;
  const wordCount = agentData?.total_words ?? state.totalWords;
  const maxTok = agentData?.max_tokens ?? state.maxTokens;

  // Pool mirror: show ALL messages including system prompt — no filtering
  const displayMsgs = msgs;
  const lastMsg = displayMsgs.length > 0 ? displayMsgs[displayMsgs.length - 1] : null;

  // 1. Ensure basic structure exists (once)
  if (!panel.dataset.initialized) {
    panel.dataset.initialized = "true";

    // Scroll Container — unified class matches root chat panel
    const scrollContainer = document.createElement('div');
    scrollContainer.className = 'messages messages-scroll';
    panel.appendChild(scrollContainer);
  }

  const scrollContainer = panel.querySelector('.messages');

  // Initialize scroll lock state and attach listener (if not already done)
  initSubAgentScrollLock(name, scrollContainer);

  // Update global activity bar if this is the active visible tab
  if (isVisible) {
    ActivityBar.render();
  }

  // 3. LAZY RENDERING: Skip expensive message work if the tab isn't visible
  if (!isVisible) {
    // Release scroll lock so returning to this tab doesn't force-scroll to bottom.
    // Auto-scroll will only re-engage if user is at the bottom (handled later).
    if (subAgentScrollLocks[name]) {
      subAgentScrollLocks[name].locked = false;
    }
    // Still update status bar stats even when hidden (was in old renderMessages)
    if (statusWords) statusWords.textContent = `${wordCount} words`;
    if (statusTokens) statusTokens.textContent = `${tokCount} tokens`;
    return;
  }

  // Update status bar stats
  if (statusWords) statusWords.textContent = `${wordCount} words`;
  if (statusTokens) statusTokens.textContent = `${tokCount} tokens`;

  // 4. Check Content Key EARLY to skip all layout reads and DOM work when nothing changed
  // Optimized: use .length directly on strings (no String() wrapper needed for known-string values)
  // and short-circuit early checks before expensive operations
  const lastMsgTextLen = lastMsg ? (Array.isArray(lastMsg.content)
    ? lastMsg.content.reduce((s, item) => s + (item.text?.length || 0), 0)
    : (lastMsg.content || '').length) : 0;
  const reasoningLen = lastMsg ? (lastMsg.reasoning_content || '').length : 0;
  const funcCallLen = lastMsg?.function_call?.arguments ? (lastMsg.function_call.arguments + '').length : 0;
  // Agent-specific active flag only — no global fallback (prevents cross-agent pulsing)
  const activeFlag = agentData?.active ?? false;

  // Include token count in contentKey so status bar updates even when text length is unchanged.
  // During tool execution pauses, text doesn't grow but tokens do — without this the render skips.
  const tokPart = (typeof tokCount === 'number' && !isNaN(tokCount)) ? tokCount : '0';

  // Tool-bubble signature: capture the name+arguments of EVERY tool-call bubble (not just the
  // last message). A changed/dropped non-last parallel tool bubble must force a re-render — the
  // old key only reflected the LAST message's function_call args, so a collapsed second bubble
  // left the key unchanged and the panel froze after the first tool bubble. Args are short, so
  // append the raw signature directly (no hash); this also catches same-length arg swaps.
  const toolSig = displayMsgs.filter(m => m.function_call)
    .map(m => (m.function_call.name || '') + ':' + (m.function_call.arguments || ''))
    .join('|');

  // Include streaming state in contentKey so bubble UI (waiting animation, token count) updates even when content dims match
  const contentKey = displayMsgs.length + ':' + lastMsgTextLen + ':' + reasoningLen + ':' + funcCallLen + ':' + activeFlag + ':' + (state.generating ? '1' : '0') + ':' + tokPart + ':' + toolSig;

  const contentUnchanged = panel.dataset.contentKey === contentKey && state.editingIndex === null && parseInt(panel.dataset.lastRenderedCount || '0') === displayMsgs.length;
  // Ghosts must paint even when no persisted message changed: a /help with no new turn
  // hits this content-key fast-path, so the early return is gated on the ghost version
  // too — a newly-arrived ghost makes content LOOK unchanged but must still repaint.
  const ghostPending = panel.dataset.ghostVersion !== String(ghostVersion(name));
  if (contentUnchanged) {
    // Nothing changed — skip scrollHeight read and all DOM updates.
    // BUT during active streaming, force at least one render per throttle cycle to catch
    // incremental append drift (raw text appended via updateBubbleContent may diverge from
    // markdown-structured state). The incrementCount resets every 8 ticks, so we use that
    // as a freshness signal — if generating and no new messages, still validate once.
    if (!state.generating && !ghostPending) {
      return;
    }
    // During streaming: always update the bubble content to ensure incremental appends are flushed.
    // This is lightweight (updateBubbleContent has its own prev-content check).
  }

  panel.dataset.contentKey = contentKey;

  // 6. Incremental Rendering
  const currentCount = displayMsgs.length;
  const lastCount = parseInt(panel.dataset.lastRenderedCount || '0');

  if (currentCount < lastCount || lastCount === 0) {
    scrollContainer.innerHTML = '';
    // Full rebuild destroyed any in-progress edit UI — clear stale editing
    // indices so later Save/Cancel don't mis-target a rebuilt bubble.
    state.editingIndex = null;
    state.editingInstance = null;
    // Pass isGenerating via config override so all messages know the streaming state
    const subConfig = getAgentConfig(name);
    subConfig.isGenerating = isActive;
    scrollContainer.appendChild(renderAgentConversation(name, displayMsgs, 1, null, subConfig));

    // Show a loading placeholder when agent is active but has no messages yet
    if (currentCount === 0 && isActive) {
      const loadingDiv = document.createElement('div');
      loadingDiv.className = 'message msg-system';
      loadingDiv.dataset.placeholder = 'initializing';
      loadingDiv.innerHTML = '<div class="msg-content">⏳ Initializing…</div>';
      scrollContainer.appendChild(loadingDiv);
    }

    // Update context bar with unified token counts
    updateContextBar(document.getElementById('subContextFill-' + name), displayMsgs, tokCount, maxTok);
  } else {
    // CRITICAL: Verify DOM actually contains lastCount child elements before appending.
    // If the container was cleared by another path (tab switch, retry, etc.) but
    // lastRenderedCount wasn't reset in time, appending would create duplicates.
    // BUG_0437: the ghost layer is a non-message child appended after the bubbles,
    // so it must be excluded here — otherwise a visible ghost keeps children.length
    // one above lastRenderedCount and this guard would force a full innerHTML=''
    // rebuild on every streaming frame (killing the incremental-append fast path).
    let actualChildCount = 0;
    for (let i = 0; i < scrollContainer.children.length; i++) {
      if (!scrollContainer.children[i].classList.contains('ghost-layer')) actualChildCount++;
    }
    if (actualChildCount !== lastCount) {
      // DOM is out of sync — do a full re-render instead of append
      scrollContainer.innerHTML = '';
      // Full rebuild destroyed any in-progress edit UI — clear stale editing
      // indices so later Save/Cancel don't mis-target a rebuilt bubble.
      state.editingIndex = null;
      state.editingInstance = null;
      const subConfig = getAgentConfig(name);
      subConfig.isGenerating = isActive;
      scrollContainer.appendChild(renderAgentConversation(name, displayMsgs, 1, null, subConfig));

      // Show a loading placeholder when agent is active but has no messages yet
      if (currentCount === 0 && isActive) {
        const loadingDiv = document.createElement('div');
        loadingDiv.className = 'message msg-system';
        loadingDiv.dataset.placeholder = 'initializing';
        loadingDiv.innerHTML = '<div class="msg-content">⏳ Initializing…</div>';
        scrollContainer.appendChild(loadingDiv);
      }

      // Update context bar since we just did a full re-render
      updateContextBar(document.getElementById('subContextFill-' + name), displayMsgs, tokCount, maxTok);
    } else {
      // Safe to append — DOM matches expected state
      // Remove loading placeholder if it exists (messages have arrived)
      if (currentCount > 0) {
        const existingPlaceholder = scrollContainer.querySelector('[data-placeholder="initializing"]');
        if (existingPlaceholder) {
          existingPlaceholder.remove();
        }
      }

      // Feature Plan #021: Before adding new messages, ensure the PREVIOUS last message
      // gets one final full render to ensure it's fully formatted (e.g. reasoning block finished).
      const prevMsgEl = lastMessageChild(scrollContainer);
      if (currentCount > lastCount && prevMsgEl) {
        const subConfig = getAgentConfig(name);
        // The previous message is by definition not the "actively generating" one anymore
        // if a new message has arrived.
        subConfig.isGenerating = false;
        updateBubbleContent(prevMsgEl, displayMsgs[lastCount - 1], subConfig);
      }

      const newMsgs = [];
      for (let i = lastCount; i < currentCount; i++) {
        newMsgs.push(displayMsgs[i]);
      }

      // OPTIMIZATION #2: Use direct DOM append for single messages to avoid DocumentFragment overhead.
      // For streaming deltas (commonly 1 message), direct append is faster than building a fragment.
      if (newMsgs.length === 1) {
        const subConfig = getAgentConfig(name);
        subConfig.isGenerating = isActive;
        const msgEl = createMessageEl(newMsgs[0], lastCount, subConfig);
        scrollContainer.appendChild(msgEl);
      } else {
        // Multiple messages — use DocumentFragment for efficiency
        const newIndexMap = [];
        for (let i = lastCount; i < currentCount; i++) {
          newIndexMap.push(i);
        }
        const subConfig = getAgentConfig(name);
        subConfig.isGenerating = isActive;
        scrollContainer.appendChild(renderAgentConversation(name, newMsgs, 1, newIndexMap, subConfig));
      }

      // OPTIMIZATION #4: Update context bar unconditionally (actual work is cheap - just updating a progress bar).
      // Removed per-agent throttling to reduce blocking during render cycle.
      const fillEl = document.getElementById('subContextFill-' + name);
      if (fillEl) {
        updateContextBar(fillEl, displayMsgs, tokCount, maxTok);
      }
    }

    // Use unified bubble content update with isGenerating passed via config.
    // lastMessageChild (not lastElementChild): the ghost layer may be the trailing
    // child, and this runs after appends where a new message sits after the prev ghost.
    const curMsgEl = lastMessageChild(scrollContainer);
    if (curMsgEl) {
      const subConfig = getAgentConfig(name);
      subConfig.isGenerating = isActive;
      updateBubbleContent(curMsgEl, displayMsgs[currentCount - 1], subConfig);
    }
  }
  panel.dataset.lastRenderedCount = currentCount;

  // Paint the ephemeral ghost layer AFTER the persisted bubbles (idempotent). Doing it
  // here means every non-early-return path refreshes it — including full rebuilds that
  // cleared scrollContainer.innerHTML. Recording the version tells the content-key
  // fast-path the layer is already current, so it skips redundant re-painting. (BUG_0437)
  paintGhostMessages(scrollContainer, name);
  panel.dataset.ghostVersion = String(ghostVersion(name));

  // Step 8: Auto-scroll using unified helper
  // requestAnimationFrame fires before all streaming content is rendered (stale scrollHeight),
  // causing scroll position to lag behind during rapid tool output/reasoning. Immediate execution
  // after DOM update ensures we use the current scrollHeight.
  if (subAgentScrollLocks[name] && isVisible) {
    const lock = subAgentScrollLocks[name];
    if (lock.locked) {
      // Force scroll to bottom
      scrollPanelToBottom(panel, name, true);
    } else if (!contentUnchanged) {
      // Only read scrollHeight (forces reflow) when content actually changed this tick.
      // This branch runs only when the lock is already off (user scrolled up); the
      // scroll-handler debounce (app.js:385-388) independently re-enables the lock on
      // any user scroll event, so skipping the read here cannot leave the scroll stuck.
      const atBottom = scrollContainer.scrollHeight - scrollContainer.scrollTop - scrollContainer.clientHeight < AUTO_SCROLL_THRESHOLD;
      if (atBottom) {
        // User scrolled back to bottom — re-enable auto-scroll
        lock.locked = true;
      }
    }
  }
}

function switchMainTab(tabId) {
  // Update tab buttons
  mainTabBar.querySelectorAll('.main-tab').forEach(t => t.classList.remove('active'));
  const activeTab = mainTabBar.querySelector(`.main-tab[data-tab="${tabId}"]`);
  if (activeTab) activeTab.classList.add('active');

  // Mark agent messages as read when switching to that tab
  if (tabId === 'sub-agent-messages') {
    markAllMessagesRead();
    renderAgentMessages(); // Re-render to show updated read state
  }

  // Re-fetch MCP config + status when the MCP Config tab is opened, so the textarea
  // always reflects on-disk truth (also serves as the clobber-refresh after any change).
  if (tabId === 'sub-' + MCP_CONFIG_TAB_NAME) {
    refreshMcpConfigPanel();
  }

  // Re-fetch stored schedules + the job list when the Scheduled Jobs tab is opened, so the
  // editor's full-replacement base always reflects on-disk truth.
  if (tabId === 'sub-' + SCHEDULED_JOBS_TAB_NAME) {
    refreshScheduledJobsPanel();
  }

  // Update panels — all tabs use the same dynamic panel system now
  mainTabPanels.querySelectorAll('.main-tab-panel').forEach(p => p.classList.remove('active'));

  const name = tabId.startsWith('sub-') ? tabId.slice(4) : tabId; // strip 'sub-' prefix (works for root too: sub-Maine → Maine)
  const panel = document.getElementById('panelSub-' + name);
  if (panel) {
    panel.classList.add('active');
    scrollPanelToBottom(panel, name, false);
  }

  state.activeSubTab = tabId;
  ActivityBar.setActiveTab();

  // Invalidate target panel's content key cache to force a full re-render.
  // Without this, if the agent didn't receive new messages while hidden,
  // the content key matches and ALL rendering is skipped (including activity bar
  // updates, context bar updates, and status bar updates). This ensures the
  // visible tab always gets a proper render on tab switch.
  if (panel) {
    delete panel.dataset.contentKey;
    delete panel.dataset.lastRenderedCount;
  }

  // Reset throttle timer so the new tab renders immediately
  state.genStats.lastSubAgentRender = 0;

  renderSubAgents();

  // Ensure active class is set on tab and panel after renderSubAgents()
  // (When switching to a brand-new agent, the tab/panel didn't exist when
  // we tried to add 'active' above — re-apply now that they've been created.)
  const targetTab = mainTabBar.querySelector(`.main-tab[data-tab="${tabId}"]`);
  if (targetTab) targetTab.classList.add('active');
  // Re-query in case panel was just created by renderSubAgents() for a new agent
  const finalPanel = document.getElementById('panelSub-' + name);
  if (finalPanel) finalPanel.classList.add('active');

  // Request fresh full state for the newly-visible agent tab so it renders
  // immediately with complete data (avoids waiting up to 60s for periodic force_full).
  _sendRequestState(name);
}

// Root tab is now created dynamically via renderSubAgents() — no static wiring needed

// ── Request-state helper: send request_state WS message with error handling ──
function _sendRequestState(instanceName) {
  try {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'request_state', instance: instanceName }));
    }
  } catch (e) {
    console.warn(`[stream] request_state send failed for ${instanceName}:`, e);
  }
}

// ── Resync helper: request full state immediately, then rate-limit repeats ───
function _maybeRequestState(instanceName, agentState) {
  // Send immediately on first detection (don't wait 5s), then rate-limit to
  // once per 5s while still stuck. This minimizes recovery latency.
  const now = Date.now();
  if (!agentState._resyncRequestedAt || now - agentState._resyncRequestedAt > 5000) {
    _sendRequestState(instanceName);
    agentState._resyncRequestedAt = now;
  }
}

// Rate-limited resync store for the NO-BASELINE case (see the WS delta fallback
// branch): when a (re)attached client receives a delta frame for an agent it has
// no baseline for, we request a full snapshot so it resyncs in ~1 round-trip
// instead of waiting up to ~60s for the periodic force_full. Keyed by instance
// name; one request per 5s (same cadence as _maybeRequestState).
const _noBaselineResyncAt = {};

// ── Agent selector ───────────────────────────────────────────────────────────

const settingAgentSelect = $('#setting-agent-select');
const settingToolsList = $('#setting-tools-list');
const settingSkillsList = $('#setting-skills-list');
const settingDelegatorWorkflow = $('#setting-delegator-workflow');
// Per-class delegator workflow booleans; server is authoritative. Absent = ON.
let agentDelegatorWorkflow = {};

// Per-agent always-load skill list (BUG_0572). Mirrors agentDisabledTools: server is
// authoritative, no localStorage. Keyed by agent.name -> list[str] of skill names that
// are always injected. An agent ABSENT from this map means "use the server-side default"
// (Self-Augmentation); a PRESENT-but-empty [] means "none" (Self-Aug off for this agent).
let agentAutoLoadSkills = {};
// Server's DEFAULT_AUTO_LOAD_SKILLS (from ps.auto_load_skills_default). A class ABSENT from
// agentAutoLoadSkills loads THIS, not nothing — so the UI must show it checked and the first
// toggle must start from it (else checking one skill silently drops the default).
let autoLoadSkillsDefault = [];

if (!localStorage.getItem('agent-cascade-tools-migrated-v2')) {
  localStorage.removeItem('agent-cascade-disabled-tools');
  localStorage.setItem('agent-cascade-tools-migrated-v2', '1');
}

let agentDisabledTools = JSON.parse(localStorage.getItem('agent-cascade-disabled-tools') || localStorage.getItem('qwen-disabled-tools') || '{}');

function renderAgentSelect() {
  if (agentSelect) agentSelect.innerHTML = '';
  if (settingAgentSelect) settingAgentSelect.innerHTML = '';

  let updatedDisabledTools = false;

  for (const agent of state.agents) {
    if (!agentDisabledTools[agent.name] && agent.tools) {
      const defaultTools = agent.default_tools || agent.tools;
      agentDisabledTools[agent.name] = agent.tools.filter(t => !defaultTools.includes(t));
      updatedDisabledTools = true;
    }

    if (agentSelect) {
      const opt = document.createElement('option');
      opt.value = agent.index;
      opt.textContent = agent.name;
      if (agent.index === state.agentIndex) opt.selected = true;
      agentSelect.appendChild(opt);
    }
    if (settingAgentSelect) {
      const opt2 = document.createElement('option');
      opt2.value = agent.index;
      opt2.textContent = agent.name;
      if (agent.index === state.viewingAgentIndex) opt2.selected = true;
      settingAgentSelect.appendChild(opt2);
    }
  }

  // Server is authoritative for disabled_tools (Batch B) — no localStorage write.
  renderToolsForSelectedAgent();
  // Same first-load guarantee for the Auto-Load Skills panel: render now (not only on a
  // select change / later frame) so an absent class shows the server default checked at once.
  renderSkillsForSelectedAgent();
  renderDelegatorWorkflowForSelectedAgent();
}

function renderDelegatorWorkflowForSelectedAgent() {
  if (!settingDelegatorWorkflow || !settingAgentSelect) return;
  const idx = parseInt(settingAgentSelect.value);
  if (isNaN(idx)) return;
  const agent = state.agents.find(a => a.index === idx);
  if (!agent || String(agent.name).toLowerCase() !== 'orchestrator') {
    settingDelegatorWorkflow.innerHTML =
      '<div style="color: var(--text-muted); font-size: 12px;">Delegator workflow applies to orchestrators only.</div>';
    return;
  }
  const enabled = agent.name in agentDelegatorWorkflow ? Boolean(agentDelegatorWorkflow[agent.name]) : true;
  settingDelegatorWorkflow.innerHTML = `
    <label class="setting-field toggle-field">
      <span>Load delegator workflow</span>
      <input type="checkbox" class="delegator-workflow-toggle" data-agent="${escapeHtml(agent.name)}" ${enabled ? 'checked' : ''} />
    </label>`;
  const chk = settingDelegatorWorkflow.querySelector('.delegator-workflow-toggle');
  if (chk) chk.addEventListener('change', handleDelegatorWorkflowToggleChange);
}

function handleDelegatorWorkflowToggleChange(e) {
  agentDelegatorWorkflow[e.target.dataset.agent] = Boolean(e.target.checked);
  queueSettingChange('delegator_workflow', { ...agentDelegatorWorkflow });
}

function renderToolsForSelectedAgent() {
  if (!settingToolsList || !settingAgentSelect) return;
  const idx = parseInt(settingAgentSelect.value);
  if (isNaN(idx)) return;
  const agent = state.agents.find(a => a.index === idx);

  if (!agent || !agent.tools || agent.tools.length === 0) {
    settingToolsList.innerHTML = '<div style="color: var(--text-muted); font-size: 12px;">No tools available for this agent.</div>';
    return;
  }

  const disabled = agentDisabledTools[agent.name] || [];

  settingToolsList.innerHTML = agent.tools.map(toolName => `
    <label class="setting-field toggle-field">
      <span>${escapeHtml(toolName)}</span>
      <input type="checkbox" class="tool-toggle" data-agent="${escapeHtml(agent.name)}" data-tool="${escapeHtml(toolName)}" ${!disabled.includes(toolName) ? 'checked' : ''} />
    </label>
  `).join('');

  // ── Event Delegation (single listener on container, no per-checkbox leaks) ──
  if (!toolsDelegationAttached) {
    toolsDelegationAttached = true;
    settingToolsList.addEventListener('change', handleToolToggleChange);
  }
}

// ── Delegated event handler for tool toggles ────────────────────────────────
let toolsDelegationAttached = false; // Guard against accumulating listeners on settingToolsList

function handleToolToggleChange(e) {
  const chk = e.target.closest('.tool-toggle');
  if (!chk) return;
  const aName = chk.dataset.agent;
  const tName = chk.dataset.tool;
  if (!agentDisabledTools[aName]) agentDisabledTools[aName] = [];
  if (!e.target.checked) {
    if (!agentDisabledTools[aName].includes(tName)) agentDisabledTools[aName].push(tName);
  } else {
    agentDisabledTools[aName] = agentDisabledTools[aName].filter(t => t !== tName);
  }
  // Server is authoritative — send the updated map via the delta pipeline.
  queueSettingChange('disabled_tools', { ...agentDisabledTools });
}

// ── Auto-Load Skills (BUG_0572) ────────────────────────────────────────────────
// Per-agent-class "always-load" skill list, rendered as a plain textarea (one skill name
// per line) instead of a per-skill checkbox grid — the registry has 1000+ skills, so a
// toggle list is unusable. An ABSENT class loads the server default (autoLoadSkillsDefault,
// e.g. ['self-augmentation']); a PRESENT list is used verbatim ([] = "none"). Skill names
// are matched by text only — a typo simply won't match, so be it (no client-side registry
// validation; the backend filters what it can).
function renderSkillsForSelectedAgent() {
  if (!settingSkillsList || !settingAgentSelect) return;
  const idx = parseInt(settingAgentSelect.value);
  if (isNaN(idx)) return;
  const agent = state.agents.find(a => a.index === idx);
  if (!agent) return;

  // An agent PRESENT in the map renders its stored list verbatim (an explicit [] means
  // "none"). An agent ABSENT loads the server default, so seed the textarea from
  // autoLoadSkillsDefault (e.g. ['self-augmentation']) — display only; the map stays absent
  // until a real edit materializes it. [] is truthy, so a present-but-empty [] stays [].
  const autoLoad = agentAutoLoadSkills[agent.name] || autoLoadSkillsDefault;
  const value = (autoLoad || []).join('\n');

  settingSkillsList.innerHTML = `
    <textarea id="skillListInput" class="sidebar-input" autocomplete="off" rows="8"
      style="resize: vertical;" placeholder="self-augmentation">${escapeHtml(value)}</textarea>
    <div style="color:var(--text-muted);font-size:11px;margin-top:4px;line-height:1.5;">
      <strong>Auto-load skills</strong> — one skill name per line (injected into this agent
      class's context on every call).<br>
      • Default is <code>self-augmentation</code>; leave it as-is for normal use.<br>
      • Add a line for each extra skill to always load; clear the box to load <em>none</em>.<br>
      • Names are matched by text — a name that isn't a real skill simply won't match.
    </div>
  `;

  // The textarea is recreated on every render (innerHTML), so attach a fresh listener each
  // time — no accumulation (the prior element is discarded with the old innerHTML).
  const input = settingSkillsList.querySelector('#skillListInput');
  if (input) input.addEventListener('change', handleSkillListChange);
}

function handleSkillListChange(e) {
  const idx = parseInt(settingAgentSelect.value);
  if (isNaN(idx)) return;
  const agent = state.agents.find(a => a.index === idx);
  if (!agent) return;
  const aName = agent.name;
  // One skill per line: trim each, drop empties, order-preserving dedup. An empty box yields
  // [] (explicit "none"), distinct from an ABSENT class (which uses the global default).
  // Names are matched by text only — no registry check (a miss simply won't match).
  const list = [...new Set((e.target.value || '').split('\n').map(s => s.trim()).filter(Boolean))];
  agentAutoLoadSkills[aName] = list;
  queueSettingChange('auto_load_skills', { ...agentAutoLoadSkills });
}

if (settingAgentSelect) {
  settingAgentSelect.addEventListener('change', (e) => {
    state.viewingAgentIndex = parseInt(e.target.value);
    renderToolsForSelectedAgent();
    renderSkillsForSelectedAgent();
    renderDelegatorWorkflowForSelectedAgent();
  });
}

// Settings Tabs
document.querySelectorAll('.settings-tab').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.settings-tab').forEach(t => t.classList.remove('active'));
    document.querySelectorAll('.settings-tab-panel').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    const panel = document.getElementById(btn.dataset.tab);
    if (panel) panel.classList.add('active');
  });
});

// Sub-tabs within Agent & Tools panel (System vs Per Agent)
document.querySelectorAll('.settings-sub-tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.settings-sub-tab-btn').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.settings-sub-panel').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    // Use data-target attribute to explicitly link button to its panel (more maintainable than string concatenation)
    const targetPanel = document.getElementById(btn.dataset.target);
    if (targetPanel) targetPanel.classList.add('active');
  });
});

// ── Controls ─────────────────────────────────────────────────────────────────

function updateControls() {
  const isGenerating = state.generating;

  // Only do destructive innerHTML/body classList changes when generating state actually changes
  if (state._lastIsGenerating !== isGenerating) {
    if (isGenerating) {
      sendBtn.classList.add('inject-mode');
      sendBtn.title = 'Inject message into active agent (Enter)';
      // Update the active agent's tab icon to show pulse indicator only if actively streaming.
      // renderSubAgents() also handles icon updates but is throttled (~200ms); this provides instant visual feedback when generation starts/stops.
      const activeAgentName = getActiveAgentName();
      const activeTabEl = mainTabBar.querySelector(`.main-tab[data-tab="${getAgentTabId(activeAgentName)}"]`);
      if (activeTabEl) {
        const iconContainer = activeTabEl.querySelector('.tab-icon-container');
        if (iconContainer) {
          const agentData = state.subAgents[activeAgentName];
          const icon = agentData?.agent_class === 'orchestrator' ? '💬' : '🤖';
          const isStreaming = agentData?.is_partial ?? false;
          const agentState = (agentData?.agent_state || 'idle').toLowerCase();
          // A held agent (per-instance halt or global pause) is parked at a boundary — suppress the pulse.
          const shouldShowDot = !['idle', 'terminated'].includes(agentState) && !(agentData?.is_halted ?? false) && !state.paused;
          const prevActive = activeTabEl.dataset.isActive === 'true';
          const prevStreaming = activeTabEl.dataset.isStreaming === 'true';
          if (prevActive !== shouldShowDot || (shouldShowDot && prevStreaming !== isStreaming)) {
            if (shouldShowDot) {
              const pulseClass = isStreaming ? 'sub-tab-pulse' : 'sub-tab-pulse static';
              iconContainer.innerHTML = '<span class="' + pulseClass + '"></span> ' + `<span class="main-tab-icon">${icon}</span>`;
            } else {
              iconContainer.innerHTML = `<span class="main-tab-icon">${icon}</span>`;
            }
            activeTabEl.dataset.isActive = String(shouldShowDot);
            activeTabEl.dataset.isStreaming = String(isStreaming);
          }
        }
      }
      resetBtn.disabled = true;
      document.body.classList.add('is-generating');
    } else {
      sendBtn.classList.remove('inject-mode');
      sendBtn.title = 'Send (Enter)';
      // Restore active agent tab icon, showing pulse only if actively streaming.
      const activeAgentName = getActiveAgentName();
      const activeTabEl = mainTabBar.querySelector(`.main-tab[data-tab="${getAgentTabId(activeAgentName)}"]`);
      if (activeTabEl) {
        const iconContainer = activeTabEl.querySelector('.tab-icon-container');
        if (iconContainer) {
          const agentData = state.subAgents[activeAgentName];
          const icon = agentData?.agent_class === 'orchestrator' ? '💬' : '🤖';
          const isStreaming = agentData?.is_partial ?? false;
          const agentState = (agentData?.agent_state || 'idle').toLowerCase();
          // A held agent (per-instance halt or global pause) is parked at a boundary — suppress the pulse.
          const shouldShowDot = !['idle', 'terminated'].includes(agentState) && !(agentData?.is_halted ?? false) && !state.paused;
          const prevActive = activeTabEl.dataset.isActive === 'true';
          const prevStreaming = activeTabEl.dataset.isStreaming === 'true';
          if (prevActive !== shouldShowDot || (shouldShowDot && prevStreaming !== isStreaming)) {
            if (shouldShowDot) {
              const pulseClass = isStreaming ? 'sub-tab-pulse' : 'sub-tab-pulse static';
              iconContainer.innerHTML = '<span class="' + pulseClass + '"></span> ' + `<span class="main-tab-icon">${icon}</span>`;
            } else {
              iconContainer.innerHTML = `<span class="main-tab-icon">${icon}</span>`;
            }
            activeTabEl.dataset.isActive = String(shouldShowDot);
            activeTabEl.dataset.isStreaming = String(isStreaming);
          }
        }
      }
      resetBtn.disabled = false;
      document.body.classList.remove('is-generating');
    }
    state._lastIsGenerating = isGenerating;
  }
  // Held-session signals (computed once, reused for buttons + status line). A globally-paused pool
  // OR a per-instance halt both hold the active session at a clean boundary, so the session may be
  // safely reset/refreshed while held. `is_halted` is per-instance only; global pause is a separate
  // signal (is-instance-halted-is-per-instance-only). Genuine halt is surfaced in the status line.
  const activeInstance = getActiveInstanceName();
  const activeAgentData = state.subAgents[activeInstance];
  const isHalted = !!activeAgentData?.is_halted;
  const isPaused = !!state.paused;
  // Check if ANY agent is genuinely halted (per-instance compression/stop, not global pause)
  const anyHalted = Object.values(state.subAgents).some(a => a?.is_halted);

  if (stopBtn) stopBtn.style.opacity = state.generating ? '1' : '0.4';
  sendBtn.disabled = !state.connected;
  const activeMsgs = state.subAgents[getActiveAgentName()]?.messages || [];
  continueBtn.disabled = state.generating || activeMsgs.length === 0;
  const refreshBtn = document.getElementById('refreshBtn');
  const mainRB = document.getElementById('mainRetryBtn');
  const retryDisabled = state.generating || activeMsgs.length === 0;

  // New Session (`stacks_new`) parks the active stack and force-halts a running fleet's in-flight
  // turns (snapshot.park_active_stack), so the session buttons unlock only while held AND with no
  // instance still actively streaming — a held active agent must not free them over a live sibling.
  const anyAgentActive = Object.values(state.subAgents).some(a => a && a.active);
  const sessionUnlock = (isHalted || isPaused) && !anyAgentActive;

  if (refreshBtn) refreshBtn.disabled = state.generating && !sessionUnlock;
  if (mainRB) mainRB.disabled = retryDisabled;

  // New Session (resetBtn) is enable/disable-locked inside the `_lastIsGenerating` guard above,
  // which only fires when `generating` CHANGES. Override it here so a halt/pause toggle alone —
  // which never flips `generating` (pause_fix) — still refreshes it.
  resetBtn.disabled = state.generating && !sessionUnlock;

  // Show genuine halt first, then global pause, else generation — prevents misleading "Generating..." when stuck
  statusText.textContent = anyHalted ? '⏸ Halted' : (isPaused ? '⏸ Paused' : (state.generating ? 'Generating...' : ''));

  // Pause/resume button is the GLOBAL tool-hold control: driven purely by pause state.
  if (pauseBtn) {
    pauseBtn.textContent = isPaused ? '▶️ Resume' : '⏸ Pause';
  }

  // Sync terminate button visibility — unified active check
  const terminateBtn = document.getElementById('terminateBtn');
  if (terminateBtn) {
    const isInstanceActive = activeAgentData?.active ?? state.generating;
    terminateBtn.style.display = isInstanceActive ? 'inline-flex' : 'none';
  }

  // KV Save/Load buttons — always visible and always enabled. They were previously
  // gated on the backend per-instance kv_state_capable flag (only populated during a
  // real LLM call, so they vanished after restart) and disabled while generating /
  // in-flight. Both gates are gone by design: it's the user's choice to save/load at
  // any time; the server still refuses an impossible op with a toast.
  if (saveKvBtn && loadKvBtn) {
    saveKvBtn.style.display = 'inline-flex';
    loadKvBtn.style.display = 'inline-flex';
  }

  // BUG_0461 park/resume are stack-swap-only: reveal them only when the capability is on,
  // so a non-swap build never shows a control the server would reject. This is the HARD
  // capability gate (ENABLE_STACK_SWAP), NOT the pause-state toggle — required so the UI
  // stays correct on ENABLE_STACK_SWAP=off builds.
  if (parkBtn && resumeBtn) {
    const parkVisible = state.stackSwapEnabled ? 'inline-flex' : 'none';
    if (parkBtn.style.display !== parkVisible) parkBtn.style.display = parkVisible;
    if (resumeBtn.style.display !== parkVisible) resumeBtn.style.display = parkVisible;
  }

  chatInput.placeholder = state.generating
    ? 'Inject a message into the active agent...'
    : 'Send a message...';

  if (sessionNameInput && document.activeElement !== sessionNameInput) {
    sessionNameInput.value = state.sessionName;
  }
}

// ── Auto-resize textarea ─────────────────────────────────────────────────────

function autoResize(el) {
  if (!el) return;

  // Preserve cursor position before any layout-changing operations.
  // Setting height='auto' can shift the line the caret is on, causing it to jump.
  const selStart = el.selectionStart;
  const selEnd = el.selectionEnd;

  // Always assign explicit pixel height — even if unchanged, this prevents
  // latent bugs where the textarea ends up with 'auto' and inconsistent sizing.
  el.style.height = 'auto';
  el.style.height = Math.min(el.scrollHeight, 200) + 'px';

  // Restore cursor position after resize completes.
  el.selectionStart = selStart;
  el.selectionEnd = selEnd;
}

function estimateTokens(text) {
  if (!text) return 0;
  let imageTokens = 0;

  // 1. Detect and strip base64 image patterns (markdown format)
  // Handles both standard data: URIs and raw base64 (common in tool results)
  const imageRegex = /!\[(.*?)\]\((?:data:image\/[^;]+;base64,)?[a-zA-Z0-9+/=]{50,}\)/g;

  // 2. Also catch raw large base64 blobs not in markdown format (e.g. raw tool outputs)
  const rawBlobRegex = /(?:data:image\/[^;]+;base64,)?[a-zA-Z0-9+/=]{500,}/g;

  const visionEnabled = (typeof settingVisionEnabled !== 'undefined' && settingVisionEnabled) ? settingVisionEnabled.checked : false;

  let cleanedText = text.replace(imageRegex, (match, alt) => {
    if (visionEnabled) imageTokens += 255;
    return `[Image: ${alt}]`;
  });

  cleanedText = cleanedText.replace(rawBlobRegex, () => {
    // If it's a huge raw blob, we still treat it as a potential image/data block
    if (visionEnabled) imageTokens += 255;
    return '[DATA BLOB]';
  });

  // Prose estimation: average 1 token ≈ 4.86 characters
  return Math.ceil(cleanedText.length / 4.86) + imageTokens;
}

/**
 * Format token count with K/M suffixes for compact display.
 * @param {number} count - Token count to format
 * @returns {string} Formatted string (e.g., "1K", "1.5K", "2.3M")
 */
function formatTokenCount(count) {
  // Defensive: handle negative or NaN values
  if (count < 0 || isNaN(count)) count = 0;

  if (count >= 1000000) {
    return (count / 1000000).toFixed(1).replace(/\.0$/, '') + 'M';
  } else if (count >= 1000) {
    return (count / 1000).toFixed(1).replace(/\.0$/, '') + 'K';
  }
  return String(count);
}

/**
 * Update the context bar fill and numeric counter display for an agent tab.
 * @param {HTMLElement} barEl - The .context-bar-fill element to update
 * @param {Array} msgs - Message array (unused but kept for API compatibility)
 * @param {number} overrideTokens - Token count to use, or falls back to cached value
 * @param {number} overrideMax - Max token context limit from backend
 */
function updateContextBar(barEl, msgs, overrideTokens, overrideMax) {
  if (!barEl) return;

  const tokens = overrideTokens || 0;
  // Prioritize the per-agent max_tokens from the backend (actual model context limit).
  // Fall back to the UI setting only if the backend didn't provide a value, then to a hardcoded default.
  const maxContext = (overrideMax && overrideMax > 0) ? overrideMax :
                     ((settingMaxContext && settingMaxContext.value) ? parseInt(settingMaxContext.value) : 32768);

  const pct = Math.min(100, Math.max(0, (tokens / maxContext) * 100));
  barEl.style.width = pct + '%';

  // Update tooltip with full numeric values
  barEl.title = `${tokens} / ${maxContext} tokens`;

  if (pct > 90) {
    barEl.className = 'context-bar-fill danger';
  } else if (pct > 75) {
    barEl.className = 'context-bar-fill warning';
  } else {
    barEl.className = 'context-bar-fill';
  }

  // Update or create the numeric counter display on the right side of the context bar
  const contextBarContainer = barEl.parentElement;
  if (contextBarContainer) {
    let counterEl = contextBarContainer.querySelector('.context-bar-counter');
    if (!counterEl) {
      counterEl = document.createElement('span');
      counterEl.className = 'context-bar-counter';
      contextBarContainer.appendChild(counterEl);
    }
    // Display percentage: show at least 1% for any non-zero token usage
    const pctDisplay = Math.round(pct) || (tokens > 0 ? 1 : 0);
    // Display: "used / max (percentage%)" with formatted token counts
    counterEl.textContent = `${formatTokenCount(tokens)} / ${formatTokenCount(maxContext)} (${pctDisplay}%)`;
  }
}

function updateAllContextBars() {
  const sa = state.subAgents;
  for (const name of Object.keys(sa)) {
    const fillEl = document.getElementById('subContextFill-' + name);
    if (fillEl) {
      const agentData = sa[name];
      const displayMsgs = agentData?.messages || [];
      // Unified token counts: use agent-level stats if available, fall back to global
      const tokCount = agentData?.total_tokens ?? state.totalTokens;
      const maxTok = agentData?.max_tokens ?? state.maxTokens;
      updateContextBar(fillEl, displayMsgs, tokCount, maxTok);
    }
  }
}

function resetGenStats() {
  const saStartCounts = {};
  if (state.subAgents) {
    for (const name in state.subAgents) {
      saStartCounts[name] = (state.subAgents[name].messages || []).length;
    }
  }

  state.genStats = {
    startTime: performance.now(),
    firstTokenTime: 0,
    lastTokenTime: 0,
    activeGenTime: 0,
    startMsgCount: (state.subAgents[getActiveAgentName()]?.messages || []).length,
    measuredAgent: getActiveAgentName(), // Track which agent's msgs are passed as main param
    saStartCounts: saStartCounts,
    tokenCount: 0,
    active: true,
    // Reset throttle timestamps at generation start for fresh timing windows
    lastGenStatsUpdate: 0,
    lastSubAgentRender: 0,
    lastSubAgentRenderDuration: 0,
    lastContextBarUpdate: 0,
    lastControlsUpdate: 0,
    lastTelemetryUpdate: 0,
  };
  if (statusTokensSec) statusTokensSec.textContent = '— t/s';
  if (statusGenInfo) statusGenInfo.textContent = 'Starting...';
}

function updateGenStats(msgs, isFinal = false) {
  if (!state.genStats.active) return;
  if (!statusTokensSec || !statusGenInfo) return;

  // Extremely lightweight token calculation: only look at new messages in this turn
  // and use basic length division (O(1) string length reads) instead of regex
  let currentGenLength = 0;

  // 1. Main Agent Tokens
  const startIdx = state.genStats.startMsgCount || 0;
  for (let i = startIdx; i < msgs.length; i++) {
    const m = msgs[i];
    if (m.role !== 'user' && m.role !== 'function') {
      currentGenLength += (m.content || '').length + (m.reasoning_content || '').length;
      if (m.function_call) {
        currentGenLength += (m.function_call.name || '').length + (typeof m.function_call.arguments === 'string' ? m.function_call.arguments.length : JSON.stringify(m.function_call.arguments || '').length);
      }
    }
  }

  // 2. Sub-Agent Tokens (exclude the agent whose msgs were passed as main param)
  const measuredAgent = state.genStats.measuredAgent || getSessionPrimaryInstanceName();
  if (state.subAgents) {
    for (const name in state.subAgents) {
      if (name === measuredAgent) continue; // Agent handled via msgs param above
      const saMsgs = state.subAgents[name].messages || [];
      const saStart = (state.genStats.saStartCounts && state.genStats.saStartCounts[name]) || 0;
      for (let i = saStart; i < saMsgs.length; i++) {
        const m = saMsgs[i];
        if (m.role !== 'user' && m.role !== 'function') {
          currentGenLength += (m.content || '').length + (m.reasoning_content || '').length;
          if (m.function_call) {
            currentGenLength += (m.function_call.name || '').length + (typeof m.function_call.arguments === 'string' ? m.function_call.arguments.length : JSON.stringify(m.function_call.arguments || '').length);
          }
        }
      }
    }
  }

  const currentGenTokens = Math.ceil(currentGenLength / 3.5);
  const now = performance.now();

  if (currentGenTokens > state.genStats.tokenCount) {
    if (state.genStats.firstTokenTime === 0) {
      state.genStats.firstTokenTime = now;
      state.genStats.lastTokenTime = now;
      state.genStats.activeGenTime = 0;
    } else {
      const delta = now - state.genStats.lastTokenTime;
      // Cap the time addition to avoid destroying TPS during tool execution pauses
      state.genStats.activeGenTime += Math.min(delta, 2000);
      state.genStats.lastTokenTime = now;
    }
    state.genStats.tokenCount = currentGenTokens;
  }

  const totalTime = (now - state.genStats.startTime) / 1000;

  if (state.genStats.firstTokenTime > 0) {
    const activeGenTimeSec = state.genStats.activeGenTime / 1000;
    const tps = activeGenTimeSec > 0 ? state.genStats.tokenCount / activeGenTimeSec : 0;
    statusTokensSec.textContent = `${tps.toFixed(1)} t/s`;

    const ttft = (state.genStats.firstTokenTime - state.genStats.startTime) / 1000;
    if (isFinal) {
      statusGenInfo.textContent = `${state.genStats.tokenCount} tokens in ${totalTime.toFixed(1)}s (TPS: ${tps.toFixed(1)}, TTFT: ${ttft.toFixed(2)}s)`;
    } else {
      statusGenInfo.textContent = `Generating... ${state.genStats.tokenCount} tokens (${totalTime.toFixed(1)}s)`;
    }
  } else {
    statusGenInfo.textContent = `Waiting for LLM... (${totalTime.toFixed(1)}s)`;
  }
}

function getActivityPreview(msg) {
  if (!msg) return 'Streaming...';

  // Tool calls: show tool name + tail of arguments being generated
  if (msg.function_call) {
    const fc = msg.function_call;
    const name = fc.name || 'tool';
    const args = typeof fc.arguments === 'string' ? fc.arguments : JSON.stringify(fc.arguments || '');
    if (args.length > 0) {
      return `🛠️ ${name}: ${getLastWords(args.slice(-300), 20)}`;
    }
    return `🛠️ Calling ${name}...`;
  }

  // Tool results (FUNCTION role): show which tool completed + brief result preview
  if (msg.role === 'function') {
    const name = msg.name || 'tool';
    const content = (msg.content || '').trim();
    if (content.length > 0) {
      return `✅ ${name}: ${getLastWords(content.slice(-300), 15)}`;
    }
    return `✅ ${name} completed`;
  }

  // Regular content or reasoning — slice only the last 300 chars (avoids full-string concat).
  const c = msg.content || '';
  const r = msg.reasoning_content || '';
  let text;
  if (c.length >= 300) {
    text = c.slice(-300);
  } else {
    text = r.slice(-(300 - c.length)) + c;
  }
  return getLastWords(text, 20) || 'Streaming...';
}

function getLastWords(text, count) {
  if (!text) return '';
  // Remove markdown syntax for cleaner activity display
  const clean = text.replace(/[#*`_\[\]()]/g, ' ').replace(/\s+/g, ' ').trim();
  const words = clean.split(' ');
  if (words.length <= count) return clean;
  return '... ' + words.slice(-count).join(' ');
}

// ── Utilities ────────────────────────────────────────────────────────────────

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatMultimodalContent(text) {
  if (typeof text !== 'string') return text;
  const visionEnabled = settingVisionEnabled ? settingVisionEnabled.checked : false;
  if (visionEnabled) return text;

  // Vision disabled: strip image base64 (the model can't see them), leaving a
  // text placeholder. This regex is intentionally image-ONLY: audio/video have no
  // client-side toggle, so they are always passed through for the backend to save
  // and feed to audio/video-capable adapters. Stripping them here would silently
  // drop audio/video input for models that DO support it.
  // The alt group is [^\]]* (not lazy .*) so a match can never cross a ']' and
  // swallow an adjacent audio/video reference that precedes an image in the text.
  const imageRegex = /!\[([^\]]*)\]\((data:image\/[^;]+;base64,[a-zA-Z0-9+/=]+)\)/g;
  return text.replace(imageRegex, "[Image: $1]");
}



// ── Image Handling ───────────────────────────────────────────────────────────

// Insert a media markdown reference (caret-aware). `type` is the modality
// ('image' | 'audio' | 'video'); `ref` is the media target — for user-attached
// media this is a local file path returned by /api/media/upload (upload-then-
// reference); other producers may still pass a data-URI. The emitted markdown
// matches the backend _MEDIA_DATA_RE shape: ![filename](<ref>).
// `[`/`]` in the filename are neutralised to '_' so the alt text never breaks the
// `![...](...)` delimiter. The backend's alt group is `[^\]]*`, so unescaped `]`
// (e.g. Windows duplicate names like "photo[1].png") would otherwise make BOTH the
// client vision-off strip and the backend parser miss the reference and leak the
// raw reference. No-op for normal filenames, so output is byte-identical for them.
function insertMediaMarkdown(type, ref, filename) {
  const safeName = String(filename).replace(/[[\]]/g, '_');
  const markdown = `![${safeName}](${ref})`;
  const startPos = chatInput.selectionStart;
  const endPos = chatInput.selectionEnd;
  const text = chatInput.value;
  chatInput.value = text.substring(0, startPos) + markdown + text.substring(endPos);

  // Resize first, then set selection — setting height='auto' can shift layout
  // and invalidate caret position if we set selection before resize.
  autoResize(chatInput);
  chatInput.selectionStart = chatInput.selectionEnd = startPos + markdown.length;
  chatInput.focus();
}

// Single source of truth for the AUDIO/VIDEO extension vocabulary on the client.
// audio/video keys mirror agent_cascade/utils/media_utils.py::_MEDIA_EXTS_BY_MODALITY;
// images are intentionally NOT listed here — mediaModality gates them by MIME (image/*),
// or the separate ATTACH_IMAGE_EXTS when MIME is absent; they are re-encoded server-side.
// Used to reject audio/video attachments whose extension is outside the backend's
// accepted set (the decode path depends on the container).
// NOTE (accepted != decodable): the omni server (llama.cpp MiniAudio) only DECODES
// wav/mp3/flac; audio/video entries like ogg/m4a/opus are ACCEPTED here and transcoded
// to mono MP3 at the backend encode boundary (utils.utils::normalize_audio_to_mp3),
// so the server still receives a container it can decode. Do not narrow this list.
const MEDIA_EXTS_BY_MODALITY = {
  audio: ['mp3', 'wav', 'ogg', 'm4a', 'flac', 'opus'],
  video: ['mp4', 'webm', 'mkv', 'mov', 'avi'],
};

// SINGLE SOURCE for the file -> insert-mode decision on the client.
// ATTACH_DOC_EXTS mirrors agent_cascade/tools/simple_doc_parser.py::PARSER_SUPPORTED_FILE_TYPES.
// ATTACH_IMAGE_EXTS mirrors agent_cascade/utils/media_utils.py::_MEDIA_EXTS_BY_MODALITY['image'].
// audio/video reuse MEDIA_EXTS_BY_MODALITY above. Keep all four in sync with the backend.
const ATTACH_DOC_EXTS = ['pdf', 'docx', 'pptx', 'md', 'txt', 'html', 'csv', 'tsv', 'xlsx', 'xls'];
const ATTACH_IMAGE_EXTS = ['jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp'];
// ATTACH_CODE_EXTS is a CLIENT-SIDE text-read allowlist (mode 'code' reads file.text() and
// inserts it directly); it is NOT the backend /api/parse doc-parser list, so it legitimately
// diverges from ATTACH_DOC_EXTS. Checked last so real docs/media always win.
const ATTACH_CODE_EXTS = [
  'py', 'js', 'jsx', 'ts', 'tsx', 'mjs', 'cjs', 'json', 'yaml', 'yml', 'toml',
  'sh', 'bash', 'zsh', 'bat', 'cmd', 'ps1',
  'c', 'h', 'cpp', 'cc', 'cs', 'java', 'go', 'rs', 'rb', 'php', 'swift', 'scala',
  'sql', 'r', 'lua', 'css', 'scss', 'xml', 'ini', 'cfg', 'conf', 'env', 'properties',
  'proto', 'graphql', 'vue', 'svelte', 'make', 'dockerfile',
];

// Single source of truth for media modality: MIME prefix first (authoritative), then
// extension fallback for MIME browsers may omit. Mirrors the server's _classify_upload
// (api_server.py) priority. Used by BOTH classifyAttachFile (router) and processMediaFile
// (executor), so the two can never disagree on a file's modality.
function mediaModality(file) {
  if (!file) return null;
  const type = typeof file.type === 'string' ? file.type : '';
  if (type.startsWith('image/')) return 'image';
  if (type.startsWith('audio/')) return 'audio';
  if (type.startsWith('video/')) return 'video';
  const ext = (typeof file.name === 'string' ? file.name : '')
    .match(/\.([a-z0-9]+)$/i);
  if (!ext) return null;
  const e = ext[1].toLowerCase();
  if (ATTACH_IMAGE_EXTS.includes(e)) return 'image';
  if (MEDIA_EXTS_BY_MODALITY.audio.includes(e)) return 'audio';
  if (MEDIA_EXTS_BY_MODALITY.video.includes(e)) return 'video';
  return null;
}

// Pure router: returns { mode: 'media'|'doc'|'code'|'unknown', modality }. No DOM.
// Priority mirrors the server's _classify_upload (MIME first, then extension), and
// checks media -> doc -> code -> unknown so real media and docs always beat 'code'.
function classifyAttachFile(file) {
  if (!file || typeof file.name !== 'string') return { mode: 'unknown', modality: null };
  const ext = (file.name.match(/\.([a-z0-9]+)$/i) || [, ''])[1].toLowerCase();
  // 1. Media (MIME-first then ext fallback) via the shared mediaModality source.
  const m = mediaModality(file);
  if (m) return { mode: 'media', modality: m };
  // 2. Documents (backend /api/parse).
  if (ATTACH_DOC_EXTS.includes(ext)) return { mode: 'doc', modality: 'doc' };
  // 3. Known text/code files — read as plain text on the client (never sent to /api/parse).
  if (ATTACH_CODE_EXTS.includes(ext)) return { mode: 'code', modality: 'code' };
  return { mode: 'unknown', modality: null };
}

function processMediaFile(file) {
  const modality = mediaModality(file);
  if (!modality) return;

  // mediaModality() already gates media by MIME prefix then the extension allowlists,
  // mirroring the server's _classify_upload — so images are accepted via any image/* MIME
  // (re-encoded server-side, any PIL-openable format) or a recognized image extension, and
  // audio/video only via their container allowlists. No redundant re-check here.

  const statusText = document.getElementById('statusText');
  if (statusText) statusText.textContent = `Uploading ${modality} ${file.name}...`;

  const formData = new FormData();
  formData.append('file', file);

  // Upload-then-reference: the server saves the file and returns a local path;
  // we insert a path reference (NOT base64). Raw base64 is produced only at the
  // adapter boundary. This sidesteps the chat WS frame size cap for all media.
  fetch('/api/media/upload', { method: 'POST', body: formData })
    .then(resp => {
      if (!resp.ok) return resp.json().then(j => { throw new Error(j.message || resp.statusText); });
      return resp.json();
    })
    .then(data => {
      if (!data.path) throw new Error('No path returned');
      insertMediaMarkdown(modality, data.path, file.name || modality);
    })
    .catch(err => {
      showInSystemToastBar(`⚠️ ${modality} upload failed: ${err.message}`);
    })
    .finally(() => { if (statusText) statusText.textContent = ''; });
}

function processDocFile(file) {
  if (!file) return;

  const statusText = document.getElementById('statusText');
  if (statusText) statusText.textContent = `Parsing ${file.name}...`;

  const formData = new FormData();
  formData.append('file', file);

  fetch('/api/parse', {
    method: 'POST',
    body: formData
  })
  .then(resp => {
    if (!resp.ok) throw new Error(`Parse failed: ${resp.statusText}`);
    return resp.json();
  })
  .then(data => {
    if (data.text) {
      insertTextBlock(file.name, data.text);
    }
    if (statusText) statusText.textContent = '';
  })
  .catch(err => {
    console.error(err);
    if (statusText) statusText.textContent = `Error: ${err.message}`;
    showInSystemToastBar(`⚠️ Failed to parse document: ${err.message}`);
  });
}

// Shared single-source writer for the "--- DOCUMENT: name --- ... --- END DOCUMENT ---"
// block at the caret. Used by processDocFile (parsed docs) and handleUniversalFile
// (client-read code files) so both produce the exact same wrapper.
function insertTextBlock(name, text) {
  const header = `--- DOCUMENT: ${name} ---`;
  const footer = `--- END DOCUMENT ---`;
  const fullText = `\n${header}\n${text}\n${footer}\n`;

  const start = chatInput.selectionStart;
  const end = chatInput.selectionEnd;
  const oldVal = chatInput.value;
  chatInput.value = oldVal.substring(0, start) + fullText + oldVal.substring(end);

  // Resize first, then set selection — setting height='auto' can shift layout
  autoResize(chatInput);
  chatInput.selectionStart = chatInput.selectionEnd = start + fullText.length;
  chatInput.focus();
}

// Universal attach router — the single entry point for click, paste and drag-drop files.
// mode 'media' -> upload + path link; 'doc' -> /api/parse + text block; 'code' ->
// client file.text() + text block; anything else -> toast, insert nothing.
async function handleUniversalFile(file) {
  const { mode } = classifyAttachFile(file);
  if (mode === 'media') return processMediaFile(file);
  if (mode === 'doc') return processDocFile(file);
  if (mode === 'code') {
    const statusText = document.getElementById('statusText');
    if (statusText) statusText.textContent = `Reading ${file.name}...`;
    try {
      insertTextBlock(file.name, await file.text());
      if (statusText) statusText.textContent = '';
    } catch (err) {
      if (statusText) statusText.textContent = `Error: ${err.message}`;
      showInSystemToastBar(`⚠️ Failed to read file "${file.name}": ${err.message}`);
    }
    return;
  }
  showInSystemToastBar(`⚠️ Unsupported file type for "${file.name}". Attach images, audio, video, documents, or code files.`);
}

if (attachBtn && attachInput) {
  attachBtn.addEventListener('click', () => attachInput.click());
  attachInput.addEventListener('change', (e) => {
    const files = Array.from(e.target.files || []);
    files.forEach(handleUniversalFile); // multi-file: each routes independently
    e.target.value = ''; // Reset input
  });
}

chatInput.addEventListener('dragover', (e) => {
  e.preventDefault();
  chatInput.classList.add('drag-over');
});

chatInput.addEventListener('dragleave', () => {
  chatInput.classList.remove('drag-over');
});

chatInput.addEventListener('drop', (e) => {
  e.preventDefault();
  chatInput.classList.remove('drag-over');
  if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
    Array.from(e.dataTransfer.files).forEach(handleUniversalFile); // media/doc/code/unknown
  } else if (e.dataTransfer.getData('text')) {
    insertAtCursor(e.dataTransfer.getData('text')); // text drag unchanged
  }
});

function insertAtCursor(text) {
  const start = chatInput.selectionStart;
  const end = chatInput.selectionEnd;
  const oldVal = chatInput.value;
  chatInput.value = oldVal.substring(0, start) + text + oldVal.substring(end);

  // Resize first, then set selection — setting height='auto' can shift layout
  autoResize(chatInput);
  chatInput.selectionStart = chatInput.selectionEnd = start + text.length;
  chatInput.focus();
}

chatInput.addEventListener('paste', (e) => {
  if (!e.clipboardData || !e.clipboardData.items) return;
  const items = e.clipboardData.items;
  for (let i = 0; i < items.length; i++) {
    const file = items[i].getAsFile();
    if (!file) continue;                 // text/plain yields null -> default paste inserts text
    e.preventDefault();                  // we handle a file: block the browser's filename insert
    handleUniversalFile(file);           // media -> upload+link, doc -> parse, code -> read, else toast
  }
});

// ── Event listeners ──────────────────────────────────────────────────────────

// ── Image Preview System ─────────────────────────────────────────────────────
// Parse textarea content for ![name](data:image/...base64) patterns and show thumbnails.
const imagePreviewContainer = document.getElementById('imagePreviewContainer');

// Regex to match markdown media syntax with image/audio/video base64 data URIs.
// Mirrors the data-URI branch of agent_cascade/utils/thinking_block.py::_MEDIA_DATA_RE
// (data:image|audio|video/<subtype>;base64,<b64>), so the preview strip never renders
// a media reference the backend would not also parse.
const MEDIA_MARKDOWN_RE = /!\[([^\]]*)\]\((data:(?:image|audio|video)\/[^;)]+;base64,[a-zA-Z0-9+/=]+)\)/g;

// Debounce timer for image preview updates (avoids lag with large base64 strings)
let previewUpdateTimer = null;

/** Update the media preview thumbnails (image/audio/video) from textarea content. */
function updateImagePreviews() {
  if (!imagePreviewContainer) return;
  const text = chatInput.value;
  const matches = [...text.matchAll(MEDIA_MARKDOWN_RE)];

  // Clear existing previews
  imagePreviewContainer.innerHTML = '';

  for (const match of matches) {
    const [, name, dataUri] = match;
    const modality = dataUri.startsWith('data:audio/') ? 'audio'
      : dataUri.startsWith('data:video/') ? 'video' : 'image';

    const wrapper = document.createElement('div');
    wrapper.className = 'image-preview-thumbnail';
    wrapper.title = name || `${modality[0].toUpperCase()}${modality.slice(1)} attachment`;

    let child;
    if (modality === 'image') {
      child = document.createElement('img');
      child.src = dataUri;
      child.alt = name || 'preview';
      child.loading = 'eager'; // Show immediately, these are already in memory
    } else {
      // Audio/video render as native players. styles.css is out of scope for M4,
      // so tile sizing is applied inline (wider than the 72px image tile so the
      // controls stay usable). Codecs the browser can't decode (e.g. .mov/.avi)
      // show a non-playing control — cosmetic only; the markdown is still valid.
      wrapper.style.width = modality === 'video' ? '160px' : '170px';
      wrapper.style.height = modality === 'video' ? '90px' : '44px';
      child = document.createElement(modality); // <audio> / <video>
      child.src = dataUri;
      child.controls = true;
      child.setAttribute('preload', 'metadata');
      if (modality === 'video') {
        child.playsinline = true;
        child.style.cssText = 'width:100%;height:100%;object-fit:cover;display:block;background:#000;';
      } else {
        child.style.width = '100%';
      }
    }

    // Remove button — strips the corresponding markdown from textarea
    const removeBtn = document.createElement('button');
    removeBtn.className = 'image-preview-remove';
    removeBtn.textContent = '×';
    removeBtn.title = `Remove ${modality}`;
    const mediaMarkdown = match[0]; // Capture before closure
    removeBtn.addEventListener('click', () => {
      chatInput.value = chatInput.value.replace(mediaMarkdown, '').replace(/\n{2,}/g, '\n').trim();
      autoResize(chatInput);
      updateImagePreviews();
    });

    wrapper.appendChild(child);
    wrapper.appendChild(removeBtn);
    imagePreviewContainer.appendChild(wrapper);
  }
}

// Auto-resize on every input event. The autoResize function preserves cursor position internally.
chatInput.addEventListener('input', () => {
  autoResize(chatInput);
  clearTimeout(previewUpdateTimer);
  previewUpdateTimer = setTimeout(updateImagePreviews, 200);
});
continueBtn.onclick = continueMessage;

chatInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  } else if (e.key === 'Enter' && e.shiftKey && e.ctrlKey) {
    e.preventDefault();
    continueMessage();
  } else if (e.key === 'R' && e.shiftKey && e.ctrlKey) {
    e.preventDefault();
    onRetryClick();
  }
});

// ── Keep focus in chatInput when clicking anywhere in the input area ──────────
// Clicking buttons, toggles, or empty space should not steal focus from #chatInput.
// We defer focus to the task queue (setTimeout 0) so it runs AFTER all synchronous
// click handlers have finished, including any that call chatInput.focus() themselves
// (e.g., insertMediaMarkdown, insertAtCursor). This preserves button functionality
// while ensuring focus returns to the textarea for immediate typing.
const inputArea = document.querySelector('.input-area');
if (inputArea) {
  inputArea.addEventListener('click', (e) => {
    // Don't steal focus from checkbox toggles (AFK, Auto-Ask) — let them toggle normally
    if (e.target.type === 'checkbox' || e.target.closest('label:has(input[type="checkbox"])')) return;
    if (document.activeElement !== chatInput) {
      setTimeout(() => chatInput.focus(), 0);
    }
  });
}

/**
 * Rewrite local file paths in markdown media syntax to use /api/file proxy.
 * Handles: file:// URIs, Windows absolute paths (N:/...), POSIX absolute paths (/workspace/...).
 * Preserves URLs starting with http://, https://, data:, and already-proxied /api/* paths.
 */
// Output-side media extensions (used by proxyLocalMediaPaths routing AND the
// renderToolResult wrapper detection). DERIVED from MEDIA_EXTS_BY_MODALITY above —
// one JS vocabulary drives both input attach and the output player, so the render
// set can never drift from what the backend accepts (video mp4/webm/mkv/mov/avi,
// audio mp3/wav/ogg/m4a/flac/opus — matches media_utils._MEDIA_EXTS_BY_MODALITY).
const _MEDIA_VIDEO_EXTS = MEDIA_EXTS_BY_MODALITY.video;
const _MEDIA_AUDIO_EXTS = MEDIA_EXTS_BY_MODALITY.audio;
const _VIDEO_EXT_RE = new RegExp(`\\.(${_MEDIA_VIDEO_EXTS.join('|')})(?:[?#].*)?$`, 'i');
const _AUDIO_EXT_RE = new RegExp(`\\.(${_MEDIA_AUDIO_EXTS.join('|')})(?:[?#].*)?$`, 'i');
// Combined detector for markdown media links (renderToolResult wrapper condition).
const _MEDIA_LINK_RE = new RegExp(`!\\[[^\\]]*\\]\\([^)]*\\.(?:${[..._MEDIA_VIDEO_EXTS, ..._MEDIA_AUDIO_EXTS].join('|')})[^)]*\\)`, 'i');

// Shared proxy helper: return the /api/file-proxied URL for a local path, or null
// if the URL is already proxied / external / data: / unrecognizable (leave untouched).
function _proxyMediaUrl(url) {
    // Already proxied or external — leave as-is
    if (url.startsWith('/api/') || url.startsWith('/media/') ||
        url.startsWith('http://') || url.startsWith('https://') ||
        url.startsWith('data:')) {
        return null;
    }

    // file:// URI → extract path, proxy it
    let filePath = url;
    if (url.startsWith('file:///')) {
        filePath = url.slice(8);
    } else if (url.startsWith('file://')) {
        filePath = url.slice(7);
    }

    // Windows absolute path: N:/... or N:\...
    if (/^[A-Za-z]:[\\/]/.test(filePath)) {
        return `/api/file?path=${encodeURIComponent(filePath)}`;
    }

    // POSIX absolute path: /workspace/..., /logs/..., etc. (but not relative like ./foo)
    if (/^\//.test(filePath) && !filePath.startsWith('/.')) {
        return `/api/file?path=${encodeURIComponent(filePath)}`;
    }

    // Unknown format — leave as-is to avoid breaking things
    return null;
}

// Rewrite local media links (images, video, audio) to use the /api/file proxy.
// Images keep markdown syntax; local video/audio are emitted as raw HTML players
// (trusted content we built — survives DOMPurify once the tags are whitelisted).
function proxyLocalMediaPaths(text) {
    if (typeof text !== 'string') return text;

    // Strategy: match ![alt](url) and rewrite the URL portion based on its type
    return text.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, (match, alt, url) => {
        const proxied = _proxyMediaUrl(url);
        if (proxied === null) return match;

        // Route by extension: emit raw HTML players for local video/audio
        if (_VIDEO_EXT_RE.test(url)) {
            return `<video src="${proxied.replace(/"/g, '&quot;')}" controls playsinline></video>`;
        }
        if (_AUDIO_EXT_RE.test(url)) {
            return `<audio src="${proxied.replace(/"/g, '&quot;')}" controls></audio>`;
        }

        // Images and unknown extensions — keep existing markdown image behavior
        return `![${alt}](${proxied})`;
    });
}

sendBtn.addEventListener('click', sendMessage);
if (stopBtn) stopBtn.addEventListener('click', () => send({ type: 'stop' }));

// Terminate in-flight tools (async shell / call_cli_agent) for the active agent
// (and the root orchestrator); the agent stays alive and resumable.
if (terminateToolBtn) terminateToolBtn.addEventListener('click', () => {
  const activeInstance = getActiveAgentName();
  if (!activeInstance) return;
  send({ type: 'terminate_tools', instance_name: activeInstance });
});

// Generic pause/resume toggle button factory — works for any agent instance
function createPauseButton(btn, instanceSource) {
  // instanceSource: a function returning the instance name (e.g. () => sessionNameInput.value)
  if (!btn || typeof instanceSource !== 'function') return;

  btn.addEventListener('click', async () => {
    const sessionName = instanceSource();
    if (btn.textContent.includes('Pause')) {
      // Send WebSocket 'pause' message to hold ALL instances at the tool boundary.
      // Do NOT touch per-instance is_halted locally — global pause is a separate concept
      // and the backend state (data.paused) is the source of truth for the button/status.
      send({ type: 'pause' });
      btn.textContent = '▶️ Resume';
    } else {
      // Send WebSocket 'resume_all' message to release ALL held instances.
      send({ type: 'resume_all' });
      btn.textContent = '⏸ Pause';
    }
  });
}

// Main chat pause button
if (pauseBtn) createPauseButton(pauseBtn, () => getActiveInstanceName());

// BUG_0461 Save & Park / Resume Session — one-shot session ops wired like the pause
// button (a factory + one invocation), but NOT a toggle. Mirrors sendKvState's
// in-flight guard + label swap + safety timeout so a lost result frame can't strand
// the buttons. Capability-gated (ENABLE_STACK_SWAP) by the display block in
// updateControls; the server also refuses on a non-swap build, so the gate is belt
// and suspenders. Only one session op may be in flight at a time.
function createParkResumeButton(btn, action) {
  if (!btn) return;
  btn.dataset.parkLabel = btn.textContent;  // live label — restored when the result lands
  btn.addEventListener('click', () => {
    if (parkOpInFlight) return;
    // Park/resume swap the WHOLE pool out/in — confirm before the state-changing op.
    const msg = action === 'park'
      ? 'Save this session to disk and end it here? It resumes automatically on next boot.'
      : 'Resume the last parked session in this running process?';
    if (!confirm(msg)) return;
    parkOpInFlight = true;
    btn.textContent = action === 'park' ? '⏳ Parking…' : '⏳ Resuming…';
    for (const b of [parkBtn, resumeBtn]) { if (b) b.disabled = true; }
    // Safety timeout so a lost result frame can't strand the buttons (result case clears it).
    setTimeout(() => {
      if (parkOpInFlight) {
        parkOpInFlight = false;
        for (const b of [parkBtn, resumeBtn]) {
          if (b && b.textContent.startsWith('⏳')) b.textContent = b.dataset.parkLabel;
          if (b) b.disabled = false;
        }
      }
    }, 180000);
    send({ type: action === 'park' ? 'park_session' : 'resume_session' });
  });
}
if (parkBtn) createParkResumeButton(parkBtn, 'park');
if (resumeBtn) createParkResumeButton(resumeBtn, 'resume');


// Main chat terminate button
const terminateBtn = $('#terminateBtn');
if (terminateBtn) {
  terminateBtn.addEventListener('click', () => {
    const activeInstance = getActiveInstanceName();
    if (!activeInstance) return;
    // Never allow terminating the root orchestrator — it breaks the session.
    if (isSessionPrimaryAgent(activeInstance)) {
      alert(`Cannot terminate the root agent '${activeInstance}'. Use Stop instead.`);
      return;
    }
    if (confirm(`Terminate ${activeInstance}?`)) {
      send({ type: 'terminate_agent_instance', instance_name: activeInstance });
    }
  });
}

// Manual KV state save/load (active tab's instance — same targeting as terminate)
function sendKvState(action) {
  if (kvOpInFlight) return;
  const activeInstance = getActiveInstanceName();
  if (!activeInstance) return;
  kvOpInFlight = true;
  const btn = action === 'save' ? saveKvBtn : loadKvBtn;
  btn.dataset.kvLabel = btn.textContent;  // single source of truth: capture the LIVE label before overwriting
  btn.textContent = action === 'save' ? '⏳ Saving…' : '⏳ Loading…';
  btn.disabled = true;
  // Safety timeout so a lost result frame can't strand the button (Step 10 clears it on arrival).
  setTimeout(() => { if (kvOpInFlight) { kvOpInFlight = false; btn.textContent = btn.dataset.kvLabel; btn.disabled = false; } }, 180000);
  send({ type: 'kv_state', action, instance_name: activeInstance });
}
if (saveKvBtn) saveKvBtn.addEventListener('click', () => sendKvState('save'));
if (loadKvBtn) loadKvBtn.addEventListener('click', () => sendKvState('load'));

const onRetryClick = () => {
  // Invalidate ALL panel caches to force full re-render
  invalidateAllPanelCaches();
  retryGeneration();
};
const refreshBtn = document.getElementById('refreshBtn');
const mainRetryBtn = document.getElementById('mainRetryBtn');
if (refreshBtn) {
  refreshBtn.addEventListener('click', () => {
    send({ type: 'refresh_souls' });
    const span = refreshBtn.querySelector('span');
    const originalText = span ? span.textContent : 'Refresh Soul';
    if (span) span.textContent = 'Refreshing...';
    refreshBtn.disabled = true;
    setTimeout(() => {
      if (span) span.textContent = originalText;
      refreshBtn.disabled = false;
    }, 1500);
  });
}
if (mainRetryBtn) mainRetryBtn.addEventListener('click', onRetryClick);
resetBtn.addEventListener('click', () => {
  if (state.stackSwapEnabled) {
    const el = $('#new-session-modal');
    $('#new-session-name').value = '';
    el.style.display = 'block';
    $('#new-session-name').focus();
  } else if (confirm('Reset the entire conversation and start a new session?')) {
    // Clear closed tabs cache so all tabs reappear after reset
    state.closedTabs.clear();
    localStorage.removeItem('agent-cascade-closed-tabs');
    // Clear Agent Messages tab when starting a new session
    clearAgentMessages();
    // Invalidate all panel caches to force full re-render after reset
    invalidateAllPanelCaches();
    send({ type: 'reset' });
  }
});

// New Session modal handlers
const isModalOpen = () => ($('#new-session-modal')?.style.display === 'block');
$('#new-session-cancel')?.addEventListener('click', () => {
  $('#new-session-modal').style.display = 'none';
});
$('#new-session-create')?.addEventListener('click', () => {
  const name = ($('#new-session-name').value || '').trim();
  $('#new-session-modal').style.display = 'none';
  state.closedTabs.clear();
  localStorage.removeItem('agent-cascade-closed-tabs');
  clearAgentMessages();
  invalidateAllPanelCaches();
  state.sessionBusy = true;
  send({ type: 'stacks_new', name });
});
// Allow Enter key in the New Session name input — only while the modal is open (BUG_0436)
$('#new-session-name')?.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    if (isModalOpen()) $('#new-session-create')?.click();
  }
});
// Close the New Session modal on Escape or a backdrop click, without emitting a create (BUG_0436)
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && isModalOpen()) $('#new-session-modal').style.display = 'none';
});
$('#new-session-modal')?.addEventListener('click', (e) => {
  if (e.target === $('#new-session-modal')) $('#new-session-modal').style.display = 'none';
});

agentSelect.addEventListener('change', () => {
  state.agentIndex = parseInt(agentSelect.value);
  state.viewingAgentIndex = state.agentIndex;
  renderAgentSelect(); // This will also call renderToolsForSelectedAgent
  send({ type: 'select_agent', index: state.agentIndex });
});

sessionNameInput.addEventListener('change', () => {
  state.sessionName = sessionNameInput.value.trim() || DEFAULT_SESSION_NAME;
  state.closedTabs.clear();
  localStorage.removeItem('agent-cascade-closed-tabs');
  send({ type: 'set_session_name', name: state.sessionName });
});

/** Validate and clamp retry policy settings to safe ranges. Mutates cfg in place. */
function validateRetrySettings(cfg) {
    if (cfg.retry_max_attempts !== undefined) {
        cfg.retry_max_attempts = Math.min(6, Math.max(1, parseInt(cfg.retry_max_attempts) || 3));
    }
    if (cfg.endpoint_max_retries !== undefined) {
        cfg.endpoint_max_retries = Math.min(2, Math.max(0, parseInt(cfg.endpoint_max_retries) || 1));
    }
    if (cfg.retry_base_delay !== undefined) {
        cfg.retry_base_delay = Math.max(0.1, parseFloat(cfg.retry_base_delay) || 1.0);
    }
    if (cfg.retry_max_delay !== undefined) {
        cfg.retry_max_delay = Math.max(1.0, parseFloat(cfg.retry_max_delay) || 8.0);
    }
}

/** Update retry input elements to show validated/clamped values after save */
function applyRetryValidation() {
    const el = id => document.getElementById(id);
    if (el('setting-retry-max-attempts')) {
        el('setting-retry-max-attempts').value = Math.min(6, Math.max(1, parseInt(el('setting-retry-max-attempts').value) || 3));
    }
    if (el('setting-endpoint-max-retries')) {
        el('setting-endpoint-max-retries').value = Math.min(2, Math.max(0, parseInt(el('setting-endpoint-max-retries').value) || 1));
    }
    if (el('setting-retry-base-delay')) {
        el('setting-retry-base-delay').value = Math.max(0.1, parseFloat(el('setting-retry-base-delay').value) || 1.0);
    }
    if (el('setting-retry-max-delay')) {
        el('setting-retry-max-delay').value = Math.max(1.0, parseFloat(el('setting-retry-max-delay').value) || 8.0);
    }
}

function getGenerateCfg() {
  const cfg = {};
  if ($('#setting-endpoint') && $('#setting-endpoint').value.trim()) cfg.api_base = $('#setting-endpoint').value.trim();
  if ($('#setting-api-key') && $('#setting-api-key').value.trim()) cfg.api_key = $('#setting-api-key').value.trim();
  if ($('#setting-model') && $('#setting-model').value.trim()) cfg.model = $('#setting-model').value.trim();

  // Only assign when the parsed value is finite — empty/invalid input would otherwise produce
  // NaN → JSON null, which gets stored in localStorage and pushed to the server on connect.
  const _t = parseFloat($('#setting-temperature') ? $('#setting-temperature').value : ''); if (Number.isFinite(_t)) cfg.temperature = _t;
  const _tp = parseFloat($('#setting-top-p') ? $('#setting-top-p').value : ''); if (Number.isFinite(_tp)) cfg.top_p = _tp;
  const _tk = parseInt($('#setting-top-k') ? $('#setting-top-k').value : '', 10); if (Number.isFinite(_tk)) cfg.top_k = _tk;
  const _mp = parseFloat($('#setting-min-p') ? $('#setting-min-p').value : ''); if (Number.isFinite(_mp)) cfg.min_p = _mp;
  const _rp = parseFloat($('#setting-repeat-penalty') ? $('#setting-repeat-penalty').value : ''); if (Number.isFinite(_rp)) cfg.repeat_penalty = _rp;
  const _pp = parseFloat($('#setting-presence-penalty') ? $('#setting-presence-penalty').value : ''); if (Number.isFinite(_pp)) cfg.presence_penalty = _pp;
  const _fp = parseFloat($('#setting-frequency-penalty') ? $('#setting-frequency-penalty').value : ''); if (Number.isFinite(_fp)) cfg.frequency_penalty = _fp;
  if ($('#setting-max-tokens')) cfg.max_tokens = parseInt($('#setting-max-tokens').value) || 8192;
  if ($('#setting-max-context')) cfg.max_input_tokens = parseInt($('#setting-max-context').value) || 32768;

  if ($('#setting-max-turns')) cfg.max_turns = parseInt($('#setting-max-turns').value) || 50;
  if ($('#setting-soft-turn-limit')) cfg.soft_turn_limit = $('#setting-soft-turn-limit').checked;
  if ($('#setting-untrusted-tool-output-wrapper')) cfg.untrusted_tool_output_wrapper = $('#setting-untrusted-tool-output-wrapper').checked;
  if ($('#setting-agent-budgeting')) cfg.enable_agent_budgeting = $('#setting-agent-budgeting').checked;
  if ($('#setting-allow-parallel')) cfg.allow_parallel_agents = $('#setting-allow-parallel').checked;
  if ($('#setting-unload-unused-mcp')) cfg.unload_unused_tools_post_compression = $('#setting-unload-unused-mcp').checked;
  if ($('#setting-self-compression')) cfg.self_compression_enabled = $('#setting-self-compression').checked;
  if ($('#setting-precompression-kv')) cfg.compression_kv_precheckpoint = $('#setting-precompression-kv').checked;
  if ($('#setting-state-kv-save')) cfg.state_kv_save_enabled = $('#setting-state-kv-save').checked;
  if ($('#setting-max-parallel')) cfg.max_parallel_agents = parseInt($('#setting-max-parallel').value) || 3;
  if ($('#setting-auto-continue')) cfg.auto_continue = $('#setting-auto-continue').checked;
  if ($('#setting-completion-classifier')) cfg.completion_classifier_enabled = $('#setting-completion-classifier').checked;
  if ($('#setting-auto-rollback')) cfg.auto_rollback_on_loop = $('#setting-auto-rollback').checked;
  if ($('#setting-enable-skills')) cfg.default_load_skill_mode = $('#setting-enable-skills').checked ? 'AUTO' : 'NONE';
  if ($('#setting-auto-skill-mode')) cfg.auto_skill_mode = $('#setting-auto-skill-mode').value;
  if ($('#setting-skill-selector-mode')) cfg.skill_selector_mode = $('#setting-skill-selector-mode').value;
  if ($('#setting-auto-skill-gen')) cfg.auto_skill_enabled = $('#setting-auto-skill-gen').checked;
  if ($('#setting-auto-skill-min-turns')) cfg.auto_skill_min_turns = parseInt($('#setting-auto-skill-min-turns').value) || 20;
  if ($('#setting-auto-skill-extra-turns')) cfg.auto_skill_extra_turns = parseInt($('#setting-auto-skill-extra-turns').value) || 25;
  // Telegram bridge (Phase 3) — always sent so the server-side handler can idempotently start/stop.
  if ($('#setting-telegram-bridge-enabled')) cfg.telegram_bridge_enabled = $('#setting-telegram-bridge-enabled').checked;
  if ($('#setting-inner-loop-detect')) cfg.inner_loop_detect_enabled = $('#setting-inner-loop-detect').checked;
  // Loop detection tuning settings
  if ($('#setting-loop-min-chars')) cfg.loop_min_chars = parseInt($('#setting-loop-min-chars').value) || 4000;
  if ($('#setting-loop-max-chars')) cfg.loop_max_chars = parseInt($('#setting-loop-max-chars').value) || 40960;
  if ($('#setting-loop-char-run')) cfg.loop_char_run_enabled = $('#setting-loop-char-run').checked;
  if ($('#setting-loop-char-run-limit')) cfg.loop_char_run_limit = parseInt($('#setting-loop-char-run-limit').value) || 129;
  if ($('#setting-loop-max-chars-enabled')) cfg.loop_max_chars_enabled = $('#setting-loop-max-chars-enabled').checked;
  if ($('#setting-loop-two-phase')) cfg.loop_two_phase_enabled = $('#setting-loop-two-phase').checked;
  if ($('#setting-loop-suspicion-threshold')) cfg.loop_suspicion_threshold = parseInt($('#setting-loop-suspicion-threshold').value) || 7;
  if ($('#setting-loop-confirm-required')) cfg.loop_confirm_required = parseInt($('#setting-loop-confirm-required').value) || 3;
  if ($('#setting-loop-cooldown-feeds')) cfg.loop_cooldown_feeds = parseInt($('#setting-loop-cooldown-feeds').value) || 50;
  if ($('#setting-log-api-post')) cfg.log_api_post = $('#setting-log-api-post').checked;
  // Global default endpoint vision capability (consumed by llm/base.py via generate_cfg).
  if ($('#setting-vision-enabled')) cfg.vision_enabled = $('#setting-vision-enabled').checked;
  // CLI Agents: read-only extra-paths mount (bool). Server-backed (POOL_SETTINGS_MAP hydrates it);
  // must also be read here so saveSettings() -> queueSettingChange sends the toggle to the server.
  if ($('#setting-cli-paths-ro')) cfg.cli_agent_paths_ro = $('#setting-cli-paths-ro').checked;
  // Empty input → NaN; fall back to the HTML default (3). Use an explicit NaN check (NOT `|| 3`)
  // so a legitimate `0` (no rollbacks) is preserved — `0 || 3` would wrongly coerce it to 3. `-1` (unlimited) also survives.
  if ($('#setting-max-rollbacks')) { const _mar = parseInt($('#setting-max-rollbacks').value); cfg.max_auto_rollbacks = Number.isNaN(_mar) ? 3 : _mar; }
  if ($('#setting-idle-timeout')) { const _it = parseFloat($('#setting-idle-timeout').value); cfg.idle_timeout_seconds = Number.isNaN(_it) ? 900 : _it; }
  if ($('#setting-system-idle-timeout')) { const _sit = parseFloat($('#setting-system-idle-timeout').value); cfg.system_agent_idle_timeout_seconds = Number.isNaN(_sit) ? 900 : _sit; }
  if ($('#setting-tool-result-max-chars')) cfg.tool_result_max_chars = parseInt($('#setting-tool-result-max-chars').value) || 10000;
  if ($('#setting-wild-read-truncation-chars')) cfg.wild_read_truncation_chars = parseInt($('#setting-wild-read-truncation-chars').value) || 2000;
  // Memory-hint feature (plan §7) — clamped to match the server-side config handlers.
  if ($('#setting-memory-hint-enabled')) cfg.memory_hint_enabled = $('#setting-memory-hint-enabled').checked;
  if ($('#setting-memory-hint-threshold')) { const _mht = parseFloat($('#setting-memory-hint-threshold').value); cfg.memory_hint_threshold = Number.isNaN(_mht) ? 0.35 : Math.min(1, Math.max(0, _mht)); }
  if ($('#setting-memory-hint-max-entries')) { const _mme = parseInt($('#setting-memory-hint-max-entries').value); cfg.memory_hint_max_entries = Number.isNaN(_mme) ? 3 : Math.min(4, Math.max(1, _mme)); }
  if ($('#setting-memory-hint-query-chars')) { const _mqc = parseInt($('#setting-memory-hint-query-chars').value); cfg.memory_hint_query_chars = Number.isNaN(_mqc) ? 1000 : Math.min(4000, Math.max(100, _mqc)); }
  if ($('#setting-memory-hint-cooldown')) { const _mcd = parseFloat($('#setting-memory-hint-cooldown').value); cfg.memory_hint_cooldown_seconds = Number.isNaN(_mcd) ? 600 : Math.min(86400, Math.max(0, _mcd)); }
  // Skill invalidation (adaptive count-cap) — clamped to match the server-side config handlers.
  if ($('#setting-skill-invalidate-enabled')) cfg.skill_auto_invalidate_enabled = $('#setting-skill-invalidate-enabled').checked;
  // Task-aware skill cache — single master toggle drives both keys (matches server defaults).
  if ($('#setting-skill-cache-enabled')) { const _sc = $('#setting-skill-cache-enabled').checked; cfg.skill_cache_active_enabled = _sc; cfg.skill_cache_commit_enabled = _sc; }
  if ($('#setting-skill-target-k')) { const _stk = parseFloat($('#setting-skill-target-k').value); cfg.skill_active_target_k = Number.isNaN(_stk) ? 1.0 : Math.min(5.0, Math.max(0.1, _stk)); }
  if ($('#setting-skill-min-cap')) { const _smc = parseInt($('#setting-skill-min-cap').value); cfg.skill_active_min_cap = Number.isNaN(_smc) ? 20 : Math.min(200, Math.max(1, _smc)); }
  if ($('#setting-skill-max-cap')) { const _smx = parseInt($('#setting-skill-max-cap').value); const _smin = cfg.skill_active_min_cap ?? 20; cfg.skill_active_max_cap = Number.isNaN(_smx) ? 200 : Math.min(1000, Math.max(_smin, _smx)); }
  // Skill auto-load (BUG_0263) — clamped 1..10 to match the server-side config handler (max(1, val)).
  if ($('#setting-skill-autoload-enabled')) cfg.memory_hint_skill_autoload_enabled = $('#setting-skill-autoload-enabled').checked;
  if ($('#setting-skill-autoload-threshold')) { const _sat = parseInt($('#setting-skill-autoload-threshold').value); cfg.memory_hint_skill_autoload_threshold = Number.isNaN(_sat) ? 3 : Math.min(10, Math.max(1, _sat)); }
  // Skill relevance/recency auto-load gate (BUG_0469) — band clamped 0..1 to match the server handler.
  if ($('#setting-skill-relevance-gate')) cfg.memory_hint_skill_relevance_gate = $('#setting-skill-relevance-gate').checked;
  if ($('#setting-skill-relevance-band')) { const _br = parseFloat($('#setting-skill-relevance-band').value); cfg.memory_hint_skill_relevance_band = Number.isNaN(_br) ? 0.5 : Math.min(1, Math.max(0, _br)); }
  // Skill-scoring constants (research §5/§7/§18 + D-SAFE) — clamps byte-identical to the config handlers.
  if ($('#setting-skill-score-q0')) { const _v = parseFloat($('#setting-skill-score-q0').value); cfg.skill_score_q0 = Number.isNaN(_v) ? 5.0 : Math.min(10.0, Math.max(0.0, _v)); }
  if ($('#setting-skill-score-kq')) { const _v = parseInt($('#setting-skill-score-kq').value); cfg.skill_score_kq = Number.isNaN(_v) ? 5 : Math.min(20, Math.max(0, _v)); }
  if ($('#setting-skill-score-nhalf')) { const _v = parseFloat($('#setting-skill-score-nhalf').value); cfg.skill_score_nhalf = Number.isNaN(_v) ? 8 : Math.min(50.0, Math.max(1.0, _v)); }
  if ($('#setting-skill-score-ghalf')) { const _v = parseFloat($('#setting-skill-score-ghalf').value); cfg.skill_score_ghalf = Number.isNaN(_v) ? 20 : Math.min(100.0, Math.max(1.0, _v)); }
  if ($('#setting-skill-score-rflood')) { const _v = parseFloat($('#setting-skill-score-rflood').value); cfg.skill_score_rflood = Number.isNaN(_v) ? 0.5 : Math.min(0.99, Math.max(0.0, _v)); }
  if ($('#setting-skill-score-tau-turns')) { const _v = parseInt($('#setting-skill-score-tau-turns').value); cfg.skill_score_tau_turns = Number.isNaN(_v) ? 200 : Math.min(5000, Math.max(10, _v)); }
  if ($('#setting-skill-score-dq')) { const _v = parseFloat($('#setting-skill-score-dq').value); cfg.skill_score_dq = Number.isNaN(_v) ? 0.5 : Math.min(3.0, Math.max(0.1, _v)); }
  if ($('#setting-skill-score-nmin')) { const _v = parseInt($('#setting-skill-score-nmin').value); cfg.skill_score_nmin = Number.isNaN(_v) ? 5 : Math.min(20, Math.max(1, _v)); }
  if ($('#setting-skill-fair-window-turns')) { const _v = parseInt($('#setting-skill-fair-window-turns').value); cfg.skill_fair_window_turns = Number.isNaN(_v) ? 50 : Math.min(1000, Math.max(0, _v)); }
  if ($('#setting-skill-max-evictions-per-pass')) { const _v = parseInt($('#setting-skill-max-evictions-per-pass').value); cfg.skill_max_evictions_per_pass = Number.isNaN(_v) ? 25 : Math.min(1000, Math.max(0, _v)); }
  if ($('#setting-candidate-min-ratings')) { const _v = parseInt($('#setting-candidate-min-ratings').value); cfg.candidate_min_ratings = Number.isNaN(_v) ? 5 : Math.min(20, Math.max(1, _v)); }
  if ($('#setting-candidate-eval-interval-seconds')) { const _v = parseFloat($('#setting-candidate-eval-interval-seconds').value); cfg.candidate_eval_interval_seconds = Number.isNaN(_v) ? 30 : Math.min(3600, Math.max(30, _v)); }
  if ($('#setting-candidate-max-pending-days')) { const _v = parseFloat($('#setting-candidate-max-pending-days').value); cfg.candidate_max_pending_days = Number.isNaN(_v) ? 14 : Math.min(365, Math.max(0, _v)); }
  if ($('#setting-candidate-expiry-policy')) { const _v = $('#setting-candidate-expiry-policy').value; cfg.candidate_expiry_policy = (_v === 'discard') ? 'discard' : 'promote'; }

  // Compression threshold settings (PoolSettings fields) — clamped to match saveSettings() validation
  if ($('#setting-compression-warning-threshold')) cfg.compression_warning_threshold = Math.min(99, Math.max(50, parseFloat($('#setting-compression-warning-threshold').value) || 90));
  if ($('#setting-compression-force-threshold')) cfg.compression_force_threshold = Math.min(99, Math.max(51, parseFloat($('#setting-compression-force-threshold').value) || 95));
  if ($('#setting-compression-precheckpoint-threshold')) cfg.compression_kv_precheckpoint_threshold = Math.min(99, Math.max(50, parseFloat($('#setting-compression-precheckpoint-threshold').value) || 90));
  if ($('#setting-compression-proactive-threshold')) cfg.compression_proactive_threshold = Math.min(96, Math.max(50, parseFloat($('#setting-compression-proactive-threshold').value) || 88));
  if ($('#setting-compression-context-reserve-tokens')) cfg.compression_context_reserve_tokens = Math.min(10000, Math.max(500, parseInt($('#setting-compression-context-reserve-tokens').value) || 3000));
  if ($('#setting-compression-fraction')) cfg.compression_fraction = Math.min(90, Math.max(10, parseInt($('#setting-compression-fraction').value) || 70));
  // 0 is a legit value (gate off) — do NOT use `|| 2`; empty input → 0, clamp to handler range 0..5.
  if ($('#setting-compression-review-max-retries')) { const _crrRaw = parseInt($('#setting-compression-review-max-retries').value, 10); cfg.compression_review_max_retries = Number.isNaN(_crrRaw) ? 0 : Math.min(5, Math.max(0, _crrRaw)); }
  if ($('#setting-compression-size-trigger-enabled')) cfg.compression_size_trigger_enabled = $('#setting-compression-size-trigger-enabled').checked;
  if ($('#setting-compression-consolidation-threshold')) { const _cct = parseInt($('#setting-compression-consolidation-threshold').value, 10); cfg.compression_consolidation_threshold = Number.isNaN(_cct) ? 8 : Math.min(100, Math.max(3, _cct)); }
  if ($('#setting-compression-count-trigger-enabled')) cfg.compression_count_trigger_enabled = $('#setting-compression-count-trigger-enabled').checked;
  if ($('#setting-compression-marker-pile-min-tokens')) { const _mpm = parseInt($('#setting-compression-marker-pile-min-tokens').value, 10); cfg.compression_marker_pile_min_tokens = Number.isNaN(_mpm) ? 65000 : Math.max(0, _mpm); }
  if ($('#setting-compression-warning-band-dedup')) cfg.compression_warning_band_dedup = $('#setting-compression-warning-band-dedup').checked;
  if ($('#setting-compression-warning-band-size')) { const _bwbs = parseInt($('#setting-compression-warning-band-size').value, 10); cfg.compression_warning_band_size = Number.isNaN(_bwbs) ? 10 : Math.min(100, Math.max(1, _bwbs)); }

  // Skill bandit weight (BUG_0417): 0.0 = off (byte-identical precision path); >0 enables the
  // rank-only bandit re-rank. Clamp to [0,1]; empty/NaN input → 0.0 (off).
  if ($('#setting-skill-bandit-weight')) { const _sbwRaw = parseFloat($('#setting-skill-bandit-weight').value); cfg.skill_bandit_weight = Number.isNaN(_sbwRaw) ? 0.0 : Math.min(1, Math.max(0, _sbwRaw)); }

  if ($('#setting-grep-char-limit')) cfg.grep_char_limit = parseInt($('#setting-grep-char-limit').value) || -1;
  if ($('#setting-grep-spillover')) cfg.grep_spillover = $('#setting-grep-spillover').checked;
  if ($('#setting-shell-char-limit')) cfg.shell_char_limit = parseInt($('#setting-shell-char-limit').value) || -1;
  // BUG_0723: shell_cmd auto-async threshold (seconds). 0 = DISABLED (never auto-async). We
  // must NOT use the `parseInt(...) || 60` idiom here — that turns a legitimate 0 back into
  // the default. Parse, then fall back to 60 only on a NaN (blank/garbage) input.
  if ($('#setting-auto-async-timeout')) {
    const _aavt = parseInt($('#setting-auto-async-timeout').value, 10);
    cfg.auto_async_timeout_threshold = Number.isNaN(_aavt) ? 60 : Math.max(0, _aavt);
  }
  if ($('#setting-code-char-limit')) cfg.code_char_limit = parseInt($('#setting-code-char-limit').value) || -1;
  if ($('#setting-list-dir-char-limit')) cfg.list_dir_char_limit = parseInt($('#setting-list-dir-char-limit').value) || -1;
  if ($('#setting-read-file-max-chars')) cfg.read_file_max_chars = parseInt($('#setting-read-file-max-chars').value) || 4000;

  if ($('#setting-max-images-for-llm')) cfg.max_images_for_llm = parseInt($('#setting-max-images-for-llm').value) || 2;
  if (settingImageCaptionMode) cfg.image_caption_mode = settingImageCaptionMode.value || 'auto';

  // Approval timeout settings
  if (approvalTimeoutSeconds && approvalTimeoutSeconds.value) cfg.approval_timeout_seconds = parseInt(approvalTimeoutSeconds.value) || 300;
  if (approvalTimeoutEnabled) cfg.enable_approval_timeout = approvalTimeoutEnabled.checked;

  // Async shell console window toggle
  if (settingAsyncShellConsoleWindow) cfg.enable_async_shell_console_window = settingAsyncShellConsoleWindow.checked;

  // Cache pool settings
  if ($('#setting-cache-pool-enabled')) cfg.cache_pool_enabled = $('#setting-cache-pool-enabled').checked;
  if ($('#setting-cache-pool-size')) cfg.cache_pool_size = parseInt($('#setting-cache-pool-size').value) || 50;
  if ($('#setting-cache-threshold-chars')) cfg.cache_threshold_chars = parseInt($('#setting-cache-threshold-chars').value) || 1000;

  // Retry policy settings (Phase 6)
  if ($('#setting-retry-max-attempts')) cfg.retry_max_attempts = parseInt($('#setting-retry-max-attempts').value) || 3;
  if ($('#setting-endpoint-max-retries')) cfg.endpoint_max_retries = parseInt($('#setting-endpoint-max-retries').value) || 1;
  if ($('#setting-retry-base-delay')) cfg.retry_base_delay = parseFloat($('#setting-retry-base-delay').value) || 1.0;
  if ($('#setting-retry-max-delay')) cfg.retry_max_delay = parseFloat($('#setting-retry-max-delay').value) || 8.0;
  // Slot pool dead-man's switch activity window. Clamp to the [30, 7200] range the
  // config handler enforces, so the UI can never post a value the server rejects.
  if ($('#setting-slot-queue-timeout')) {
    cfg.slot_queue_timeout_seconds = Math.min(7200, Math.max(30, parseInt($('#setting-slot-queue-timeout').value, 10) || 300));
  }

  if (workAccessFoldersRO) {
    cfg.work_access_folders_ro = workAccessFoldersRO.value.trim() ? workAccessFoldersRO.value.trim().split('\n').map(s => s.trim()).filter(s => s) : [];
  }
  if (workAccessFoldersRW) {
    cfg.work_access_folders_rw = workAccessFoldersRW.value.trim() ? workAccessFoldersRW.value.trim().split('\n').map(s => s.trim()).filter(s => s) : [];
  }

  if (typeof agentDisabledTools !== 'undefined') {
    cfg.disabled_tools = agentDisabledTools;
  }

  // Auto-load skills (BUG_0572): forward a COPY of the full per-class always-load map so a
  // full save carries it too, matching the delta pipeline (queueSettingChange) path.
  if (typeof agentAutoLoadSkills !== 'undefined') {
    cfg.auto_load_skills = { ...agentAutoLoadSkills };
  }

  if (typeof agentDelegatorWorkflow !== 'undefined') {
    cfg.delegator_workflow = { ...agentDelegatorWorkflow };
  }

  // CLI Agents (call_cli_agent): per-harness enable + model dicts (server-authoritative,
  // hydrated from ps in syncPoolSettings). Sent as dicts so the config handler receives the
  // full map (matches the full-map-replace handler contract).
  cfg.cli_agent_enabled = { ...cliAgentEnabledMap };
  cfg.cli_agent_models = { ...cliAgentModelsMap };
  // Per-harness minimum spacing between run starts (seconds; 0 = off). Sent as a number so the
  // config handler can store it; an empty/invalid box keeps the server's current value.
  if ($('#setting-cli-rate-limit')) {
    const _gap = parseFloat($('#setting-cli-rate-limit').value);
    if (Number.isFinite(_gap) && _gap >= 0) cfg.cli_agent_rate_limit_seconds = _gap;
  }

  if (defaultWorkspace && defaultWorkspace.textContent && defaultWorkspace.textContent !== 'Loading...') {
    cfg.default_workspace = defaultWorkspace.textContent.replace(' (Pending restart)', '').trim();
  }

  // Validate retry policy settings before returning
  validateRetrySettings(cfg);

  return cfg;
}

// ─── @Mention System ────────────────────────────────────────────────────────

// Insert @mention of an agent into the chat input and focus it
function insertAgentMention(agentName) {
  const input = chatInput;
  const mention = '@' + agentName + ' ';

  // If input is empty, just set the value
  if (!input.value.trim()) {
    input.value = mention;
  } else {
    // Append to existing content with a space
    input.value += mention;
  }

  input.focus();
  autoResize(input);

  // Move cursor after the inserted mention
  const pos = input.value.length;
  input.setSelectionRange(pos, pos);
}

// Parse @mentions from message text and return { targetAgent, cleanedText }
function parseMentionRouting(text) {
  if (!text) return { targetAgent: null, cleanedText: text };

  // Match @mention at start of message (after optional whitespace)
  const mentionMatch = text.match(/^\s*@(\S+)\s+(.*)$/s);
  if (!mentionMatch) {
    return { targetAgent: null, cleanedText: text.trim() };
  }

  const mentionedName = mentionMatch[1];
  const cleanedText = mentionMatch[2].trim();

  // Validate: mentioned name must match an existing agent instance
  if (state.subAgents && state.subAgents[mentionedName]) {
    return { targetAgent: mentionedName, cleanedText: cleanedText || text.trim() };
  }

  // Unknown agent: treat as normal message (don't strip the @)
  console.log('[AgentMessages] @mention for unknown agent:', mentionedName);
  return { targetAgent: null, cleanedText: text.trim() };
}

function sendMessage(inputEl) {
  const targetInput = inputEl instanceof HTMLElement ? inputEl : chatInput;
  const rawText = targetInput.value.trim();
  if (!rawText) return;

  const text = formatMultimodalContent(rawText);
  targetInput.value = '';
  autoResize(targetInput);
  imagePreviewContainer.innerHTML = ''; // Clear image previews after sending

  // Determine routing based on active tab and @mentions
  let targetAgent = null;
  let messageText = text;

  if (state.activeSubTab === 'sub-agent-messages') {
    // In Agent Messages tab: parse @mentions for routing
    const parsed = parseMentionRouting(text);
    if (parsed.targetAgent) {
      targetAgent = parsed.targetAgent;
      messageText = parsed.cleanedText || text;
    } else {
      // No valid @mention: route to session primary agent (orchestrator)
      targetAgent = getSessionPrimaryInstanceName();
    }

    // Echo user's reply into the Agent Messages list so conversation thread is visible
    const userEchoMsg = {
      id: crypto.randomUUID(),
      sender: 'You',
      message: messageText,
      timestamp: Date.now() / 1000,
      read: true,
      role: 'user'
    };
    addAgentMessage(userEchoMsg);
    appendAgentMessageToVisible(userEchoMsg);
  } else {
    // Normal behavior: route to the active tab's agent
    targetAgent = getActiveAgentName();
  }

  // Clear ephemeral ghost messages for this agent — they should not persist
  // once the user moves on to a real conversation. (BUG_0437)
  if (targetAgent && state.ghostMessages[targetAgent]) {
    state.ghostMessages[targetAgent] = [];
  }

  if (state.generating) {
    // Async injection during generation
    send({ type: 'message', text: messageText, target_agent: targetAgent });
    return;
  }

  resetGenStats();
  send({
    type: 'message',
    text: messageText,
    target_agent: targetAgent,
    agent_index: state.agentIndex,
    session_name: state.sessionName,
    generate_cfg: getGenerateCfg()
  });

  // Optimistic echo: show the user's message in the active instance's panel immediately.
  // Otherwise it only appears once the first stream_update frame from the backend arrives —
  // which can be delayed (or temporarily gated by _needsResync), making the message look
  // like it "disappeared". The server frame that carries this same message at the same index
  // reconciles/replaces it via the positional splice in the merge logic, so no duplication.
  const echoInst = state.subAgents[targetAgent];
  if (echoInst && Array.isArray(echoInst.messages)) {
    const lastMsg = echoInst.messages.length > 0 ? echoInst.messages[echoInst.messages.length - 1] : null;
    // Dedup: skip if the server already echoed this exact user message (e.g. fast re-render).
    const lastText = lastMsg && typeof lastMsg.content === 'string' ? lastMsg.content : '';
    if (!(lastMsg && lastMsg.role === 'user' && lastText === messageText)) {
      const nextIndex = lastMsg && typeof lastMsg.index === 'number' ? lastMsg.index + 1 : (echoInst.messages.length);
      echoInst.messages.push({ role: 'user', content: messageText, index: nextIndex });
    }
  }
}

function continueMessage() {
  if (state.generating) return;

  // FIX: Send a 'continue' type instead of a regular 'message'.
  // This tells the server to resume generation without inserting a new user message.
  resetGenStats();
  const targetAgent = getActiveAgentName();
  send({
    type: 'continue',
    target_agent: targetAgent,
    agent_index: state.agentIndex,
    session_name: state.sessionName,
    generate_cfg: getGenerateCfg()
  });
}

function retryGeneration() {
  if (state.generating) return;
  resetGenStats();
  const targetAgent = getActiveAgentName();
  send({
    type: 'retry',
    target_agent: targetAgent,
    agent_index: state.agentIndex,
    session_name: state.sessionName,
    generate_cfg: getGenerateCfg()
  });
}

// ── Init ─────────────────────────────────────────────────────────────────────
ActivityBar.init();

// ── Visibility catch-up ──────────────────────────────────────────────────────
// Chrome starves a background/occluded tab's JS event loop, so ws.onmessage stops
// firing while hidden and no state is merged / rendered. On return to the foreground
// all buffered frames fire at once and the first one dumps the whole backlog. This
// handler makes the UI catch up INSTANTLY on visibilitychange → visible: it resets
// the render-throttle timestamps (so the next render isn't gated behind a stale
// "last rendered" time), invalidates panel caches, and forces an immediate
// renderSubAgents().
// ORDERING NOTE: on return to foreground, the browser flushes buffered ws.onmessage frames
// and dispatches this visibilitychange event; the spec doesn't guarantee which runs first.
// If this handler runs before all buffered frames have merged, renderSubAgents() might
// paint a slightly stale frame — but the very next onmessage tick (~250ms) re-renders
// with full catch-up, so correctness is preserved either way.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return; // only catch up on return to foreground
  try {
    // Only act when the WS is live and there's something to render.
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (!state.subAgents || Object.keys(state.subAgents).length === 0) return;
    // Reset the render-throttle timers so the next render fires immediately, not after a stale interval.
    state.genStats.lastSubAgentRender = 0;
    state.genStats.lastSubAgentRenderDuration = 0;
    // Force panels to re-render (bypass lastRenderedCount/contentKey cache) and paint now.
    invalidateAllPanelCaches();
    renderSubAgents();
    // Refresh the full telemetry tables immediately on return to the foreground.
    fetchTelemetry();
  } catch (err) {
    console.error('[visibility] catch-up failed:', err);
  }
});

connect();
startTelemetryPoll(); // WS-independent ~30s refresh of the full telemetry tables (created once)
initAgentMessagesTab(); // NEW: initialize Agent Messages tab
// MCP Config tab is intentionally NOT created at startup — it opens only on request
// via the "Open MCP Config" button handler below (initMcpConfigTab() runs on demand).
if ($('#open-mcp-config-btn')) {
  $('#open-mcp-config-btn').addEventListener('click', () => {
    // Re-create the tab if it was closed
    if (!document.getElementById('panelSub-' + MCP_CONFIG_TAB_NAME)) {
      initMcpConfigTab();
    }
    switchMainTab('sub-' + MCP_CONFIG_TAB_NAME);
  });
}

// Scheduled Jobs tab is intentionally NOT created at startup — it opens only on request
// via the "Open Scheduled Jobs" button handler below (initScheduledJobsTab() on demand).
if ($('#open-scheduled-jobs-btn')) {
  $('#open-scheduled-jobs-btn').addEventListener('click', () => {
    // Re-create the tab if it was closed
    if (!document.getElementById('panelSub-' + SCHEDULED_JOBS_TAB_NAME)) {
      initScheduledJobsTab();
    }
    switchMainTab('sub-' + SCHEDULED_JOBS_TAB_NAME);
  });
}

if ($('#restart-server-btn')) {
  $('#restart-server-btn').addEventListener('click', () => {
    if (confirm('Are you sure you want to restart the server? This will interrupt any active generations.')) {
      send({ type: 'restart_server' });
      const btn = $('#restart-server-btn');
      btn.textContent = 'Restarting...';
      btn.disabled = true;
      setTimeout(() => {
        window.location.reload();
      }, 3000);
    }
  });
}

// Effort slider: for low|medium|high|ultra the select's value IS the notch string, sent
// verbatim as the effort_level pool key via the debounced delta path. The synthetic
// "auto" option toggles auto_effort_enabled instead (BUG_0413) — the stored notch stays
// the ceiling, so auto never exceeds the dial the user had. Hydration + reject revert are
// map-driven (see POOL_SETTINGS_MAP entry for effort_level; syncEffortSelectMode restores
// the auto option from the server snapshot).
if ($('#effort-slider')) {
  $('#effort-slider').addEventListener('change', (e) => {
    if (e.target.value === 'auto') {
      queueSettingChange('auto_effort_enabled', true);
    } else {
      // An explicit notch pick is a dial choice: leave auto mode, apply the notch.
      queueSettingChange('auto_effort_enabled', false);
      queueSettingChange('effort_level', e.target.value);
    }
    renderEffortInfo(state.pool_settings);   // update the sidebar info
  });
}



// ── Telemetry Panel ──────────────────────────────────────────────────────────

function formatNumber(n) {
  if (n === undefined || n === null) return '—';
  if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
  if (n >= 1000) return (n / 1000).toFixed(1) + 'K';
  return String(n);
}

function formatMs(ms) {
      if (!ms || ms === 0) return '—';
      if (ms >= 60000) return (ms / 60000).toFixed(1) + 'min';
      if (ms >= 1000) return (ms / 1000).toFixed(1) + 's';
      return Math.round(ms) + 'ms';
    }

    function formatDuration(ms) {
      if (!ms || ms === 0) return '—';
      const h = Math.floor(ms / 3600000);
      const m = Math.floor((ms % 3600000) / 60000);
      const s = Math.floor((ms % 60000) / 1000);
      if (h > 0) return h + 'h ' + m + 'm';
      if (m > 0) return m + 'm ' + s + 's';
      // Single decimal digit for sub-second (e.g., 1.5s = 1s + ~500ms)
      return s + '.' + Math.round((ms % 1000) / 100) + 's';
    }

function getSuccessClass(rate) {
  if (rate >= 95) return 'telem-success';
  if (rate >= 75) return 'telem-warning';
  return 'telem-danger';
}

function updateTelemetryPanel(telemetry) {
  if (!telemetry) return;

  // Session stats cards
  const set = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  };

  // Completed runs, matching the sum of the Agent Class Usage "Runs" column
  // (total_user_runs counts only runs that consumed a budget, so it can differ).
  set('telem-turns', formatNumber(telemetry.total_runs));
  set('telem-llm-calls', formatNumber(telemetry.total_llm_calls));
  set('telem-tool-calls', formatNumber(telemetry.total_tool_calls));
  set('telem-sa-calls', formatNumber(telemetry.agent_instance_calls));
  set('telem-input-tokens', formatNumber(telemetry.total_input_tokens_est));
  set('telem-output-tokens', formatNumber(telemetry.total_output_tokens_est));
  set('telem-total-tokens', formatNumber(telemetry.total_tokens));
  set('telem-avg-tps', telemetry.avg_tps ? telemetry.avg_tps.toFixed(1) : '—');
  set('telem-avg-llm-lat', formatMs(telemetry.avg_llm_latency_ms));
  set('telem-avg-tool-lat', formatMs(telemetry.avg_tool_latency_ms));
  // Sum of LLM + non-delegation tool durations across all agents (can exceed real
  // time with parallelism; excludes call_agent wait, idle and queue time).
  set('telem-wallclock', telemetry.wallclock_ms != null ? formatDuration(telemetry.wallclock_ms) : '—');
  set('telem-compressions', formatNumber(telemetry.total_compressions));
  set('telem-hints-posted', formatNumber(telemetry.total_hints_posted));
  set('telem-hint-chars', formatNumber(telemetry.total_hint_chars));
  set('telem-malformed', formatNumber(telemetry.total_auto_continues));
  set('telem-loops-outer', formatNumber(telemetry.loops_outer));
  set('telem-loops-inner', formatNumber(telemetry.loops_inner));
  set('telem-cache-hit-ratio', telemetry.llm_cache_hit_ratio != null ? (telemetry.llm_cache_hit_ratio * 100).toFixed(1) + '%' : '—');

  // Cache waste (borrow-audit #7): wasted prompt tokens + detected miss count.
  // The $ segment renders only when the summary carries llm_wasted_cost (i.e. MODEL_PRICING is set).
  {
    const wTok = telemetry.llm_wasted_tokens || 0;
    const wEv = telemetry.llm_waste_count || 0;
    if (wTok > 0 || wEv > 0) {
      let wasteStr = formatNumber(wTok) + ' tok · ' + formatNumber(wEv) + ' miss';
      if (telemetry.llm_wasted_cost != null) wasteStr += ' ($' + telemetry.llm_wasted_cost.toFixed(3) + ')';
      set('telem-cache-waste', wasteStr);
    } else {
      set('telem-cache-waste', '—');
    }
  }

  // Session spend ($): renders only when the summary carries session_cost
  // (i.e. at least one priced endpoint served a measured call); — otherwise.
  set('telem-session-cost', telemetry.session_cost != null ? '$' + telemetry.session_cost.toFixed(3) : '—');

  // Tool effectiveness table (sortable via the shared telemetry-table helper)
  if (telemetry.tool_effectiveness) {
    updateTelemetryToolTable(Object.entries(telemetry.tool_effectiveness));
  }
}

// ── Tool Effectiveness table (sortable, uncapped) ────────────────────────────
let telemetryToolRows = [];
let telemetryToolSort = { key: 'calls', dir: 'desc' }; // default: most calls first

function updateTelemetryToolTable(entries) {
  // entries: array of [toolName, {total, success_rate, avg_latency_ms}] → flat sortable rows.
  telemetryToolRows = (entries || []).map(([name, data]) => ({
    tool: name,
    calls: data.total,
    success_rate: data.success_rate,
    avg_latency_ms: data.avg_latency_ms,
  }));
  renderTelemetryToolTable();
}

function renderTelemetryToolTable() {
  const tbody = document.getElementById('telem-tool-tbody');
  if (tbody && tbody.parentElement) {
    telemetryAttachSort(tbody.parentElement.querySelector('thead'), telemetryToolSort, renderTelemetryToolTable, ['tool']);
  }
  const renderRow = (r) => {
    const rateClass = getSuccessClass(r.success_rate);
    return `<tr>
      <td title="${escapeHtml(r.tool)}">${escapeHtml(r.tool)}</td>
      <td>${r.calls}</td>
      <td class="${rateClass}">${r.success_rate}%</td>
      <td>${formatMs(r.avg_latency_ms)}</td>
    </tr>`;
  };
  telemetryRenderSortableTable('telem-tool-tbody', telemetryToolRows, telemetryToolSort, renderRow,
    '<tr><td colspan="4" style="text-align:center; color:var(--text-secondary)">No tool data yet</td></tr>');
}

// ── Config Fingerprint (A/B) table (sortable, uncapped) ──────────────────────
let telemetryConfigRows = [];
let telemetryConfigSort = { key: 'llm_calls', dir: 'desc' }; // default: most LLM calls first

function updateTelemetryConfigTable(configs) {
  telemetryConfigRows = Array.isArray(configs) ? configs : [];
  renderTelemetryConfigTable();
}

function renderTelemetryConfigTable() {
  const tbody = document.getElementById('telem-config-tbody');
  if (tbody && tbody.parentElement) {
    // 'config_fingerprint' is a hash-like label → default to asc when its column is clicked.
    telemetryAttachSort(tbody.parentElement.querySelector('thead'), telemetryConfigSort, renderTelemetryConfigTable, ['config_fingerprint']);
  }
  const renderRow = (c) => {
    const desc = c.config_description || {};
    const safeModel = desc.model ? escapeHtml(desc.model) : '';
    // The fingerprint groups by MODEL ONLY (sampling params are not part of the
    // key), so showing a T= value would present a first-seen sample as if it
    // described the whole row (BUG_0131). Keep the fingerprint in the tooltip.
    const label = desc.model
      ? safeModel
      : c.config_fingerprint.slice(0, 8);
    return `<tr>
      <td title="${escapeHtml(c.config_fingerprint)}"><span class="telem-config-tag">${label}</span></td>
      <td>${formatNumber(c.llm_calls || 0)}</td>
      <td>${formatNumber(c.total_tokens)}</td>
      <td>${formatMs((c.total_llm_latency_sec || 0) * 1000)}</td>
      <td>${formatMs((c.total_duration_sec || 0) * 1000)}</td>
      <td>${c.avg_tps ? c.avg_tps.toFixed(1) : '—'}</td>
      <td>${(c.cache_hits ?? 0)}/${(c.cache_misses ?? 0)}${c.cache_hit_ratio != null ? ' (' + (c.cache_hit_ratio * 100).toFixed(0) + '%)' : ''}</td>
    </tr>`;
  };
  telemetryRenderSortableTable('telem-config-tbody', telemetryConfigRows, telemetryConfigSort, renderRow,
    '<tr><td colspan="7" style="text-align:center; color:var(--text-secondary)">No config data yet</td></tr>');
}

// ── Agent Class Usage table (sortable, uncapped) ─────────────────────────────
let telemetryAgentClassRows = [];
let telemetryAgentClassSort = { key: 'runs', dir: 'desc' }; // default: most runs first

function updateTelemetryAgentClassTable(rows) {
  telemetryAgentClassRows = Array.isArray(rows) ? rows : [];
  renderTelemetryAgentClassTable();
}

function renderTelemetryAgentClassTable() {
  const tbody = document.getElementById('telem-agentclass-tbody');
  if (tbody && tbody.parentElement) {
    telemetryAttachSort(tbody.parentElement.querySelector('thead'), telemetryAgentClassSort, renderTelemetryAgentClassTable, ['agent_class']);
  }
  const renderRow = (r) => {
    const hasAcc = r.tool_usage_accuracy !== null && r.tool_usage_accuracy !== undefined;
    const accCell = hasAcc
      ? `<span class="${getSuccessClass(r.tool_usage_accuracy)}">${r.tool_usage_accuracy.toFixed(1)}%</span>`
      : '—';
    return `<tr>
      <td>${escapeHtml(r.agent_class)}</td>
      <td>${formatNumber(r.runs || 0)}</td>
      <td>${accCell}</td>
      <td>${formatMs((r.total_time_sec || 0) * 1000)}</td>
      <td>${formatMs((r.llm_time_sec || 0) * 1000)}</td>
      <td>${formatNumber(r.tokens_generated)}</td>
    </tr>`;
  };
  telemetryRenderSortableTable('telem-agentclass-tbody', telemetryAgentClassRows, telemetryAgentClassSort, renderRow,
    '<tr><td colspan="6" style="text-align:center; color:var(--text-secondary)">No agent class data yet</td></tr>');
}

// ── Skill Usage table (sortable, uncapped) ───────────────────────────────────
let telemetrySkillRows = [];
let telemetrySkillSort = { key: 'loads', dir: 'desc' }; // default: most-loaded first

function updateTelemetrySkillTable(rows) {
  telemetrySkillRows = Array.isArray(rows) ? rows : [];
  renderTelemetrySkillTable();
}

function renderTelemetrySkillTable() {
  const tbody = document.getElementById('telem-skill-tbody');
  if (tbody && tbody.parentElement) {
    // 'agent_classes' is a multi-value display column (not a scalar) → left non-sortable.
    telemetryAttachSort(tbody.parentElement.querySelector('thead'), telemetrySkillSort, renderTelemetrySkillTable, ['skill', 'top_mode']);
  }
  const renderRow = (r) => {
    const classes = Array.isArray(r.agent_classes) ? r.agent_classes.join(', ') : (r.agent_classes || '');
    return `<tr>
      <td title="${escapeHtml(r.skill)}">${escapeHtml(r.skill)}</td>
      <td>${formatNumber(r.loads)}</td>
      <td title="${escapeHtml(classes)}">${escapeHtml(classes) || '—'}</td>
      <td>${escapeHtml(r.top_mode || '')}</td>
    </tr>`;
  };
  telemetryRenderSortableTable('telem-skill-tbody', telemetrySkillRows, telemetrySkillSort, renderRow,
    '<tr><td colspan="4" style="text-align:center; color:var(--text-secondary)">No skill data yet</td></tr>');
}

// ── Shared telemetry-table helpers: display cap + sortable column headers ─────
// The three telemetry tables (Hint Usage, Skill Evolution, DNA Versions) can each
// accumulate many rows, so they all cap their DISPLAY to TELEMETRY_TABLE_CAP rows of
// the active sort, and let the user reorder by clicking a column header. The full row
// set is kept in memory per table; only the sorted, capped slice is rendered.
const TELEMETRY_TABLE_CAP = 25;

// Shared comparator: sort a copy of `rows` by (key, dir). null/undefined values always
// sink to the bottom, in either direction; strings compare case-insensitively.
function telemetrySortRows(rows, key, dir) {
  return [...rows].sort((a, b) => {
    const av = a[key], bv = b[key];
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    if (typeof av === 'string' || typeof bv === 'string') {
      const s = String(av).toLowerCase(), t = String(bv).toLowerCase();
      return dir === 'asc' ? s.localeCompare(t) : t.localeCompare(s);
    }
    return dir === 'asc' ? av - bv : bv - av;
  });
}

// Render a sortable telemetry table body and reflect the active sort on its headers
// (▲ asc / ▼ desc + accent highlight). `renderRow(row)` returns the <tr>…</tr>; `noData`
// is the empty-state row. `cap` (optional) limits the rendered rows; omit it (or pass
// null) to show every row — the hint/evo/dna tables pass TELEMETRY_TABLE_CAP, the
// tool/config/agent-class/skill tables pass nothing (uncapped).
function telemetryRenderSortableTable(tbodyId, rows, sort, renderRow, noData, cap) {
  const tbody = document.getElementById(tbodyId);
  if (!tbody) return;
  if (!rows.length) { tbody.innerHTML = noData; return; }
  const sorted = telemetrySortRows(rows, sort.key, sort.dir);
  const shown = (cap == null) ? sorted : sorted.slice(0, cap);
  tbody.innerHTML = shown.map(renderRow).join('');
  const thead = tbody.parentElement.querySelector('thead');
  if (thead) thead.querySelectorAll('th[data-sort]').forEach(th => {
    const active = th.dataset.sort === sort.key;
    th.textContent = th.textContent.replace(/\s*[▲▼]$/, '') + (active ? (sort.dir === 'asc' ? ' ▲' : ' ▼') : '');
    th.classList.toggle('th-sortable-active', active);
  });
}

// Wire a thead's column headers to a per-table sort state. Click sorts by that column;
// re-click flips the direction. Text columns (in `textCols`) default to asc, numeric to
// desc (biggest first). Idempotent — attaches once per thead.
function telemetryAttachSort(thead, sortRef, onSort, textCols) {
  if (!thead || thead.__telemetrySortAttached) return;
  thead.__telemetrySortAttached = true;
  thead.addEventListener('click', e => {
    const th = e.target.closest('th[data-sort]');
    if (!th) return;
    const key = th.dataset.sort;
    if (sortRef.key === key) {
      sortRef.dir = sortRef.dir === 'asc' ? 'desc' : 'asc';
    } else {
      sortRef.key = key;
      sortRef.dir = (textCols && textCols.includes(key)) ? 'asc' : 'desc';
    }
    onSort();
  });
}

// ── Hint Usage table ───────────────────────────────────────────────────────────
let telemetryHintRows = [];
let telemetryHintSort = { key: 'hinted', dir: 'desc' }; // default: most-hinted first

function updateTelemetryHintTable(rows) {
  telemetryHintRows = Array.isArray(rows) ? rows : [];
  renderTelemetryHintTable();
}

function renderTelemetryHintTable() {
  const tbody = document.getElementById('telem-hint-tbody');
  if (tbody && tbody.parentElement) {
    telemetryAttachSort(tbody.parentElement.querySelector('thead'), telemetryHintSort, renderTelemetryHintTable, ['skill']);
  }
  const renderRow = (r) => {
    // action_rate = total_loads / hinted. Both hinted and total_loads are DURABLE-ledger
    // counters (BUG_0616 — not session-scoped), and total_loads is a SUPERSET (it also
    // counts init-time AUTO/advisor/explicit loads), so the rate CAN exceed 1.0 (>100%).
    // Reuse getSuccessClass only for the ≤1.0 range; a >100% rate is not a "success" —
    // render it neutral (no success class) so 150% is not painted green. (Display-only,
    // never a gate.)
    const rate = r.action_rate;
    const pct = rate * 100;
    const rateClass = rate > 1 ? '' : getSuccessClass(pct);
    const rateCell = (rate !== null && rate !== undefined)
      ? `<span class="${rateClass}">${pct.toFixed(1)}%</span>`
      : '—';
    return `<tr>
      <td title="${escapeHtml(r.skill)}">${escapeHtml(r.skill)}</td>
      <td>${formatNumber(r.hinted || 0)}</td>
      <td>${formatNumber(r.total_loads || 0)}</td>
      <td>${formatNumber(r.hint_loaded || 0)}</td>
      <td>${rateCell}</td>
    </tr>`;
  };
  telemetryRenderSortableTable('telem-hint-tbody', telemetryHintRows, telemetryHintSort, renderRow,
    '<tr><td colspan="5" style="text-align:center; color:var(--text-secondary)">No hint data yet</td></tr>', TELEMETRY_TABLE_CAP);
}

// ── Skill Evolution table ────────────────────────────────────────────────────
let telemetryEvoRows = [];
let telemetryEvoSort = { key: 'updates', dir: 'desc' }; // default: most-updated first

function updateTelemetryEvoTable(rows) {
  telemetryEvoRows = Array.isArray(rows) ? rows : [];
  renderTelemetryEvoTable();
}

function renderTelemetryEvoTable() {
  const tbody = document.getElementById('telem-evo-tbody');
  if (tbody && tbody.parentElement) {
    telemetryAttachSort(tbody.parentElement.querySelector('thead'), telemetryEvoSort, renderTelemetryEvoTable, ['skill', 'status']);
  }
  const renderRow = (r) => {
    // status is 'active' | 'inactive' | null (never churned). Degrade to '—', never 'null'.
    const status = r.status == null ? '—' : escapeHtml(r.status);
    return `<tr>
      <td title="${escapeHtml(r.skill)}">${escapeHtml(r.skill)}</td>
      <td>${formatNumber(r.updates || 0)}</td>
      <td>${formatNumber(r.promotions || 0)}</td>
      <td>${formatNumber(r.discards || 0)}</td>
      <td>${formatNumber(r.transitions || 0)}</td>
      <td>${status}</td>
    </tr>`;
  };
  telemetryRenderSortableTable('telem-evo-tbody', telemetryEvoRows, telemetryEvoSort, renderRow,
    '<tr><td colspan="6" style="text-align:center; color:var(--text-secondary)">No evolution data yet</td></tr>', TELEMETRY_TABLE_CAP);
}

function updateTelemetryEvoCards(agg) {
  // Local setter mirrors updateTelemetryPanel's `set` idiom. The evolution panel is fed ONLY
  // by the full /api/telemetry fetch (the WS session summary carries no evolution aggregate),
  // so these cards update at the same cadence as the table — never blanked by a WS frame.
  const set = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  };
  // acceptance_rate is null when no candidate has been decided (0/0) → render '—', never NaN.
  const acc = (agg != null) ? agg.acceptance_rate : null;
  set('telem-evo-accept', (acc === null || acc === undefined) ? '—' : (acc * 100).toFixed(1) + '%');
  set('telem-evo-churn', formatNumber(agg && agg.net_inactive != null ? agg.net_inactive : 0));
}

// ── DNA Versions table ───────────────────────────────────────────────────────
let telemetryDnaRows = [];
let telemetryDnaSort = { key: 'sessions', dir: 'desc' }; // default: most sessions first
let telemetryDnaCurrentHash = null;

function updateTelemetryDnaTable(versions, currentHash) {
  telemetryDnaRows = Array.isArray(versions) ? versions : [];
  telemetryDnaCurrentHash = currentHash || null;
  renderTelemetryDnaTable();
}

function renderTelemetryDnaTable() {
  const tbody = document.getElementById('telem-dna-tbody');
  if (tbody && tbody.parentElement) {
    // 'time_range' is a nested {start,end} object → not a sortable column (left plain).
    telemetryAttachSort(tbody.parentElement.querySelector('thead'), telemetryDnaSort, renderTelemetryDnaTable, ['dna_version', 'gate_status']);
  }
  const currentHash = telemetryDnaCurrentHash;
  const fmtT = (t) => t ? String(t).replace('T', ' ').replace('Z', '') : '—';
  const renderRow = (v) => {
    const isCur = currentHash && v.prompt_hash === currentHash;
    const tr = v.time_range || {};
    const range = escapeHtml(`${fmtT(tr.start)} → ${fmtT(tr.end)}`);
    // cost / avg_cost are null when unpriced (server never emits a misleading $0) → '—'.
    const cost = v.total_cost == null ? '—' : '$' + Number(v.total_cost).toFixed(2);
    const gate = v.gate_status == null ? '—' : escapeHtml(v.gate_status);
    return `<tr${isCur ? ' style="background:rgba(88,166,255,0.10)"' : ''}>
      <td title="${escapeHtml(v.prompt_hash || '')}">${escapeHtml(v.dna_version || '?')}${isCur ? ' ◂ current' : ''}</td>
      <td>${formatNumber(v.sessions || 0)}</td>
      <td>${formatNumber(v.total_turns || 0)}</td>
      <td>${formatNumber(v.generated_tokens || 0)}</td>
      <td>${cost}</td>
      <td>${formatNumber(v.avg_tokens_per_turn || 0)}</td>
      <td>${formatNumber(v.avg_generated_tokens_per_root_run || 0)}</td>
      <td>${gate}</td>
      <td title="${range}">${range}</td>
    </tr>`;
  };
  telemetryRenderSortableTable('telem-dna-tbody', telemetryDnaRows, telemetryDnaSort, renderRow,
    '<tr><td colspan="9" style="text-align:center; color:var(--text-secondary)">No DNA version data yet</td></tr>', TELEMETRY_TABLE_CAP);
}

async function fetchDnaSummary() {
  try {
    const res = await fetch('/api/telemetry/dna_summary');
    const data = await res.json();
    updateTelemetryDnaTable(data.versions, data.current && data.current.prompt_hash);
  } catch (err) {
    console.warn('Failed to fetch DNA summary:', err);
  }
}

// Poll on a fixed ~30s cadence matching the server cache TTL, independent of
// _workInProgress() so the cohort table still refreshes when the main run is idle.
// Guarded so a reconnect never spawns duplicate timers.
let _dnaSummaryPollStarted = false;
function startDnaSummaryPoll() {
  if (_dnaSummaryPollStarted) return;
  _dnaSummaryPollStarted = true;
  setInterval(fetchDnaSummary, 30000);
}

// Trigger: on first Telemetry-tab open, start the poll and fetch once immediately.
// Guarded by _dnaSummaryPollStarted so repeated tab clicks never stack timers.
document.querySelectorAll('.settings-tab').forEach(tab => {
  tab.addEventListener('click', () => {
    if (tab.dataset.tab === 'settings-telemetry') {
      startDnaSummaryPoll();
      fetchDnaSummary();
    }
  });
});

// Fetch full telemetry from API (for config comparison data not in WebSocket)
async function fetchTelemetry() {
  try {
    const res = await fetch('/api/telemetry');
    const data = await res.json();
    if (data.session) updateTelemetryPanel(data.session);
    if (data.configs) updateTelemetryConfigTable(data.configs);
    if (data.agent_classes) updateTelemetryAgentClassTable(data.agent_classes);
    if (data.skills) updateTelemetrySkillTable(data.skills);
    if (data.hints?.skill_table) updateTelemetryHintTable(data.hints.skill_table);
    if (data.evolution?.table) updateTelemetryEvoTable(data.evolution.table);
    if (data.evolution?.aggregate) updateTelemetryEvoCards(data.evolution.aggregate);
  } catch (err) {
    console.warn('Failed to fetch telemetry:', err);
  }
}

// True when there's agent work in progress worth keeping the full telemetry tables fresh:
// the main generation is running, or any sub-agent that is currently active or not yet
// halted (i.e., still potentially producing telemetry). We deliberately keep polling while
// a sub-agent exists but isn't halted — it may be blocked on a long tool call with no frames.
function _workInProgress() {
  return state.generating ||
    Object.values(state.subAgents).some(sa => sa && (sa.active || !sa.is_halted));
}

// WS-independent periodic re-fetch of the FULL telemetry tables (Config Fingerprint A/B,
// Agent Class Usage, Skill Usage). The WS stream only carries the session summary, and a
// long tool call blocks the engine so no stream_update frames flow — a real setInterval is
// the only thing that guarantees the ~30s cadence. Created exactly once (guarded by
// _telemetryPollStarted) so a reconnect never spawns duplicate timers. No-op when idle via
// _workInProgress().
function startTelemetryPoll() {
  if (_telemetryPollStarted) return;
  _telemetryPollStarted = true;
  setInterval(() => {
    if (_workInProgress()) fetchTelemetry();
  }, THROTTLE.TELEMETRY_FETCH_MS);
}

// Export telemetry JSONL
const telemExportBtn = document.getElementById('telem-export-btn');
if (telemExportBtn) {
  telemExportBtn.addEventListener('click', () => {
    window.open('/api/telemetry/export', '_blank');
  });
}

// Refresh telemetry when the Telemetry settings tab becomes active
document.querySelectorAll('.settings-tab').forEach(tab => {
  tab.addEventListener('click', () => {
    if (tab.dataset.tab === 'settings-telemetry') {
      fetchTelemetry();
    }
  });
});

// ── API Router Management ──────────────────────────────────────────────────

let apiEndpointsListenersAttached = false; // Guard against accumulating listeners on listEl

// First entry 'auto' is a sentinel: the backend auto-deduces the LLM client from
// model + api_base (see agent_cascade/llm/__init__.py deduce_model_type). The remaining
// entries are LLM_REGISTRY keys (agent_cascade/llm/__init__.py raises on unknown).
// Drift risk: a new @register_llm backend is not selectable in the UI until this array is updated.
const LLM_MODEL_TYPES = [
  'auto', 'qwenvl_oai', 'oai', 'qwen_dashscope', 'qwenvl_dashscope', 'qwenvlo_dashscope',
  'qwenomni_oai', 'qwenaudio_dashscope', 'azure', 'openvino', 'transformers',
];

function renderApiEndpoints() {
  const listEl = document.getElementById('api-endpoints-list');
  if (!listEl) return;

  const endpoints = (state.api_router && state.api_router.endpoints) ? state.api_router.endpoints : [];

  if (endpoints.length === 0) {
    listEl.innerHTML = `
      <div class="api-endpoint-empty" style="text-align:center;color:var(--text-muted);padding:12px;font-size:12px;">
        No extra endpoints configured. Agents use the General Settings API.
      </div>`;
    return;
  }

  // Preserve open states
  const openDetails = new Set();
  listEl.querySelectorAll('.api-endpoint-details.open').forEach(el => {
    openDetails.add(el.dataset.id);
  });

  listEl.innerHTML = endpoints.map((ep, index) => {
      const isFirst = index === 0;
      const isLast = index === endpoints.length - 1;
      const isOpen = openDetails.has(ep.id);

      // Defaults for new fields (backward compat: old endpoints may not have these)
      const epVision = ep.vision_enabled !== false;       // default True
      const epCustomSampling = !!ep.use_custom_sampling;  // default False
      const epStateSave = !!ep.state_save_enabled;        // default False
      const epAudio = !!ep.audio_enabled;                 // default False (Phase-1 flag)
      const epVideo = !!ep.video_enabled;                 // default False (Phase-1 flag)
      const epThoughtSig = !!ep.supports_thought_signature; // default False (Gemini echo gate, BUG_0543)

      return `
         <div class="api-endpoint-card ${ep.enabled ? '' : 'disabled'}" data-id="${escapeHtml(ep.id)}">
           <div class="api-endpoint-header">
             <input type="checkbox" class="api-endpoint-toggle" ${ep.enabled ? 'checked' : ''} title="Enable/Disable">
             <div class="api-endpoint-name" title="${escapeHtml(ep.name)}">${escapeHtml(ep.name)}</div>
             <div class="api-endpoint-meta">${escapeHtml(ep.model || 'No model specified')}</div>

             <div class="api-endpoint-arrows">
               <button class="api-endpoint-move-up" ${isFirst ? 'disabled style="opacity:0.2"' : ''} title="Move Up">▲</button>
               <button class="api-endpoint-move-down" ${isLast ? 'disabled style="opacity:0.2"' : ''} title="Move Down">▼</button>
             </div>

             <button class="api-endpoint-expand ${isOpen ? 'open' : ''}">▸</button>
           </div>

           <div class="api-endpoint-details ${isOpen ? 'open' : ''}" data-id="${escapeHtml(ep.id)}">
             <label class="setting-field">
               <span>Name</span>
               <input type="text" class="ep-input-name" value="${escapeHtml(ep.name)}">
             </label>
             <label class="setting-field">
               <span>API Endpoint</span>
               <input type="text" class="ep-input-base" value="${escapeHtml(ep.api_base)}">
             </label>
             <label class="setting-field">
               <span>API Key</span>
               <div class="api-key-field">
                 <input type="password" class="ep-input-key" value="${escapeHtml(ep.api_key)}">
                 <button class="api-key-toggle" title="Show/Hide">👁</button>
               </div>
             </label>
             <label class="setting-field">
               <span>Model</span>
               <input type="text" class="ep-input-model" value="${escapeHtml(ep.model)}">
             </label>
             <div style="display:flex;gap:8px;flex-wrap:wrap;">
               <label class="setting-field" style="flex:1 1 120px;min-width:0;">
                 <span>Retries</span>
                 <input type="number" min="0" max="10" class="ep-input-retries" value="${ep.max_retries ?? 2}">
               </label>
               <label class="setting-field" style="flex:1 1 120px;min-width:0;">
                 <span>Concurrency</span>
                 <input type="number" min="-1" max="100" class="ep-input-concurrency" value="${ep.concurrency_limit ?? -1}" title="-1 = Unlimited. Set to 1 for local servers like LM Studio.">
               </label>
               <label class="setting-field" style="flex:1 1 120px;min-width:0;">
                 <span>Token Limit</span>
                 <input type="number" min="0" step="1000" class="ep-input-tokens" value="${ep.max_input_tokens ?? 0}" title="0 = Use General Settings. Caps context for this endpoint.">
               </label>
             </div>
             <div style="display:flex;gap:8px;margin-top:6px;">
               <label class="setting-field" style="flex:1 1 120px;min-width:0;">
                 <span>Rate Limit (rpm)</span>
                 <input type="number" min="0" step="1" class="ep-input-rate-limit" value="${ep.rate_limit_rpm ?? 0}" title="Requests per minute. 0 = unlimited">
               </label>
               <label class="setting-field" style="flex:1 1 120px;min-width:0;">
                 <span>Rate Limit (tpm)</span>
                 <input type="number" min="0" step="1000" class="ep-input-rate-limit-tpm" value="${ep.rate_limit_tpm ?? 0}" title="Tokens per minute (optional pre-throttle). 0 = unlimited">
               </label>
             </div>
             <div style="display:flex;gap:8px;margin-top:6px;flex-wrap:wrap;">
               <label class="setting-field" style="flex:1 1 140px;min-width:0;">
                 <span>Input $/1M</span>
                 <input type="number" min="0" step="0.01" class="ep-input-cost-input" value="${ep.input_per_m ?? 0}" title="Non-cached input price per 1M tokens (USD). 0 = unpriced (no cost tracked).">
               </label>
               <label class="setting-field" style="flex:1 1 140px;min-width:0;">
                 <span>Output $/1M</span>
                 <input type="number" min="0" step="0.01" class="ep-input-cost-output" value="${ep.output_per_m ?? 0}" title="Output price per 1M tokens (USD). 0 = unpriced.">
               </label>
               <label class="setting-field" style="flex:1 1 140px;min-width:0;">
                 <span>Cache Read $/1M</span>
                 <input type="number" min="0" step="0.01" class="ep-input-cost-cache-read" value="${ep.cache_read_per_m ?? 0}" title="Cached-prompt (cache read) price per 1M tokens (USD). 0 = unpriced.">
               </label>
               <label class="setting-field" style="flex:1 1 140px;min-width:0;">
                 <span>Cache Write $/1M</span>
                 <input type="number" min="0" step="0.01" class="ep-input-cost-cache-write" value="${ep.cache_write_per_m ?? 0}" title="Cache-creation price per 1M tokens (USD). 0 = unpriced. Inert on OpenAI-compatible backends (no cache-creation tokens reported).">
               </label>
             </div>

             <!-- Per-endpoint feature toggles -->
             <label class="setting-field toggle-field" style="margin:8px 0 0 0;font-size:12px;cursor:pointer;" title="When enabled, per-endpoint sampler params override global settings">
               <span>🎲 Custom Sampling</span>
               <input type="checkbox" class="ep-input-custom-sampling" ${epCustomSampling ? 'checked' : ''}>
             </label>
             <label class="setting-field toggle-field" style="margin:4px 0 0 0;font-size:12px;cursor:pointer;" title="Enable KV cache state save/restore for this endpoint (autoloader only)">
               <span>💾 State Save</span>
               <input type="checkbox" class="ep-input-state-save" ${epStateSave ? 'checked' : ''}>
             </label>
             <label class="setting-field toggle-field" style="margin:4px 0 0 0;font-size:12px;cursor:pointer;">
               <span>👁 Vision Enabled</span>
               <input type="checkbox" class="ep-input-vision" ${epVision ? 'checked' : ''}>
             </label>
             <label class="setting-field toggle-field" style="margin:4px 0 0 0;font-size:12px;cursor:pointer;" title="Whether this endpoint accepts audio input">
               <span>🎧 Audio Enabled</span>
               <input type="checkbox" class="ep-input-audio" ${epAudio ? 'checked' : ''}>
             </label>
             <label class="setting-field toggle-field" style="margin:4px 0 0 0;font-size:12px;cursor:pointer;" title="Whether this endpoint accepts video input">
               <span>🎬 Video Enabled</span>
               <input type="checkbox" class="ep-input-video" ${epVideo ? 'checked' : ''}>
             </label>
             <label class="setting-field toggle-field" style="margin:4px 0 0 0;font-size:12px;cursor:pointer;" title="Echo Gemini thought_signature on request-build (BUG_0543). Enable only for Gemini-style endpoints that require it; falsy = off.">
               <span>🧠 Thought Signature</span>
               <input type="checkbox" class="ep-input-thought-sig" ${epThoughtSig ? 'checked' : ''}>
             </label>
              <!-- Per-endpoint reasoning effort pulldown -->
              <div style="display:flex;gap:8px;margin-top:6px;">
                <label class="setting-field" style="flex:1;" title="Controls how much reasoning/thinking the LLM does for calls routed to this endpoint. 'None' = default behavior (param not sent). Only works with models that support reasoning_effort (e.g., OpenAI o1/o3).">
                  <span>Reasoning Effort</span>
                  <select class="ep-input-reasoning-effort" style="width:100%;">
                    <option value="none" ${!ep.reasoning_effort ? 'selected' : ''}>None (default)</option>
                    <option value="low" ${ep.reasoning_effort === 'low' ? 'selected' : ''}>Low</option>
                    <option value="medium" ${ep.reasoning_effort === 'medium' ? 'selected' : ''}>Medium</option>
                    <option value="high" ${ep.reasoning_effort === 'high' ? 'selected' : ''}>High</option>
                    <option value="xhigh" ${ep.reasoning_effort === 'xhigh' ? 'selected' : ''}>X-High</option>
                  </select>
                </label>
              </div>

              <!-- Per-endpoint model_type (LLM backend) pulldown -->
              <div style="display:flex;gap:8px;margin-top:6px;">
                <label class="setting-field" style="flex:1;" title="Which LLM client the API router uses to talk to this endpoint (api_base). Default auto = backend auto-deduces the client from the model name and api_base; pick an explicit value to force one (e.g. qwenvl_oai = OpenAI-compatible for LM Studio, llama.cpp server, vLLM, etc.).">
                  <span>Model Type</span>
                  <select class="ep-input-model-type" style="width:100%;">
                    ${LLM_MODEL_TYPES.map(mt => `<option value="${mt}" ${(ep.model_type || 'auto') === mt ? 'selected' : ''}>${mt}</option>`).join('')}
                  </select>
                </label>
              </div>

              <!-- Per-endpoint extra_body (raw request-body params) -->
              <div style="display:flex;gap:8px;margin-top:6px;">
                <label class="setting-field" style="flex:1;" title="Extra request-body params merged verbatim into the chat/completion POST body, as a JSON object, e.g. {&quot;safety_identifier&quot;:&quot;&lt;token&gt;&quot;}. Empty = nothing extra sent. Rejected on save if not a JSON object.">
                  <span>Extra Body (JSON)</span>
                  <input type="text" class="ep-input-extra-body" style="width:100%;font-family:monospace;"
                         value="${escapeHtml(Object.keys(ep.extra_body ?? {}).length ? JSON.stringify(ep.extra_body) : '')}">
                  <span class="ep-extra-body-error" style="color:var(--danger);font-size:11px;display:block;min-height:14px;"></span>
                </label>
              </div>

              <!-- Collapsible Sampling Parameters section (shown/hidden based on custom sampling toggle) -->
             <div class="ep-sampling-section ${epCustomSampling ? '' : 'ep-sampling-hidden'}">
               <div class="ep-sampling-header">Sampling Parameters</div>
               <div style="display:flex;gap:8px;margin-top:4px;">
                 <label class="setting-field" style="flex:1;">
                   <span>Temperature <output>${ep.temperature || '—'}</output></span>
                   <input type="range" min="0" max="2" step="0.05" class="ep-input-temperature" value="${ep.temperature || 0}">
                 </label>
                 <label class="setting-field" style="flex:1;">
                   <span>Top-P <output>${ep.top_p || '—'}</output></span>
                   <input type="range" min="0" max="1" step="0.01" class="ep-input-top-p" value="${ep.top_p || 0}">
                 </label>
               </div>
               <div style="display:flex;gap:8px;margin-top:4px;">
                 <label class="setting-field" style="flex:1;">
                   <span>Top-K</span>
                   <input type="number" min="0" max="200" step="1" class="ep-input-top-k" value="${ep.top_k || 0}" title="0 = use default">
                 </label>
                 <label class="setting-field" style="flex:1;">
                   <span>Min-P</span>
                   <input type="number" min="0" max="1" step="0.01" class="ep-input-min-p" value="${ep.min_p || 0}" title="0 = use default">
                 </label>
                 <label class="setting-field" style="flex:1;">
                   <span>Repeat Penalty</span>
                   <input type="number" min="1" max="2" step="0.01" class="ep-input-repeat-penalty" value="${ep.repeat_penalty || 0}" title="0 = use default">
                 </label>
               </div>
               <div style="display:flex;gap:8px;margin-top:4px;">
                 <label class="setting-field" style="flex:1;">
                   <span>Presence Penalty</span>
                   <input type="number" min="-2" max="2" step="0.1" class="ep-input-presence-penalty" value="${ep.presence_penalty || 0}" title="0 = use default">
                 </label>
                 <label class="setting-field" style="flex:1;">
                   <span>Frequency Penalty</span>
                   <input type="number" min="-2" max="2" step="0.1" class="ep-input-frequency-penalty" value="${ep.frequency_penalty || 0}" title="0 = use default">
                 </label>
                 <label class="setting-field" style="flex:1;">
                   <span>Max Tokens</span>
                   <input type="number" min="0" step="256" class="ep-input-max-tokens" value="${ep.max_tokens || 0}" title="0 = use default">
                 </label>
               </div>
             </div>

             <button class="api-endpoint-delete">Delete Endpoint</button>
           </div>
         </div>
       `;
    }).join('');

    // ── Event Delegation (no per-card listeners to leak) ──────────────────────
  // Flag guard prevents accumulating listeners on listEl across render calls
  if (!apiEndpointsListenersAttached) {
    apiEndpointsListenersAttached = true;

    // Click handler for buttons (expand, toggle visibility, move up/down, delete)
    listEl.addEventListener('click', handleApiEndpointClick);

    // Change handler for toggle checkbox (enable/disable endpoint)
    listEl.addEventListener('change', handleApiEndpointToggle);

    // Blur handler for input fields — save edits when focus leaves an input (capture phase)
    listEl.addEventListener('blur', handleApiEndpointBlur, true);

    // Keydown handler for input fields — Enter triggers save via blur (capture phase)
    listEl.addEventListener('keydown', handleApiEndpointKeydown, true);

    // Live update of range slider output values (temperature, top-p display)
    listEl.addEventListener('input', handleApiEndpointRangeInput);
  }
}

// ── Delegated event handlers for API endpoint cards ────────────────────────

function handleApiEndpointClick(e) {
  const card = e.target.closest('.api-endpoint-card');
  if (!card) return;
  const id = card.dataset.id;
  const endpoints = state.api_router?.endpoints || [];
  const ep = endpoints.find(ep => ep.id === id);
  if (!ep) return;

  if (e.target.closest('.api-endpoint-expand')) {
    // Expand/Collapse details panel
    const btn = e.target.closest('.api-endpoint-expand');
    const details = card.querySelector('.api-endpoint-details');
    btn.classList.toggle('open');
    details.classList.toggle('open');
  } else if (e.target.closest('.api-key-toggle')) {
    // Show/Hide API key
    const input = card.querySelector('.ep-input-key');
    if (input.type === 'password') {
      input.type = 'text';
      e.target.closest('.api-key-toggle').style.color = 'var(--accent)';
    } else {
      input.type = 'password';
      e.target.closest('.api-key-toggle').style.color = '';
    }
  } else if (e.target.closest('.api-endpoint-move-up')) {
    // Move endpoint up one position
    const idx = endpoints.indexOf(ep);
    if (idx > 0) {
      [endpoints[idx-1], endpoints[idx]] = [endpoints[idx], endpoints[idx-1]];
      sendApiRouterUpdate();
    }
  } else if (e.target.closest('.api-endpoint-move-down')) {
    // Move endpoint down one position
    const idx = endpoints.indexOf(ep);
    if (idx < endpoints.length - 1) {
      [endpoints[idx+1], endpoints[idx]] = [endpoints[idx], endpoints[idx+1]];
      sendApiRouterUpdate();
    }
  } else if (e.target.closest('.api-endpoint-delete')) {
    // Delete endpoint and clean up assignments
    if (confirm(`Delete endpoint "${ep.name}"?`)) {
      state.api_router.endpoints = endpoints.filter(e => e.id !== id);
      if (state.api_router.agent_priorities) {
        for (const type in state.api_router.agent_priorities) {
          state.api_router.agent_priorities[type] = state.api_router.agent_priorities[type].filter(e => e !== id);
        }
      }
      sendApiRouterUpdate();
    }
  }
}

function handleApiEndpointToggle(e) {
  // Enable/disable endpoint toggle
  const toggle = e.target.closest('.api-endpoint-toggle');
  if (toggle) {
    const card = toggle.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) { ep.enabled = e.target.checked; updateEndpointRest(ep); }
    return;
  }

  // Custom sampling toggle — show/hide the sampling section and save state
  const customSamplingToggle = e.target.closest('.ep-input-custom-sampling');
  if (customSamplingToggle) {
    const card = customSamplingToggle.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) {
      ep.use_custom_sampling = e.target.checked;
      // Toggle visibility of the sampling parameters section
      const section = card.querySelector('.ep-sampling-section');
      if (section) {
        section.classList.toggle('ep-sampling-hidden', !e.target.checked);
      }
      updateEndpointRest(ep);
    }
    return;
  }

  // Vision toggle — just save state immediately
  const visionToggle = e.target.closest('.ep-input-vision');
  if (visionToggle) {
    const card = visionToggle.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) {
      ep.vision_enabled = e.target.checked;
      updateEndpointRest(ep);
    }
  }

  // State save toggle — just save state immediately
  const stateSaveToggle = e.target.closest('.ep-input-state-save');
  if (stateSaveToggle) {
    const card = stateSaveToggle.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) {
      ep.state_save_enabled = e.target.checked;
      updateEndpointRest(ep);
    }
  }

  // Audio toggle — user click is the only writer, so the key stays absent on
  // endpoints the user never touched (absence-preserving).
  const audioToggle = e.target.closest('.ep-input-audio');
  if (audioToggle) {
    const card = audioToggle.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) {
      ep.audio_enabled = e.target.checked;
      updateEndpointRest(ep);
    }
  }

  // Video toggle — user click is the only writer (see audio toggle note).
  const videoToggle = e.target.closest('.ep-input-video');
  if (videoToggle) {
    const card = videoToggle.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) {
      ep.video_enabled = e.target.checked;
      updateEndpointRest(ep);
    }
  }

  // Thought signature toggle — save state immediately (mirror of vision/state save)
  const thoughtSigToggle = e.target.closest('.ep-input-thought-sig');
  if (thoughtSigToggle) {
    const card = thoughtSigToggle.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) {
      ep.supports_thought_signature = e.target.checked;
      updateEndpointRest(ep);
    }
  }

  // Reasoning effort pulldown — save state immediately on change
  const reasoningEffortSel = e.target.closest('.ep-input-reasoning-effort');
  if (reasoningEffortSel) {
    const card = reasoningEffortSel.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) {
      ep.reasoning_effort = e.target.value;
      updateEndpointRest(ep);
    }
  }

  // Model type pulldown — save state immediately on change (mirrors reasoning_effort)
  const modelTypeSel = e.target.closest('.ep-input-model-type');
  if (modelTypeSel) {
    const card = modelTypeSel.closest('.api-endpoint-card');
    const endpoints = state.api_router?.endpoints || [];
    const ep = endpoints.find(ep => ep.id === card.dataset.id);
    if (ep) {
      ep.model_type = e.target.value;
      updateEndpointRest(ep);
    }
  }
}

// Sentinel meaning "the user supplied nothing for this field" — the input element was
// absent, blank, or unparseable. BUG_0060: handleApiEndpointBlur used to coerce these
// into a hardcoded default (parseInt('') -> NaN -> 0), which then got persisted for the
// whole endpoint and destroyed values the user never touched (e.g. a -1 concurrency limit
// became 0, a 120000 token cap became 0).
const _EP_UNSET = Symbol('ep_unset');

// Read a value from an input inside an endpoint card.
// Returns _EP_UNSET when the element is missing, the value is blank, or parsing fails;
// callers use _epSet to decide what that means. An explicit "0" parses successfully and
// is therefore returned as a real value — 0 is a legitimate setting ("auto"), so it must
// never be confused with "the user said nothing".
function _epVal(card, selector, parseFn) {
  const el = card.querySelector(selector);
  if (!el) return _EP_UNSET;
  const raw = String(el.value ?? '').trim();
  if (raw === '') return _EP_UNSET;
  try {
    const v = parseFn(raw);
    return (Number.isNaN(v) || v === null || v === undefined) ? _EP_UNSET : v;
  } catch { return _EP_UNSET; }
}

// Assign ep[key] only when the user actually supplied a parseable value; otherwise the
// prior value is left untouched.
function _epSet(ep, card, key, selector, parseFn) {
  const v = _epVal(card, selector, parseFn);
  if (v !== _EP_UNSET) ep[key] = v;
}

function handleApiEndpointBlur(e) {
  const card = e.target.closest('.api-endpoint-card');
  if (!card || !card.querySelector(':scope > .api-endpoint-header')) return;
  const id = card.dataset.id;
  const endpoints = state.api_router?.endpoints || [];
  const ep = endpoints.find(ep => ep.id === id);
  if (!ep) return;

  // BUG_0060: every field below is written only when the user supplied a parseable
  // value. A blank box (e.g. select-all-then-click-away while retyping) now keeps the
  // stored value instead of persisting a manufactured default.
  // Note: clearing the API-key box therefore leaves the previous key in place rather
  // than writing the literal 'EMPTY'.
  _epSet(ep, card, 'name', '.ep-input-name', v => v.trim());
  _epSet(ep, card, 'api_base', '.ep-input-base', v => v.trim());
  _epSet(ep, card, 'api_key', '.ep-input-key', v => v.trim());
  _epSet(ep, card, 'model', '.ep-input-model', v => v.trim());

  // Integer fields
  _epSet(ep, card, 'max_retries', '.ep-input-retries', parseInt);
  _epSet(ep, card, 'concurrency_limit', '.ep-input-concurrency', parseInt);
  _epSet(ep, card, 'max_input_tokens', '.ep-input-tokens', parseInt);

  _epSet(ep, card, 'rate_limit_rpm', '.ep-input-rate-limit', parseInt);
  _epSet(ep, card, 'rate_limit_tpm', '.ep-input-rate-limit-tpm', parseInt);

  // Per-endpoint cost pricing (per-1M-token USD). parseFloat → blank keeps the
  // stored value (BUG_0060); a parsed 0 means "unpriced".
  _epSet(ep, card, 'input_per_m', '.ep-input-cost-input', parseFloat);
  _epSet(ep, card, 'output_per_m', '.ep-input-cost-output', parseFloat);
  _epSet(ep, card, 'cache_read_per_m', '.ep-input-cost-cache-read', parseFloat);
  _epSet(ep, card, 'cache_write_per_m', '.ep-input-cost-cache-write', parseFloat);

  // Checkbox toggles (optional elements)
  const visionCb = card.querySelector('.ep-input-vision');
  if (visionCb) ep.vision_enabled = visionCb.checked;
  const customSamplingCb = card.querySelector('.ep-input-custom-sampling');
  if (customSamplingCb) ep.use_custom_sampling = customSamplingCb.checked;
  const stateSaveCb = card.querySelector('.ep-input-state-save');
  if (stateSaveCb) ep.state_save_enabled = stateSaveCb.checked;
  // Absence-preserving readback: only re-sync audio/video when the key is already
  // present on the endpoint, so committing an unrelated text field never stamps a
  // False onto an endpoint whose key was never set. (Toggling on/off goes through
  // the change handler, which is the sole writer that first creates the key.)
  const audioCb = card.querySelector('.ep-input-audio');
  if (audioCb && ('audio_enabled' in ep)) ep.audio_enabled = audioCb.checked;
  const videoCb = card.querySelector('.ep-input-video');
  if (videoCb && ('video_enabled' in ep)) ep.video_enabled = videoCb.checked;
  // Unconditional readback (like vision/state_save): supports_thought_signature is falsy=off
  // with no absent-vs-False semantic difference, so stamping False on commit is harmless.
  const thoughtSigCb = card.querySelector('.ep-input-thought-sig');
  if (thoughtSigCb) ep.supports_thought_signature = thoughtSigCb.checked;
  const reasoningEffortSel = card.querySelector('.ep-input-reasoning-effort');
  if (reasoningEffortSel) ep.reasoning_effort = reasoningEffortSel.value || 'none';
  const modelTypeSel = card.querySelector('.ep-input-model-type');
  if (modelTypeSel) ep.model_type = modelTypeSel.value || 'auto';

  // Sampler parameters (blank means "leave as stored"; a parsed 0 means "use default")
  _epSet(ep, card, 'temperature', '.ep-input-temperature', parseFloat);
  _epSet(ep, card, 'top_p', '.ep-input-top-p', parseFloat);
  _epSet(ep, card, 'top_k', '.ep-input-top-k', parseInt);
  _epSet(ep, card, 'min_p', '.ep-input-min-p', parseFloat);
  _epSet(ep, card, 'repeat_penalty', '.ep-input-repeat-penalty', parseFloat);
  _epSet(ep, card, 'presence_penalty', '.ep-input-presence-penalty', parseFloat);
  _epSet(ep, card, 'frequency_penalty', '.ep-input-frequency-penalty', parseFloat);
  _epSet(ep, card, 'max_tokens', '.ep-input-max-tokens', parseInt);

  // extra_body — parse JSON text; reject malformed / non-object. Must run BEFORE the PUT.
  const extraBodyInput = card.querySelector('.ep-input-extra-body');
  if (extraBodyInput) {
    const errEl = card.querySelector('.ep-extra-body-error');
    const raw = extraBodyInput.value.trim();
    let parsed;
    try {
      parsed = raw ? JSON.parse(raw) : {};
    } catch (e) {
      if (errEl) errEl.textContent = '✕ extra_body: invalid JSON — ' + e.message;
      return;                       // do not PUT; mirrors app.js:5105-5106
    }
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      if (errEl) errEl.textContent = '✕ extra_body: must be a JSON object, e.g. {"key":"value"}';
      return;
    }
    // Only re-stamp ep.extra_body on an actual value change (the blur→PUT below is unconditional).
    if (JSON.stringify(parsed) !== JSON.stringify(ep.extra_body ?? {})) {
      ep.extra_body = parsed;
    }
    if (errEl) errEl.textContent = '';
  }

  updateEndpointRest(ep);
}

function handleApiEndpointKeydown(e) {
  if (e.key !== 'Enter') return;
  const input = e.target.closest('input.ep-input-name, input.ep-input-base, input.ep-input-key, input.ep-input-model, input.ep-input-retries, input.ep-input-concurrency, input.ep-input-tokens, input.ep-input-base-delay, input.ep-input-max-delay, input.ep-input-rate-limit, input.ep-input-cost-input, input.ep-input-cost-output, input.ep-input-cost-cache-read, input.ep-input-cost-cache-write, input.ep-input-top-k, input.ep-input-min-p, input.ep-input-repeat-penalty, input.ep-input-presence-penalty, input.ep-input-frequency-penalty, input.ep-input-max-tokens, input.ep-input-extra-body');
  if (input) input.blur();
}

// Live update range slider output values (temperature, top-p display next to label)
function handleApiEndpointRangeInput(e) {
  const slider = e.target.closest('input.ep-input-temperature, input.ep-input-top-p');
  if (!slider) return;
  // Find the <output> element in the same setting-field label
  const outputEl = slider.parentElement.querySelector('output');
  if (outputEl && parseFloat(slider.value) > 0) {
    outputEl.textContent = slider.value;
  } else if (outputEl) {
    outputEl.textContent = '—';
  }
}

function renderAgentApiAssignments() {
  // Reserved pseudo endpoint-ID, must match the _ENDPOINT_SENTINELS tuple in
  // agent_cascade/api_router_pkg/router.py (USE_LAST_ENDPOINT).
  // __use_last_endpoint__ = DYNAMIC Tier 1.5 (rides the global last-released/last-active marker).
  // With NO assignment the agent falls to the General Settings API default. Keep literals in sync.
  const USE_LAST_ENDPOINT = '__use_last_endpoint__';
  const container = document.getElementById('agent-api-assignments');
  if (!container) return;

  const endpoints = (state.api_router && state.api_router.endpoints) ? state.api_router.endpoints : [];
  const priorities = (state.api_router && state.api_router.agent_priorities) ? state.api_router.agent_priorities : {};

  // Show placeholder when agents haven't loaded yet (no endpoints to assign anyway)
  if (endpoints.length === 0) {
    container.innerHTML = `
      <div style="text-align:center;color:var(--text-muted);padding:12px;font-size:12px;">
        Add endpoints above, then assign them to agent types.
      </div>`;
    return;
  }

  // Extract unique agent types and their friendly names
  const typeToName = {};
  if (state.agents) {
    state.agents.forEach(a => {
      const type = (a.agent_type || 'orchestrator').toLowerCase();
      if (!typeToName[type]) typeToName[type] = a.name;
    });
  }

  const agentTypes = Object.keys(typeToName);
  // Ensure orchestrator and coder are always in the list even if missing
  if (!agentTypes.includes('orchestrator')) {
    agentTypes.unshift('orchestrator');
    typeToName['orchestrator'] = 'Orchestrator';
  }
  if (!agentTypes.includes('coder') && !agentTypes.includes('coder_agent')) {
    agentTypes.push('coder');
    typeToName['coder'] = 'Coder';
  }
  // Ensure Compressor is always in the list so users can assign API endpoints to it
  if (!agentTypes.includes('compressor')) {
    agentTypes.push('compressor');
    typeToName['compressor'] = 'Compressor';
  }
  // Ensure Security is always in the list so users can assign API endpoints to it
  if (!agentTypes.includes('security')) {
    agentTypes.push('security');
    typeToName['security'] = 'Security';
  }
  // Reserved pseudo-type: the Classifier's endpoint fallback list (shared by skill
  // selection and the completion classifier), stored under agent_priorities['skill_selector'].
  // Reuses the same ▲/▼/✕ UI + update_endpoints persistence.
  if (!agentTypes.includes('skill_selector')) {
    agentTypes.push('skill_selector');
    typeToName['skill_selector'] = 'Classifier';
  }
  // Reserved pseudo-type: the captioner's endpoint fallback list, stored under
  // agent_priorities['caption'] and resolved by router._get_caption_endpoint_cfg.
  // Like skill_selector it is a direct fallback list (NOT get_endpoint_chain), so
  // the sentinel endpoints are no-ops and are hidden (see showUseLast).
  if (!agentTypes.includes('caption')) {
    agentTypes.push('caption');
    typeToName['caption'] = 'Captioner';
  }

  if (endpoints.length === 0) {
    container.innerHTML = `
      <div style="text-align:center;color:var(--text-muted);padding:12px;font-size:12px;">
        Add endpoints above, then assign them to agent types.
      </div>`;
    return;
  }

  container.innerHTML = agentTypes.map(type => {
    const assignedIds = priorities[type] || [];
    const availableEndpoints = endpoints.filter(ep => !assignedIds.includes(ep.id));
    const friendlyName = typeToName[type] || (type.charAt(0).toUpperCase() + type.slice(1));

    // The sentinel option is always available (independent of availableEndpoints) so a user can
    // opt into last-active (dynamic) even when every real endpoint is already assigned.
    // It is hidden once assigned, mirroring real-endpoint dedup to avoid duplicates.
    // TODO 90 Scope B: the sentinel rides agent_priorities[type] and is honored ONLY by
    // get_endpoint_chain (Tier 1.5). The Classifier (skill_selector) resolves its endpoints via
    // skills/selector.py:resolve_endpoints, which drops non-endpoint ids and never calls
    // get_endpoint_chain — so the sentinel is a no-op there, and it is not deliberately offered.
    const showUseLast = type !== 'skill_selector' && type !== 'caption';
    const useLastOption = (showUseLast && !assignedIds.includes(USE_LAST_ENDPOINT))
      ? `<option value="${USE_LAST_ENDPOINT}">Use Last Endpoint</option>`
      : '';
    const addSelectHtml = `
      <select class="agent-api-add-select">
        <option value="">+ Add Endpoint</option>
        ${availableEndpoints.map(ep => `<option value="${escapeHtml(ep.id)}">${escapeHtml(ep.name)}</option>`).join('')}
        ${useLastOption}
      </select>
    `;

    let listHtml = assignedIds.map((eid, idx) => {
      const isLastActive = eid === USE_LAST_ENDPOINT;
      const ep = endpoints.find(e => e.id === eid);
      // Real endpoint removed from the list → hide it; a sentinel is never a real endpoint so it
      // must render even though endpoints.find misses it — EXCEPT where sentinels are never
      // offered (see showUseLast), so hide any stale persisted sentinel too.
      if (isLastActive && !showUseLast) return '';
      if (!isLastActive && !ep) return '';
      const displayName = isLastActive ? 'Use Last Endpoint' : ep.name;
      return `
        <div class="agent-api-priority-item">
          <span class="priority-num">${idx + 1}.</span>
          <span class="priority-name" title="${escapeHtml(displayName)}">${escapeHtml(displayName)}</span>
          <button class="agent-api-move-up" data-id="${escapeHtml(eid)}" ${idx === 0 ? 'disabled style="opacity:0.2"' : ''}>▲</button>
          <button class="agent-api-move-down" data-id="${escapeHtml(eid)}" ${idx === assignedIds.length - 1 ? 'disabled style="opacity:0.2"' : ''}>▼</button>
          <button class="agent-api-remove" data-id="${escapeHtml(eid)}">✕</button>
        </div>
      `;
    }).join('');

    return `
      <div class="agent-api-assignment" data-type="${escapeHtml(type)}">
        <div class="agent-api-assignment-header">
          <div class="agent-api-assignment-name">${escapeHtml(friendlyName)}:</div>
          <div class="agent-api-assignment-add">
            ${addSelectHtml}
          </div>
        </div>
        ${listHtml ? `<div class="agent-api-assignment-list">${listHtml}</div>` : `<div class="agent-api-default-label">(using General Settings API default)</div>`}
      </div>
    `;
  }).join('');

  // Bind Events
  container.querySelectorAll('.agent-api-assignment').forEach(block => {
    const type = block.dataset.type;
    const assignedIds = priorities[type] || [];

    // Add Select
    const select = block.querySelector('.agent-api-add-select');
    if (select) {
      select.addEventListener('change', (e) => {
        const id = e.target.value;
        if (id) {
          if (!priorities[type]) priorities[type] = [];
          priorities[type].push(id);
          updatePrioritiesRest();
        }
      });
    }

    // List actions
    block.querySelectorAll('.agent-api-priority-item').forEach(item => {
      const id = item.querySelector('.agent-api-remove').dataset.id;

      item.querySelector('.agent-api-remove').addEventListener('click', () => {
        priorities[type] = priorities[type].filter(eid => eid !== id);
        // Do NOT delete the key when the list empties. updatePrioritiesRest() posts the whole
        // agent_priorities object, so the old `delete` here made the POST omit the key entirely —
        // the server kept its entry and the assignment reappeared on the next broadcast. Sending
        // type: [] lets the server clear it; it drops the key on the next broadcast and the
        // re-sync settles cleanly.
        updatePrioritiesRest();
      });

      const upBtn = item.querySelector('.agent-api-move-up');
      if (upBtn) {
        upBtn.addEventListener('click', () => {
          const idx = priorities[type].indexOf(id);
          if (idx > 0) {
            [priorities[type][idx-1], priorities[type][idx]] = [priorities[type][idx], priorities[type][idx-1]];
            updatePrioritiesRest();
          }
        });
      }

      const downBtn = item.querySelector('.agent-api-move-down');
      if (downBtn) {
        downBtn.addEventListener('click', () => {
          const idx = priorities[type].indexOf(id);
          if (idx < priorities[type].length - 1) {
            [priorities[type][idx+1], priorities[type][idx]] = [priorities[type][idx], priorities[type][idx+1]];
            updatePrioritiesRest();
          }
        });
      }
    });
  });
}

// ── Media Generation Settings (image/video/music/TTS; separate REST resource) ──
// Config lives server-side in the shared pool_settings.json ('media_gen' key) and is
// read/written via /api/media_gen — independent of the localStorage settings blob.
// (Supersedes the deprecated image_gen UI, which was removed.)

// Fallback directories used only to seed the pulldowns on the very first load, when
// no config exists yet. They are derived from the install dir the server reports in
// GET /api/media_gen as `project_root` — NOT from the agent workspace, which is a
// different directory (AgentWorkspace) that holds no config/ tree at all.
// Until the first load resolves, fall back to relative segments so the fields are
// never seeded with another machine's absolute path.
let mgProjectRoot = null;       // set from the server on first successful load
let mgRootResolved = false;
// Data-driven panel state: the backend manifest (labels + field specs) is fetched
// once from GET /api/media_gen/manifest and the DOM is BUILT from it; subsequent
// loads only hydrate values in place (risk R6: the sub-tab hook re-runs this).
let MG_MANIFEST = null;
let mgDomBuilt = false;
// Backend blocks exactly as loaded from disk at hydrate time; saveMediaGenSettings
// consults it to tell "user-set" advanced fields apart from manifest-default
// hydration (C3: never stamp defaults/absent keys back into the config).
let MG_LOADED_BLOCKS = {};
let mgInitialLoadDone = false;

// Join the server-reported install root with a config-relative path. Falls back to
// the bare relative segment when the root is unknown, so we never emit a stale
// hardcoded absolute path from this machine.
function _mgRootedDir(rel) {
  if (mgProjectRoot) {
    return mgProjectRoot.replace(/[\\/]+$/, '') + '/' + rel;
  }
  return rel;
}

function _mgSetStatus(msg, type) {
  const el = document.getElementById('mg-status');
  if (!el) return;
  const colors = { ok: 'var(--accent)', error: '#ff6b6b', info: 'var(--text-muted)' };
  el.style.color = colors[type] || colors.info;
  el.textContent = msg || '';
}

function _mgShowSaved() {
  _mgSetStatus('✓ Saved', 'ok');
  clearTimeout(_mgShowSaved._t);
  _mgShowSaved._t = setTimeout(() => _mgSetStatus('', 'info'), 2500);
}

// ── Manifest-driven DOM construction ───────────────────────────────────────────
// Field element ids are mg-field-<backend>-<key>; build/hydrate/save all key off
// the manifest, so a new backend needs no UI edit.

function _mgFieldId(backendId, key) {
  return 'mg-field-' + backendId + '-' + key;
}

// One <label class="setting-field"><span title>… + <input …> per the existing
// settings-panel convention; input kind/limits come from the FieldSpec kind.
function _mgBuildField(backendId, spec) {
  const label = document.createElement('label');
  label.className = 'setting-field';
  const span = document.createElement('span');
  span.title = spec.help || spec.label || spec.key;
  span.textContent = spec.label || spec.key;
  label.appendChild(span);
  const el = document.createElement('input');
  el.id = _mgFieldId(backendId, spec.key);
  if (spec.kind === 'number') {
    el.type = 'number';
    if (spec.min != null) el.setAttribute('min', String(spec.min));
    if (spec.max != null) el.setAttribute('max', String(spec.max));
    if (spec.step != null) el.setAttribute('step', String(spec.step));
  } else if (spec.kind === 'checkbox') {
    el.type = 'checkbox';
    el.checked = true; // release_model_around_call: checked = ON (the default)
    label.className = 'setting-field toggle-field';
  } else if (spec.kind === 'url') {
    el.type = 'url';
  } else {
    el.type = 'text';
  }
  if (spec.placeholder) el.placeholder = spec.placeholder;
  label.appendChild(el);
  return label;
}

// Build the backend <select> options and one #mg-block-<id> per manifest entry:
// connection fields, then advanced fields, then a READ-ONLY output-path line
// (the media root is fixed, user decision O4). All fields are visible inline.
function _mgBuildDom() {
  const host = document.getElementById('mg-blocks');
  const sel = document.getElementById('mg-backend');
  if (!host || !sel || !MG_MANIFEST) return;
  while (sel.firstChild) sel.removeChild(sel.firstChild);
  for (const [id, m] of Object.entries(MG_MANIFEST)) {
    const opt = document.createElement('option');
    opt.value = id;
    opt.textContent = (m.label || id) + ' (' + (m.media_types || []).join('/') + ')';
    sel.appendChild(opt);
  }
  if (sel.options.length) sel.options[0].selected = true;
  for (const [id, m] of Object.entries(MG_MANIFEST)) {
    const block = document.createElement('div');
    block.id = 'mg-block-' + id;
    block.style.display = 'none';
    (m.connection_fields || []).forEach(spec => block.appendChild(_mgBuildField(id, spec)));
    (m.advanced_fields || []).forEach(spec => block.appendChild(_mgBuildField(id, spec)));
    const info = document.createElement('div');
    info.className = 'setting-note';
    info.title = 'Where generated media is written (fixed; not configurable)';
    info.textContent = 'Media output: <workspace>/logs/media/<images|audio|video>/';
    block.appendChild(info);
    host.appendChild(block);
  }
  mgDomBuilt = true;
}

// Show exactly one #mg-block-<id> per the backend selector (a config-tab switcher;
// the agent picks the real backend per-call). Unknown id -> first manifest entry.
function _mgToggleBackendVisibility(backend) {
  const ids = Object.keys(MG_MANIFEST || {});
  if (!ids.length) return;
  if (!ids.includes(backend)) backend = ids[0];
  document.querySelectorAll('[id^="mg-block-"]').forEach(el => {
    el.style.display = (el.id === 'mg-block-' + backend) ? '' : 'none';
  });
}

// Load current config and populate the fields. FIRST call fetches the manifest
// once and BUILDS the DOM; every later call (sub-tab hook) only HYDRATES values
// in place — never rebuilds (risk R6).
async function loadMediaGenSettings() {
  const mgBackend = document.getElementById('mg-backend');
  if (!mgBackend) return;

  if (!MG_MANIFEST) {
    try {
      const res = await fetch('/api/media_gen/manifest');
      if (res.ok) {
        const data = await res.json();
        if (data && data.backends && typeof data.backends === 'object') MG_MANIFEST = data.backends;
      }
    } catch (err) {
      console.warn('Failed to fetch media gen manifest:', err);
    }
  }
  if (!MG_MANIFEST) return; // panel stays inert until the manifest is reachable
  if (!mgDomBuilt) _mgBuildDom();

  let cfg = {};
  try {
    const res = await fetch('/api/media_gen');
    if (res.ok) {
      const data = await res.json();
      if (data && typeof data === 'object') cfg = data;
    }
  } catch (err) {
    console.warn('Failed to load media gen settings:', err);
  }

  // The server reports the install dir so fallbacks stay portable across machines.
  if (!mgRootResolved && typeof cfg.project_root === 'string' && cfg.project_root) {
    mgProjectRoot = cfg.project_root;
    mgRootResolved = true;
  }

  // Snapshot the on-disk blocks so save can tell user-set values from defaults.
  MG_LOADED_BLOCKS = cfg;

  // default_backend is vestigial (the agent picks the backend per-call); keep the
  // whitelist derived from the manifest so a config tab is always shown.
  const ids = Object.keys(MG_MANIFEST);
  mgBackend.value = ids.includes(cfg.default_backend) ? cfg.default_backend : (ids[0] || '');

  const mgTimeout = document.getElementById('mg-timeout');
  if (mgTimeout) {
    mgTimeout.value = (cfg.timeout != null) ? cfg.timeout : 180;
  }

  for (const [id, manifestEntry] of Object.entries(MG_MANIFEST)) {
    const block = (cfg[id] && typeof cfg[id] === 'object') ? cfg[id] : {};
    _mgHydrateFields(id, manifestEntry, block);
  }

  _mgToggleBackendVisibility(mgBackend.value);
}

// Set one field element from the config block, per its FieldSpec kind. Values
// come ONLY from the config block or the <AgentCascade_root> placeholder; an
// absent advanced number stays EMPTY (never the manifest default) so a later
// save cannot stamp a default over the user's global/config fallback (F1).
function _mgHydrateFields(backendId, manifestEntry, block) {
  const specs = (manifestEntry.connection_fields || []).concat(manifestEntry.advanced_fields || []);
  for (const spec of specs) {
    const el = document.getElementById(_mgFieldId(backendId, spec.key));
    if (!el) continue;
    const raw = block[spec.key];
    if (spec.kind === 'checkbox') {
      // Checkbox default comes from the spec (auto_launch/idle_unload default
      // OFF); None means legacy ON (release_model_around_call and any checkbox
      // added before FieldSpec.default). Normalise an absent/null value to the
      // effective default so the UI and the Python resolver agree on OFF.
      el.checked = (typeof raw === 'boolean') ? raw : (spec.default ?? true);
    } else if (spec.kind === 'number') {
      el.value = (raw != null) ? String(raw) : '';
    } else if (typeof raw === 'string' && raw !== '') {
      el.value = raw;
    } else if (spec.placeholder && spec.placeholder.includes('<AgentCascade_root>')) {
      el.value = _mgRootedDir(spec.placeholder.replace('<AgentCascade_root>/', ''));
    } else {
      el.value = '';
    }
  }
}

// Save via POST /api/media_gen. The body is built GENERICALLY from the manifest
// field specs for ALL backend blocks (not just the visible one), so a Save can
// never wipe an unrendered backend even without the server-side merge. Cleared
// text/url fields post '' (merge-preserve only fills ABSENT keys, so '' stays
// cleared); advanced numbers/checkboxes are written ONLY when the user set them
// (F1: no default-stamping; F3/C3: release_model_around_call absent unless OFF).
async function saveMediaGenSettings() {
  if (!MG_MANIFEST) return;
  const mgBackend = document.getElementById('mg-backend');
  if (!mgBackend) return;
  const visible = mgBackend.value;
  const body = {};

  const mgTimeout = document.getElementById('mg-timeout');
  if (mgTimeout) {
    let t = parseInt(mgTimeout.value, 10);
    if (isNaN(t)) t = 180;
    t = Math.min(600, Math.max(30, t));
    mgTimeout.value = String(t);
    body.timeout = t;
  }

  for (const [id, manifestEntry] of Object.entries(MG_MANIFEST)) {
    const block = {};
    const loaded = MG_LOADED_BLOCKS[id] && typeof MG_LOADED_BLOCKS[id] === 'object' ? MG_LOADED_BLOCKS[id] : {};
    const specs = (manifestEntry.connection_fields || []).concat(manifestEntry.advanced_fields || []);
    for (const spec of specs) {
      const el = document.getElementById(_mgFieldId(id, spec.key));
      if (!el) continue;
      if (spec.kind === 'checkbox') {
        // Round-trip against the LOADED effective value, never the spec default:
        // write el.checked only when it differs from what is on disk today, so a
        // default-OFF toggle persists its first enable AND an explicit false can
        // revert to true, while an untouched field is never stamped (server-side
        // merge-preserve fills absent keys only, so an omitted key keeps its value).
        const effDefault = spec.default ?? true;
        const eff = (loaded[spec.key] !== undefined && loaded[spec.key] !== null)
          ? loaded[spec.key] : effDefault;
        if (el.checked !== eff) block[spec.key] = el.checked;
        continue;
      }
      if (spec.kind === 'number') {
        // F1: an empty field was never typed into — leave the key absent so the
        // global/config fallback applies. Only user-typed numbers are written.
        const rawNum = (el.value || '').trim();
        if (rawNum === '') continue;
        let n = parseInt(rawNum, 10);
        if (isNaN(n)) continue;
        if (spec.min != null) n = Math.max(spec.min, n);
        if (spec.max != null) n = Math.min(spec.max, n);
        el.value = String(n);
        block[spec.key] = n;
        continue;
      }
      const v = (el.value || '').trim();
      if (spec.kind === 'url' && v && !/^https?:\/\//i.test(v)) {
        _mgSetStatus('✕ ' + (spec.label || spec.key) + ' must start with http:// or https://', 'error');
        return;
      }
      if (spec.kind === 'url' && !v && id === visible) {
        _mgSetStatus('✕ ' + (spec.label || spec.key) + ' is required for the selected backend', 'error');
        return;
      }
      if (spec.required && !v && id === visible) {
        _mgSetStatus('✕ ' + (spec.label || spec.key) + ' is required', 'error');
        return;
      }
      block[spec.key] = v;
    }
    body[id] = block;
  }

  try {
    const res = await fetch('/api/media_gen', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    let data = {};
    try { data = await res.json(); } catch (e) { /* non-JSON error body */ }

    if (res.ok && (data.status === 'ok' || data.ok === true)) {
      // The POST succeeded, so the posted body IS the new on-disk state for
      // every block we sent. Refresh the snapshot here — MG_LOADED_BLOCKS must
      // mirror disk or a later save mis-answers "did this key exist before"
      // (e.g. release-flag OFF→save→ON→save would silently drop the true).
      for (const id in body) {
        if (MG_LOADED_BLOCKS[id] && typeof MG_LOADED_BLOCKS[id] === 'object') {
          Object.assign(MG_LOADED_BLOCKS[id], body[id]);
        } else {
          MG_LOADED_BLOCKS[id] = body[id];
        }
      }
      _mgShowSaved();
    } else {
      const msg = data.message || data.error || `Save failed (${res.status})`;
      _mgSetStatus('✕ ' + msg, 'error');
    }
  } catch (err) {
    _mgSetStatus('✕ Save failed: ' + err.message, 'error');
  }
}

function initMediaGenSettings() {
  if (!mgInitialLoadDone && document.getElementById('mg-backend')) {
    mgInitialLoadDone = true;
    loadMediaGenSettings();
  }

  const mgSave = document.getElementById('mg-save');
  if (mgSave) {
    mgSave.addEventListener('click', (e) => {
      e.stopPropagation();
      saveMediaGenSettings();
    });
  }

  // Backend selector toggle: show/hide the manifest-built field blocks.
  const mgBackend = document.getElementById('mg-backend');
  if (mgBackend) {
    mgBackend.addEventListener('change', () => _mgToggleBackendVisibility(mgBackend.value));
  }
  // No directory-change pulldown reloaders: the endpoint-fed pulldowns were removed
  // (their ComfyUI keys were dead — C2; the live default_config keys are plain
  // Advanced text fields now). The agent-facing list of configs lives in __help (W3).
}

// Reload config whenever the Agent & Tools → System sub-tab is shown so edits
// made elsewhere are always reflected.
document.querySelectorAll('.settings-sub-tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    if (btn.dataset.target === 'subtab-system') {
      loadMediaGenSettings();
    }
  });
});

initMediaGenSettings();

/** Bulk endpoint/priority update — import-style + structural add/delete/reorder only.
 * Carries base_revision as a stale-tab guard (the server logs a mismatch; last-write-wins).
 * Single-endpoint field edits and priority-order changes use the REST helpers below. */
function sendApiRouterUpdate() {
  if (!state.api_router) return;
  send({
    type: 'update_endpoints',
    base_revision: endpointsRevision,
    endpoints: state.api_router.endpoints || [],
    agent_priorities: state.api_router.agent_priorities || {}
  });
  endpointsRevision += 1; // optimistic advance; the server broadcast re-syncs it
  // Optimistically re-render locally
  renderApiEndpoints();
  renderAgentApiAssignments();
}

/** Single-endpoint field edit → PUT /api/endpoints/{id} (persists + broadcasts server-side). */
function updateEndpointRest(ep) {
  if (!ep || !ep.id) return;
  fetch(`/api/endpoints/${encodeURIComponent(ep.id)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(ep),
  }).catch(err => console.warn('[endpoints] PUT /api/endpoints/{id} failed:', err));
  renderApiEndpoints();
}

/** Priority-order change → POST /api/endpoints/priorities (persists + broadcasts server-side). */
function updatePrioritiesRest() {
  if (!state.api_router) return;
  fetch('/api/endpoints/priorities', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ agent_priorities: state.api_router.agent_priorities || {} }),
  }).catch(err => console.warn('[endpoints] POST /api/endpoints/priorities failed:', err));
  renderAgentApiAssignments();
}

const btnAddEndpoint = document.getElementById('btn-add-endpoint');
if (btnAddEndpoint) {
  btnAddEndpoint.addEventListener('click', (e) => {
    e.stopPropagation(); // Prevent the settings section from collapsing
    if (!state.api_router) state.api_router = { endpoints: [], agent_priorities: {} };
    if (!state.api_router.endpoints) state.api_router.endpoints = [];

    // Add a new blank endpoint with defaults matching the backend dataclass.
      // Schema-complete on purpose (BUG_0060): an omitted field used to be filled in
      // downstream by a `?? 0` renderer, which is indistinguishable from a real 0.
      state.api_router.endpoints.push({
        id: crypto.randomUUID(),
        name: 'New Endpoint',
        api_base: 'http://localhost:1234/v1',
        api_key: 'EMPTY',
        model: '',
        model_type: 'auto',
        enabled: true,
        max_retries: 2,
        concurrency_limit: -1, // -1 = unlimited (backend default)
        max_input_tokens: 0,
        rate_limit_rpm: 0,
        rate_limit_tpm: 0,
        temperature: 0,
        top_p: 0,
        top_k: 0,
        min_p: 0,
        repeat_penalty: 0,
        presence_penalty: 0,
        frequency_penalty: 0,
        max_tokens: 0,
        vision_enabled: true,
        use_custom_sampling: false,
        state_save_enabled: false,
        audio_enabled: false,
        video_enabled: false,
        supports_thought_signature: false,
        reasoning_effort: 'none',
        extra_body: {}
      });

    sendApiRouterUpdate();
  });
}

// ── Chrome session-history form-state restore (BUG_0134) ─────────────────────
// Chrome stores form-control state in the session history entry and restores it on
// Back/Forward *after* the page scripts have run (verified: the DOM already holds
// the stale snapshot when `pageshow` fires). Opt every settings control out of that
// mechanism so the localStorage store stays the single source of truth. The initial
// sweep covers the whole document (sidebar session/workspace/security/AFK controls
// are settings too); the chat draft and session filter keep Chrome's restore because
// they hold transient text, not settings.
function disableSessionHistoryFormRestore(root) {
  if (!root) return;
  const keepRestore = new Set(['chatInput', 'sessionSearch']);
  const mark = (el) => {
    if (!el || el.type === 'file') return;
    if (el.id && keepRestore.has(el.id)) return;
    if (!el.hasAttribute('autocomplete')) el.setAttribute('autocomplete', 'off');
  };
  if (typeof root.matches === 'function' && root.matches('input, select, textarea')) mark(root);
  if (typeof root.querySelectorAll === 'function') {
    root.querySelectorAll('input, select, textarea').forEach(mark);
  }
}
disableSessionHistoryFormRestore(document);
if (sidePanel) {
  new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      for (const node of mutation.addedNodes) {
        if (node.nodeType === 1) disableSessionHistoryFormRestore(node);
      }
    }
  }).observe(sidePanel, { childList: true, subtree: true });
}

// Chrome may also restore the whole page from the back/forward cache without
// re-running loadSettings(). Re-apply the store on any history restore, then push
// the restored config if the socket is already open (a reconnect that raced the
// restore may have sent the browser's stale snapshot back to the server).
function _isBackForwardNavigation() {
  try {
    const nav = performance.getEntriesByType && performance.getEntriesByType('navigation')[0];
    return !!nav && nav.type === 'back_forward';
  } catch (e) {
    return false;
  }
}
window.addEventListener('pageshow', (event) => {
  if (!settingsLoaded) return;
  if (!(event && event.persisted) && !_isBackForwardNavigation()) return;
  loadSettings();
  // Backend-authoritative (Batch B): re-hydrate from the server's last snapshot instead of
  // pushing a full update_config. The server value wins over any bfcache-restored form state.
  if (pendingSettings) syncPoolSettings(pendingSettings);
});

// ── Page hide/unload: clear debounce timers and flush settings ──
// `beforeunload` is NOT fired when the page enters the back/forward cache, so
// flush on `pagehide` too (it fires for navigation, tab close and bfcache entry).
function flushSettingsForPageExit() {
  clearAutoSecurityTimers();

  // Flush any pending debounced save timer
  if (_saveSettingsTimer) {
    clearTimeout(_saveSettingsTimer);
    _saveSettingsTimer = null;
  }

  // Only force-save if loadSettings has already run (avoids saving HTML defaults on first load + close)
  if (!settingsLoaded) return;

  try {
    saveSettings(false);
  } catch (e) {
    // Silently ignore errors during unload
  }
}
window.addEventListener('beforeunload', flushSettingsForPageExit);
window.addEventListener('pagehide', flushSettingsForPageExit);
