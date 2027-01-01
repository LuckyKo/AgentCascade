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

import ast
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

from agent_cascade.constants import DEFAULT_SECURITY_DISABLED_TOOLS

# Settings for LLMs
DEFAULT_MAX_INPUT_TOKENS: int = int(
    os.getenv('AGENT_CASCADE_DEFAULT_MAX_INPUT_TOKENS',
              65000))  # The LLM will truncate the input messages if they exceed this limit

# Settings for agents
MAX_LLM_CALL_PER_RUN: int = int(os.getenv('AGENT_CASCADE_MAX_LLM_CALL_PER_RUN', 250))
DEFAULT_MAX_TURNS: int = int(os.getenv('AGENT_CASCADE_DEFAULT_MAX_TURNS',
                                       250))  # Default turn limit per agent execution
# ── Soft turn limit ──────────────────────────────────────────────────────────
# When enabled, a run continues past max_turns (with budget warnings + a wrap-up
# nudge every SOFT_TURN_LIMIT_WARNING_INTERVAL turns); this ceiling is the hard stop.
SOFT_TURN_LIMIT: bool = False
SOFT_TURN_LIMIT_WARNING_INTERVAL: int = 5
SOFT_TURN_LIMIT_ABSOLUTE_MAX: int = int(
    os.getenv('AGENT_CASCADE_SOFT_TURN_LIMIT_ABSOLUTE_MAX',
              1000))  # Hard ceiling for soft mode (effectuated turns per run)
# ── Effort level (coarse turn/nesting/budgeting preset) ────────────────────────
# A single dial that bounds per-call turn count, nested sub-agent depth, and (via the
# budgeting gate) whether per-call max_turns/token_budget overrides are honored. The
# preset is read live by the engine on each run; it never mutates the persisted
# max_turns / enable_agent_budgeting values — those keep the user's own setting and are
# combined with the notch at enforcement time.
EFFORT_LEVELS: Tuple[str, ...] = ('low', 'medium', 'high', 'ultra')

# Default notch. 'ultra' imposes no notch cap and defers to Max Turns per Run / the
# user's existing budgeting choice, so it is a pure no-op vs. the pre-dial engine — a
# zero-surprise upgrade that never silently restricts an existing install. Env-backed
# (AGENT_CASCADE_EFFORT_LEVEL); an env value outside EFFORT_LEVELS falls back to 'ultra'.
_EFFORT_ENV_RAW = os.getenv('AGENT_CASCADE_EFFORT_LEVEL', 'ultra')
_EFFORT_ENV_NORM = _EFFORT_ENV_RAW.strip().lower() if isinstance(_EFFORT_ENV_RAW, str) else ''
EFFORT_LEVEL_DEFAULT: str = _EFFORT_ENV_NORM if _EFFORT_ENV_NORM in EFFORT_LEVELS else 'ultra'


def _normalize_effort_level(value) -> str:
    """Normalize an effort value to 'low'|'medium'|'high'|'ultra'; unknown -> EFFORT_LEVEL_DEFAULT."""
    v = value.strip().lower() if isinstance(value, str) else ''
    return v if v in EFFORT_LEVELS else EFFORT_LEVEL_DEFAULT


# Public alias: the canonical normalizer (consumers import this).
normalize_effort_level = _normalize_effort_level

# Per-notch per-call turn ceiling, in turns per agent run. None (ultra) = no notch cap;
# defer to Max Turns per Run (instance.max_turns / DEFAULT_MAX_TURNS).
EFFORT_TURN_CAPS: Dict[str, Optional[int]] = {
    'low': 30, 'medium': 50, 'high': 100, 'ultra': None,
}

# Per-notch nested sub-agent depth ceiling (depth of the child; 1 = direct child of the
# root). 0 (low) = zero sub-agents (delegation rejected); None (ultra) = defer to
# pool.settings.max_nesting_depth (the server hard ceiling).
EFFORT_NESTED_CAPS: Dict[str, Optional[int]] = {
    'low': 0, 'medium': 3, 'high': 7, 'ultra': None,
}


def effort_budgeting_forced_off(level: str) -> bool:
    """True for ultra: budgeting is forced off so the run always uses max turns (no
    per-call token budget). False for low/med/high: the user's Enable Agent Budgeting
    toggle is honored. 'ultra' is the all-out notch, so it never lets a budget cap it."""
    return normalize_effort_level(level) == 'ultra'


def effort_suppresses_auto_skill(level: str) -> bool:
    """True only for the 'low' notch: the one notch that forbids the auto-skill
    reflection extension.

    medium/high/ultra keep the extension — their turn cap bounds the ORIGINAL run and
    the reflection budget is granted on top, as before. Suppressing it at medium/high
    too silently disabled skill generation for anyone who moved the dial off 'ultra'.
    """
    return normalize_effort_level(level) == 'low'


def effective_turn_cap(requested_or_none: Optional[int], effort_level: str) -> int:
    """Clamp a per-call turn budget by the active effort notch.

    ``notch`` = EFFORT_TURN_CAPS[level]; None (ultra) defers to Max Turns per Run
    (``requested_or_none`` is the instance's own per-run bound, which already carries the
    pool's Max Turns per Run upstream). low/med/high return min(base, notch) — an explicit
    request above the notch is clamped down to the notch; ultra passes the base through
    unchanged. For a non-ultra notch the effective floor is the notch itself (>= 30).
    """
    notch = EFFORT_TURN_CAPS.get(normalize_effort_level(effort_level))
    base = requested_or_none if requested_or_none else DEFAULT_MAX_TURNS
    if notch is None:                 # ultra: no notch cap, defer to Max Turns per Run
        return base
    return min(base, notch)


def effective_soft_limit_cap(initial_turns_available: int, effort_level: str) -> int:
    """Absolute turn ceiling for the soft-turn-limit path, bounded by the active notch.

    When ``soft_turn_limit`` is ON the loop may run past max_turns up to
    SOFT_TURN_LIMIT_ABSOLUTE_MAX. For low/med/high the notch is the hard per-run
    ceiling, so the soft path can never exceed it (otherwise ``soft_turn_limit``
    silently defeats the effort cap). ultra has no notch, so it keeps the existing
    ceiling — at least initial_turns_available, else SOFT_TURN_LIMIT_ABSOLUTE_MAX.
    """
    notch = EFFORT_TURN_CAPS.get(normalize_effort_level(effort_level))
    base = max(initial_turns_available, SOFT_TURN_LIMIT_ABSOLUTE_MAX)
    return base if notch is None else min(base, notch)


def soft_ceiling_for_run(initial_turns_available: int, effort_level: str,
                         soft_turn_limit: bool) -> int:
    """Absolute turn ceiling for the soft-turn-limit path, honoring the user's intent.

    When ``soft_turn_limit`` is ON the user has explicitly asked to respect the soft limit
    at ALL effort levels, so the ceiling is the absolute max (never notch-collapsed) — a
    run may over-run past the effort notch. When OFF the ceiling is notch-collapsed via
    :func:`effective_soft_limit_cap` (the notch is the hard per-run ceiling; the soft path
    is inert anyway when OFF).
    """
    if soft_turn_limit:
        return max(initial_turns_available, SOFT_TURN_LIMIT_ABSOLUTE_MAX)
    return effective_soft_limit_cap(initial_turns_available, effort_level)


# ── Auto effort mode (per-dispatch difficulty → effort notch) ──────────────────
# OPT-IN (default OFF). When enabled, a fresh call_agent child gets its effort notch
# estimated per dispatch (classifier path, else the zero-cost heuristic) instead of
# inheriting the flat pool dial. When OFF the feature is fully inert: effort_level_override
# stays None and effective_effort_level returns the pool notch — byte-identical to the
# pre-feature engine. See agent_cascade.effort_estimator.

def _env_float(name: str, default: float) -> float:
    """Env float with a safe fallback; a malformed override never crashes import."""
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


# Master switch. False (default) = feature inert; the estimator is never invoked.
AUTO_EFFORT_ENABLED: bool = os.getenv('AGENT_CASCADE_AUTO_EFFORT', '0').strip().lower() in ('1', 'true', 'yes', 'on')
# Estimator preference: 'classifier' | 'heuristic'. An unknown value is coerced to
# 'classifier' here and revalidated (defensively) in the estimator and config handler.
AUTO_EFFORT_ESTIMATOR: str = (os.getenv('AGENT_CASCADE_AUTO_EFFORT_ESTIMATOR', 'classifier').strip().lower() or 'classifier')

# Notch used when the classifier has NO opinion (endpoint down / timeout / abstention /
# an answer outside trivial|standard|hard). A degraded estimate must not silently
# down-shift every task, so it defaults to the conservative 'high'; the manual dial is
# still a ceiling, so this can only tighten, never bypass, the user's dial. Must be one of
# EFFORT_LEVELS — an invalid value falls back to 'high' (NOT EFFORT_LEVEL_DEFAULT, whose
# 'ultra' fallback would be reckless for a failure path). Only consulted when the
# estimator is 'classifier'; an explicit 'heuristic' mode always uses the heuristic score.
AUTO_EFFORT_FALLBACK_NOTCH: str = (
    os.getenv('AGENT_CASCADE_AUTO_EFFORT_FALLBACK_NOTCH', 'high').strip().lower() or 'high')
if AUTO_EFFORT_FALLBACK_NOTCH not in EFFORT_LEVELS:
    AUTO_EFFORT_FALLBACK_NOTCH = 'high'

# Score thresholds that map a 0..1 difficulty estimate to a notch; must be strictly
# increasing (low < medium < high). Shipped defaults are the fallback if an env override
# breaks monotonicity, because non-monotonic thresholds make notch selection nonsensical.
_AUTO_EFFORT_LOW_MAX_DEFAULT = 0.40     # score < this -> 'low'
_AUTO_EFFORT_MEDIUM_MAX_DEFAULT = 0.70  # score < this -> 'medium'
_AUTO_EFFORT_HIGH_MAX_DEFAULT = 0.95    # score < this -> 'high', else 'ultra'
AUTO_EFFORT_LOW_MAX: float = _env_float('AGENT_CASCADE_AUTO_EFFORT_LOW_MAX', _AUTO_EFFORT_LOW_MAX_DEFAULT)
AUTO_EFFORT_MEDIUM_MAX: float = _env_float('AGENT_CASCADE_AUTO_EFFORT_MEDIUM_MAX', _AUTO_EFFORT_MEDIUM_MAX_DEFAULT)
AUTO_EFFORT_HIGH_MAX: float = _env_float('AGENT_CASCADE_AUTO_EFFORT_HIGH_MAX', _AUTO_EFFORT_HIGH_MAX_DEFAULT)

if not (AUTO_EFFORT_LOW_MAX < AUTO_EFFORT_MEDIUM_MAX < AUTO_EFFORT_HIGH_MAX):
    from agent_cascade.log import logger as _auto_effort_logger
    _auto_effort_logger.warning(
        'auto-effort thresholds not strictly increasing (low=%s medium=%s high=%s); '
        'falling back to defaults', AUTO_EFFORT_LOW_MAX, AUTO_EFFORT_MEDIUM_MAX, AUTO_EFFORT_HIGH_MAX)
    AUTO_EFFORT_LOW_MAX = _AUTO_EFFORT_LOW_MAX_DEFAULT
    AUTO_EFFORT_MEDIUM_MAX = _AUTO_EFFORT_MEDIUM_MAX_DEFAULT
    AUTO_EFFORT_HIGH_MAX = _AUTO_EFFORT_HIGH_MAX_DEFAULT

# When True (default) the manual effort dial is a CEILING on the auto notch: auto may pick
# low/medium/high but never above the dial. False -> auto fully overrides the dial.
AUTO_EFFORT_RESPECT_MANUAL_CEILING: bool = os.getenv('AGENT_CASCADE_AUTO_EFFORT_CEILING', '1').strip().lower() in ('1', 'true', 'yes', 'on')

# Bounded classifier dispatch: single endpoint attempt (latency ceiling) and input truncation.
AUTO_EFFORT_CLASSIFIER_TIMEOUT_SECONDS: float = _env_float('AGENT_CASCADE_AUTO_EFFORT_CLASSIFIER_TIMEOUT', 3.0)
AUTO_EFFORT_CLASSIFIER_MAX_CHARS: int = int(_env_float('AGENT_CASCADE_AUTO_EFFORT_CLASSIFIER_MAX_CHARS', 4000))


def effective_effort_level(pool_level, instance=None) -> str:
    """Resolve the effort notch for one agent run — the single source of truth.

    A per-instance auto-effort override (set on a call_agent dispatch) wins when it is a
    valid notch; otherwise fall back to the pool dial (normalized). Every notch reader
    (turn clamp / nesting cap / budgeting gate / auto-skill gate) must call this so the
    four gates never disagree about which notch a run is on.

    Tolerates instance=None (pool-level previews) and an instance lacking the override
    attribute (legacy doubles). A non-strings override (e.g. a MagicMock auto-attribute)
    is ignored and the pool dial is used, so mocks and partial objects behave as before.
    """
    override = getattr(instance, 'effort_level_override', None) if instance is not None else None
    if isinstance(override, str) and override.strip().lower() in EFFORT_LEVELS:
        return override.strip().lower()
    return normalize_effort_level(pool_level)


# ── Token budget (cost/token-budget feature, Slice 2) ─────────────────────────
# Optional, ADDITIVE per-instance cap on GENERATED tokens (completion-only), a
# second mode of the turn budget. 0 (default) = disabled: turns-mode stays
# byte-for-byte unchanged and no token logic runs. When > 0, the run-loop budget
# warnings are driven by the cumulative generated-token accumulator (telemetry
# ``get_instance_generated_tokens``) instead of the turn count, so re-sent prompt
# context never spends the budget. The hard-cut toggle (``soft_turn_limit``) is
# reused — no new toggle. The ``$`` shown alongside is only rendered when the
# serving endpoint is priced (Slice 1 ``cost.py``).
DEFAULT_TOKEN_BUDGET: int = int(os.getenv('AGENT_CASCADE_DEFAULT_TOKEN_BUDGET', 0))
# BUG_0510 Phase 0 — non-LLM progress-proxy (stuck) signal. 0 = OFF (default):
# the turn-boundary novelty computation is skipped entirely (zero hot-path cost).
# When > 0, a consecutive low-novelty turn counter is maintained on the
# AgentInstance and one ``progress_signal`` telemetry event is emitted per
# low-novelty turn. Read-only aggregation of data the loop already produces —
# no LLM call, no control-flow change. Phase 1 will wire this counter to the
# existing warn→escalate ladder; nothing consumes it yet.
PROGRESS_SIGNAL_ENABLED: int = int(os.getenv('AGENT_CASCADE_PROGRESS_SIGNAL_ENABLED', 0))
SECURITY_AGENT_MAX_TURNS: int = int(os.getenv('AGENT_CASCADE_SECURITY_AGENT_MAX_TURNS',
                                              10))  # Turn limit for system-launched Security advisor
# Skill Advisor: single semantic-match decision (read skill list + emit JSON verdict) — tight budget.
SKILL_ADVISOR_MAX_TURNS: int = int(
    os.getenv('AGENT_CASCADE_SKILL_ADVISOR_MAX_TURNS',
              10))  # Turn limit for the system-launched Skill Advisor (semantic skill matcher)
# Skill Advisor pre-filter cap: max candidate skills passed into the advisor prompt.
# Coarse keyword pre-filter (SkillMatcher) ranks skills against task+context; when fewer than
# this many match, ALL skills are passed instead (safe fallback — no regression). Raise if the
# corpus grows well past ~100 and token budget demands a tighter cap.
SKILL_ADVISOR_MAX_CANDIDATES: int = int(
    os.getenv('AGENT_CASCADE_SKILL_ADVISOR_MAX_CANDIDATES',
              12))  # Top-N skill candidates in the advisor prompt (keyword pre-filter)

# ── Debug-verbosity switches (BUG_0291) ──────────────────────────────────────────
# Extra per-module slot/scheduler tracing, OFF by default ('0'/unset = off). A normal
# acquire+release already emits one structured line per transition; set
# AGENT_CASCADE_DEBUG_SLOTS=1 to additionally emit the redundant per-module duplicates
# (EndpointScheduler.acquire internals, SLOT_REACQUIRED, router recovery,
# last_released_endpoint, SECURITY_SLOT_*), the per-turn [MEMORY_HINT] submit line, and
# the toggle-off [STATE_SAVE_SKIP]/[STATE_RESTORE_SKIP] repeats. Deliberately NOT derived
# from AGENT_CASCADE_DEBUG — a routine DEBUG run stays quiet (same rationale as
# AGENT_CASCADE_DEBUG_HTTP; see log.py). Gated sites read settings.DEBUG_SLOTS so tests can
# monkeypatch it.
DEBUG_SLOTS: bool = os.getenv('AGENT_CASCADE_DEBUG_SLOTS', '0').strip().lower() in ('1', 'true')

# ── Post-compression MCP tool unload ──────────────────────────────────────────
# After every successful L1 compression, mark every still-loaded discovered MCP
# (deferred) tool for unload (agent_instance._mcp_tools_marked_for_unload) and drop
# only those still marked from the previous compression — a dispatch since then
# unmarks, and tools named in the post-compression summary text are exempt while
# named. The first compression after a load therefore marks only; a still-unused
# tool is unloaded at the next compression. The unload is announced as ONE marker queued onto the next tool result
# so it survives session reload (see pool/session_io re-derive). The
# deferred-tool token win is an optimization, not a correctness fix, so this ships
# dark: set AGENT_CASCADE_UNLOAD_UNUSED_TOOLS_POST_COMPRESSION=1 to enable. Off
# (default) ⇒ byte-identical behavior to append-only discovery (no marker queued,
# re-derive unchanged). Gated sites read settings.UNLOAD_UNUSED_TOOLS_POST_COMPRESSION
# so tests can monkeypatch it.
UNLOAD_UNUSED_TOOLS_POST_COMPRESSION: bool = os.getenv(
    'AGENT_CASCADE_UNLOAD_UNUSED_TOOLS_POST_COMPRESSION', '0'
).strip().lower() in ('1', 'true')

# BUG_0631 self-compression: when enabled, an in-loop compression may summarize the L1 window on
# the SAME agent instance (prefix-cache hit) instead of spawning a separate Compressor. Off
# (default) ⇒ byte-identical to the Compressor path (the same-agent attempt is inert when the flag
# is False or engine is None). Gated sites read settings.SELF_COMPRESSION_ENABLED and
# settings.SELF_COMPRESSION_MAX_TURNS so tests can monkeypatch them.
SELF_COMPRESSION_ENABLED: bool = os.getenv(
    'AGENT_CASCADE_SELF_COMPRESSION_ENABLED', '0'
).strip().lower() in ('1', 'true')
SELF_COMPRESSION_MAX_TURNS: int = int(
    os.getenv('AGENT_CASCADE_SELF_COMPRESSION_MAX_TURNS', 3
    ))  # N-turn budget for the same-agent self-summary before falling back to the Compressor

# BUG_0631 companion — pre-compression KV checkpoint (off by default).
# OFF (default) ⇒ NO checkpoint save/restore at all (no drive burn; byte-identical to today).
# ON ⇒ at the compression warning threshold (X−5%) AC saves a dedicated KV checkpoint
# ``L1ckp_<instance>``, and immediately before the same-agent self-compression turn it restores
# that checkpoint so the model's prefix cache hits the warm pre-compression prefix instead of
# re-prefilling. The dedicated ``L1ckp_`` label deliberately does NOT match AC's ``_cleanup_old_states``
# pattern (``<instance>_<TS>``), so the regular per-instance save cleanup never eats it. AC does
# NO cleanup of these files — the autoloader's own eviction (newest-N / byte-budget) reaps them, and
# the checkpoint is KEPT for reuse across compressions. Only applies to the same-agent self-compression
# path (NOT the separate-Compressor fallback, which passes save_fn=None). Gated sites read
# settings.COMPRESSION_KV_PRECHECKPOINT / pool.settings.compression_kv_precheckpoint so tests can monkeypatch.
COMPRESSION_KV_PRECHECKPOINT: bool = os.getenv(
    'AGENT_CASCADE_COMPRESSION_KV_PRECHECKPOINT', '0'
).strip().lower() in ('1', 'true')

# User-configurable save band for the pre-checkpoint (mirrors COMPRESSION_WARNING_THRESHOLD).
# When the toggle above is ON, AC pre-saves the L1ckp_<instance> checkpoint once usage_pct exceeds
# THIS percentage (independent of the warning/force thresholds, which keep their own roles).
# Default 90.0 == the warning threshold. Clamped 50.0..99.0 by the config handler.
COMPRESSION_KV_PRECHECKPOINT_THRESHOLD: float = float(
    os.getenv('AGENT_CASCADE_COMPRESSION_KV_PRECHECKPOINT_THRESHOLD', '90'))

# KV state-save gates (state_ops.save_instance_state_result): per-instance cooldown
# between successful saves and a minimum context size worth persisting. 0 disables
# each gate. Read live from pool.settings (PoolSettings defaults seeded here);
# state_ops falls back to these constants when no pool is attached.
STATE_SAVE_COOLDOWN_S: float = 600
STATE_SAVE_MIN_CONTEXT_TOKENS: int = 100000

# ── Tool dry-run / preview-before-commit + preview-verified auto-confirm (BUG_0425) ──
# Optional preview of a side-effecting tool's concrete effect (unified diff for write/edit,
# affected-files+sizes for delete/copy/move, command-echo for shell) BEFORE it commits, plus
# the ability to surface that preview on the approval a human sees and to auto-confirm a
# bounded, in-workspace, agent-owned change. ALL FIVE default OFF ⇒ every gated code path
# behaves exactly as before (no preview computed, no dry_run param advertised to the model,
# no auto-confirm). Gated sites read settings.<FLAG> (module attribute) so tests can
# monkeypatch it.
#
# TOOL_DRY_RUN_ENABLED: when ON, side-effecting tools advertise a `dry_run` boolean schema
# param and honour it — dry_run=True returns the preview WITHOUT touching disk (no write, no
# backup, no ownership change, no approval request). OFF (default) ⇒ the param is not in the
# schema, so the model cannot request it and every call path is unchanged.
TOOL_DRY_RUN_ENABLED: bool = os.getenv(
    'AGENT_CASCADE_TOOL_DRY_RUN_ENABLED', '0'
).strip().lower() in ('1', 'true')
#
# TOOL_PREVIEW_ATTACHED_TO_APPROVAL: when ON, a tool call that DOES require a human approval
# carries its computed preview (diff / affected-files / command-echo) on the PendingApproval,
# surfaced in the Telegram body, the REST list_pending_approvals payload, and the WebUI. A
# no-op without a preview, so defaulting OFF is consistent.
TOOL_PREVIEW_ATTACHED_TO_APPROVAL: bool = os.getenv(
    'AGENT_CASCADE_TOOL_PREVIEW_ATTACHED_TO_APPROVAL', '0'
).strip().lower() in ('1', 'true')
#
# TOOL_AUTO_CONFIRM_ENABLED: when ON, a bounded, in-workspace, agent-owned, low-risk preview
# may skip the human approval gate (see ApprovalMixin.preview_auto_confirms). OFF (default) ⇒
# every non-auto-approved operation still blocks on the human/security gate exactly as today.
TOOL_AUTO_CONFIRM_ENABLED: bool = os.getenv(
    'AGENT_CASCADE_TOOL_AUTO_CONFIRM_ENABLED', '0'
).strip().lower() in ('1', 'true')
#
# TOOL_AUTO_CONFIRM_MAX_DIFF_LINES: the ceiling on preview size (in diff lines) for an
# auto-confirm — a preview longer than this is treated as too big to trust and escalates.
# Only consulted when TOOL_AUTO_CONFIRM_ENABLED is on. Default 200.
TOOL_AUTO_CONFIRM_MAX_DIFF_LINES: int = int(os.getenv('AGENT_CASCADE_TOOL_AUTO_CONFIRM_MAX_DIFF_LINES', 200))
#
# TOOL_AUTO_CONFIRM_SCOPE: the ownership/scope policy for auto-confirm. 'owned-in-workspace'
# (default) requires every affected path to resolve inside the workspace AND be owned by the
# requesting agent. Any other value is treated as the most conservative (no auto-confirm) —
# unknown values fall back to 'owned-in-workspace' rather than widening the blast radius.
TOOL_AUTO_CONFIRM_SCOPE: str = (
    os.getenv('AGENT_CASCADE_TOOL_AUTO_CONFIRM_SCOPE', 'owned-in-workspace').strip().lower()
    or 'owned-in-workspace'
)

# ── Lazy / on-use MCP server connect (BUG_0310 follow-up) ────────────────────
# Default ON. Boot PARKS every enabled MCP server — it registers stub tool objects carrying
# real schema (read from config/mcp_tools_cache.json) into every template's function_map and
# connects ZERO of them, removing the synchronous `mcp_connect` boot phase (warm median
# ≈3.7 s; see [[bug0310-boot-baselines-mcp-is-hot-skill-scan-is-not]]). A parked server
# connects lazily on first use of one of its tools (tool_search unlock + a dispatcher
# pre-flight backstop) under a per-server single-flight guard. If ALL of a server's tools
# become disabled for every agent it is turned off (disconnected + suppressed); re-enabling
# restores connectability. Set AGENT_CASCADE_MCP_LAZY_CONNECT=0 to restore the exact previous
# eager connect-at-boot path (kill-switch). Tests patch this module attribute. See
# [[ac-mcp-lazy-connect-gotchas]].
MCP_LAZY_CONNECT: bool = os.getenv('AGENT_CASCADE_MCP_LAZY_CONNECT', '1').strip().lower() not in ('0', 'false', '')
# Per-step wall-clock cap (connect handshake AND tools/list, applied to each) for the lazy
# on-use connect. Default 30.0 — matches the value connect_server hardcoded before it was
# parameterized, so enabling lazy mode does not silently make connects more likely to time
# out. The dispatcher's DMS `_in_blocking_tool` bound around a connect is derived from THIS
# value (mcp_manager.lazy_connect_dms_bound = 2× this + teardown margin), so a legitimately
# slow connect is never DMS-terminated in its tail.
MCP_LAZY_CONNECT_TIMEOUT_S: float = float(os.getenv('AGENT_CASCADE_MCP_LAZY_CONNECT_TIMEOUT_S', 30.0))
# When the tool-metadata cache is cold/stale for a parked server, boot spawns ONE bounded
# one-shot daemon thread that does connect→tools/list→disconnect to populate
# config/mcp_tools_cache.json off the boot thread (so the synchronous `mcp_connect` phase
# still measures ≈0). Set AGENT_CASCADE_MCP_LAZY_COLD_INTERROGATE=0 to suppress it — e.g.
# the BUG_0310 boot probe (plans/bug0310_probe.py), which must not spawn a real chrome-devtools
# child to measure the stub-registration-only phase. Off ⇒ a cold cache simply stays cold;
# tools surface once metadata is cached (next boot with the flag on).
MCP_LAZY_COLD_INTERROGATE: bool = os.getenv('AGENT_CASCADE_MCP_LAZY_COLD_INTERROGATE', '1').strip().lower() not in ('0', 'false', '')

# ── Durable message outbox ──────────────────────────────────────────────────
# Master switch for delivering messages sent to a reaped/dismissed destination
# (one not present in pool.instances). ON (default): such a message is persisted
# to logs/outbox/<name>.jsonl and drained into the queue when a same-named
# instance is (re)registered — closing the recurring report-loss gap. OFF: send
# to a nonexistent destination returns the legacy lossy error and writes nothing.
# Kill-switch via AGENT_CASCADE_DURABLE_MESSAGE_OUTBOX=0. Gated sites read this
# module attribute (not an imported name) so tests can monkeypatch it.
DURABLE_MESSAGE_OUTBOX_ENABLED: bool = os.getenv('AGENT_CASCADE_DURABLE_MESSAGE_OUTBOX', '1').strip().lower() not in ('0', 'false', '')

# ── AFK nudge mode (basic | admin) ─────────────────────────────────────────────
# 'basic' keeps the current AFK behavior (auto-reject + canned idle nudge). 'admin'
# spawns a read-only Admin agent that reviews the idle session and hands back the
# continuation message. Admin is a per-call fresh spawn (like call_agent children) —
# it never seeds or shares the fixed Security warm-reuse name.
def _normalize_afk_mode(value) -> str:
    """Normalize an AFK mode value to 'basic' | 'admin'; non-string/unknown -> 'basic'."""
    v = value.strip().lower() if isinstance(value, str) else ''
    return 'admin' if v == 'admin' else 'basic'


# Public alias: the canonical normalizer (runtime_state re-exports it for its consumers).
normalize_afk_mode = _normalize_afk_mode

AFK_MODE_DEFAULT: str = _normalize_afk_mode(os.getenv('AGENT_CASCADE_AFK_MODE', 'basic'))
AFK_ADMIN_MAX_TURNS: int = int(
    os.getenv('AGENT_CASCADE_AFK_ADMIN_MAX_TURNS', 30))  # Turn budget for the AFK Admin agent
AFK_ADMIN_FIRST_YIELD_TIMEOUT: float = float(
    os.getenv('AGENT_CASCADE_AFK_ADMIN_FIRST_YIELD_TIMEOUT', 45.0))  # First-yield guard (s)
# Fixed instance_name of the session-continuing AFK Admin call_agent child. Re-called on every
# AFK window so the child's session (and KV) persists across windows; the reaper provides the
# fresh view once it goes idle past AGENT_IDLE_TIMEOUT. Must match the name the root passes in
# its AFK trigger text — any drift on re-call is hard-rejected by the call_agent identity guard.
AFK_ADMIN_INSTANCE_NAME: str = (
    os.getenv('AGENT_CASCADE_AFK_ADMIN_INSTANCE_NAME') or 'AFK_Admin')

# ── Security agent warm reuse ──────────────────────────────────────────────────
# Reuse a single warm Security instance across security checks so the LLM prompt prefix
# stays byte-identical and hits the server-side KV cache, instead of spawning a fresh
# Security_<rid> per check. Default ON; flip AGENT_CASCADE_SECURITY_REUSE=0 to reproduce
# today's fresh-spawn-per-check behavior exactly (the mandatory env kill-switch).
SECURITY_REUSE_ENABLED: bool = os.getenv('AGENT_CASCADE_SECURITY_REUSE',
                                         '1').strip().lower() not in ('0', 'false', 'off', 'no')
# Fixed instance name for the shell_cmd / tool-approval path (security_handler.py). A fixed
# name is REQUIRED for the cache win — a per-rid name changes the prompt bytes every check.
SECURITY_REUSE_APPROVAL_NAME: str = os.getenv('AGENT_CASCADE_SECURITY_REUSE_APPROVAL_NAME', 'Security_guard')
# Fixed instance name for the skill-advisor path (advisor_runner.py). Deliberately distinct
# from the approval name: that path holds no lock, so it must not share one warm object.
SECURITY_REUSE_SKILL_ADVISOR_NAME: str = os.getenv('AGENT_CASCADE_SECURITY_REUSE_SKILL_ADVISOR_NAME', 'Security_skilladvisor')

# ── Compressor agent warm reuse ───────────────────────────────────────────────
# BUG_0330: reuse one warm Compressor (+ one warm CompressorReview) across compressions/
# consolidations/reviews so the stable conversation[0] prefix hits the server-side KV cache
# instead of a fresh Compressor_<n> / CompressionReviewer_<n> per op. Default ON; set
# AGENT_CASCADE_COMPRESSOR_REUSE=0 (or false/off/no) to fall back to the legacy per-op
# fresh-name behavior (byte-identical to pre-feature: the warm names are never created).
COMPRESSOR_REUSE_ENABLED: bool = os.getenv('AGENT_CASCADE_COMPRESSOR_REUSE',
                                           '1').strip().lower() not in ('0', 'false', 'off', 'no')
# Fixed instance name for the warm Compressor (L1 compression + L2 consolidation share it: same
# soul, same prefix; they already share the Compressor_<n> name space today). A fixed name is
# REQUIRED for the cache win — a per-op name changes the prompt bytes every op.
COMPRESSOR_WARM_NAME: str = os.getenv('AGENT_CASCADE_COMPRESSOR_WARM_NAME', 'Compressor_warm')
# Fixed name for the warm compaction reviewer. Deliberately distinct from the summarizer warm
# name: the reviewer runs the Compressor class with a different task prompt and config
# (tool-less, max_turns=1), and a distinct claim keeps a held summarizer from blocking a review.
COMPRESSOR_REVIEWER_WARM_NAME: str = os.getenv(
    'AGENT_CASCADE_COMPRESSOR_REVIEWER_WARM_NAME', 'CompressorReviewer_warm')
# The single source of truth for the fixed warm-reuse instance names. Idle-dismissal
# (pool/idle_manager.py) and boot-restore warm-agent reset (snapshot.py) both key on this
# frozenset instead of re-listing the four constants, so a new warm name is defined once.
WARM_REUSE_INSTANCE_NAMES: frozenset[str] = frozenset({
    SECURITY_REUSE_APPROVAL_NAME, SECURITY_REUSE_SKILL_ADVISOR_NAME,
    COMPRESSOR_WARM_NAME, COMPRESSOR_REVIEWER_WARM_NAME,
})
# Insurance cap (defense-in-depth): N > 0 retires + re-seeds the warm instances after N
# successful reuses. Default 0 = off, matching Security's uncapped warm behavior. Revisit only
# if telemetry shows a prompt-DNA drift signal (start at N=100 then).
COMPRESSOR_REUSE_MAX_REUSES: int = int(os.getenv('AGENT_CASCADE_COMPRESSOR_REUSE_MAX_REUSES', 0))
# Max seconds an L2 consolidation waits for a HELD Compressor_warm claim — e.g. one held by a
# concurrent in-flight L1 base compression — before falling back to a fresh Compressor_<n>,
# instead of immediately abandoning KV-cache reuse. Covers only the transient "another op is
# mid-run" case; a miss on a FREE claim (instance ineligible / empty-after-release) is never waited on.
# 0 disables the wait entirely (immediate fresh-spawn fallback).
COMPRESSOR_REUSE_CLAIM_WAIT_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_COMPRESSOR_REUSE_CLAIM_WAIT', '90'))

# ── System-launched advisor toolset ───────────────────────────────────────────
# Disabled tools for SYSTEM-LAUNCHED advisors (the Security guard and the Skill Advisor).
# Deliberately separate from the UI per-agent disabled_tools map: the UI setting governs
# user- and agent-called sub-agents, while system advisors use this fixed set so a UI edit
# cannot widen or narrow their capabilities.
#
# The default is the fixed tool floor for the system-launched Security guard / Skill Advisor:
# the seed (DEFAULT_SECURITY_DISABLED_TOOLS - {'shell_cmd'}) with scan_skills dropped, plus
# image_gen / tool_search / send_message / media_gen / call_cli_agent / view_image (host/coord
# tools the guard never needs) and web_search / web_extractor / view_media — a trusted
# reviewer must not fetch untrusted web content or view media, so those untrusted-content
# tools are kept off the guard's attack surface.
# System agents keep read-only shell via restricted_shell=True, so shell_cmd stays out.
# Comma-separated tool names; empty string disables nothing (0 = no restrictions).
_ADVISOR_DISABLED_TOOLS_DEFAULT = ','.join(sorted(
    (DEFAULT_SECURITY_DISABLED_TOOLS - {'shell_cmd', 'scan_skills'})
    | {'image_gen', 'tool_search', 'send_message', 'media_gen', 'call_cli_agent', 'view_image',
       'web_search', 'web_extractor', 'view_media'}
))
ADVISOR_AGENT_DISABLED_TOOLS: frozenset[str] = frozenset(
    t.strip() for t in os.getenv('AGENT_CASCADE_ADVISOR_DISABLED_TOOLS',
                                 _ADVISOR_DISABLED_TOOLS_DEFAULT).split(',') if t.strip())
if not ADVISOR_AGENT_DISABLED_TOOLS:
    # An empty set is a deliberate escape hatch, so we do not refuse to start — but say it loudly:
    # the SYSTEM-launched Security guard / Skill Advisor would run with no tool restrictions at all.
    from agent_cascade.log import logger as _advisor_toolset_logger
    _advisor_toolset_logger.warning(
        '[ADVISOR-TOOLSET] AGENT_CASCADE_ADVISOR_DISABLED_TOOLS resolved to an EMPTY set — the '
        'system-launched Security guard / Skill Advisor runs UNGUARDED, with destructive tools '
        '(write_file, edit_file, delete_file, code_interpreter, call_cli_agent, ...) ENABLED. '
        'Unset the env var to restore the default protection: %s', _ADVISOR_DISABLED_TOOLS_DEFAULT)
# ── Security approval cache ───────────────────────────────────────────────────
# Caches Security-guard verdicts keyed by tool-call signature (tool_name + sha1 of
# canonical tool_args) so repeated identical guard reviews collapse into one LLM turn.
# Default ON; flip AGENT_CASCADE_SECURITY_APPROVAL_CACHE=0 to reproduce today's
# review-every-time behavior exactly (the mandatory env kill-switch).
SECURITY_APPROVAL_CACHE_ENABLED: bool = os.getenv('AGENT_CASCADE_SECURITY_APPROVAL_CACHE',
                                                 '1').strip().lower() not in ('0', 'false', 'off', 'no')
# TTL (seconds) a cached verdict stays authoritative before the guard re-reviews it.
# This is a staleness bound, NOT a disable toggle — the kill-switch is
# AGENT_CASCADE_SECURITY_APPROVAL_CACHE above. A single LLM verdict governs all
# repeats of a signature for this window, so a fluke verdict (unlucky deny on a
# safe command, approve on a borderline one) is amplified across repeats; the TTL
# is the bound on that exposure.
SECURITY_APPROVAL_CACHE_TTL_SECONDS: float = float(os.getenv(
    'AGENT_CASCADE_SECURITY_APPROVAL_CACHE_TTL', 300))
# Compressor: its tool restrictions come from UI config (seeded by the one-time class-defaults
# migration, which disables nearly all of its tools) — it only performs compression internally.
# A single turn forces no tool calls, guaranteeing a pure one-shot summary. Bump only if the
# Compressor is ever given tools back.
COMPRESSOR_AGENT_MAX_TURNS: int = int(os.getenv('AGENT_CASCADE_COMPRESSOR_AGENT_MAX_TURNS',
                                                1))  # Turn limit for the system-launched Compressor agent
MAX_AUTO_CONTINUE_ATTEMPTS: int = 5  # Max consecutive auto-continue attempts per episode before giving up (each attempt consumes one real turn)
# Reasoning-only soft "continue" (pure-resend) attempts before falling back to a full retry.
# Soft continues share the MAX_AUTO_CONTINUE_ATTEMPTS budget with full retries, so an episode is
# bounded at exactly min(N, cap) soft + (cap - min(N, cap)) full attempts.
REASONING_ONLY_CONTINUE_ATTEMPTS: int = int(os.getenv('AGENT_CASCADE_REASONING_ONLY_CONTINUE_ATTEMPTS', 2))
# Soft-continue mode for the reasoning-only path. When True (default), each reasoning-only soft
# continue injects an escalating USER nudge ("stop thinking / produce output") so the model gets an
# explicit instruction instead of a bare resend. When False, a reasoning-only soft continue is a PURE
# RESEND: no message is appended and nothing is rolled back — the LLM is simply re-called on the same
# history with the reasoning message still in place. Set AGENT_CASCADE_SOFT_CONTINUE_NUDGE=0 to get
# the pure-resend behavior.
SOFT_CONTINUE_NUDGE_ENABLED: bool = os.getenv('AGENT_CASCADE_SOFT_CONTINUE_NUDGE', '1') == '1'

# Trust boundary (OWASP LLM01, indirect prompt injection): when ON, untrusted tool
# outputs are wrapped in <tag> delimiters and a standing system-prompt line tells the
# model to treat delimited content as data, never instructions. Default OFF (opt-in)
# to keep the per-turn wrapper overhead out of the working set; set
# AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT=1 to enable the wrapper. (The 2026-11-27 security
# audit SEC-04 had made it ON-by-default; it was flipped back to OFF on 2026-11-29
# because the ~500 persisted wraps in a large session are re-sent every turn, a
# non-trivial compounding token cost. Re-enable per-deployment if you ingest
# attacker-controllable content.)
UNTRUSTED_TOOL_OUTPUT_WRAPPER: bool = os.getenv('AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT', '0') == '1'
# Single source of truth for the trust-boundary delimiter tag, shared by the
# tool-output wrapper (engine/tool_execution.py) and the system-prompt line
# (engine/turn_setup.py).
UNTRUSTED_TOOL_OUTPUT_TAG: str = 'untrusted_tool_output'

# ── Memory vault write screen (OWASP LLM01, persistent indirect prompt injection) ──
# Screen writes into .agent_lessons/ and admin_suggestion_box/ for instruction-injection
# patterns before they hit disk. This is the only PERSISTENT injection vector in AC — a
# poisoned vault note is re-loaded as context by every future agent. Default ON: it rejects
# only obviously malicious directives (pattern list + zero-false-positive validation live in
# _INJECTION_PATTERNS in operation_manager/file_operations.py). Disable with
# AGENT_CASCADE_MEMORY_VAULT_WRITE_SCREEN=0.
MEMORY_VAULT_WRITE_SCREEN: bool = os.getenv('AGENT_CASCADE_MEMORY_VAULT_WRITE_SCREEN', '1') == '1'

# ── Secure remote control (BUG_0435) — auth / audit / rate config ──────────────
# Deployment-level controls for secure remote control of the AC server. Env-only,
# NEVER persisted to pool_settings.json (they are secrets + deployment topology;
# must not round-trip through the WebUI settings save or appear in GET /api/settings).
# The SECRET credentials and the bind host are read live in agent_cascade/auth.py at
# request time (so tests can flip enforcement via monkeypatch.setenv without a reload):
#   AGENT_CASCADE_HOST (default 127.0.0.1 — loopback-first; replaces old hard-coded 0.0.0.0)
#   AGENT_CASCADE_ADMIN_API_KEY   (controller REST key; unset => inert on loopback)
#   AGENT_CASCADE_VIEWER_API_KEYS (comma-separated read-only keys; unset => none)
# NOTE these are distinct from AGENT_CASCADE_API_KEY, which is the LLM *provider* key
# (api_server.py __main__) and must never be conflated with server auth.
# Operational knobs below are env-at-import constants (house pattern), read once.
AUDIT_ENABLED: bool = os.getenv('AGENT_CASCADE_AUDIT_ENABLED', '1') == '1'
AUDIT_RETENTION_DAYS: int = int(os.getenv('AGENT_CASCADE_AUDIT_RETENTION_DAYS', '30'))
RATE_LIMIT_MUTATING_PER_MIN: int = int(os.getenv('AGENT_CASCADE_RATE_LIMIT_MUTATING_PER_MIN', '30'))
RATE_LIMIT_HANDSHAKE_PER_MIN: int = int(os.getenv('AGENT_CASCADE_RATE_LIMIT_HANDSHAKE_PER_MIN', '10'))
RATE_LIMIT_APPROVE_PER_MIN: int = int(os.getenv('AGENT_CASCADE_RATE_LIMIT_APPROVE_PER_MIN', '60'))
RATE_LIMIT_SLOWROUTE_PER_MIN: int = int(os.getenv('AGENT_CASCADE_RATE_LIMIT_SLOWROUTE_PER_MIN', '10'))
# (No TRUST_PROXY constant here on purpose: auth.trust_proxy_enabled() reads
# AGENT_CASCADE_TRUST_PROXY live at call time so tests/ops can flip it without
# re-import. An import-time copy here would be a misleading dead duplicate.)


def resolve_config_dir(fallback: 'str | Path | None' = None) -> Path:
    """Resolve the project config directory that holds shared config files
    (``mcp_servers.json``, ``pool_settings.json``, ``api_endpoints*.json``, ...).

    Priority:
    1. ``AGENT_CASCADE_CONFIG_DIR`` env var — per-run override that relocates the whole
       ``config/`` dir (e.g. to a per-save workspace). Unset = default behavior.
    2. The ``fallback`` argument — for call sites whose config dir is relative to a
       caller-supplied root (e.g. ``shared_init`` passes ``project_root``). Joined with
       ``'config'``.
    3. ``<project root>/config`` (this file lives in ``agent_cascade/``, one level below root).

    This is the production counterpart of the test-only ``AGENT_CASCADE_TEST_CONFIG_DIR``
    redirect; it never reads that var, so tests are unaffected.
    """
    env_val = os.getenv('AGENT_CASCADE_CONFIG_DIR')
    if env_val:
        # User-facing input — may contain a home-dir tilde, so expand it. The `fallback`
        # below is a caller-supplied Path (already resolved, never a tilde), so it is not.
        return Path(env_val).expanduser()
    if fallback is not None:
        return Path(fallback) / 'config'
    return Path(__file__).resolve().parent.parent / 'config'


def resolve_agents_dir(fallback: 'str | Path | None' = None) -> Path:
    """Resolve the agents (souls) directory. ``AGENT_CASCADE_AGENTS_DIR`` wins (C1);
    unset -> ``<fallback>/agents`` or ``<project root>/agents`` (unchanged default)."""
    env_val = os.getenv('AGENT_CASCADE_AGENTS_DIR')
    if env_val:
        return Path(env_val).expanduser()
    if fallback is not None:
        return Path(fallback) / 'agents'
    return Path(__file__).resolve().parent.parent / 'agents'


def resolve_shared_skills_dir() -> 'Path | None':
    """Resolve ``AGENT_CASCADE_SHARED_SKILLS_DIR`` (C1). Returns None when unset so
    SkillManager keeps its CWD-relative ``agents/global/*`` defaults byte-identically."""
    env_val = os.getenv('AGENT_CASCADE_SHARED_SKILLS_DIR')
    return Path(env_val).expanduser() if env_val else None


def _resolve_default_workspace() -> str:
    """Resolve DEFAULT_WORKSPACE at import time.

    Priority:
    1. AGENT_CASCADE_DEFAULT_WORKSPACE env var (if set)
    2. Docker mount point /workspace (only if running inside a Docker container)
    3. Sibling AgentWorkspace directory relative to project root (e.g., ../AgentWorkspace from agent_cascade/)
    4. workspace/ under project root

    This ensures images/logs go to the correct workspace regardless of CWD when server starts.
    """
    env_val = os.getenv('AGENT_CASCADE_DEFAULT_WORKSPACE')
    if env_val:
        return os.path.abspath(env_val)

    # Docker deployment: /workspace is mounted as AgentWorkspace
    # Only use this if we're actually inside a Docker container (/.dockerenv marker)
    if os.path.exists('/.dockerenv') and Path('/workspace').exists():
        return str(Path('/workspace').resolve())

    # Determine project root: agent_cascade/ is one level below project root
    project_root = Path(__file__).resolve().parent.parent

    # Prefer sibling AgentWorkspace directory (e.g., N:\work\WD\AgentWorkspace)
    sibling_ws = project_root.parent / 'AgentWorkspace'
    if sibling_ws.exists():
        return str(sibling_ws.resolve())

    # Check for workspace/ under project root
    local_ws = project_root / 'workspace'
    if local_ws.exists():
        return str(local_ws.resolve())

    # Ultimate fallback: workspace/ under project root (always valid, will be created)
    return str((project_root / 'workspace').resolve())


# Settings for tools
DEFAULT_WORKSPACE: str = _resolve_default_workspace()
# Global tool-result safety net: any tool result over this trigger is cut to
# DEFAULT_WILD_READ_TRUNCATION_CHARS with a spillover pointer + warning. Default 25000 chars.
DEFAULT_TOOL_RESULT_MAX_CHARS: int = int(os.getenv('AGENT_CASCADE_TOOL_RESULT_MAX_CHARS', 25000))
# Truncation CUT for wild reads / over-limit results (when the trip threshold above is
# exceeded). Content beyond this window is probably useless, so the agent gets just enough
# to see what's there. Default 4000 chars.
DEFAULT_WILD_READ_TRUNCATION_CHARS: int = int(os.getenv('AGENT_CASCADE_WILD_READ_TRUNCATION_CHARS', 4000))
DEFAULT_READ_FILE_MAX_LINES: int = int(os.getenv('AGENT_CASCADE_READ_FILE_MAX_LINES', 120))  # DEPRECATED — not used for no-limit reads
# read_file default CHAR truncation for a NO-LIMIT read (limit is None): the body is cut to
# this many rendered chars at a whole-line boundary (last line kept complete, never chopped).
# A bounded read (explicit limit/range) is NOT char-truncated — the requested range wins.
# Reads incrementally to ~this size so memory is O(window), not O(file). UI + env:
# read_file_max_chars / AGENT_CASCADE_READ_FILE_MAX_CHARS. -1/0 DISABLES (falls back to the
# 25k global net only).
DEFAULT_READ_FILE_MAX_CHARS: int = int(os.getenv('AGENT_CASCADE_READ_FILE_MAX_CHARS', 4000))
# Wall-clock ceiling (seconds) for a single grep search before it aborts with a
# "narrow your search" error. Kept low so a pathological wide search can't hang the
# agent for tens of seconds; ripgrep searches normally finish well under this.
DEFAULT_GREP_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_GREP_TIMEOUT', 5.0))
# ripgrep is told not to STREAM files larger than this as text. With `--text`
# (required so NUL-byte files are not silently skipped) a multi-GB model artifact is read
# byte-by-byte, blows the grep timeout and reports a misleading "scope too broad" error.
# Such files are instead skipped by the streaming search and only their FIRST
# GREP_LARGE_FILE_HEAD_KB KiB are scanned (enough for JSON/model headers), with the skip
# reported in the result. Set to 0 to disable the cap (old, unbounded behaviour).
GREP_MAX_FILE_SIZE_MB: int = int(os.getenv('AGENT_CASCADE_GREP_MAX_FILE_SIZE_MB', 100))
GREP_LARGE_FILE_HEAD_KB: int = int(os.getenv('AGENT_CASCADE_GREP_LARGE_FILE_HEAD_KB', 64))
# Safety caps for the header scan of over-size files: never scan more than this many files
# or spend more than this many seconds walking/stat-ing the scope to find them.
GREP_LARGE_FILE_SCAN_LIMIT: int = int(os.getenv('AGENT_CASCADE_GREP_LARGE_FILE_SCAN_LIMIT', 50))
GREP_LARGE_FILE_SCAN_BUDGET_S: float = float(
    os.getenv('AGENT_CASCADE_GREP_LARGE_FILE_SCAN_BUDGET_S', 0.75))
# One matched line is not necessarily one line of text — a JSONL record (or any
# minified log) can be 5-500 KB on a single line. The char budget is applied to rendered
# entries, so without a per-line cap a handful of JSONL matches consume the whole budget and
# dump megabytes into the spillover file. Each rendered content column is abbreviated to
# this many characters (0 disables the cap); the omitted length is disclosed on the line so
# the agent can re-target with read_logs/read_file. Kept generous enough that ordinary code
# lines are byte-identical to before.
GREP_MAX_LINE_CHARS: int = int(os.getenv('AGENT_CASCADE_GREP_MAX_LINE_CHARS', 500))

DEFAULT_HEURISTIC_MATCH_THRESHOLD: float = float(os.getenv('AGENT_CASCADE_HEURISTIC_MATCH_THRESHOLD', 0.90))
# Wall-clock ceiling (seconds) for the CPU-bound document-parse step in web_extractor /
# SimpleDocParser. The network download is already bounded by _HTTP_FETCH_TIMEOUT
# (utils.py); this bounds pdfminer/pdfplumber etc., which can run for minutes on a
# large/corrupt PDF. On timeout the parse is abandoned in a worker thread and a clean
# DocParserError is returned to the agent.
# PDF gets the longest budget (pdfminer on a 100-page PDF can take 30-90s); fast
# text-based types (txt/html/csv/tsv/md) fall back to the default below.
WEB_EXTRACTOR_PARSE_TIMEOUT_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_WEB_EXTRACTOR_PARSE_TIMEOUT', 30.0))  # default for fast types
WEB_EXTRACTOR_PARSE_TIMEOUT_BY_TYPE: dict = {
    'pdf': 120.0,
    'docx': 60.0,
    'pptx': 60.0,
    'xlsx': 60.0,
    'xls': 60.0,
}
# Pool size for the shared parse-timeout worker executor (module-level in
# simple_doc_parser.py). One hung parse occupies one worker; the rest stay available.
WEB_EXTRACTOR_PARSE_WORKERS: int = int(os.getenv('AGENT_CASCADE_WEB_EXTRACTOR_PARSE_WORKERS', 4))

# Settings for RAG
DEFAULT_MAX_REF_TOKEN: int = int(os.getenv('AGENT_CASCADE_DEFAULT_MAX_REF_TOKEN',
                                           20000))  # The window size reserved for RAG materials
DEFAULT_PARSER_PAGE_SIZE: int = int(os.getenv('AGENT_CASCADE_DEFAULT_PARSER_PAGE_SIZE',
                                              500))  # Max tokens per chunk when doing RAG
DEFAULT_RAG_KEYGEN_STRATEGY: Literal['None', 'GenKeyword', 'SplitQueryThenGenKeyword', 'GenKeywordWithKnowledge',
                                     'SplitQueryThenGenKeywordWithKnowledge'] = os.getenv(
                                         'AGENT_CASCADE_DEFAULT_RAG_KEYGEN_STRATEGY', 'GenKeyword')
DEFAULT_RAG_SEARCHERS: List[str] = ast.literal_eval(
    os.getenv('AGENT_CASCADE_DEFAULT_RAG_SEARCHERS',
              "['keyword_search', 'front_page_search']"))  # Sub-searchers for hybrid retrieval

# Settings for compression
DEFAULT_COMPRESSION_COOLDOWN_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_DEFAULT_COMPRESSION_COOLDOWN_SECONDS',
              2.0))  # Minimum seconds between forced compressions to prevent thrashing
DEFAULT_COMPRESSION_MAX_ATTEMPTS: int = int(
    os.getenv('AGENT_CASCADE_COMPRESSION_MAX_ATTEMPTS',
              100))  # Safety net: max forced compressions before terminating
COMPRESSION_FORCE_THRESHOLD: float = float(os.getenv('AGENT_CASCADE_COMPRESSION_FORCE_THRESHOLD',
                                                     96.0))  # Force compress at X% token usage
COMPRESSION_WARNING_THRESHOLD: float = float(os.getenv('AGENT_CASCADE_COMPRESSION_WARNING_THRESHOLD',
                                                       90.0))  # Warn at X% token usage
COMPRESSION_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_COMPRESSION_TIMEOUT',
                                             120.0))  # Max seconds for compression to complete
DEFAULT_COMPRESSION_PROACTIVE_THRESHOLD: float = float(
    os.getenv('AGENT_CASCADE_DEFAULT_COMPRESSION_PROACTIVE_THRESHOLD',
              95.0))  # Proactive compress at X% usage (post-tool, async drain checks)
DEFAULT_COMPRESSION_CONTEXT_RESERVE_TOKENS: int = int(
    os.getenv('AGENT_CASCADE_COMPRESSION_CONTEXT_RESERVE_TOKENS',
              3000))  # Tokens reserved for LLM call overhead (system prompt, function schemas, reasoning)
COMPRESSION_OVERFLOW_TOLERANCE_PCT: float = float(
    os.getenv('AGENT_CASCADE_COMPRESSION_OVERFLOW_TOLERANCE_PCT',
              3.0))  # Tolerance margin for overflow detection before raising exception
# Recount threshold: when delta token estimates are unavailable, force a full recount
# if cached usage already exceeds this fraction of the allocated max (cache may be stale).
COMPRESSION_RECOUNT_THRESHOLD: float = float(
    os.getenv('AGENT_CASCADE_COMPRESSION_RECOUNT_THRESHOLD',
              0.85))  # Force full recount at X fraction of allocated max when cache invalidated
# Immutable env-var seed only — used at import time to initialize
# runtime_state.state.compression_fraction. The LIVE mutable value lives on the state singleton;
# this name is NOT a runtime setting and must not be read or mutated by consumers.
COMPRESSION_DEFAULT_FRACTION_SEED: float = float(os.getenv('AGENT_CASCADE_COMPRESSION_DEFAULT_FRACTION',
                                                           0.7))  # Default fraction of history to discard (70%)
COMPRESSION_MIN_USAGE_PCT: float = float(os.getenv('AGENT_CASCADE_COMPRESSION_MIN_USAGE_PCT',
                                                    50.0))  # Refuse agent-triggered compression below X% context usage
COMPRESSION_MIN_FRACTION: float = float(os.getenv('AGENT_CASCADE_COMPRESSION_MIN_FRACTION',
                                                  0.1))  # Minimum allowed compression fraction
COMPRESSION_MAX_FRACTION: float = float(os.getenv('AGENT_CASCADE_COMPRESSION_MAX_FRACTION',
                                                  0.9))  # Maximum allowed compression fraction
COMPRESSION_SECURITY_CHECK_TIMEOUT: float = float(os.getenv(
    'AGENT_CASCADE_COMPRESSION_SECURITY_CHECK_TIMEOUT', 120.0))  # Max seconds for security advisor during compression
COMPRESSION_MAX_RETRIES: int = int(
    os.getenv('AGENT_CASCADE_COMPRESSION_MAX_RETRIES',
              5))  # Max retry attempts for compression agent invocation on marker validation failure

# Hierarchical memory consolidation settings
COMPRESSION_CONSOLIDATION_THRESHOLD: int = int(os.getenv('AGENT_CASCADE_COMPRESSION_CONSOLIDATION_THRESHOLD',
                                                         8))  # Markers at which to trigger consolidation
COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT: float = float(
    os.getenv('AGENT_CASCADE_COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT',
              10.0))  # Trigger L2 consolidation when stacked marker tokens exceed X% of effective window (0 = off)
COMPRESSION_MARKER_PILE_MIN_TOKENS: int = int(
    os.getenv('AGENT_CASCADE_COMPRESSION_MARKER_PILE_MIN_TOKENS',
              65000))  # Floor (tokens) for the marker-pile consolidation budget; 65k keeps the size trigger quiet until the pile is large (see BUG_0464)
# Opt-in switch for the marker-pile SIZE branch of the L2 consolidation trigger. OFF (the
# default) makes _should_consolidate count-only; ON additionally fires when the stacked pile
# tokens exceed the budget (pct/min above). Pool-backed (compression_size_trigger_enabled)
# and UI-editable; the gate live-reads pool.settings so a UI save applies without restart.
COMPRESSION_SIZE_TRIGGER_ENABLED: bool = os.getenv('AGENT_CASCADE_COMPRESSION_SIZE_TRIGGER_ENABLED',
                                                   'false').lower() in ('1', 'true', 'yes',
                                                       'on')  # Enable the marker-pile token-budget L2 consolidation trigger (default OFF)
# Enable the marker-COUNT branch of the L2 consolidation trigger. ON (the default) makes
# _should_consolidate fire when the L1 marker pile reaches compression_consolidation_threshold;
# OFF disables the count branch so only the opt-in size trigger can consolidate. Pool-backed
# (compression_count_trigger_enabled) and UI-editable; the gate live-reads pool.settings so a
# UI save applies without restart.
COMPRESSION_COUNT_TRIGGER_ENABLED: bool = os.getenv('AGENT_CASCADE_COMPRESSION_COUNT_TRIGGER_ENABLED',
                                                    'true').lower() in ('1', 'true', 'yes',
                                                        'on')  # Enable the marker-count L2 consolidation trigger (default ON)
# Band-dedup limiter for the context-window warning banner. ON (the default) dedups the banner to
# once per escalation band (see COMPRESSION_WARNING_BAND_SIZE); OFF re-fires the banner every turn
# the context stays over the threshold (first full, later terse). Pool-backed
# (compression_warning_band_dedup) and UI-editable; the gate live-reads pool.settings so a UI save
# applies without restart.
COMPRESSION_WARNING_BAND_DEDUP: bool = os.getenv('AGENT_CASCADE_COMPRESSION_WARNING_BAND_DEDUP',
                                                  'true').lower() in ('1', 'true', 'yes',
                                                      'on')  # Once-per-band context warning (default ON)
# Width (percentage points) of the escalation band used by the band-dedup limiter above; the band
# is usage floored to this step (1 -> a banner once per whole-percent step). Only consulted when
# COMPRESSION_WARNING_BAND_DEDUP is ON. Minimum 1 guards against a zero-modulo band. Pool-backed
# (compression_warning_band_size) and UI-editable; the gate live-reads pool.settings.
COMPRESSION_WARNING_BAND_SIZE: int = int(os.getenv('AGENT_CASCADE_COMPRESSION_WARNING_BAND_SIZE',
                                                   1))  # Escalation-band width (pct points) for the warning dedup (min 1)
COMPRESSION_CONSOLIDATION_CALL_TOKENS: int = int(os.getenv('AGENT_CASCADE_COMPRESSION_CONSOLIDATION_CALL_TOKENS',
                                                            100000))  # Max tokens for ONE consolidation LLM call
# BUG_0633: bounded retry on a transient consolidation failure (missing/invalid end marker or an
# empty summary). 0 disables retry (byte-identical single-shot). Mirrors the L1 compression retry
# bound; small on purpose — each extra attempt is a full fresh Compressor call.
CONSOLIDATION_MAX_RETRIES: int = int(os.getenv('AGENT_CASCADE_CONSOLIDATION_MAX_RETRIES',
                                               2))  # Extra consolidation attempts after a failed first try

# Post-consolidation data-integrity validation gate (L2 hop only). The reviewer is a separate,
# tool-less Compressor instance (no dedicated soul). Advisory-on-failure: a validation failure never
# blocks compaction nor turns a successful compaction into a failure.
# COMPRESSION_REVIEWER_ENABLED=False disables the gate entirely, making consolidation byte-identical
# to the pre-gate behavior.
COMPRESSION_REVIEWER_ENABLED: bool = os.getenv('AGENT_CASCADE_COMPRESSION_REVIEWER_ENABLED',
                                               'true').lower() in ('1', 'true', 'yes',
                                                   'on')  # Run the compaction-reviewer gate on each L2 consolidation hop (default ON)
# BUG_0739 (hard cut): system-call output contracts are JSON-only, always on.
# SYSTEM_OUTPUT_CONTRACTS_ENABLED flag removed.
COMPRESSION_REVIEW_MAX_RETRIES: int = int(
    os.getenv('AGENT_CASCADE_COMPRESSION_REVIEW_MAX_RETRIES',
              2))  # Extra consolidation attempts on a LOSS verdict (re-pays 2 LLM calls each; small bound on purpose)

# The compaction reviewer is a single-shot diff-check: it must never iterate. Its max_turns is
# deliberately NOT tied to COMPRESSOR_AGENT_MAX_TURNS so a future bump of the Compressor budget
# cannot silently grant the reviewer multi-turn tool loops. Keep this at 1.
COMPACTION_REVIEWER_MAX_TURNS: int = int(os.getenv('AGENT_CASCADE_COMPACTION_REVIEWER_MAX_TURNS', 1))  # Single-shot reviewer turn budget (decoupled from the Compressor).

# Compression agent invocation timeout (5 minutes for large compression/consolidation tasks)
COMPRESSION_AGENT_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_COMPRESSION_AGENT_TIMEOUT', 300.0))

# Hard cap on the <last_supervisor_task> block appended to a compression marker.
# Bounds marker growth and its tokens_after accounting; tasks over this are truncated with an
# explicit "[truncated]" suffix so the agent knows the text is partial.
COMPRESSION_MAX_LAST_TASK_CHARS: int = int(os.getenv('AGENT_CASCADE_COMPRESSION_MAX_LAST_TASK_CHARS', 4000))

# Settings for agent pool
AGENT_IDLE_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_IDLE_TIMEOUT',
                                            1600.0))  # Auto-dismiss regular agents after X seconds inactivity
SYSTEM_AGENT_IDLE_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_SYSTEM_AGENT_IDLE_TIMEOUT',
                                                    300.0))  # Auto-dismiss Compressor/Security after X seconds inactivity (5 min)
# Warm-reuse system agents (Security guard/advisor, warm Compressor/reviewer) get their OWN,
# deliberately long idle-dismiss window so the byte-identical prompt/KV prefix stays hot across a
# practical gap of back-to-back work, then the idle reaper finally reclaims one that has been
# genuinely idle the whole time (they used to be exempt forever, which leaked one zombie per warm
# name per server lifetime). Units: seconds. Default 3600.0 (60 min) — well above both
# AGENT_IDLE_TIMEOUT and SYSTEM_AGENT_IDLE_TIMEOUT. 0 = off (never auto-dismiss).
WARM_AGENT_IDLE_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_WARM_AGENT_IDLE_TIMEOUT', 3600.0))
AGENT_IDLE_CHECK_INTERVAL: float = float(os.getenv('AGENT_CASCADE_IDLE_CHECK_INTERVAL', 60.0))  # Check every N seconds
# Holder-side dead-man's-switch window: a conc=0 slot holder with NO turn-progress
# (last_activity) for >= this many seconds while NOT in a legitimately-bounded operation
# (approval / media-gen / in-bounded blocking tool / in-flight LLM call) is terminated by
# the idle-checker to free the wedged slot. Default 300s; must stay >= the largest
# un-excluded tool bound.
HOLDER_DMS_WINDOW_S: float = float(os.getenv('AGENT_CASCADE_HOLDER_DMS_WINDOW_S', 300.0))
# Fallback DMS bound for a synchronous tool that declares NO finite bound (BaseTool.dms_bound()
# returns None). The dispatch boundary carries this as the marker bound so an unbounded marker can
# never shield a holder forever. Default 900s == the media/image fallback
# ceiling; must stay >= any legitimate sync tool's max bound or genuine long ops get killed.
HOLDER_DMS_MAX_BOUND_S: float = float(os.getenv('AGENT_CASCADE_HOLDER_DMS_MAX_BOUND_S', 900.0))
# Max outputs from ONE media_gen batch call (len(prompts) × variations), BUG_0350. Guards GPU
# time, the holder-DMS shield (dms_bound scales with batch size) and (for vision agents)
# context growth from N images in one tool result. 0 = off (uncapped). Env-only knob (no UI).
MEDIA_GEN_MAX_BATCH: int = int(os.getenv('AGENT_CASCADE_MEDIA_GEN_MAX_BATCH', 8))
# ── Log/telemetry retention (bounds unbounded logs + telemetry jsonl growth) ──
# Days of top-level <workspace>/logs/*.jsonl (agent sessions) and
# <workspace>/telemetry/*.jsonl (telemetry_*) to keep before the retention scheduler
# gzips them into each root's archive/ subdir (LOG_RETENTION_ARCHIVE) or deletes them.
# 0 = off (no sweep runs, scheduler is not started). Env-only knob (no UI).
LOG_RETENTION_DAYS: int = int(os.getenv('AGENT_CASCADE_LOG_RETENTION_DAYS', 30))
# How often the retention sweep runs, in hours. Only used when LOG_RETENTION_DAYS > 0.
LOG_RETENTION_INTERVAL_HOURS: int = int(os.getenv('AGENT_CASCADE_LOG_RETENTION_INTERVAL_HOURS', 6))
# True (default): gzip stale logs into each root's archive/<name>.jsonl.gz. False: delete them outright.
LOG_RETENTION_ARCHIVE: bool = os.getenv('AGENT_CASCADE_LOG_RETENTION_ARCHIVE', '1').strip().lower() not in ('0', 'false', 'off', 'no')
# BUG_0472 P0: chapter-rotation foundation. When ON, L2 consolidation seals the
# current log as an immutable chapter (top-level, `sealed: true` line-1 flag) and
# rotates to a fresh working-set log.
LOG_CHAPTERS_ENABLED: bool = os.getenv('AGENT_CASCADE_LOG_CHAPTERS', '1').strip().lower() in ('1', 'true', 'yes', 'on')
# ── 7z log archive (housekeeping; runs alongside the gzip path above, not instead of it) ──
# Additively packs <workspace>/logs/*.jsonl (session logs + sealed chapters) and
# <workspace>/telemetry/*.jsonl older than the cutoff into one 7z, then removes the sources.
# Inert when py7zr is not installed (logs a warning and no-ops). Env-only knobs (no UI).
# False = the 7z sweep is fully disabled.
LOGS_ARCHIVE_7Z: bool = os.getenv('AGENT_CASCADE_LOGS_ARCHIVE_7Z', '1').strip().lower() not in ('0', 'false', 'off', 'no')
# Logs modified more than this many days ago are eligible to pack. 0 = off (no sweep).
LOGS_ARCHIVE_RETENTION_DAYS: int = int(os.getenv('AGENT_CASCADE_LOGS_ARCHIVE_RETENTION_DAYS', 7))
# True (default): run a one-shot sweep on a daemon thread at server startup (non-blocking).
LOGS_ARCHIVE_ON_STARTUP: bool = os.getenv('AGENT_CASCADE_LOGS_ARCHIVE_ON_STARTUP', '1').strip().lower() not in ('0', 'false', 'off', 'no')
# Target archive path. Empty = <workspace>/logs/logs_archive.7z (next to the files being packed).
LOGS_ARCHIVE_PATH: str = os.getenv('AGENT_CASCADE_LOGS_ARCHIVE_PATH', '')
# Hard floor: the N most-recent files per root are always kept, even if older than the cutoff,
# so a long absence can never pack an entire root down to zero. 0 disables the floor (pure cutoff).
LOGS_MIN_KEEP: int = int(os.getenv('AGENT_CASCADE_LOGS_MIN_KEEP', 20))
AGENT_MAX_AUTO_ROLLBACKS: int = int(os.getenv('AGENT_CASCADE_MAX_AUTO_ROLLBACKS', 5))  # Max loop recovery retries
# ── Two-tier loop detection ──
# Tier 1 — exact matcher (exact_loop_detect.py). Rollback still respects auto_rollback_on_loop / max_auto_rollbacks.
LOOP_EXACT_ROLLBACK_ENABLED: bool = os.getenv('AGENT_CASCADE_LOOP_EXACT_ROLLBACK',
                                              '1') == '1'  # Tier 1 runs and rolls back on exact hits
# Tier 2 — fuzzy detector (tool_loop_detect.py), warning-first: ONE advisory per run, no destructive path.
LOOP_FUZZY_WARNING_ENABLED: bool = os.getenv('AGENT_CASCADE_LOOP_FUZZY_WARNING',
                                             '1') == '1'  # Tier 2 runs and may inject the advisory
# Tier 2 escalation: fuzzy loop persisting FUZZY_ESCALATION_TURNS turns after the warning → full rollback. Off by default.
TOOL_LOOP_FUZZY_ROLLBACK_ENABLED: bool = os.getenv('AGENT_CASCADE_TOOL_LOOP_FUZZY_ROLLBACK',
                                                   '0') == '1'  # Escalation off by default
# Tier 2 warning throttle: after an advisory warning is injected, Tier 2 re-arms
# when the fuzzy pattern stops matching OR at least this many LLM turns pass.
FUZZY_WARNING_COOLDOWN_TURNS: int = 3
# Tier 2 escalation: with TOOL_LOOP_FUZZY_ROLLBACK_ENABLED on, a fuzzy loop still
# matching this many LLM turns after the warning escalates to full rollback.
FUZZY_ESCALATION_TURNS: int = 2
# DEPRECATED — legacy kill switch: can DISABLE the fuzzy tier (LOOP_FUZZY_WARNING_ENABLED AND this) but never enable it.
TOOL_LOOP_DETECTION_ENABLED: bool = os.getenv('AGENT_CASCADE_TOOL_LOOP_DETECTION',
                                              '1') == '1'  # Legacy kill switch for the fuzzy tier
# Tier 2 (fuzzy) similarity floor: minimum difflib SequenceMatcher.ratio() between
# each candidate pair's core and the trailing (tail) core for a Layer 2 run to
# chain. Applies to all tools.
TOOL_LOOP_SIM_THRESHOLD: float = float(os.getenv('AGENT_CASCADE_TOOL_LOOP_SIM_THRESHOLD',
                                                 '0.95'))  # Default 0.95 (unchanged behavior unless opted in)
AGENT_MAX_NESTING_DEPTH: int = int(os.getenv('AGENT_CASCADE_MAX_NESTING_DEPTH', 10))  # Max depth of nested agent calls
AGENT_MAX_WORKERS: int = int(os.getenv('AGENT_CASCADE_MAX_WORKERS', 3))  # ThreadPoolExecutor workers
# DEPRECATED — unused; kept for backward compatibility.
AGENT_SLEEPING_TIMEOUT: float = float(
    os.getenv('AGENT_CASCADE_SLEEPING_TIMEOUT',
              300.0))  # DEPRECATED — unused
AGENT_SLEEPING_WAKEUP_INTERVAL: float = float(os.getenv('AGENT_CASCADE_SLEEPING_WAKEUP_INTERVAL',
                                                        5.0))  # Wakeup log interval while SLEEPING
# Conservative estimate used for compression template overhead estimation.
# Counts system prompt overhead and structural tokens, so a higher divisor
# (more chars per token) yields safer/more conservative estimates.
CHARS_PER_TOKEN_ESTIMATE: float = float(os.getenv('AGENT_CASCADE_CHARS_PER_TOKEN_ESTIMATE', 5.0))

# Settings for forget_last tool
DEFAULT_FORGET_LAST_TRUNCATE_MAX_CHARS: int = int(os.getenv(
    'AGENT_CASCADE_FORGET_LAST_TRUNCATE_MAX_CHARS', 100))  # Maximum characters to keep when truncating tool responses
DEFAULT_FORGET_LAST_MIN_CHAR_LIMIT: int = int(
    os.getenv('AGENT_CASCADE_FORGET_LAST_MIN_CHAR_LIMIT',
              200))  # Skip truncation for responses ≤ this size (too small to benefit from truncation)

# Settings for endpoint scheduling
ENDPOINT_SLOT_ACQUIRE_TIMEOUT: int = int(os.getenv('AGENT_CASCADE_ENDPOINT_SLOT_ACQUIRE_TIMEOUT',
                                                   30))  # Timeout in seconds for acquiring endpoint scheduling slots

# Bounded FAST re-acquire window (post-yield fast path); on timeout the instance
# re-enters FIFO at tail (unbounded).
REACQUIRE_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_REACQUIRE_TIMEOUT', 30.0))

# Bounded TAIL re-acquire after a post-yield fast-path miss. Deliberately a
# SEPARATE, SHORT, LITERAL bound: this call does NOT pass `pool=`, so the holder-activity
# resolver is absent and the dead-man's-switch window can never reset here. Without an
# explicit cap the wait would inherit the user's window and then the derived 6x hard cap —
# i.e. a Security check could hold its worker for up to 6x the user's setting. Passed as
# BOTH timeout and hard_cap, which makes the sliding logic inert (the two deadlines
# coincide and the cap fires first) — a plain fixed wait.
POST_YIELD_REACQUIRE_TIMEOUT: float = 120.0


# HTTP timeout for state save/restore POSTs to the autoloader. A restore may
# cold-start a multi-GB model first; override with AGENT_CASCADE_STATE_HTTP_TIMEOUT
# for rigs with slower cold-starts.
STATE_HTTP_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_STATE_HTTP_TIMEOUT', 120.0))

# KV state save before a slot-yield/delegation swap is BEST-EFFORT (a warm-context
# optimization, not a requirement): a failed save never blocks the child — it just
# starts cold. The former BUG_0481 swap-save gate (KV_SWAP_SAVE_GATE) was removed
# because a warm-context bonus must not hard-block a sub-agent spawn.


# Crash-forensics capture layer (agent_cascade.crash_forensics). Kill switch:
# 1 (default) arms the layer at server start; 0 disables it entirely (install()
# returns False and the server runs with no forensic capture). Units: count.
# Env AGENT_CASCADE_CRASH_FORENSICS.
CRASH_FORENSICS: int = int(os.getenv('AGENT_CASCADE_CRASH_FORENSICS', 1))

# Informational size threshold for the append-only forensic log, in bytes
# (default 2,000,000 = 2 MB; 0 = never note). The forensic file is tiny (a few
# KB/run); when it exceeds this size the layer writes a one-line note but does
# NOT rotate — the file handle is continuously open and faulthandler-bound, so
# moving it on Windows would raise PermissionError and both handles would keep
# writing to the renamed inode. Env AGENT_CASCADE_CRASH_FORENSIC_MAX_BYTES.
CRASH_FORENSIC_MAX_BYTES: int = int(os.getenv('AGENT_CASCADE_CRASH_FORENSIC_MAX_BYTES', 2_000_000))

# Per-endpoint reasoning effort values (UI pulldown → LLM API `reasoning_effort`).
# "none" means the param is NOT sent (model uses default behavior).
# "xhigh" passes through verbatim (the engine's top reasoning level, e.g. ninfer accepts it).
REASONING_EFFORT_VALUES: tuple = ('none', 'low', 'medium', 'high', 'xhigh')

# Settings for the Telegram bridge (agent_cascade/telegram_bridge/)
# NOTE on env-var naming: TG_TASK_TIMEOUT_SEC and TG_POLL_INTERVAL_SEC intentionally
# read the SAME unprefixed user-facing env vars that config.py has always used —
# live deployments set those exact names, so introducing AGENT_CASCADE_-prefixed
# aliases for them would silently create two knobs for one setting. The newer
# knobs (offline cap, HTTP timeout, 429 backoff, message length) had no env var
# before and follow the standard AGENT_CASCADE_ prefix convention.
TG_TASK_TIMEOUT_SEC: int = int(os.getenv('TG_TASK_TIMEOUT_SEC', 28800))  # Max seconds to wait per task (8h — AC runs can be long); env: TG_TASK_TIMEOUT_SEC
TG_TASK_WAIT_CEILING_SEC: float = float(os.getenv('AGENT_CASCADE_TG_TASK_WAIT_CEILING_SEC', 86400))  # Outer hard ceiling for how long the waiter keeps polling after task-timeout 'still working' notices before giving up entirely (24h)
TG_POLL_INTERVAL_SEC: float = float(os.getenv('TG_POLL_INTERVAL_SEC', 2.5))  # /api/status poll cadence; env: TG_POLL_INTERVAL_SEC
TG_OFFLINE_AFTER_SEC: float = float(os.getenv('AGENT_CASCADE_TG_OFFLINE_AFTER_SEC', 30.0))  # Surface "AC offline" after this many seconds unreachable (capped at task timeout)
TG_HTTP_REQUEST_TIMEOUT_SEC: float = float(os.getenv('AGENT_CASCADE_TG_HTTP_REQUEST_TIMEOUT_SEC', 30.0))  # Per-request httpx timeout to the AC REST API
TG_SEND_RETRY_BACKOFF_BASE_SEC: float = float(os.getenv('AGENT_CASCADE_TG_SEND_RETRY_BACKOFF_BASE_SEC', 1.0))  # Initial delay for Telegram 429 retries (doubles each attempt)
TG_SEND_RETRY_BACKOFF_CAP_SEC: float = float(os.getenv('AGENT_CASCADE_TG_SEND_RETRY_BACKOFF_CAP_SEC', 30.0))  # Ceiling for any single 429 retry delay
TG_MAX_MESSAGE_LEN: int = int(os.getenv('AGENT_CASCADE_TG_MAX_MESSAGE_LEN', 4096))  # Telegram hard limit of chars per message (chunking boundary)

# Outbound media delivery.
# TG_OUTBOUND_MEDIA is the master switch: False restores the text-only behaviour exactly.
# Ship enabled — the feature is invisible otherwise. Names follow the AGENT_CASCADE_
# prefix convention of the newer knobs above (constant == env name minus the prefix).
TG_OUTBOUND_MEDIA: bool = os.getenv('AGENT_CASCADE_TG_OUTBOUND_MEDIA', 'true').lower() in ('1', 'true', 'yes', 'on')  # Send image/audio references as real Telegram photo/audio messages
TG_MEDIA_DETECT_BARE_PATHS: bool = os.getenv('AGENT_CASCADE_TG_MEDIA_DETECT_BARE_PATHS', 'true').lower() in ('1', 'true', 'yes', 'on')  # Also detect bare absolute media paths (the media_gen/view_image output format); kill-switch for false positives from quoted logs
TG_MEDIA_MAX_PHOTO_BYTES: int = int(os.getenv('AGENT_CASCADE_TG_MEDIA_MAX_PHOTO_BYTES', 10 * 1024 * 1024))  # Bot API multipart photo upload limit (PTB send_photo: "photo must be at most 10MB")
TG_MEDIA_MAX_OTHER_BYTES: int = int(os.getenv('AGENT_CASCADE_TG_MEDIA_MAX_OTHER_BYTES', 50 * 1024 * 1024))  # Bot API multipart limit for audio/other uploads
TG_MEDIA_ALLOWED_ROOTS: str = os.getenv('AGENT_CASCADE_TG_MEDIA_ALLOWED_ROOTS', '')  # os.pathsep-separated extra directories allowed for outbound media (appended to the /api/file roots in path_security)
TG_MEDIA_SEND_VIDEO: bool = os.getenv('AGENT_CASCADE_TG_MEDIA_SEND_VIDEO', 'false').lower() in ('1', 'true', 'yes', 'on')  # Stretch goal, off: video references stay text unless explicitly enabled


# Settings for endpoint cooldown (time-based skip of failed endpoints)
def _parse_endpoint_cooldown():
    """Parse AGENT_CASCADE_ENDPOINT_COOLDOWN with safe defaults."""
    try:
        val = int(os.getenv('AGENT_CASCADE_ENDPOINT_COOLDOWN', '60'))
        return max(0, val)  # Clamp to 0 if negative
    except (ValueError, TypeError):
        return 60


ENDPOINT_COOLDOWN_SECONDS: int = _parse_endpoint_cooldown()  # Seconds to skip a failed endpoint before retrying
ENDPOINT_FAILURE_CLEANUP_HOURS: int = int(os.getenv('AGENT_CASCADE_ENDPOINT_FAILURE_CLEANUP_HOURS',
                                                    24))  # Remove failure records older than this many hours

# Absolute wall-clock deadline for a single LLM call.
# Caps the total time (all retries included) that _execute_llm_call_with_retry may
# spend before aborting with a [SYSTEM ERROR]. Prevents unbounded retry churn when
# backoff is misconfigured or an endpoint never recovers. Set to 0 to disable.
LLM_CALL_DEADLINE_SECONDS: int = int(
    os.getenv('AGENT_CASCADE_LLM_CALL_DEADLINE_SECONDS',
              2400))  # Wall-clock deadline (seconds) for one LLM call, all retries included

# Lightweight pre-allocation API sanity probe.
# Before the router allocates an endpoint to a real call, it checks reachability
# and auth via a fast GET /models request (no model loading or GPU thrashing).
# Probes fire once per connection-establishment: an instance that already holds a
# committed endpoint (a real call succeeded on it) is NOT re-probed — see
# _instance_committed_endpoint in router.py. Set SANITY_PROBE_ENABLED to False to disable.
SANITY_PROBE_ENABLED: bool = os.getenv('AGENT_CASCADE_SANITY_PROBE_ENABLED',
                                       'true').lower() in ('1', 'true', 'yes', 'on'
                                                          )  # Master toggle for the pre-allocation sanity probe
SANITY_PROBE_TIMEOUT_SECONDS: float = float(os.getenv(
    'AGENT_CASCADE_SANITY_PROBE_TIMEOUT_SECONDS', 10.0))  # HTTP READ timeout (seconds) for the lightweight probe GET
    # request. Sized for a BUSY local server (may be mid-stream on another agent's request),
    # not an idle probe. Default 10.0s.

# Endpoint blacklist for deterministic failures.
# An endpoint that fails ENDPOINT_DETERMINISTIC_FAILURE_THRESHOLD consecutive times
# with a DETERMINISTIC client error (one that will recur on every attempt, e.g. an
# HTTP 400 "not supported") is blacklisted for ENDPOINT_BLACKLIST_SECONDS — longer
# than the 60s cooldown because deterministic errors don't self-resolve quickly, but
# short enough (5 min) to re-try a recovered endpoint without waiting an hour.
# Non-deterministic failures (network, timeout, 5xx) reset the counter instead.
ENDPOINT_DETERMINISTIC_FAILURE_THRESHOLD: int = int(
    os.getenv('AGENT_CASCADE_ENDPOINT_DETERMINISTIC_FAILURE_THRESHOLD',
              3))  # Consecutive deterministic failures before blacklisting an endpoint
ENDPOINT_BLACKLIST_SECONDS: int = int(
    os.getenv('AGENT_CASCADE_ENDPOINT_BLACKLIST_SECONDS',
              300))  # Blacklist duration (seconds) for a persistently-failing endpoint

# Cap on SLEEPING duration.
# Max seconds an agent may remain in SLEEPING state waiting for background tools
# (async agent calls / async shells). On expiry the agent is forced to COMPLETING
# with an error message so a hung background tool can no longer hold it forever.
# Set to 0 to disable the cap (unbounded wait).
AGENT_SLEEPING_MAX_WAIT_SECONDS: int = int(
    os.getenv('AGENT_CASCADE_AGENT_SLEEPING_MAX_WAIT_SECONDS',
              3600))  # Max seconds in SLEEPING before forcing COMPLETING with error

# Settings for API router circuit breaker
BREAKER_BASE_WINDOW_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_BREAKER_BASE_WINDOW_SECONDS',
              20.0))  # Initial open-state window for the per-server circuit breaker (seconds)
BREAKER_MAX_WINDOW_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_BREAKER_MAX_WINDOW_SECONDS',
              120.0))  # Cap for exponential window growth on repeated failed probes (seconds)
BREAKER_WINDOW_GROWTH: float = float(os.getenv('AGENT_CASCADE_BREAKER_WINDOW_GROWTH',
                                               2.0))  # Window multiplier applied on each repeated failed probe
SERVER_BUSY_WAIT_CAP_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_SERVER_BUSY_WAIT_CAP_SECONDS',
              30.0))  # Per-call cap for the D1 fail-fast wait when the whole endpoint chain is breaker-gated (seconds)
SERVER_BUSY_RETRY_DELAY_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_SERVER_BUSY_RETRY_DELAY_SECONDS',
              0.0))  # Minimum seconds to wait before the next retry on a busy-loading 503, so the per-endpoint budget spans a real model load. 0 = generic backoff (Retry-After is still honoured when present). Bounded by LLM_CALL_DEADLINE_SECONDS

# ── Fleet-level shared rate limiter (anti-thundering-herd) ───────────────────
# Master switch for the shared per-normalized-api_base token-bucket rate limiter and
# cooperative HTTP 429 cooldown. False (default, 0) preserves the legacy per-endpoint
# sliding-window deque and per-agent-only retry backoff. Set to 1/true to enable.
FLEET_RATE_LIMIT_ENABLED: bool = os.getenv(
    'AGENT_CASCADE_FLEET_RATE_LIMIT_ENABLED', '0'
).strip().lower() in ('1', 'true', 'yes', 'on')
# Fraction of rate_limit_rpm allowed as initial/max token-bucket burst capacity [0.0, 1.0]
# (always >= 1 request when rate_limit_rpm > 0). 1.0 = full-minute burst; 0.25 smooths spikes.
FLEET_RATE_LIMIT_BURST_FRACTION: float = max(0.0, min(1.0, float(
    os.getenv('AGENT_CASCADE_FLEET_RATE_LIMIT_BURST_FRACTION', '1.0'))))
# Minimum shared fleet cooldown (seconds) on HTTP 429 when Retry-After is absent. 0 = off
# (rely only on Retry-After or per-agent backoff).
FLEET_429_BASE_COOLDOWN_SECONDS: float = max(0.0, float(
    os.getenv('AGENT_CASCADE_FLEET_429_BASE_COOLDOWN_SECONDS', '2.0')))
# Maximum shared fleet cooldown (seconds) on HTTP 429. 0 = uncapped.
FLEET_429_MAX_COOLDOWN_SECONDS: float = max(0.0, float(
    os.getenv('AGENT_CASCADE_FLEET_429_MAX_COOLDOWN_SECONDS', '60.0')))
# Per-waiter stagger step (seconds) applied when queued callers wake after a shared 429
# cooldown so parallel agents do not fire on the same millisecond. 0 = off.
FLEET_RATE_LIMIT_STAGGER_SECONDS: float = max(0.0, float(
    os.getenv('AGENT_CASCADE_FLEET_RATE_LIMIT_STAGGER_SECONDS', '0.25')))
# Max seconds a single attempt will wait in the fleet rate-limit gate before failing over
# to the next endpoint in the fallback chain. 0 = unbounded wait (up to call deadline).
FLEET_RATE_LIMIT_MAX_WAIT_SECONDS: float = max(0.0, float(
    os.getenv('AGENT_CASCADE_FLEET_RATE_LIMIT_MAX_WAIT_SECONDS', '120.0')))

# Settings for token estimation
# Aggressive estimate used for telemetry and output estimation.
# Based on typical English text (~4 chars/token).
TOKEN_ESTIMATE_CHAR_DIVISOR: float = float(os.getenv('AGENT_CASCADE_TOKEN_ESTIMATE_CHAR_DIVISOR', 4.0))
IMAGE_TOKEN_ESTIMATE: int = int(os.getenv('AGENT_CASCADE_IMAGE_TOKEN_ESTIMATE',
                                          255))  # Fallback tokens per image when dimensions are unreadable
# Dimension-aware image token estimation (Qwen3-VL dynamic resolution). The flat IMAGE_TOKEN_ESTIMATE
# above is only a fallback for images whose pixel dimensions cannot be read (remote URL, missing
# file, malformed data URI). For readable images the token cost is computed from the sent pixel
# dimensions. Defaults target Qwen3-VL (16px patches merged 2x2 -> 32px cells); use
# AGENT_CASCADE_IMAGE_TOKEN_PATCH_SIZE=28 for Qwen2.5-VL.
IMAGE_TOKEN_PATCH_SIZE: int = int(os.getenv('AGENT_CASCADE_IMAGE_TOKEN_PATCH_SIZE',
                                            32))  # Vision cell size in px (patch_size * merge_size)
IMAGE_TOKEN_MIN: int = int(os.getenv('AGENT_CASCADE_IMAGE_TOKEN_MIN',
                                     11))  # Observed floor for tiny images (vision markers + padding)
IMAGE_MAX_SHORT_SIDE: int = int(os.getenv('AGENT_CASCADE_IMAGE_MAX_SHORT_SIDE',
                                          1080))  # Short-side cap applied before sending (single source of truth)
CHAT_TEMPLATE_TOKEN_OVERHEAD: int = int(
    os.getenv('AGENT_CASCADE_CHAT_TEMPLATE_TOKEN_OVERHEAD',
              8))  # Overhead per message from llama.cpp chat template (bos, role tags, newlines, etc.)
MESSAGE_TOKEN_ESTIMATE: int = int(os.getenv('AGENT_CASCADE_MESSAGE_TOKEN_ESTIMATE',
                                            500))  # Estimated tokens per message during compression
CONTEXT_RESERVATION_RATIO: float = float(os.getenv('AGENT_CASCADE_CONTEXT_RESERVATION_RATIO',
                                                   0.9))  # Reserve 90% for input, 10% for output during compression

# Settings for LLM retry/backoff
DEFAULT_MAX_TOKENS: int = int(os.getenv('AGENT_CASCADE_DEFAULT_MAX_TOKENS', 128000))  # Default max tokens for LLM calls
LLM_MAX_RETRIES: int = int(os.getenv('AGENT_CASCADE_LLM_MAX_RETRIES', 1))  # Max retries for LLM calls
LLM_RETRY_BASE_DELAY: float = float(os.getenv('AGENT_CASCADE_LLM_RETRY_BASE_DELAY',
                                              1.0))  # Base delay in seconds for retry backoff
LLM_RETRY_MAX_BACKOFF: float = float(os.getenv('AGENT_CASCADE_LLM_RETRY_MAX_BACKOFF',
                                               5.0))  # Maximum backoff cap in seconds

# Settings for streaming timeouts (Layer 1-3 defense against stuck streams).
# Enforced by the watchdog reader thread in utils/streaming.py::watch_stream, so these
# values are authoritative even when the endpoint heartbeats without producing events
# (the transport-level AGENT_CASCADE_HTTP_READ_TIMEOUT below is only an idle-byte backstop).
STREAM_MAX_SILENCE_SECONDS: float = float(os.getenv(
    'AGENT_CASCADE_STREAM_MAX_SILENCE_SECONDS', 180.0))  # Max seconds between chunks before considering stream stalled
STREAM_MAX_TOTAL_SECONDS: float = float(os.getenv('AGENT_CASCADE_STREAM_MAX_TOTAL_SECONDS',
                                                  900.0))  # Max total duration of a streaming response
# Additive/delta streaming: when enabled (default ON), partial (streaming) frames send only a
# small safe tail instead of the full committed history; force_full / connect-time frames stay full.
# Set AGENT_CASCADE_STREAM_DELTA=0 to disable and revert to full-send legacy behavior.
STREAM_DELTA_ENABLED: bool = os.getenv('AGENT_CASCADE_STREAM_DELTA',
                                       '1').strip().lower() not in ('0', 'false', 'off', 'no')
# Minimum seconds between streaming partial refreshes / UI stream_update compressions
# (0 = no time throttle). Shared by the engine streaming loop and ephemeral UI forwarders.
# Env: AGENT_CASCADE_STREAM_UPDATE_MIN_INTERVAL_SEC.
STREAM_UPDATE_MIN_INTERVAL_SEC: float = float(
    os.getenv('AGENT_CASCADE_STREAM_UPDATE_MIN_INTERVAL_SEC', '0.1'))

# Stack-swap / fleet-snapshot prerequisite (BUG_0323 S1, refined by BUG_0362). When
# enabled, a root's identity is its clean display name (Maine); a second live stack
# sharing that name gets a numeric suffix (Maine_2) so two stacks never collide on
# KV labels or log paths. Birth stamps (Maine_20261115_143022) are legacy-only —
# preserved verbatim when restoring old sessions, never minted. ON by default; set
# AGENT_CASCADE_ENABLE_STACK_SWAP=false to restore the legacy plain-identity behavior
# (byte-identical to pre-BUG_0323).
_ENABLE_STACK_SWAP_ENV = 'AGENT_CASCADE_ENABLE_STACK_SWAP'
ENABLE_STACK_SWAP_FROM_ENV: bool = _ENABLE_STACK_SWAP_ENV in os.environ
ENABLE_STACK_SWAP: bool = os.getenv(_ENABLE_STACK_SWAP_ENV,
                                    'true').strip().lower() in ('true', '1', 'yes')

# Restore the last active saved session at server start. On by default (user decision).
# Off = fall back to the legacy "load newest log" boot path; saves still happen, and the
# newest log is the live one (there is no log rotation), so nothing is lost either way.
STACK_RESTORE_ON_BOOT: bool = True

# Automatic session saves (restart, shutdown, root run end). Park saves on new/swap are
# inherent and unaffected. False = only explicit/park saves.
SNAPSHOT_AUTOSAVE_ENABLED: bool = os.getenv('AGENT_CASCADE_SNAPSHOT_AUTOSAVE',
                                            'true').strip().lower() in ('true', '1', 'yes')

# Task-end autosave only: a session save when a root run() ends. Off by default
# (muted); set AGENT_CASCADE_SNAPSHOT_TASK_END_AUTOSAVE=true to restore it.
# Independent of SNAPSHOT_AUTOSAVE_ENABLED, which still gates cadence and
# restart/shutdown saves.
SNAPSHOT_TASK_END_AUTOSAVE_ENABLED: bool = os.getenv(
    'AGENT_CASCADE_SNAPSHOT_TASK_END_AUTOSAVE', 'false').strip().lower() in ('true', '1', 'yes')

# Per-instance grace window (seconds) granted to an in-flight turn when the pool
# parks the active stack for a swap. The turn is given this much time to reach its
# next turn boundary and stop cooperatively (work preserved); if it is still wedged
# when the window expires it is force-halted, its in-flight background tools are
# killed, and its turn discarded at the last coherent point, then the swap proceeds.
# Supersedes the old drain-rejection timeout: a parked stack is never rejected for
# exceeding it. Only read when ENABLE_STACK_SWAP is on.
def _parse_snapshot_grace() -> int:
    """Defensively parse AGENT_CASCADE_SNAPSHOT_GRACE_SECONDS; fall back to 10 on bad values."""
    raw = os.getenv('AGENT_CASCADE_SNAPSHOT_GRACE_SECONDS', '10').strip()
    try:
        value = int(raw)
    except ValueError:
        return 10
    return value if value >= 0 else 10


SNAPSHOT_GRACE_SECONDS: int = _parse_snapshot_grace()

# When a stack park force-halts the in-flight turns of a nested ``call_agent`` chain,
# the DEEPEST in-flight instance (the leaf — the working end where the delegation is
# actually happening) is SUSPENDED instead of force-halted-and-discarded: its
# background tools are still killed, but its trailing unanswered tool call is left
# open and recorded (pending tool call + a suspend marker on the snapshot) so the
# job-resume path can re-dispatch that one call and let the interrupted turn
# COMPLETE, rather than closing it with a killed-result and re-driving from a
# poisoned point. The blocked ancestors keep their force-halt-with-open-call_agent
# treatment either way. ON by default; 0 = OFF (every in-flight instance takes the
# legacy force-halt+discard path, byte-identical to the pre-suspend behavior). Only
# read when ENABLE_STACK_SWAP is on.
SUSPEND_NESTED_CHAIN_ON_PARK: bool = os.getenv(
    'AGENT_CASCADE_SUSPEND_NESTED_CHAIN_ON_PARK', '1').strip() in ('1', 'true', 'yes', 'on')

# When ON, a park that interrupts a mid-turn instance records a DURABLE resume point on
# the snapshot (park_state + pending_op_ledger + the pre-park state) and the restore
# path re-drives the interrupted chain from the open-call graph instead of collapsing the
# instance and stranding its parent's open call_agent. Covers BOTH freeze sub-shapes:
# an answered tool tail (nothing re-dispatchable, the turn just needs to continue) and a
# tool call awaiting a security verdict. 0 = OFF: the snapshot keeps the legacy shape
# (byte-identical payloads) and no re-drive happens. Only read when ENABLE_STACK_SWAP
# is on (every branch is dual-gated on both).
PARK_EXACT_PRESERVATION: bool = os.getenv(
    'AGENT_CASCADE_PARK_EXACT_PRESERVATION', '1').strip() in ('1', 'true', 'yes', 'on')


def park_exact_preservation_active() -> bool:
    """Whether freeze-the-stack capture/re-drive is in effect.

    Dual-gated: requires both ENABLE_STACK_SWAP and PARK_EXACT_PRESERVATION.
    This is the single source of truth for the gate — call sites must use
    this helper, not the raw conjunction.
    """
    return bool(ENABLE_STACK_SWAP and PARK_EXACT_PRESERVATION)


def _parse_snapshot_cadence_turns() -> int:
    """Defensively parse AGENT_CASCADE_SNAPSHOT_CADENCE_TURNS; fall back to 10.

    ``0`` disables the cadence trigger (no periodic autosave); a negative value is
    treated as off too, so a malformed override never turns the timer on.
    """
    raw = os.getenv('AGENT_CASCADE_SNAPSHOT_CADENCE_TURNS', '10').strip()
    try:
        value = int(raw)
    except ValueError:
        return 10
    return value if value >= 0 else 0


# Cadence trigger: the root run loop captures a control-plane-only fleet snapshot
# (kv=None, never a KV cache write) once every ``SNAPSHOT_CADENCE_TURNS`` root-agent
# turns. ``0`` = off. Only read when ENABLE_STACK_SWAP and SNAPSHOT_AUTOSAVE_ENABLED
# are both on. Units: turns. Default 10.
SNAPSHOT_CADENCE_TURNS: int = _parse_snapshot_cadence_turns()


def _parse_snapshot_history_size() -> int:
    """Defensively parse AGENT_CASCADE_SNAPSHOT_HISTORY_SIZE; fall back to 3.

    Unused under the single-state model (BUG_0478): rollback only reaches the one
    embedded ``stack_state``, so nothing bounds a ring-buffer window anymore. Values
    below 1 clamp to 1. Kept so the env var remains accepted for compatibility.
    """
    raw = os.getenv('AGENT_CASCADE_SNAPSHOT_HISTORY_SIZE', '3').strip()
    try:
        value = int(raw)
    except ValueError:
        return 3
    return value if value >= 1 else 1


# Unused under the single-state model; env var accepted for compatibility only.
# Units: snapshots. Default 3.
SNAPSHOT_HISTORY_SIZE: int = _parse_snapshot_history_size()


def _parse_job_stack_depth() -> int:
    """Defensively parse AGENT_CASCADE_JOB_STACK_DEPTH; fall back to 8 on bad values.

    Clamps to >=1 so a malformed override can never create a zero-capacity queue
    (which would reject every trigger). Only read when ENABLE_STACK_SWAP is on.
    """
    raw = os.getenv('AGENT_CASCADE_JOB_STACK_DEPTH', '8').strip()
    try:
        value = int(raw)
    except ValueError:
        return 8
    return value if value >= 1 else 8


# Hard cap on the event-job LIFO trigger stack. Overflow (a job triggered while the
# stack is full) is rejected rather than silently dropped, so an unbounded burst of
# events can never grow memory without limit. Units: jobs. Default 8. Only read when
# ENABLE_STACK_SWAP is on.
JOB_STACK_DEPTH: int = _parse_job_stack_depth()

# Default agent class used for /quick tasks when the job definition does not specify
# an ``agent_class``. Env-backed via AGENT_CASCADE_QUICK_JOB_AGENT_CLASS; empty/unset
# falls back to 'generalist'.
QUICK_JOB_AGENT_CLASS: str = (
    os.getenv('AGENT_CASCADE_QUICK_JOB_AGENT_CLASS', 'generalist') or 'generalist'
).strip() or 'generalist'

# Ceiling (seconds) after which the solo quick-job resume watchdog force-resumes a stream
# still cooperative-halted in ``_compression_halted``. The quick-job driver's ``finally``
# is the primary, guaranteed wake source; this is a backstop for the rare case where the
# driver thread is hard-killed before reaching it, so a halted holder is not stranded in
# ``_wait_for_compression_to_clear`` forever. Set generously above any plausible quick-job
# duration so it never interrupts a legitimate run. Env-backed via
# AGENT_CASCADE_QUICK_JOB_WATCHDOG_SECONDS; 0 disables the watchdog (the finally alone is
# then the only wake source). CONTRACT: the Timer fires UNCONDITIONALLY at this ceiling
# regardless of whether the job is still running — a quick job that outruns it gets its
# halted streams force-resumed MID-RUN, so the holder can contend for its endpoint slot
# again while the job still holds it. This is performance-only (a throughput dip, never a
# correctness issue: the finally's resume is then an idempotent no-op). Set the ceiling
# generously above any plausible quick-job duration so the mid-run resume never triggers.
QUICK_JOB_WATCHDOG_SECONDS: float = _env_float('AGENT_CASCADE_QUICK_JOB_WATCHDOG_SECONDS', 900.0)

# ── Scheduled quick jobs (BUG_0377) ────────────────────────────────────────
# Master switch for the time-trigger layer. When true the scheduler daemon
# thread always ticks, even with zero schedules. When false (default) it still
# starts if the schedule store contains an enabled schedule — a saved job
# implies a running scheduler — so false only means "no force-start when there
# is no enabled work", not a hard veto over saved jobs (a plain bool has no
# distinct "explicitly off" state). Firing edits schedules in
# ``<log_dir>/job_schedules.json`` via ``trigger_solo_quick`` (same posture as
# ENABLE_STACK_SWAP). See agent_cascade.job_scheduler.
ENABLE_JOB_SCHEDULER: bool = os.getenv(
    'AGENT_CASCADE_ENABLE_JOB_SCHEDULER', 'false'
).strip().lower() in ('true', '1', 'yes')

# How often (seconds) the scheduler thread re-scans schedules. Smaller = tighter
# fire timing, more wakeups. Read once at scheduler construction.
JOB_SCHEDULER_TICK_SECONDS: float = _env_float('AGENT_CASCADE_JOB_SCHEDULER_TICK_SECONDS', 5.0)

# Ceiling (seconds) a job's scheduler-side in-flight entry is trusted before it is
# treated as stale and reclaimed, so a run that never calls ``on_complete`` (hard
# crash mid-SOLO) cannot permanently block that job's future fires. Set generously
# above any plausible quick-job duration (mirrors QUICK_JOB_WATCHDOG_SECONDS).
JOB_SCHEDULER_INFLIGHT_CEILING_SECONDS: float = _env_float(
    'AGENT_CASCADE_JOB_SCHEDULER_INFLIGHT_CEILING_SECONDS', 900.0)


def _parse_stream_tail() -> int:
    """Defensively parse AGENT_CASCADE_STREAM_TAIL; fall back to 1 on bad values.

    settings.py has no logger and uses plain module-level env parsing, so a bad value
    falls back silently rather than crashing at import time.
    """
    raw = os.getenv('AGENT_CASCADE_STREAM_TAIL', '1')
    try:
        return int(str(raw).strip())
    except (ValueError, TypeError):
        return 1


STREAM_DELTA_TAIL_COMMITTED: int = _parse_stream_tail()


def _parse_stream_force_full_interval() -> float:
    """Defensively parse AGENT_CASCADE_STREAM_FORCE_FULL_INTERVAL; fall back to 60.0 on bad values.

    Seconds between periodic full (force_full) state frames per instance. The full frame is a
    self-healing safety net that re-syncs the UI if individual delta frames were dropped while
    the WS send queue was full. Falls back silently (settings.py has no logger).
    """
    raw = os.getenv('AGENT_CASCADE_STREAM_FORCE_FULL_INTERVAL', '30')
    try:
        return float(str(raw).strip())
    except (ValueError, TypeError):
        return 60.0


STREAM_FORCE_FULL_INTERVAL: float = _parse_stream_force_full_interval()

# Dismiss thread join timeout (seconds to wait for agent thread to stop cooperatively)
DISMISS_THREAD_JOIN_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_DISMISS_THREAD_JOIN_TIMEOUT', 2.0))

# HTTP client timeouts (passed to httpx)
# read is a per-chunk idle backstop, silent on BOTH holder-DMS timestamps, so it must
# sit well under HOLDER_DMS_WINDOW_S (300s). Default 120s (the longest tool bound,
# CODE_EXECUTION_TIMEOUT=120 → 2.5x margin). Streaming is unaffected: the 180s stream-silence
# watchdog (utils/streaming.py) is authoritative and fires first. Env-overridable as usual.
HTTP_READ_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_HTTP_READ_TIMEOUT',
                                           120.0))  # Idle read backstop; strictly under HOLDER_DMS_WINDOW_S
HTTP_CONNECT_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_HTTP_CONNECT_TIMEOUT',
                                              10.0))  # Timeout for establishing TCP connection
HTTP_WRITE_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_HTTP_WRITE_TIMEOUT',
                                            60.0))  # Timeout for sending request body
HTTP_POOL_TIMEOUT: float = float(os.getenv('AGENT_CASCADE_HTTP_POOL_TIMEOUT',
                                           30.0))  # Timeout waiting for connection from pool

# Settings for telemetry
DEFAULT_RECENT_EVENT_COUNT: int = int(os.getenv('AGENT_CASCADE_DEFAULT_RECENT_EVENT_COUNT',
                                                50))  # Default recent events count
MAX_EVENTS_IN_MEMORY: int = int(os.getenv('AGENT_CASCADE_MAX_EVENTS_IN_MEMORY',
                                          5000))  # Max events in memory before trimming
# Events between periodic telemetry_stats checkpoints (BUG_0400 (a)) — bounds the
# aggregates lost to an unhandled hard-kill (SIGKILL/taskkill/OOM), where no graceful
# shutdown or stack-park write can run. Counts written events, not wall-clock time.
# Default 50; 0 disables the periodic checkpoint (graceful/park checkpoints still run).
TELEMETRY_CHECKPOINT_EVENT_INTERVAL: int = int(os.getenv('AGENT_CASCADE_TELEMETRY_CHECKPOINT_EVENT_INTERVAL',
                                                         50))  # Events per periodic telemetry checkpoint; 0 disables

# Optional $-cost map for cache-waste telemetry (borrow-audit #7). Empty by default:
# cache waste is always reported in tokens (provider-agnostic). Populate to ALSO
# surface llm_wasted_cost. Shape: {model_name: {'input_per_m': float, 'cache_read_per_m': float}}
# Env-overridable (Python dict literal, same pattern as DEFAULT_RAG_SEARCHERS).
MODEL_PRICING: Dict[str, Dict[str, float]] = ast.literal_eval(
    os.getenv('AGENT_CASCADE_MODEL_PRICING', '{}'))

# ── DNA cohort accumulation loop (BUG_0401 PHASE 2) ──
# Master toggle for the periodic dna_cohort analysis loop. When enabled, a
# long-interval server-lifetime task re-scans the telemetry dir and (on a
# CUT_CANDIDATE with human-supplied content) stages a one-click approve artifact.
# It NEVER commits, reloads, or edits dna.py beyond the staged patch. Default OFF
# = the loop idles (the cut stays human-approved). Env-overridable: 0/false disables.
DNA_COHORT_LOOP_ENABLED: bool = os.getenv('AGENT_CASCADE_DNA_COHORT_LOOP_ENABLED',
                                          '0').strip().lower() in ('1', 'true', 'yes', 'on')
# Tick interval between dna_cohort passes (seconds); re-read every tick so a live
# settings change takes effect without a restart. Only used when the loop is enabled.
DNA_COHORT_INTERVAL_SECS: int = int(os.getenv('AGENT_CASCADE_DNA_COHORT_INTERVAL_SECS',
                                              3600))  # Seconds between dna_cohort passes

# ── Judge guard loop ──
# Master toggle for the periodic judge_guard measurement loop. When enabled, a
# long-interval server-lifetime task measures the completion judge against the
# frozen gold set off the turn hot path and appends a health row. Default OFF
# = the loop idles (no LLM calls, no rows, byte-identical turn behavior).
JUDGE_GUARD_LOOP_ENABLED: bool = os.getenv('AGENT_CASCADE_JUDGE_GUARD_LOOP_ENABLED',
                                           '0').strip().lower() in ('1', 'true', 'yes', 'on')
# Tick interval between judge_guard passes (seconds); re-read every tick so a
# live settings change takes effect without a restart. Only used when enabled.
JUDGE_GUARD_INTERVAL_SECS: int = int(os.getenv('AGENT_CASCADE_JUDGE_GUARD_INTERVAL_SECS',
                                               86400))  # Seconds between judge_guard passes

# ── A/B shadow-eval ──
# Master toggle for active A/B shadow-eval (ab_shadow_eval.run_shadow_eval).
# When off, run_shadow_eval returns the DISABLED sentinel with no executor
# calls. Default OFF = byte-identical behavior to before the feature.
AB_SHADOW_EVAL_ENABLED: bool = os.getenv('AGENT_CASCADE_AB_SHADOW_EVAL_ENABLED',
                                         '0').strip().lower() in ('1', 'true', 'yes', 'on')

# Settings for LM Studio
LM_STUDIO_KEEPALIVE_SECONDS: float = float(os.getenv('AGENT_CASCADE_LM_STUDIO_KEEPALIVE',
                                                     3.0))  # Keepalive expiry in seconds


# ── Inner-loop detection settings ───────────────────────────────────
@dataclass
class InnerLoopSettings:
    """Tunable parameters for the inner-loop repetition detector.

    Only the char_run and max_chars guards plus the
    two-phase semantic loop detector remain active. All scoring-based fields
    below are DEPRECATED and kept only for backward compatibility with existing
    code that constructs InnerLoopSettings with explicit values.

    Active detection modes:
    - Character run detection (char_run_enabled, char_run_limit)
    - Max chars guard (default_max_chars)
    - Two-phase semantic loop detector (configured via two_phase_loop_detect.py settings)

    All fields have defaults matching current production values. Override by
    constructing a custom instance and passing it to ``InnerLoopDetector``.
    """

    # ── Active settings ────────────────────────────────────────────────

    # Character run detection (last line of defense against degenerate output)
    char_run_enabled: bool = os.getenv('AGENT_CASCADE_LOOP_CHAR_RUN', '1') != '0'
    char_run_limit: int = 129  # Max consecutive identical chars before alert

    # Activation thresholds
    default_min_chars: int = 4000  # Min chars to accumulate before full detection (kept for compatibility)
    default_max_chars: int = 40960  # Hard character limit — force-trigger detection if exceeded (~8K tokens). Production uses PoolSettings.loop_max_chars (default 60960) via llm_call.

    # Max chars guard toggle — controls the hard character limit detection guard.
    loop_max_chars_enabled: bool = True  # Enable max chars hard limit guard

    # Two-phase semantic loop detection settings
    loop_two_phase_enabled: bool = True  # Enable two-phase semantic loop detection
    loop_suspicion_threshold: int = 7  # N-gram occurrence count to trigger suspicion [5-15]
    loop_confirm_required: int = 5  # Exact matches required for confirmation [2-6]
    loop_cooldown_feeds: int = 50  # Feeds to suppress after failed confirmation [10-200]

    # ── Deprecated settings (scoring-based modes removed) ────
    # These fields are no longer used by InnerLoopDetector but kept for backward
    # compatibility with code that passes explicit values when constructing settings.

    # Memory bounds (deprecated — scoring counters removed)
    max_counter_entries: int = 200  # DEPRECATED: was max entries per Counter before pruning
    max_tokens: int = 1000  # DEPRECATED: was max tokens in the sliding window

    # Activation thresholds (deprecated)
    default_batch_interval: int = 1  # DEPRECATED: was run heavy checks every N-th feed call

    # Structural parameters (deprecated — scoring modes removed)
    ngram_size: int = 64  # DEPRECATED: was token window size for n-gram repetition scoring
    block_size: int = 128  # DEPRECATED: was token window size for block repetition scoring
    entropy_window: int = 128  # DEPRECATED: was token window for Shannon entropy calculation

    # Scoring system (deprecated — entirely removed)
    score_threshold: int = 350  # DEPRECATED: was cumulative score to trigger loop detection
    score_decay_rate: float = 0.97  # DEPRECATED: was multiplicative decay per feed cycle
    max_score: int = 500  # DEPRECATED: was hard cap to prevent unbounded score growth

    # Detection thresholds (deprecated — scoring modes removed)
    sentence_repetition_threshold: int = 15  # DEPRECATED: was sentence count to flag repetition
    ngram_repetition_threshold: int = 7  # DEPRECATED: was n-gram count to flag repetition
    block_repetition_threshold: int = 6  # DEPRECATED: was block count to flag repetition
    entropy_threshold: float = 2.0  # DEPRECATED: was Shannon entropy below which a loop is suspected

    # Per-mode toggles for removed modes (deprecated)
    sentence_rep_enabled: bool = os.getenv('AGENT_CASCADE_LOOP_SENTENCE_REP',
                                           '1') != '0'  # DEPRECATED: sentence scoring removed
    ngram_rep_enabled: bool = os.getenv('AGENT_CASCADE_LOOP_NGRAM_REP',
                                        '1') != '0'  # DEPRECATED: n-gram scoring removed
    block_rep_enabled: bool = os.getenv('AGENT_CASCADE_LOOP_BLOCK_REP', '1') != '0'  # DEPRECATED: block scoring removed
    entropy_collapse_enabled: bool = os.getenv('AGENT_CASCADE_LOOP_ENTROPY',
                                               '1') != '0'  # DEPRECATED: entropy detection removed


# ── Code interpreter settings ────────────────
CI_EXECUTION_TIMEOUT: int = int(os.getenv('M6_CODE_INTERPRETER_EXEC_TIMEOUT',
                                          '120'))  # Per-call execution timeout (seconds)
CI_WATCHDOG_TIMEOUT: int = int(os.getenv('M6_CODE_INTERPRETER_WATCHDOG_TIMEOUT',
                                         '300'))  # Kernel inactivity watchdog timeout (seconds)
CI_STALE_CONTAINER_TTL: int = int(os.getenv('M6_CODE_INTERPRETER_STALE_TTL',
                                            '1200'))  # Stale container cleanup TTL (seconds)
CI_MIN_EXECUTION_TIMEOUT: int = 1  # Minimum per-call execution timeout (seconds)
CI_MIN_WATCHDOG_TIMEOUT: int = 30  # Minimum watchdog timeout (seconds)
CI_MIN_STALE_CONTAINER_TTL: int = 30  # Minimum stale container TTL (seconds)

# BUG_0411: tool-argument dispatch gate (D1 default ON; kill-switch restores old path)
TOOL_ARG_VALIDATION_ENFORCED: bool = os.getenv('AGENT_CASCADE_TOOL_ARG_VALIDATION', '1') != '0'
TOOL_ARG_VALIDATION_MCP: bool = os.getenv('AGENT_CASCADE_TOOL_ARG_VALIDATION_MCP', '1') != '0'

# ── External CLI coding-agent (call_cli_agent) settings ──
CLI_AGENT_TIMEOUT: int = int(os.getenv('M6_CLI_AGENT_TIMEOUT', '1800'))  # Hard wall-clock cap per one-shot run (seconds)
CLI_AGENT_MIN_TIMEOUT: int = 1  # Minimum one-shot wall-clock cap (seconds)
MAX_CLI_AGENT_CHILDREN: int = int(os.getenv('M6_MAX_CLI_AGENT_CHILDREN', '2'))  # Concurrent one-shot containers cap
CLI_AGENT_MIN_CHILDREN: int = 1  # Minimum concurrent one-shot cap (never 0)

# Master read-only toggle for inherited extra-paths: when True the runner also mounts the
# agent's ``operation_manager.extra_work_folders_ro`` (read-only) into the CLI container.
# 0/False = workspace-only mount (current behavior, default). RO only — the external CLI is untrusted.
CLI_AGENT_PATHS_RO_DEFAULT: bool = False

#: Shared multi-harness image tag built from ``Dockerfile.cli_agent`` (claude + opencode on
#: PATH). One build / one containment surface; the ``cli_agent_images`` pool map still permits
#: per-harness tags and ``M6_CLI_AGENT_DOCKER_IMAGE`` stays the ops escape hatch.
CLI_AGENT_DEFAULT_IMAGE: str = 'cli_agent:all'

#: Dedicated image tag for antigravity (agy). agy ships a non-npm binary installer so it is
#: intentionally NOT baked into the shared image; built from ``Dockerfile.cli_agent_agy``.
CLI_AGENT_ANTIGRAVITY_IMAGE: str = 'cli_agent_agy'

#: Periodic refresh window in days for a CLI-agent image: an existing image older than this is
#: rebuilt on next use (so npm-installed CLIs + the agy installer pull the latest), re-checked on a
#: cadence so refresh happens within a running process. 0 or negative disables staleness rebuilds
#: (the image is only built when missing).
CLI_AGENT_IMAGE_MAX_AGE_DAYS: int = int(os.getenv('M6_CLI_AGENT_IMAGE_MAX_AGE_DAYS', '7'))

#: Named Docker volume that persists an OAuth-based CLI's account store across one-shot runs
#: (consumed when the adapter declares ``auth_type='oauth'`` + ``auth_volume_target``; agy mounts
#: it at /root/.gemini so a one-time interactive login survives container teardown).
#: '' or '0' = OFF: no volume is mounted and the user supplies credentials another way.
CLI_AGENT_AGY_AUTH_VOLUME: str = os.getenv('M6_CLI_AGENT_AGY_AUTH_VOLUME', 'cli_agent_agy_auth')

#: Minimum spacing between STARTS of one-shot runs for the SAME harness (seconds). Some providers
#: ban an account that receives fast automated bursts, so a burst of call_cli_agent calls is
#: spread out: each caller waits for its own start slot instead of firing back-to-back.
#: 0 = OFF (no spacing — every call starts as soon as the concurrency cap allows).
CLI_AGENT_RATE_LIMIT_SECONDS: float = float(os.getenv('AGENT_CASCADE_CLI_AGENT_RATE_LIMIT_SECONDS', '5'))

#: Stall watchdog (BUG_0343): seconds with NO new stdout/stderr line before an async CLI run is
#: reported as "STALLED" in __status and logged once. Warn only — the run keeps going, so a
#: legitimately silent long step is never killed by this alone. 0 = OFF (no stall verdict).
CLI_AGENT_STALL_WARN_SECONDS: float = float(os.getenv('AGENT_CASCADE_CLI_AGENT_STALL_WARN_SECONDS', '300'))

#: Stall watchdog hard limit: seconds with NO new stdout/stderr line before the async tracker
#: terminates the container, independent of the wall-clock cap (which may be much longer).
#: 0 = OFF (never auto-kill on silence; recovery stays with the wall-clock timeout / __kill).
CLI_AGENT_STALL_KILL_SECONDS: float = float(os.getenv('AGENT_CASCADE_CLI_AGENT_STALL_KILL_SECONDS', '0'))


def cli_agent_default_image(harness: str) -> str:
    """Default Docker image tag for a CLI harness. antigravity resolves to its dedicated
    image (agy is not in the shared image); every other harness shares cli_agent:all."""
    if harness == 'antigravity':
        return CLI_AGENT_ANTIGRAVITY_IMAGE
    return CLI_AGENT_DEFAULT_IMAGE

# ── Cache pool settings ────────────────────────
CACHE_POOL_ENABLED: bool = False  # Toggle cache pool on/off (default: disabled)
CACHE_POOL_SIZE: int = int(os.getenv('AGENT_CASCADE_CACHE_POOL_SIZE', '50'))  # Rolling buffer entries per instance
CACHE_THRESHOLD_CHARS: int = int(os.getenv('AGENT_CASCADE_CACHE_THRESHOLD_CHARS',
                                           '1000'))  # Min chars for output & granular arg caching

# ── Async shell command settings ───────────
MAX_ASYNC_SHELL_PER_AGENT: int = 5  # Max concurrent async shells per agent
# DEPRECATED — async shell truncation uses shell_char_limit from llm_cfg (default 2048, same as sync mode)
ASYNC_SHELL_HEARTBEAT_TRUNCATE_CHARS: int = int(os.getenv('AGENT_CASCADE_ASYNC_SHELL_HEARTBEAT_CHARS',
                                                          '800'))  # noqa: F841
ASYNC_SHELL_DEFAULT_TIMEOUT: int = 3600  # Default timeout for async shells (1 hour)

# ── Async shell stall-watchdog idle floor (BUG_0385) ─────────────────────────────
# The declared `timeout` is the LAST-RESORT top-down tree-kill backstop, NOT the close
# trigger: a wedged-but-alive child (alive, zero new stdout/stderr, internally crashed) must
# close strictly BEFORE the deadline. These knobs feed AsyncShellTracker._stall_*_seconds
# (tracker.py), which drive the already-built poll-loop wedge detector (line-count delta) and
# the stall branch in _track_task that reuses the SAME _kill_process_tree tree-killer as the
# timeout path. They are OWNER-TUNABLE policy knobs; the detector only counts new output
# lines, so any progress resets it — the residual risk (premature kill of a legitimately
# silent-but-working command, e.g. a buffered compile) is bounded by choosing CONSERVATIVE
# fractions of the user's own `timeout`.
#
# The kill floor is derived as min(ASYNC_SHELL_STALL_KILL_DEFAULT,
# ASYNC_SHELL_STALL_KILL_FRACTION * timeout). Because the fraction is < 1, the kill floor
# sits below timeout for any realistic timeout, so enabling the watchdog can only ADVANCE
# closure past today's behavior, never delay it beyond the existing deadline. The `timeout`
# backstop (_track_task -> _kill_process_tree) stays the unconditional ceiling for hangs the
# idle detector cannot see (e.g. an output trickle that never stays quiet long enough to trip).
#: Cap on the idle floor (seconds): never wait longer than this on silence, even for a very
#: large `timeout` — a run silent for this long has almost certainly wedged. The ONLY lever to
#: widen the floor once it is cap-dominated is raising ASYNC_SHELL_STALL_KILL_DEFAULT itself;
#: raising `timeout` widens the floor only while KILL_FRACTION * timeout < KILL_DEFAULT and has
#: NO effect once the KILL_DEFAULT cap dominates. 0 = OFF.
ASYNC_SHELL_STALL_KILL_DEFAULT: float = float(os.getenv('AGENT_CASCADE_ASYNC_SHELL_STALL_KILL_DEFAULT', '600'))
#: Fraction of `task.timeout` the kill floor is capped to (must be < 1.0 so the wedge-close
#: always precedes the deadline): the kill floor is min(KILL_DEFAULT, this * timeout).
ASYNC_SHELL_STALL_KILL_FRACTION: float = float(os.getenv('AGENT_CASCADE_ASYNC_SHELL_STALL_KILL_FRACTION', '0.8'))
#: Fraction of the kill floor at which __status first logs/verdicts a warning (status only,
#: never kills). Kept well below the kill floor so a slow step is reported before it is reaped.
ASYNC_SHELL_STALL_WARN_FRACTION: float = float(os.getenv('AGENT_CASCADE_ASYNC_SHELL_STALL_WARN_FRACTION', '0.5'))

HEARTBEAT_CHECK_INTERVAL: float = 0.5  # How often the tracker thread checks for heartbeats (seconds)
HEARTBEAT_TRUNCATE_FIRST_LINES: int = 5  # Lines kept at start when truncating heartbeat output
HEARTBEAT_TRUNCATE_LAST_LINES: int = 10  # Lines kept at end when truncating heartbeat output
EARLY_OUTPUT_CHECK_TIMEOUT: float = 2.0  # Max seconds to wait for early output/completion after launch
AUTO_ASYNC_TIMEOUT_THRESHOLD: int = 60  # Seconds: timeout above this triggers auto-async mode
DEFAULT_AUTO_ASYNC_HEARTBEAT: int = 30  # Default heartbeat interval for auto-async shells
# shell_cmd AUTO low-RAM guard (see PoolSettings.safe_mode_auto_ram_floor_mb / safe_mode_auto_vram_floor_mb):
# below the RAM floor, AUTO forces safe-mode to avoid OOM-killing the host; VRAM is advisory only.
SAFE_MODE_AUTO_RAM_FLOOR_MB: int = 4096   # MB free system RAM — HARD floor (force safe mode)
SAFE_MODE_AUTO_VRAM_FLOOR_MB: int = 512  # MB free GPU VRAM — ADVISORY floor (warn only)
WAIT_CMD_MAX_TIMEOUT: float = 180.0  # Max seconds __wait will block when heartbeats are configured (3 min)
WAIT_CMD_DEFAULT_TIMEOUT: float = 30.0  # Seconds __wait blocks when no heartbeats are configured (-1)
WAIT_CMD_POLL_INTERVAL: float = 0.5  # Seconds between state polls inside the __wait loop
# Sync shell_cmd Stop watcher: how often a blocked sync command re-checks whether the
# user pressed Stop (pool.stopped) or a newer run generation superseded it. 0 = off
# (a sync command then always runs to its own timeout, even after Stop).
SHELL_STOP_POLL_INTERVAL: float = float(os.getenv('AGENT_CASCADE_SHELL_STOP_POLL_INTERVAL', '0.5'))
# Foreground Stop escalation + explicit Detach on turn interrupt (terminate-tools path only).
# OFF (default) ⇒ request_terminate_tools uses today's immediate tree-kill; no creation-time
# fingerprint is captured at spawn, no graceful signal is ever sent, no detach record is kept,
# and the response marker text is unchanged — i.e. byte-identical to the pre-feature path.
# ON ⇒ foreground handles are fingerprinted at spawn (one Get-CimInstance each, Windows only),
# Stop escalates SIGINT -> forced tree-kill, and request_terminate_tools(detach=True) leaves the
# blocking call running instead of killing it.
FOREGROUND_STOP_DETACH: bool = os.getenv(
    'AGENT_CASCADE_FOREGROUND_STOP_DETACH', '0'
).strip().lower() in ('1', 'true')
# Seconds to wait after a graceful SIGINT before escalating to the forced tree-kill.
# 0 = no graceful phase (forced-only, i.e. today's behaviour) even when the flag is ON.
FOREGROUND_KILL_GRACE_S: float = float(os.getenv('AGENT_CASCADE_FOREGROUND_KILL_GRACE_S', '3.0'))
# Seconds between proc.poll() liveness re-checks inside the grace window.
FOREGROUND_KILL_POLL_S: float = float(os.getenv('AGENT_CASCADE_FOREGROUND_KILL_POLL_S', '0.2'))
# Per-instance wall-clock budget for the whole Stop escalation. Once breached, every remaining
# handle skips the graceful phase and goes straight to the forced kill, so a turn never hangs on
# the grace window. 0 disables the ceiling (never — a bounded budget is the point).
FOREGROUND_KILL_HARD_CEILING_S: float = float(
    os.getenv('AGENT_CASCADE_FOREGROUND_KILL_HARD_CEILING_S', '15.0'))

# ── Skills system settings ────────────
LOAD_SKILL_AUTO: str = 'AUTO'  # Auto-match relevant skills from task context
LOAD_SKILL_NONE: str = 'NONE'  # No skill loading (saves tokens)
DEFAULT_LOAD_SKILL_MODE: str = os.getenv('AGENT_CASCADE_DEFAULT_LOAD_SKILL',
                                         'AUTO')  # Default load_skill mode: AUTO or NONE
# AUTO Skill Helper sub-mode (only applies when default_load_skill_mode == AUTO):
#   "basic"    — keyword-only matching via resolve_load_skill() (existing behavior, no extra LLM call)
#   "advanced" — invokes the Skill Advisor (Security agent) for semantic matching + delegation validation
#   "none"     — disables system-injected auto-matched skills entirely (no Basic keyword match,
#                no Advanced advisor). Self-Augmentation (global toggle) and caller-explicit
#                load_skill lists are still preserved.
DEFAULT_AUTO_SKILL_MODE: str = os.getenv('AGENT_CASCADE_DEFAULT_AUTO_SKILL_MODE', 'basic')
AUTO_SKILL_MODE_BASIC: str = 'basic'
AUTO_SKILL_MODE_ADVANCED: str = 'advanced'
AUTO_SKILL_MODE_NONE: str = 'none'
# Default always-load skills for an agent class that has NO per-class
# `auto_load_skills` entry. Self-augmentation is the foundational root skill, so an
# unset class keeps today's behavior (self-aug always loaded). A class can override
# this (add/remove members, or [] for none) via the agent-class settings panel.
# Per-class overrides live in pool_settings.json::auto_load_skills (an EXTRA key,
# same surface as disabled_tools) — this constant is only the fallback default.
DEFAULT_AUTO_LOAD_SKILLS: list[str] = ['self-augmentation']
# Skill selector mode — which strategy backs SkillManager.match_skills auto-matching:
#   "keyword" (default) — existing keyword matcher only (today's behavior, byte-identical)
#   "api"             — decision-model endpoint (/v1/systemone) picks the best skill,
#                       degrading gracefully to keyword on any failure.
DEFAULT_SKILL_SELECTOR_MODE: str = os.getenv('AGENT_CASCADE_DEFAULT_SKILL_SELECTOR_MODE', 'keyword')
SKILL_SELECTOR_MODE_KEYWORD: str = 'keyword'
SKILL_SELECTOR_MODE_API: str = 'api'
# Exponential backoff base/max seconds for ApiSelector / decision-model endpoints on
# HTTP 429/5xx/timeouts/connection errors; 0.0 disables circuit-breaker backoff.
SKILL_SELECTOR_BACKOFF_BASE_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_SKILL_SELECTOR_BACKOFF_BASE_SECONDS', '30.0'))
SKILL_SELECTOR_BACKOFF_MAX_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_SKILL_SELECTOR_BACKOFF_MAX_SECONDS', '300.0'))
SKILL_MATCH_THRESHOLD: float = float(os.getenv('AGENT_CASCADE_SKILL_MATCH_THRESHOLD',
                                                '0.25'))  # Minimum relevance score for AUTO mode skill loading
MAX_AUTO_SKILLS_PER_CALL: int = 3  # Hard cap on Basic AUTO keyword-matched skills per call (self-augmentation excluded)
# The `## Active Skills` block is assembled ONCE at spawn and never rebuilt (idempotency guard
# in engine/helpers.py), so all pruning happens at assembly time. This bounds that static block
# by skill count; set to 0 to disable. SKILL_MATCH_THRESHOLD (above) is the separate AUTO-mode
# floor that shrinks the tail entering it. This is a hard ceiling on skills in the per-session
# block (self-augmentation COUNTED) — the only knob covering the uncapped explicit-list and
# advisor paths that MAX_AUTO_SKILLS_PER_CALL misses. 0 = off. Env-reversible.
MAX_ACTIVE_SKILLS_PER_SESSION: int = int(os.getenv('AGENT_CASCADE_MAX_ACTIVE_SKILLS_PER_SESSION', 8))
# Minimum interval before the SAME skill may be hinted again. ``memory_hint_cooldown_seconds``
# is a separate MEMORY-re-read knob that a user may legitimately set very low; reusing it for
# skills lets one skill re-appear on nearly every turn, so skill entries get their own floor,
# applied as max(memory_hint_cooldown_seconds, this) — a low memory cooldown can never turn
# skill suggestions into per-turn spam (nor can a high one shorten this guard). Default 1800s (30 min).
SKILL_HINT_ENTRY_COOLDOWN_SECONDS: float = float(
    os.getenv('AGENT_CASCADE_SKILL_HINT_ENTRY_COOLDOWN_SECONDS', 1800.0))
# ── Skill-hint selector-precision lever (memory-hint sub-pipeline only) ──
# A post-Gate-3 ranking layer in memory_hint/manager.py._match_skills_for_hint (Gate 4).
# It reads the persistent load ledger (agents/global/skills-metrics.json) and DEMOTES a
# skill that is hinted often but loaded rarely, and hard-drops one hinted many times yet
# NEVER loaded. It never feeds SKILL_MATCH_THRESHOLD or the AUTO-mode loader — it only
# changes WHICH names the hint block lists and in what order. All four knobs are
# env-reversible; set weight to 0 and N to 0 to disable the layer entirely.
# SKILL_PRECISION_WEIGHT: master toggle for the re-rank — 1 = on (default), 0 = off.
# When off, the candidate order is the raw score-descending order, unchanged.
SKILL_PRECISION_WEIGHT: int = int(os.getenv('AGENT_CASCADE_SKILL_PRECISION_WEIGHT', '1'))
# SKILL_PRECISION_K: Laplace smoothing pseudo-count in
# w(s) = max(FLOOR, min(1, (loads+K)/(hints+K))). Larger K shrinks the swing on thin
# evidence; 1.0 means a single load already lifts a 0-load skill to full weight.
SKILL_PRECISION_K: float = float(os.getenv('AGENT_CASCADE_SKILL_PRECISION_K', '1.0'))
# SKILL_PRECISION_FLOOR: lower bound on w(s), so a heavy-hint / low-load skill is demoted
# but never buried below FLOOR × score — other skills stay promotable (the guardrail for
# rare-but-correct skills that are rarely topical and so never accumulate enough hints).
# Lower floor ⇒ repeatedly-unloaded skills decay out faster (less hint noise). Default 0.10.
SKILL_PRECISION_FLOOR: float = float(os.getenv('AGENT_CASCADE_SKILL_PRECISION_FLOOR', '0.10'))

# ── Skill-hint Thompson-Sampling bandit (self-adapting value ranking) ──────────
# A ranking-only layer that REPLACES Gate-4's precision demote re-rank when enabled,
# at the same slot (memory_hint/manager.py). Default OFF (weight 0.0) ⇒ the existing
# Gate-4 path runs ⇒ deploy-time behaviour is byte-identical to today; rollout is an
# env-var A/B. See plans/skill-hint-self-adapting_DIG.md.
# SKILL_BANDIT_WEIGHT: master toggle + modulation blend in [0,1]. 0.0 = OFF (default);
#   1.0 = full Thompson-Sampling value re-rank; 0<W<1 ramps from raw order to full.
#   The path is taken iff weight > 0.0 (a true predicate, not merely "is the setting set").
#   NOTE (BUG_0417): with SKILL_BANDIT_CONTROLLER off (the default), any weight > 0.0 is
#   RANK-ONLY — the re-rank reorders hints using the warm base-rate prior p̄ (learned from the
#   durable global ledger; see SKILL_BANDIT_PRIOR_MASS) but the θ_min admission bar stays at its
#   0.0 seed ⇒ admit-all / demote-only: no candidate is ever dropped. The bounded θ_min bar is
#   gated SEPARATELY by SKILL_BANDIT_CONTROLLER (opt-in ON); only then does weight > 0.0 ALSO
#   arm the self-adapting fire-rate controller that drifts the bar.
#
#   BUG_0417 — optimal value: there is NO universal optimum to hardcode. The weight is
#   workload/data-dependent: the re-rank only adds value once the per-skill ledger has
#   signal (p̄ ≠ 0); on a cold ledger p̄=0 ⇒ _value_rank returns raw order, so any W>0 WITH the
#   controller ON (opt-in, SKILL_BANDIT_CONTROLLER=1) arms the fire-rate controller for zero value
#   signal (pure churn; with the controller OFF — the default — W>0 is rank-only, no churn). The
#   bandit test
#   harness is mechanics-only (determinized sampler; no recall/precision sweep over W),
#   so no empirical optimum is derivable. RESOLUTION (Option A): keep the default OFF
#   (0.0) to preserve deploy-time byte-identity — a non-zero default would REPLACE the
#   ACTIVE Gate-4 precision-demote branch (SKILL_PRECISION_WEIGHT defaults ON).
#   Recommended OPT-IN: set AGENT_CASCADE_SKILL_BANDIT_WEIGHT=0.5 as a starting point,
#   enable it only once the ledger has real usage signal, ramp toward 1.0 on measured
#   conversion gain, and roll back by clearing the env var. Evidence:
#   reports/BUG_0417_skill_bandit_weight_findings.md.
SKILL_BANDIT_WEIGHT: float = float(os.getenv('AGENT_CASCADE_SKILL_BANDIT_WEIGHT', '0.0'))
# SKILL_BANDIT_CONTROLLER: gates the self-adapting θ_min fire-rate controller
# (_update_skill_fire_rate in memory_hint/manager.py). 0 = OFF (default, BUG_0417) ⇒ θ_min
# stays at its 0.0 seed ⇒ the bandit is RANK-ONLY (admit-all / demote-only): it reorders hints
# but never drops a candidate. 1 = ON ⇒ the full self-adapting controller drifts θ_min to hold
# SKILL_BANDIT_TARGET_FIRE (the pre-tweak behaviour; opt-in — no evidence it improves recall).
# Set to 1/true to enable; everything else (including unset) is OFF.
SKILL_BANDIT_CONTROLLER: bool = os.getenv('AGENT_CASCADE_SKILL_BANDIT_CONTROLLER', '0').strip().lower() in ('1', 'true')
# SKILL_BANDIT_PRIOR_MASS: prior mass m₀ of the base-rate-centred informed prior
#   Beta(m₀·p̄ + s, m₀·(1−p̄) + f). Small m₀ = aggressive dormancy exploration; large =
#   conservative. p̄ is the running global action-rate learned from the ledger, so a
#   dormant skill's posterior mean is p̄ (eligible) rather than 0.5 (which would mass-spam).
SKILL_BANDIT_PRIOR_MASS: float = float(os.getenv('AGENT_CASCADE_SKILL_BANDIT_PRIOR_MASS', '3.0'))
# SKILL_BANDIT_TARGET_FIRE: outcome target — the fraction of processed skill-hint turns
#   that should render ≥1 skill. The in-memory controller drifts the admission bar θ_min
#   to hold this; it is a target, not a hand-tuned threshold. 0.10 = fire on ~10% of turns.
SKILL_BANDIT_TARGET_FIRE: float = float(os.getenv('AGENT_CASCADE_SKILL_BANDIT_TARGET_FIRE', '0.10'))
# SKILL_BANDIT_GAIN: per-turn controller drift cap (η). Bounds how fast θ_min moves, which
#   damps oscillation alongside the EWMA damping (SKILL_EWMA_ALPHA reused for the fire EWMA).
SKILL_BANDIT_GAIN: float = float(os.getenv('AGENT_CASCADE_SKILL_BANDIT_GAIN', '0.02'))
# SKILL_BANDIT_THETA_MAX: hard ceiling on the admission bar θ_min ∈ [0, θ_max]. Since θ_max
#   < 1 and every skill's posterior mean is centred on p̄ > 0, mass-suppression is
#   structurally impossible: the bar can never reach 1, so a candidate set is never all
#   dropped by the bandit. 0.0 (the seed / safe state) = admit-all = rank-only identity.
SKILL_BANDIT_THETA_MAX: float = float(os.getenv('AGENT_CASCADE_SKILL_BANDIT_THETA_MAX', '0.6'))

# SKILL_CONVERSION_METRIC: master toggle for the skill-hint→load CONVERSION metric
# (top-1 recommendation from admin_suggestion_box/tier7-skill-hint-load-conversion.md).
# 1/true = ON (default) ⇒ the manager records a per-(instance,skill) ledger (first-hint
# turn, total hints, first-observed-loaded turn) at the existing hint choke point and
# emits a periodic "loads within N turns / total hints" summary.
# 0/false = OFF ⇒ zero overhead: the memory-hint manager records NO per-skill
# hint→load ledger and emits NO summary (deploy-time behaviour byte-identical to today).
# PURELY ADDITIVE / OBSERVABILITY-ONLY: it never feeds back into hinting, thresholds,
# the bandit, or hint emission. Any value other than 1/true is OFF.
SKILL_CONVERSION_METRIC: bool = os.getenv('AGENT_CASCADE_SKILL_CONVERSION_METRIC', '1').strip().lower() in ('1', 'true')

# ── Memory-hint Thompson-Sampling bandit (self-adapting value ranking, BUG_0317) ──
# A ranking-only layer applied in _match_memories between the dedup/cooldown result
# and the max_entries cap (memory_hint/manager.py). It multiplies the cosine relevance
# score by the same scale-agnostic base-rate-centred multiplier the skill bandit uses,
# so it COMPOSES with the cosine floor rather than re-gating. Default OFF (weight 0.0)
# ⇒ the block is skipped ⇒ _match_memories returns the matcher's score-descending order
# ⇒ deploy-time behaviour is byte-identical to today; rollout is an env-var A/B. The
# reward is the durable per-lesson reads/hints ratio in memory_stats.json (Q4), NOT the
# session telemetry actioned counter. See plans/bug0317_memory-hint-bandit.md.
# MEMORY_BANDIT_WEIGHT: master toggle + modulation blend in [0,1]. 0.0 = OFF (default);
#   1.0 = full Thompson-Sampling value re-rank; 0<W<1 ramps from raw order to full.
#   The path is taken iff weight > 0.0 (a true predicate). NOTE: any weight > 0.0 turns
#   on BOTH the value re-rank AND the bounded θ_min admission bar (which arms the
#   fire-rate controller), AND the render-time `hints` ledger bump — a small weight is
#   NOT a "rank-only" mode; the bar still seeds at 0.0 (admit-all) and only drifts once
#   the controller sees turns.
MEMORY_BANDIT_WEIGHT: float = float(os.getenv('AGENT_CASCADE_MEMORY_BANDIT_WEIGHT', '0.0'))
# MEMORY_BANDIT_PRIOR_MASS: prior mass m₀ of the base-rate-centred informed prior
#   Beta(m₀·p̄ + s, m₀·(1−p̄) + f), s = min(reads, hints). Small m₀ = aggressive dormancy
#   exploration; large = conservative. p̄ is the learned base rate, so a never-read lesson's
#   posterior mean is p̄ (eligible) rather than 0.5 (which would mass-spam).
MEMORY_BANDIT_PRIOR_MASS: float = float(os.getenv('AGENT_CASCADE_MEMORY_BANDIT_PRIOR_MASS', '3.0'))
# MEMORY_BANDIT_TARGET_FIRE: outcome target — the fraction of processed memory-hint turns
#   that should render ≥1 lesson. The in-memory controller drifts θ_min to hold this; a
#   target, not a hand-tuned threshold. 0.10 = fire on ~10% of turns.
MEMORY_BANDIT_TARGET_FIRE: float = float(os.getenv('AGENT_CASCADE_MEMORY_BANDIT_TARGET_FIRE', '0.10'))
# MEMORY_BANDIT_GAIN: per-turn controller drift cap (η). Bounds how fast θ_min moves,
#   damping oscillation alongside the EWMA damping (EWMA_ALPHA reused for the fire EWMA).
MEMORY_BANDIT_GAIN: float = float(os.getenv('AGENT_CASCADE_MEMORY_BANDIT_GAIN', '0.02'))
# MEMORY_BANDIT_THETA_MAX: hard ceiling on the admission bar θ_min ∈ [0, θ_max]. Since θ_max
#   < 1 and every lesson's posterior mean is centred on p̄ > 0, mass-suppression is
#   structurally impossible: the bar can never reach 1, so a candidate set is never all
#   dropped by the bandit. 0.0 (the seed / safe state) = admit-all = rank-only identity.
MEMORY_BANDIT_THETA_MAX: float = float(os.getenv('AGENT_CASCADE_MEMORY_BANDIT_THETA_MAX', '0.6'))
# MEMORY_BANDIT_M_FLOOR: promote/demote multiplier band floor (mirrors SKILL_PRECISION_FLOOR).
#   The effective multiplier is clamped to [M_FLOOR, 1/M_FLOOR], centre-neutral about p̄. A
#   dedicated knob (memories have no precision-floor setting) avoids coupling memory tuning
#   to the skill's demote floor; default identical (0.35).
MEMORY_BANDIT_M_FLOOR: float = float(os.getenv('AGENT_CASCADE_MEMORY_BANDIT_M_FLOOR', '0.35'))
# ── Cross-session recall scoring (recency × importance × relevance, BUG_0428) ──
# Weights for the memory-hint candidate blend: score = w_rec·recency + w_imp·importance
# + w_rel·relevance (memory_hint/matcher.py). Relevance stays at 1.0 (base scale
# unchanged); importance (0.3) is the active default term; recency is OFF by default
# (0.0, opt-in) because a just-created lesson has mtime ≈ now → recency ≈ 1.0, which
# would lift weak matches above the gate's self-calibrating floor (a recall regression).
# Importance is 0 for a never-read lesson, so a fresh vault scores like pure cosine.
MEMORY_HINT_RECALL_WEIGHTS = {
    'recency': float(os.getenv('AGENT_CASCADE_MEMORY_HINT_RECALL_W_RECENCY', '0.0')),
    'importance': float(os.getenv('AGENT_CASCADE_MEMORY_HINT_RECALL_W_IMPORTANCE', '0.3')),
    'relevance': float(os.getenv('AGENT_CASCADE_MEMORY_HINT_RECALL_W_RELEVANCE', '1.0')),
}
# Recency normalization half-life (days): recency = 0.5 ** (age_days / half_life). A
# lesson modified within the half-life scores ≥0.5 recency; older decays geometrically.
MEMORY_HINT_RECENCY_HALF_LIFE_DAYS: float = float(
    os.getenv('AGENT_CASCADE_MEMORY_HINT_RECENCY_HALF_LIFE_DAYS', '14.0'))
# Importance normalization scale: importance = min(1.0, (reads + hints) / scale). A
# lesson read/hinted `scale`+ times reaches max importance (1.0).
MEMORY_HINT_IMPORTANCE_SCALE: int = int(os.getenv('AGENT_CASCADE_MEMORY_HINT_IMPORTANCE_SCALE', '5'))

# Same-turn, opportunistic hint delivery. ON by default, but the feature still stays off
# unless llm_cfg 'memory_hint_enabled' is set — this flag only selects inline vs deferred
# delivery mode, it is not the master on/off switch. When True AND memory_hint enabled, the
# submit at the Phase-3/4 boundary returns a completion handle and the post-Phase-4 peek
# attaches an already-computed hint to the SAME turn as a SYSTEM note. If the worker is not
# ready at the peek, the hint defers to the next turn (no block). NO wait budget: the peek
# is always non-blocking, so there is no delay knob to tune. Set
# AGENT_CASCADE_MEMORY_HINT_INLINE=0 for deferred-only delivery.
MEMORY_HINT_INLINE: bool = os.getenv('AGENT_CASCADE_MEMORY_HINT_INLINE', '1').lower() in ('1', 'true', 'yes')

# BUG_0416 Lever 1 (opt-in, default OFF): bounded micro-wait budget for the inline peek.
# When > 0, the post-Phase-4 peek waits at most this many ms (via h.ready.wait, OUTSIDE
# h.lock) for the worker to compute the hint before deciding claim-vs-abandon. This is the
# ONLY deliberate relaxation of the "never block the turn-critical path" invariant; it is
# bounded and never joins the worker thread. 0 = skip the wait entirely → byte-identical to
# the pre-BUG_0416 non-blocking peek. Recommend opt-in values of 50–100 ms.
try:
    MEMORY_HINT_INLINE_WAIT_MS: int = max(0, int(os.getenv('AGENT_CASCADE_MEMORY_HINT_INLINE_WAIT_MS', '0')))
except (TypeError, ValueError):
    MEMORY_HINT_INLINE_WAIT_MS: int = 0

# BUG_0416 Lever 2 (the real fix, default OFF): surface undrained tool warnings (memory
# hints) that were queued but never reached the model because the run's next/last turn had
# no tool result to drain them. When True, run-loop finalize drains instance._tool_warnings
# into a SYSTEM-role <system-notification> note on the persistent conversation (NEVER a
# user message — R1) so the next model call sees it. False → the method is never called →
# byte-identical to today. Set AGENT_CASCADE_MEMORY_HINT_SURFACE_ON_TEXT_TURN=1 to enable.
MEMORY_HINT_SURFACE_ON_TEXT_TURN: bool = os.getenv(
    'AGENT_CASCADE_MEMORY_HINT_SURFACE_ON_TEXT_TURN', '0').lower() in ('1', 'true', 'yes')

# Hard-reject similarity gate for propose_skill: a NEW skill (or an UPDATE) whose
# frontmatter text is MORE similar than this ratio to any existing registered skill
# is rejected before approval/registration. Strict `>` comparison — a score of exactly
# 0.95 PASSES (is not rejected); only scores strictly greater than 0.95 are rejected.
# Frontmatter fields only (name + description + triggers); the body is excluded for speed.
SKILL_DUP_SIM_THRESHOLD: float = float(os.getenv('AGENT_CASCADE_SKILL_DUP_SIM_THRESHOLD', '0.8'))
SKILL_CACHE_TTL_SECONDS: float = float(os.getenv('AGENT_CASCADE_SKILL_CACHE_TTL',
                                                 30.0))  # Cache TTL for mtime-based discovery cache

_SKILLS_DISABLED_RAW: str = os.getenv('AGENT_CASCADE_SKILLS_DISABLED', '')
SKILLS_DISABLED: List[str] = [s.strip().lower() for s in _SKILLS_DISABLED_RAW.split(',') if s.strip()
                             ] if _SKILLS_DISABLED_RAW else []

# ── Auto-skill generation settings ──
# NOTE (BUG_0677): this module constant is NOT the operative default. The auto-skill gate
# reads pool.settings.auto_skill_enabled (engine/auto_skill.py), whose effective value is
# ENABLED by default — config/pool_settings.json ships "auto_skill_enabled": true and the
# config handler defaults ui_cfg.get('auto_skill_enabled', True). This constant is only a
# last-resort getattr() fallback in that gate, so reflection runs ON in practice; the value
# is deliberately left False (not flipped) — see BUG_0677 item 4.
AUTO_SKILL_ENABLED: bool = False  # Low-precedence getattr fallback; pool setting (true) wins — see note
AUTO_SKILL_EXTRA_TURNS: int = int(
    os.getenv('AGENT_CASCADE_AUTO_SKILL_EXTRA_TURNS',
              12))  # BUG_0677: 25 -> 12 (observed reflection use ~5-15 turns; still a ceiling, env override intact). NOTE: this is the fallback/dataclass-default for PoolSettings.auto_skill_extra_turns (agent_instance.py:1270); config/pool_settings.json overrides it at runtime (auto_skill_extra_turns: 20), so lowering this constant alone does not move the live ceiling.
AUTO_SKILL_MIN_TURNS: int = int(os.getenv('AGENT_CASCADE_AUTO_SKILL_MIN_TURNS',
                                          20))  # Fire reflection when turns effectuated > N (strictly greater)
# Activity-clock wall-clock fallback rate:
# seconds of real time mapped to one "activity turn" when the durable turns counter is
# unavailable (global_activity_turns == 0). Only used as a bounded fallback; the primary
# clock is the persisted cumulative user-turn counter. A larger value ages skills SLOWER
# (more conservative — keeps them PROTECTED longer on a stuck clock).
SKILL_WALLCLOCK_SECONDS_PER_TURN: int = int(
    os.getenv('AGENT_CASCADE_SKILL_WALLCLOCK_SECONDS_PER_TURN', '3600'))  # 1h ~ 1 turn

# ── Skill invalidation (adaptive count-cap) ────────────────────────────────
# Defaults for the startup rebalance pass: raw = round(K × n_valuable); the
# evict threshold is clamped to [MIN_CAP, MAX_CAP]. n_valuable counts
# serve-candidates classified PROTECTED/USEFUL (value-driven, not touched-count).
SKILL_ACTIVE_TARGET_K: float = float(os.getenv('AGENT_CASCADE_SKILL_ACTIVE_TARGET_K', '1.0'))
SKILL_ACTIVE_MIN_CAP: int = int(os.getenv('AGENT_CASCADE_SKILL_ACTIVE_MIN_CAP', '20'))
SKILL_ACTIVE_MAX_CAP: int = int(os.getenv('AGENT_CASCADE_SKILL_ACTIVE_MAX_CAP', '200'))

# ── Task-aware skill cache (LRU working-set + prefetch-probation) ──────────
# When enabled, the active-skill pool is sized by a fixed target and managed by a
# single eviction order (expired probation → remaining probation → demand LRU),
# replacing the multiplier-driven sizing of rebalance_active_skills. Master switch
# skill_cache_active_enabled now defaults ON (full mode: machinery runs and, with
# commit on, mutates the pool). Opt out via the UI "Skill Cache" toggle or
# AGENT_CASCADE_SKILL_CACHE_ACTIVE_ENABLED=0 — then every cache method is a no-op.
# The numeric settings are clamped to [SKILL_ACTIVE_MIN_CAP, SKILL_ACTIVE_MAX_CAP]
# by the cache itself so a stray value can't grow the pool beyond the hard ceiling.
# Master switch for the task-aware skill cache. True (default) = machinery runs: the
# prefetch worker and eviction tick read and (when commit is on) write the pool.
# False = complete no-op: every cache method short-circuits before touching the pool.
# Defaults ON so the cache is live out of the box; opt out via the UI toggle or env var.
SKILL_CACHE_ACTIVE_ENABLED: bool = (
    os.getenv('AGENT_CASCADE_SKILL_CACHE_ACTIVE_ENABLED', '1').strip().lower() in ('1', 'true', 'yes', 'on'))
# Whether the skill cache ACTS on its decisions vs only logs them. Only consulted when
# skill_cache_active_enabled is ON (the methods short-circuit first). True (default) =
# full mode: computed admissions are applied and victims are retired. False = shadow:
# prefetch/evict compute and log their choices but never mutate the active pool.
SKILL_CACHE_COMMIT_ENABLED: bool = (
    os.getenv('AGENT_CASCADE_SKILL_CACHE_COMMIT_ENABLED', '1').strip().lower() in ('1', 'true', 'yes', 'on'))
# Desired steady-state size of the active-skill pool (skills). Operating band 50-80.
SKILL_CACHE_TARGET_SIZE: int = int(os.getenv('AGENT_CASCADE_SKILL_CACHE_TARGET_SIZE', '60'))
# Number of top-ranked inactive skills a root-task-boundary prefetch speculatively
# admits (as probation). Kept small (3) so speculative admission does not flood
# the active pool with >99% unconfirmed churn. 0 disables prefetch admission.
SKILL_CACHE_PREFETCH_TOP_K: int = int(os.getenv('AGENT_CASCADE_SKILL_CACHE_PREFETCH_TOP_K', '3'))
# Minimum keyword-match score required for speculative prefetch admission; 0.0 = off.
SKILL_CACHE_PREFETCH_MIN_SCORE: float = float(
    os.getenv('AGENT_CASCADE_SKILL_CACHE_PREFETCH_MIN_SCORE', str(SKILL_MATCH_THRESHOLD)))
# Skip speculative prefetch for skills hinted at least this many times with 0
# deliberate agent_selected_loads (known hint-noise candidates); 0 = off.
SKILL_CACHE_PREFETCH_SPAM_HINTS_MIN: int = int(
    os.getenv('AGENT_CASCADE_SKILL_CACHE_PREFETCH_SPAM_HINTS_MIN', '20'))
# How long (global activity-turns) a prefetched probation skill may idle before it
# becomes eligible to evict first. Bounds idle-prefetch churn; insensitive to hit-rate.
SKILL_CACHE_PROBATION_TTL_TURNS: int = int(os.getenv('AGENT_CASCADE_SKILL_CACHE_PROBATION_TTL_TURNS', '50'))
# Upper bound on evictions applied in a single cache_evict_tick, so one boundary
# cannot sweep the active set. Bounds churn, independent of how far over target it is.
SKILL_CACHE_MAX_EVICT_PER_TICK: int = int(os.getenv('AGENT_CASCADE_SKILL_CACHE_MAX_EVICT_PER_TICK', '10'))
# Slow idle safety tick (seconds). cache_evict_tick is otherwise reached only at a root task
# boundary, so a pool that stays idle never triggers eviction; this timer drains probation TTL /
# over-target active sets on long-idle pools too (plan §2.4). The tick self-gates on
# skill_cache_active_enabled, so it is a no-op call (zero behavior change) when the cache is off.
SKILL_CACHE_IDLE_TICK_SECONDS: int = int(os.getenv('AGENT_CASCADE_SKILL_CACHE_IDLE_TICK_SECONDS', str(6 * 3600)))

# ── Skill-scoring constants ──────────────────
# Every formula/gate constant in the skill scoring is a named setting here. Each default
# matches the hard-coded fallbacks read by pool/core.py and skills/manager.py
# (_SKILL_SCORE_DEFAULTS), so exposing them changes no behavior at defaults.
SKILL_SCORE_Q0: float = float(os.getenv('AGENT_CASCADE_SKILL_SCORE_Q0', '5.0'))  # neutral quality baseline (5.0)
SKILL_SCORE_KQ: int = int(os.getenv('AGENT_CASCADE_SKILL_SCORE_KQ', '5'))  # shrinkage prior strength
SKILL_SCORE_NHALF: float = float(os.getenv('AGENT_CASCADE_SKILL_SCORE_NHALF', '8'))  # usage saturation
SKILL_SCORE_GHALF: float = float(os.getenv('AGENT_CASCADE_SKILL_SCORE_GHALF', '20'))  # load-waste scale
SKILL_SCORE_RFLOOR: float = float(os.getenv('AGENT_CASCADE_SKILL_SCORE_RFLOOR', '0.5'))  # recency floor; must stay <1
SKILL_SCORE_TAU_TURNS: int = int(os.getenv('AGENT_CASCADE_SKILL_SCORE_TAU_TURNS', '200'))  # activity-recency decay
SKILL_SCORE_DQ: float = float(os.getenv('AGENT_CASCADE_SKILL_SCORE_DQ', '0.5'))  # quality margin / neutral-band width
SKILL_SCORE_NMIN: int = int(os.getenv('AGENT_CASCADE_SKILL_SCORE_NMIN', '5'))  # meaningful-use bar
SKILL_FAIR_WINDOW_TURNS: int = int(os.getenv('AGENT_CASCADE_SKILL_FAIR_WINDOW_TURNS', '50'))  # PROTECTED window
SKILL_MAX_EVICTIONS_PER_PASS: int = int(os.getenv('AGENT_CASCADE_SKILL_MAX_EVICTIONS_PER_PASS', '25'))  # max evictions per pass
# Minimum hint count with zero deliberate agent_selected_loads (past the fair window)
# before skill_classify marks a skill CLASS_USELESS; 0 disables the non-conversion rule.
SKILL_HINT_USELESS_MIN: int = int(os.getenv('AGENT_CASCADE_SKILL_HINT_USELESS_MIN', '25'))
# Days of zero loads and zero ratings before archive_cold_skills() may move a global skill
# into INACTIVE/ (reversible; metrics kept). 0 = off.
SKILL_ARCHIVE_COLD_DAYS: int = int(os.getenv('AGENT_CASCADE_SKILL_ARCHIVE_COLD_DAYS', '0'))
# Anchored outcome-to-rating mapping used by propose_skill when `outcome` is supplied
# without an explicit numeric `rating` (0-10 scale).
SKILL_OUTCOME_RATINGS: dict[str, float] = {
    'helped': 8.0,
    'redundant': 4.0,
    'stale': 3.0,
    'harmful': 1.0,
}

# Meta/process skills that must NEVER be evicted by the rebalance pass, even if their metrics
# would classify them BAD (BAD normally overrides the fair-window PROTECTED). This is a STRING
# setting (comma-separated names), NOT one of the clamped numeric SKILL_SCORE_SETTINGS above — it
# is normalized to the canonical lowercase comma-separated string via
# format_skill_always_protected() at load/ingress time (consumers re-parse it). The defaults
# are the process/orchestration skills the system itself depends on; a user can add/remove
# without code changes.
SKILL_ALWAYS_PROTECTED_DEFAULT: str = (
    'bug-tracker-entry-format,goal-first-minimal-change-planning,'
    'memory-vault-consolidation,orchestrator-workflow-auto,orchestrator-workflow-high,'
    'orchestrator-workflow-low,orchestrator-workflow-medium,orchestrator-workflow-ultra,'
    'project-memory-writing,self-augmentation,skill-creator')


def parse_skill_always_protected(value) -> frozenset:
    """Parse the ``skill_always_protected`` setting into a lowercase name set.

    Accepts a comma-separated string (or an already-parsed list/tuple/set). Empty and whitespace-only
    tokens are ignored; every surviving token is stripped + lowercased so matching against live skill
    names is case-insensitive on both sides. On ``None``/empty/unparseable input the DEFAULT
    protected set is returned, so a missing or blank config always protects the meta-skill set (safe).
    """
    _DEFAULT_SET = frozenset(t.strip().lower() for t in SKILL_ALWAYS_PROTECTED_DEFAULT.split(','))
    if value is None:
        raw = SKILL_ALWAYS_PROTECTED_DEFAULT
    elif isinstance(value, str):
        raw = value
        if raw.strip().lower().startswith(('frozenset(', 'set(')):
            # Legacy poisoned literal (e.g. "frozenset({'a','b'})") — tokenizing it would
            # mint junk "skills" and silently unprotect the meta-skills; the default set is
            # the only safe interpretation of a value that is no longer a name list.
            return _DEFAULT_SET
    elif isinstance(value, (list, tuple, set, frozenset)):
        # An incoming collection (UI may send a list) — normalize the same way; an empty
        # collection falls back to the default so it can never silently unprotect the meta-skills.
        # NOTE: frozenset is NOT a subclass of set, so it must be listed explicitly here.
        result = frozenset(str(v).strip().lower() for v in value if str(v).strip())
        return result or _DEFAULT_SET
    else:
        try:
            raw = str(value)
        except Exception:  # noqa: BLE001 — never let a bad setting break config load
            raw = SKILL_ALWAYS_PROTECTED_DEFAULT
    tokens = [t.strip().lower() for t in raw.split(',')]
    result = frozenset(t for t in tokens if t)
    return result or _DEFAULT_SET


def format_skill_always_protected(value) -> str:
    """Canonical persistable STRING form of ``skill_always_protected``.

    Parses via :func:`parse_skill_always_protected` and re-joins the sorted names
    comma-separated, so the value stored in ``llm_cfg`` (and persisted through
    pool_settings.json / api_endpoints.json) is always JSON-serializable. Consumers
    re-parse the string with ``parse_skill_always_protected`` (order- and
    case-insensitive), so the sorted canonical form is lossless.
    """
    return ','.join(sorted(parse_skill_always_protected(value)))


SKILL_REBALANCE_MIN_INTERVAL_SECONDS: float = float(os.getenv(
    'AGENT_CASCADE_SKILL_REBALANCE_MIN_INTERVAL', 300.0))  # Pool-level cooldown between run-end skill rebalance passes (BUG_0710)

# ── Single source of truth for the skill-scoring clamp ranges ─
# Each setting's (default, lo, hi, type) lives HERE exactly once. config_handlers.py,
# pool/config_persist.py, pool/core.py and api_server.py all derive their clamps from this
# table via clamp_skill_setting() instead of hardcoding min(max(lo, val), hi) in four places.
SKILL_SCORE_SETTINGS = {
    # BUG_0710 run-end rebalance cooldown (pool-level, read live at each run-end).
    'skill_rebalance_min_interval': {'default': SKILL_REBALANCE_MIN_INTERVAL_SECONDS, 'lo': 0.0, 'hi': 3600.0, 'type': float},
    'skill_score_q0':            {'default': SKILL_SCORE_Q0,             'lo': 0.0,  'hi': 10.0,  'type': float},
    'skill_score_kq':            {'default': SKILL_SCORE_KQ,             'lo': 0,    'hi': 20,    'type': int},
    'skill_score_nhalf':         {'default': SKILL_SCORE_NHALF,          'lo': 1.0,  'hi': 50.0,  'type': float},
    'skill_score_ghalf':         {'default': SKILL_SCORE_GHALF,          'lo': 1.0,  'hi': 100.0, 'type': float},
    # NOTE: the llm_cfg key is deliberately 'skill_score_rflood' (matches pool/core.py's read), but it
    # maps to the r_floor recency factor in the scoring formula — so its clamp must stay < 1.
    'skill_score_rflood':        {'default': SKILL_SCORE_RFLOOR,         'lo': 0.0,  'hi': 0.99,  'type': float},
    'skill_score_tau_turns':     {'default': SKILL_SCORE_TAU_TURNS,      'lo': 10,   'hi': 5000,  'type': int},
    'skill_score_dq':            {'default': SKILL_SCORE_DQ,             'lo': 0.1,  'hi': 3.0,   'type': float},
    'skill_score_nmin':          {'default': SKILL_SCORE_NMIN,           'lo': 1,    'hi': 20,    'type': int},
    'skill_fair_window_turns':   {'default': SKILL_FAIR_WINDOW_TURNS,    'lo': 0,    'hi': 1000,  'type': int},
    'skill_max_evictions_per_pass': {'default': SKILL_MAX_EVICTIONS_PER_PASS, 'lo': 0, 'hi': 1000, 'type': int},
}


def clamp_skill_setting(key: str, value):
    """Clamp one skill-scoring setting to its [lo, hi] range (single source of truth).

    Uses the SKILL_SCORE_SETTINGS table. Returns the typed clamped value (int for int settings,
    float for float settings); on an unparseable/None input it returns the setting's default (already
    within range). Raises KeyError if ``key`` is not in the table. This is the one place where a
    skill-scoring clamp is computed, so every call site (config handlers, persistence restore,
    pool/core.py reads, api_server preview) stays byte-identical. Callers that must *skip* an
    unparseable value (e.g. the persistence restore path) should cast the raw value themselves first.
    """
    spec = SKILL_SCORE_SETTINGS[key]
    cast = spec['type']
    try:
        val = cast(value)
    except (TypeError, ValueError):
        val = cast(spec['default'])
    return min(max(spec['lo'], val), spec['hi'])



AUTO_SKILL_PROMOTION_THRESHOLD: float = 0.3  # Self-match score threshold for auto-promotion
# Applies to NEW skills only: a newly-registered skill is moved straight from the pending
# staging dir into agents/global/skills/. Upgrade proposals (name == existing production skill)
# do NOT use this flag — they become live-serving candidates in agents/global/candidates/ and
# are promoted/discarded by the rating-based decision gate (evaluate_candidates).
AUTO_SKILL_AUTO_PROMOTE: bool = True  # Auto-promote validated NEW skills to agents/global/skills/
CANDIDATE_MIN_RATINGS: int = int(
    os.getenv('AGENT_CASCADE_CANDIDATE_MIN_RATINGS',
              5))  # Ratings a candidate must accumulate before the decision gate compares it with the incumbent
CANDIDATE_EVAL_INTERVAL_SECONDS: float = float(os.getenv(
    'AGENT_CASCADE_CANDIDATE_EVAL_INTERVAL', 30.0))  # Safety-net interval for the candidate evaluation timer
CANDIDATE_MAX_PENDING_DAYS: float = float(os.getenv(
    'AGENT_CASCADE_CANDIDATE_MAX_PENDING_DAYS', 14.0))  # A candidate still short of CANDIDATE_MIN_RATINGS after this
# many days is resolved by expiry policy instead of hanging forever; 0 disables the deadline.
# Policy for UNRATED (0-rating) candidates on expiry: 'promote' | 'discard'.
# Candidates with >=1 rating that trail the incumbent (avg_cand < avg_prod) are always discarded on expiry.
DEFAULT_CANDIDATE_EXPIRY_POLICY: str = 'promote'
CANDIDATE_EXPIRY_POLICY: str = os.getenv(
    'AGENT_CASCADE_CANDIDATE_EXPIRY_POLICY', DEFAULT_CANDIDATE_EXPIRY_POLICY).strip().lower()

# BUG_0711 (Option A′): when ON, the quality classification (`_classify_active`) and the
# candidate-promotion gate count DISTINCT RATERS (the lineage-rooted rater keys stamped at
# rating time by _record_rating) instead of the raw rating COUNT, so no single rater — e.g.
# one orchestrator repeatedly re-reflecting on the same skill through its child fan-out —
# can satisfy `n_min`/CANDIDATE_MIN_RATINGS on its own. Read at CALL time (never frozen at
# import), and it degrades byte-identically to the raw-count behavior when OFF or when an
# entry predates the stamping (no `raters` field). scoring.py is untouched: it still takes `n`.
SKILL_DISTINCT_RATER: bool = os.getenv(
    'AGENT_CASCADE_SKILL_DISTINCT_RATER', '0').strip().lower() in ('1', 'true', 'yes')

# ── Single source of truth for the candidate-promotion gate clamp ranges ─
# Mirrors the SKILL_SCORE_SETTINGS shape but governs the promotion GATE, not the scoring
# formula. Defaults are env-derived (so an env opt-in survives seeding, exactly like the
# skill_score_* family). candidate_expiry_policy is a STRING enum and therefore lives OUTSIDE
# this numeric table (normalized by normalize_candidate_expiry_policy below), mirroring how
# skill_always_protected is kept out of the numeric SKILL_SCORE_SETTINGS table.
CANDIDATE_GATE_SETTINGS = {
    # Ratings a candidate must accumulate before the gate compares it with the incumbent.
    # Floor 1: 0 would let an unrated candidate hit the compare gate on its first tick.
    'candidate_min_ratings':           {'default': CANDIDATE_MIN_RATINGS, 'lo': 1,    'hi': 20,    'type': int},
    # Safety-net timer period. Convergence relies on this interval MATCHING SKILL_CACHE_TTL_SECONDS
    # (both default 30s): manager.py:3497-3499 warns "do not lower the TTL below the interval" — the
    # design point is EQUALITY, not a one-sided interval >= TTL. The 30.0 floor guards the interval
    # from drifting below that convergence value; it is a hardcoded literal and does NOT track an
    # env-overridden SKILL_CACHE_TTL_SECONDS (AGENT_CASCADE_SKILL_CACHE_TTL), so raising the TTL via
    # env while leaving this floor at 30.0 breaks the equality — keep the two env vars aligned.
    'candidate_eval_interval_seconds': {'default': CANDIDATE_EVAL_INTERVAL_SECONDS, 'lo': 30.0, 'hi': 3600.0, 'type': float},
    # A candidate short of the bar after this many days is resolved by expiry policy.
    # 0 is a valid, documented "disable the deadline" value; ceiling one year.
    'candidate_max_pending_days':      {'default': CANDIDATE_MAX_PENDING_DAYS, 'lo': 0.0, 'hi': 365.0, 'type': float},
}

# Candidate expiry policy is a STRING enum — deliberately NOT in the numeric clamp table.
CANDIDATE_EXPIRY_POLICIES: frozenset = frozenset({'promote', 'discard'})


def clamp_candidate_setting(key: str, value):
    """Clamp one candidate-gate setting to its [lo, hi] range (single source of truth).

    Same contract as clamp_skill_setting: typed cast, return the default on an
    unparseable/None input, KeyError if key is not in the table. Used by config handlers
    and the config_persist restore path so a candidate gate value is clamped byte-identically
    everywhere."""
    spec = CANDIDATE_GATE_SETTINGS[key]
    cast = spec['type']
    try:
        val = cast(value)
    except (TypeError, ValueError):
        val = cast(spec['default'])
    return min(max(spec['lo'], val), spec['hi'])


def normalize_candidate_expiry_policy(value) -> str:
    """Normalize a candidate-expiry policy to 'promote' or 'discard'.

    Anything not in {'promote', 'discard'} (including None / blank) falls back to the literal
    'promote' code default, so a typo in a hand-built payload never silently changes behavior.
    The UI uses a <select> with exactly these two options; this is the defense-in-depth for
    config files and API bodies."""
    if isinstance(value, str) and value.strip().lower() in CANDIDATE_EXPIRY_POLICIES:
        return value.strip().lower()
    return DEFAULT_CANDIDATE_EXPIRY_POLICY
AUTO_SKILL_MAX_SIZE_KB: int = 16  # Maximum SKILL.md file size in KB (16384 bytes = 2^14, a clean power-of-two boundary)
MIN_SKILL_BODY_LENGTH: int = 100  # Minimum body char count for skill validation
MIN_DESCRIPTION_LENGTH: int = 20  # Minimum description length for skill validation
# Propose_skill's non-fatal unresolved-skill-reference scan (advisory only — it
# never blocks registration or candidate promotion).
SKILL_REF_SCAN_MODE: str = os.getenv('AGENT_CASCADE_SKILL_REF_SCAN_MODE', 'hybrid')  # hybrid | cue | typo | off
SKILL_REF_SUGGEST_CUTOFF: float = 0.6  # difflib similarity floor for "did you mean" suggestions
SKILL_REF_MAX_REPORT: int = 5  # Cap on unresolved references listed per response (+N more)


# ?? Non-PoolSettings configurable defaults (single source of truth) ??????????
# Runtime-state / pool_settings.json extra keys.
DEFAULT_AUTO_SECURITY: bool = True
DEFAULT_AFK_ENABLED: bool = False
DEFAULT_AFK_MESSAGE: str = ''
DEFAULT_ENABLE_APPROVAL_TIMEOUT: bool = True
DEFAULT_APPROVAL_TIMEOUT_SECONDS: int = 300
DEFAULT_ENABLE_ASYNC_SHELL_CONSOLE_WINDOW: bool = False
DEFAULT_ENABLE_ASYNC_SHELL_DURABLE_REGISTRY: bool = False
# Persisted UI/registry seed for the stack-swap toggle (the env-driven feature flag
# ENABLE_STACK_SWAP above defaults ON; the persisted setting's neutral seed is OFF).
DEFAULT_ENABLE_STACK_SWAP: bool = False
DEFAULT_STACK_RESTORE_ON_BOOT: bool = True

# llm_cfg-sourced keys (initial_llm_cfg + registry seeds).
DEFAULT_GREP_CHAR_LIMIT: int = 12000
DEFAULT_GREP_SPILLOVER: bool = True
DEFAULT_SHELL_CHAR_LIMIT: int = 8000
DEFAULT_CODE_CHAR_LIMIT: int = 8000
DEFAULT_LIST_DIR_CHAR_LIMIT: int = 8000

# Memory-hint llm_cfg defaults.
DEFAULT_MEMORY_HINT_ENABLED: bool = False
DEFAULT_MEMORY_HINT_THRESHOLD: float = 0.0
DEFAULT_MEMORY_HINT_MAX_ENTRIES: int = 3
DEFAULT_MEMORY_HINT_QUERY_CHARS: int = 2000
DEFAULT_MEMORY_HINT_SKILL_QUERY_CHARS: int = 1000
DEFAULT_MEMORY_HINT_COOLDOWN_SECONDS: int = 600
DEFAULT_MEMORY_HINT_SKILL_SUGGESTIONS: bool = True
DEFAULT_MEMORY_HINT_SKILL_THRESHOLD: float = 0.0
DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_ENABLED: bool = True
DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_THRESHOLD: int = 3
DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_GATE: bool = False
DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_BAND: float = 0.5

# Skill llm_cfg defaults (non-score-table).
DEFAULT_SKILL_AUTO_INVALIDATE_ENABLED: bool = True

# default_llm_cfg bootstrap defaults (api_server initial seed; env-overridable at boot).
DEFAULT_LLM_MODEL: str = 'gpt-4o'
DEFAULT_LLM_API_BASE: str = 'https://api.openai.com/v1'
DEFAULT_LLM_API_KEY: str = 'EMPTY'
# Neutral default_llm_cfg validation seeds (empty config).
DEFAULT_LLM_CONFIG_MODEL: str = ''
DEFAULT_LLM_CONFIG_API_BASE: str = ''
DEFAULT_LLM_CONFIG_API_KEY: str = ''
DEFAULT_TEMPERATURE: float = 0.7
DEFAULT_TOP_P: float = 1.0
DEFAULT_TOP_K: int = 40
DEFAULT_MIN_P: float = 0.0
DEFAULT_REPEAT_PENALTY: float = 1.1
DEFAULT_PRESENCE_PENALTY: float = 0.0
DEFAULT_FREQUENCY_PENALTY: float = 0.0
DEFAULT_LLM_MAX_TOKENS: int = 8192
DEFAULT_MAX_OUTPUT_TOKENS: int = 4096
DEFAULT_STOP_SEQUENCES: str = ''
DEFAULT_LLM_TIMEOUT: float = 120.0
DEFAULT_MODEL_TYPE: str = 'chat'
DEFAULT_LOG_API_POST: bool = False
DEFAULT_VISION_ENABLED: bool = True

# Session identity and collection/extra pool_settings.json key seeds.
DEFAULT_SESSION_NAME: str = 'Maine'
DEFAULT_COMPRESSION_FRACTION_PCT: float = round(COMPRESSION_DEFAULT_FRACTION_SEED * 100, 1)
DEFAULT_WORK_ACCESS_FOLDERS_RO: List[str] = []
DEFAULT_WORK_ACCESS_FOLDERS_RW: List[str] = []
DEFAULT_UNSET_ENDPOINT_ID: str = ''
DEFAULT_DISABLED_TOOLS: Dict[str, List[str]] = {}
DEFAULT_MEDIA_GEN: Dict[str, object] = {}
DEFAULT_AUTO_LOAD_SKILLS_SEED: Dict[str, List[str]] = {}
DEFAULT_DELEGATOR_WORKFLOW: Dict[str, bool] = {}
DEFAULT_CLI_AGENT_ENABLED: Dict[str, bool] = {}
DEFAULT_CLI_AGENT_IMAGES: Dict[str, str] = {}
DEFAULT_CLI_AGENT_MODELS: Dict[str, str] = {}
DEFAULT_MCP_SERVERS: Dict[str, dict] = {}

# Telegram bridge (standalone process) defaults.
TG_BRIDGE_ENABLED_DEFAULT: bool = False
TG_BOT_TOKEN_DEFAULT: str = ''
TG_ALLOWED_USERS_RAW_DEFAULT: str = ''
TG_AC_BASE_URL_DEFAULT: str = 'http://127.0.0.1:12345'
TG_TARGET_AGENT_DEFAULT: str = ''


@dataclass
class BridgeConfig:
    """Runtime configuration for the Telegram bridge process."""

    enabled: bool = TG_BRIDGE_ENABLED_DEFAULT
    bot_token: str = TG_BOT_TOKEN_DEFAULT
    allowed_users: List[int] = field(default_factory=list)
    ac_base_url: str = TG_AC_BASE_URL_DEFAULT
    target_agent: str = TG_TARGET_AGENT_DEFAULT
    poll_interval_sec: float = TG_POLL_INTERVAL_SEC
    task_timeout_sec: int = TG_TASK_TIMEOUT_SEC
    task_wait_ceiling_sec: float = TG_TASK_WAIT_CEILING_SEC
    # Outbound media (todo.md:102). bot.py reads the settings constants at call time;
    # these mirror them so the standalone bridge process resolves the same knobs from
    # its own env (plan ?11) and so a running config can be inspected/diffed as one
    # object. WARNING: there is no runtime reader today, and dataclass defaults are
    # frozen at import ? load_config() is the only env-accurate path. Do NOT wire these
    # into bot.py (it must keep reading settings so a runtime override takes effect).
    outbound_media: bool = TG_OUTBOUND_MEDIA
    media_detect_bare_paths: bool = TG_MEDIA_DETECT_BARE_PATHS
    media_max_photo_bytes: int = TG_MEDIA_MAX_PHOTO_BYTES
    media_max_other_bytes: int = TG_MEDIA_MAX_OTHER_BYTES
    media_allowed_roots: str = TG_MEDIA_ALLOWED_ROOTS
    media_send_video: bool = TG_MEDIA_SEND_VIDEO

    def is_allowed(self, user_id) -> bool:
        try:
            return int(user_id) in self.allowed_users
        except (TypeError, ValueError):
            return False


# ?? PoolSettings: configurable thresholds and timeouts for the agent pool ????
@dataclass
class PoolSettings:
    """Configurable thresholds and timeouts for the agent pool."""

    idle_timeout_seconds: float = AGENT_IDLE_TIMEOUT  # Auto-dismiss regular agents after this much inactivity
    system_agent_idle_timeout_seconds: float = SYSTEM_AGENT_IDLE_TIMEOUT  # Auto-dismiss Compressor/Security after this much inactivity
    # Idle-dismiss window for warm-reuse system agents (Security guard/advisor, warm Compressor/
    # reviewer) — their own long window so the cached prompt/KV prefix stays hot across a practical
    # gap, then an idle one is reaped instead of living forever. Units: seconds. Default from
    # WARM_AGENT_IDLE_TIMEOUT (3600s), deliberately longer than the two timeouts above. 0 = off.
    warm_agent_idle_timeout_seconds: float = WARM_AGENT_IDLE_TIMEOUT
    idle_check_interval: float = AGENT_IDLE_CHECK_INTERVAL  # Check every N seconds
    # Holder-side dead-man's-switch window. 0 disables the watchdog.
    holder_dms_window_s: float = HOLDER_DMS_WINDOW_S
    # Fallback DMS bound for a sync tool that declares no finite dms_bound(). The
    # dispatch boundary carries this as the marker bound so an unbounded marker never shields forever.
    holder_dms_max_bound_s: float = HOLDER_DMS_MAX_BOUND_S
    compression_force_threshold: float = COMPRESSION_FORCE_THRESHOLD  # Force compress at X% usage
    compression_warning_threshold: float = COMPRESSION_WARNING_THRESHOLD  # Warn at X% usage
    # User-configurable save band for COMPRESSION_KV_PRECHECKPOINT (pre-checkpoint warm KV). When
    # the pre-checkpoint toggle is ON, AC pre-saves L1ckp_<instance> once usage_pct exceeds THIS
    # percentage (independent of the warning/force thresholds). Default 90.0 == warning threshold.
    compression_kv_precheckpoint_threshold: float = COMPRESSION_KV_PRECHECKPOINT_THRESHOLD
    compression_proactive_threshold: float = DEFAULT_COMPRESSION_PROACTIVE_THRESHOLD  # Proactive compress at X% (post-tool, async drain)
    compression_min_usage_pct: float = COMPRESSION_MIN_USAGE_PCT  # Refuse agent-triggered compression below X% usage
    compression_context_reserve_tokens: int = DEFAULT_COMPRESSION_CONTEXT_RESERVE_TOKENS  # Tokens reserved for LLM overhead
    compression_timeout: float = COMPRESSION_TIMEOUT  # Max seconds for compression to complete
    compression_force_cooldown: float = DEFAULT_COMPRESSION_COOLDOWN_SECONDS  # Minimum seconds between forced compressions (prevent thrashing)
    compression_max_attempts: int = DEFAULT_COMPRESSION_MAX_ATTEMPTS  # Safety net max forced compressions (overridable via env var)
    compression_review_max_retries: int = COMPRESSION_REVIEW_MAX_RETRIES  # L2 consolidation review rounds on a LOSS verdict (0 = gate off)
    compression_consolidation_threshold: int = COMPRESSION_CONSOLIDATION_THRESHOLD  # L1 markers at which L2 consolidation fires (count branch)
    compression_count_trigger_enabled: bool = COMPRESSION_COUNT_TRIGGER_ENABLED  # Marker-count L2 trigger on/off (ON default; OFF = size-trigger-only)
    compression_marker_pile_min_tokens: int = COMPRESSION_MARKER_PILE_MIN_TOKENS  # Floor (tokens) for the marker-pile token budget used by the size trigger
    compression_size_trigger_enabled: bool = COMPRESSION_SIZE_TRIGGER_ENABLED  # Opt-in marker-pile token-budget L2 trigger (OFF = count-only)
    compression_warning_band_dedup: bool = COMPRESSION_WARNING_BAND_DEDUP  # Context-warning band dedup (OFF default = re-fire every turn; ON = once per band)
    compression_warning_band_size: int = COMPRESSION_WARNING_BAND_SIZE  # Escalation-band width (pct points) for the warning dedup (min 1; only when band dedup is ON)
    security_check_timeout: float = COMPRESSION_SECURITY_CHECK_TIMEOUT  # Max seconds for security advisor
    max_auto_rollbacks: int = AGENT_MAX_AUTO_ROLLBACKS  # Max loop recovery retries
    max_nesting_depth: int = AGENT_MAX_NESTING_DEPTH  # Max depth of nested agent calls (prevent infinite chains)
    max_workers: int = AGENT_MAX_WORKERS  # ThreadPoolExecutor workers for parallel agent execution
    auto_continue: bool = True  # Auto-continue on message truncation (respects user toggle)
    # Completion classifier at natural end (Recovery & Continuity toggle). When True, a
    # text-only/tool-call-free turn is judged by the shared decision model; 'incomplete'
    # feeds the existing generic auto-continue retry path. Fail-open: no verdict = no change.
    # Default OFF: this is the single source of truth for the toggle's default.
    completion_classifier_enabled: bool = False

    # SLEEPING state settings (for async tools)
    # DEPRECATED: sleeping_timeout is no longer used; agents stay SLEEPING until woken by messages or completed.
    sleeping_timeout: float = AGENT_SLEEPING_TIMEOUT  # Max seconds to wait for background tools before timeout
    sleeping_wakeup_interval: float = AGENT_SLEEPING_WAKEUP_INTERVAL  # Wakeup log interval while SLEEPING

    # Agent execution settings
    max_turns: int = DEFAULT_MAX_TURNS  # Default turn limit per agent execution
    # Soft turn limit: allow the run to continue past max_turns (with periodic wrap-up
    # warnings) up to settings.SOFT_TURN_LIMIT_ABSOLUTE_MAX. Default OFF = hard stop.
    soft_turn_limit: bool = SOFT_TURN_LIMIT
    # Trust-boundary wrapper (OWASP LLM01): when True, tool output from the
    # _UNTRUSTED_TOOLS allowlist is wrapped in <untrusted> delimiters and a standing
    # trust-boundary line is injected into conv[0]. Default OFF. The env var
    # AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT overrides this (env wins if set) for
    # deployments that don't use the WebUI. Runtime read/writer: engine/turn_setup.py.
    untrusted_tool_output_wrapper: bool = False
    # Cost/token-budget Slice 2: pool-default token budget (generated tokens), a
    # SECOND budget alongside the turn limit. 0 = disabled (default OFF) so the
    # turns path stays byte-identical. Per-instance token_budget (call_agent) takes
    # precedence; this is the fallback for instances that carry no per-instance value.
    token_budget: int = DEFAULT_TOKEN_BUDGET
    auto_rollback_on_loop: bool = True  # Auto-rollback on detected loops (loop recovery toggle)

    # Two-tier loop detection (2026-08 redesign).
    # DEPRECATED (kill switch only): legacy flag that can still DISABLE the fuzzy
    # (Tier 2) tier but cannot enable it on its own. Tier-2 enablement is
    # settings.loop_fuzzy_warning_enabled AND tool_loop_detection_enabled,
    # evaluated in _pre_llm_checks. Removed in a later cleanup release.
    tool_loop_detection_enabled: bool = TOOL_LOOP_DETECTION_ENABLED  # Legacy kill switch for the fuzzy tier
    tool_loop_sim_threshold: float = TOOL_LOOP_SIM_THRESHOLD  # Tier 2 (fuzzy) similarity floor for near-duplicate cores (default from TOOL_LOOP_SIM_THRESHOLD, 0.95)
    # Loop-recovery toggles (persisted; consumed via getattr in engine/llm_call.py).
    loop_exact_rollback_enabled: bool = LOOP_EXACT_ROLLBACK_ENABLED  # Roll back on an exact (Tier 1) loop
    loop_fuzzy_warning_enabled: bool = LOOP_FUZZY_WARNING_ENABLED  # Warn on a fuzzy (Tier 2) loop
    tool_loop_fuzzy_rollback_enabled: bool = TOOL_LOOP_FUZZY_ROLLBACK_ENABLED  # Roll back on a fuzzy tool loop

    # Inner-loop detection toggle (enabled by default for loop prevention)
    inner_loop_detect_enabled: bool = True  # Enable in-message loop detection during streaming
    loop_min_chars: int = 4000  # Min chars before activating heavy checks
    loop_max_chars: int = 60960  # Hard char limit — force-trigger detection if exceeded (~12K tokens)

    # Per-mode toggles for inner-loop detector (individual detection modes)
    loop_char_run_enabled: bool = True  # Character run detection
    loop_char_run_limit: int = 129  # Character run limit (consecutive identical chars)

    # Max chars guard toggle — controls the hard character limit detection guard.
    loop_max_chars_enabled: bool = True  # Enable max chars hard limit guard

    # Two-phase semantic loop detection toggles (replaces scoring-based modes)
    loop_two_phase_enabled: bool = True  # Enable two-phase semantic loop detection
    loop_suspicion_threshold: int = 7  # N-gram occurrence count to trigger suspicion [5-15]
    loop_confirm_required: int = 5  # Exact matches required for confirmation [2-6]
    loop_cooldown_feeds: int = 50  # Feeds to suppress after failed confirmation [10-200]

    # Retry policy settings (Phase 6 — exposed via UI/Config with validation)
    retry_max_attempts: int = 3  # Total outer retry attempts [1, 6]
    endpoint_max_retries: int = 1  # Per-endpoint retries before failover [0, 2]
    retry_base_delay: float = 1.0  # Initial backoff delay in seconds [≥0.1]
    retry_max_delay: float = 8.0  # Maximum backoff cap in seconds [≥1.0]

    # Slot pool queueing (dead-man's switch)
    # This is the ACTIVITY WINDOW, not a throughput cap: it is reset every time the slot
    # holder shows a sign of life (new turn or LLM output), so a healthy long-running
    # holder never kills its waiters. It only fires on genuine silence, and carries the
    # holder's name + quiet duration so the failure is diagnosable. The hard ceiling
    # (6 × this value) is DERIVED at acquire time in pool/slots.py::_queue_limits — never
    # a second knob. Read live at acquire time; not cached at import.
    slot_queue_timeout_seconds: int = 300  # Activity window in seconds [30, 7200]

    # Code interpreter settings (Feature: CI session sharing)
    ci_execution_timeout: int = CI_EXECUTION_TIMEOUT  # Per-call code execution timeout (seconds)
    ci_watchdog_timeout: int = CI_WATCHDOG_TIMEOUT  # Kernel inactivity watchdog timeout (seconds)
    ci_stale_container_ttl: int = CI_STALE_CONTAINER_TTL  # Stale container cleanup TTL (seconds)

    # External CLI coding-agent (call_cli_agent) settings
    cli_agent_timeout: int = CLI_AGENT_TIMEOUT  # Hard wall-clock cap per one-shot external-CLI run (seconds)
    max_cli_agent_children: int = MAX_CLI_AGENT_CHILDREN  # Concurrent one-shot external-CLI containers cap
    cli_agent_enabled: dict = field(default_factory=dict)  # {harness: bool}; empty == every harness OFF
    cli_agent_images: dict = field(default_factory=dict)  # {harness: image:tag}; empty -> runner fallback chain
    cli_agent_models: dict = field(default_factory=dict)  # {harness: model}; empty -> CLI's own default model
    cli_agent_paths_ro: bool = CLI_AGENT_PATHS_RO_DEFAULT  # Mount inherited extra-paths read-only (0/False = off)
    cli_agent_agy_auth_volume: str = CLI_AGENT_AGY_AUTH_VOLUME  # Docker volume holding agy's OAuth store ('' / '0' = off)
    cli_agent_rate_limit_seconds: float = CLI_AGENT_RATE_LIMIT_SECONDS  # Min spacing between run starts per harness (0 = off)

    # Tail sync check
    tail_sync_check_enabled: bool = True  # Enable lightweight tail-length checks after writes

    # Cache pool settings (Feature: USE_CACHED_ENTRY_N)
    cache_pool_enabled: bool = CACHE_POOL_ENABLED  # Toggle on/off (default: disabled)
    cache_pool_size: int = CACHE_POOL_SIZE  # Rolling buffer entries per instance
    cache_threshold_chars: int = CACHE_THRESHOLD_CHARS  # Min chars for output & granular arg caching

    # Skills system settings
    default_load_skill_mode: str = DEFAULT_LOAD_SKILL_MODE  # "AUTO" (default) or "NONE" — controls whether skills auto-load on call_agent
    auto_skill_enabled: bool = False  # Controls whether auto-skill generation/proposal is allowed

    # Telegram bridge (Phase 3): when True, AC runs the bridge in-process as a daemon
    # thread via agent_pool.telegram_supervisor. Default OFF; persisted to pool_settings.json.
    telegram_bridge_enabled: bool = False

    # User-message log (t154): append every message pushed to the UI's Agent Messages tab
    # to an instance-isolated JSONL file (agent_cascade/user_message_log.py). Default ON.
    user_message_log_enabled: bool = True
    auto_skill_min_turns: int = AUTO_SKILL_MIN_TURNS  # Min turns effectuated before a natural finish triggers auto-skill reflection (strictly-greater gate)
    auto_skill_extra_turns: int = AUTO_SKILL_EXTRA_TURNS  # Fresh turn budget granted at in-loop trigger time for reflection
    # Skill-hint Thompson-Sampling bandit: master toggle + blend weight [0,1]. 0.0 = OFF
    # (default, byte-identical precision path); >0 enables the rank-only bandit re-rank LIVE via
    # config_handlers.apply_skill_bandit_weight (patches memory_hint.manager.SKILL_BANDIT_WEIGHT).
    skill_bandit_weight: float = SKILL_BANDIT_WEIGHT
    # AUTO Skill Helper sub-mode (only applies when default_load_skill_mode == "AUTO"):
    #   "basic"    — keyword-only matching via resolve_load_skill() (existing behavior)
    #   "advanced" — invokes the Skill Advisor (Security agent) for semantic matching + validation
    #   "none"     — disables system-injected auto-matched skills (no Basic match, no Advanced
    #                advisor); Self-Augmentation and caller-explicit load_skill lists still apply
    auto_skill_mode: str = DEFAULT_AUTO_SKILL_MODE  # "basic" (default), "advanced", or "none"
    # Skill selector mode — strategy backing SkillManager.match_skills auto-matching:
    #   "keyword" (default) — existing keyword matcher only (today's behavior)
    #   "api"             — decision-model endpoint picks the best skill, degrading to keyword on failure
    skill_selector_mode: str = SKILL_SELECTOR_MODE_KEYWORD  # "keyword" (default) or "api"

    # Agent budgeting settings
    enable_agent_budgeting: bool = False  # Enable max_turns propagation/budgeting for agent calls

    # Effort preset: coarse dial bounding per-call turns, nested depth, and the
    # budgeting gate (low/med/high force budgeting off at read time; ultra honors the
    # toggle above). 'ultra' imposes no notch cap. See settings.EFFORT_* tables.
    effort_level: str = EFFORT_LEVEL_DEFAULT

    # Auto effort mode: when enabled, a fresh call_agent child's effort notch is estimated
    # per dispatch (see effort_estimator) instead of inheriting effort_level. Default OFF —
    # with it off effort_level_override is never set and behavior is byte-identical. The
    # manual effort_level above is a CEILING on the auto notch when the ceiling flag is on.
    auto_effort_enabled: bool = AUTO_EFFORT_ENABLED
    # 'classifier' (bounded decision-model call, heuristic fallback) or 'heuristic' (zero-cost).
    auto_effort_estimator: str = AUTO_EFFORT_ESTIMATOR

    # Tiered model routing (FrugalGPT-style cascade, BUG_0503). Master toggle default OFF →
    # llm_router.decide() always returns 'strong' and behavior is byte-identical to today.
    # Weak tier only engages when this is True AND (weak_model or weak_endpoint_id) is set.
    tiered_routing_enabled: bool = False
    # Model NAME for the cheap tier (same-endpoint swap via merged_cfg['model']); non-empty
    # weak_model is the model-level on-switch with tiered_routing_enabled. Ignored for a tier
    # that has an endpoint_id (that endpoint carries its own model).
    weak_model: str = ''
    # Model NAME for the strong tier (same-endpoint swap). Empty → no override, the serving
    # endpoint's configured model is used unchanged.
    strong_model: str = ''
    # Endpoint UUID for the cheap tier (different-endpoint routing, e.g. local llama.cpp weak
    # / cloud strong). Prepended to the fallback chain by call_with_fallback; takes precedence
    # over weak_model for that tier. None → weak_model path (same endpoint).
    weak_endpoint_id: Optional[str] = None
    # Endpoint UUID for the strong tier (see weak_endpoint_id). None → strong_model path.
    strong_endpoint_id: Optional[str] = None
    # Turn-difficulty score (0..1) cut-off: weak iff score < this. Conservative default 0.55
    # routes only clearly-easy turns weak; live-tunable via update_settings.
    tier_threshold: float = 0.55
    # Per-agent-class difficulty weight table, comma-separated 'Class:weight' (weight 0..1),
    # e.g. 'Compressor:0.2,Coder:0.65,Security:0.8'. Unknown class defaults to 0.5.
    tier_class_weights: str = ''

    # Master dispatch-mode switch: when False, every call_agent takes the SYNC path
    # regardless of slot-collision analysis (tool_dispatcher.py:397).
    allow_parallel_agents: bool = True

    # MCP tool-unload toggle (web UI "Unload Unused MCP After Compression"). When True, on every L1
    # summarize the compression module marks still-loaded MCP tools for unload and unloads only
    # those still marked at the next summarize (a dispatch unmarks; tools named in the summary
    # are exempt while named; compression/core.py: _maybe_unload_unused_mcp_tools). Default is
    # seeded from the AGENT_CASCADE_UNLOAD_UNUSED_TOOLS_POST_COMPRESSION env var (False when
    # unset), so documented env opt-in still works in pool-backed runs; a UI change overrides it
    # live and persists. The consumer reads pool.settings live so this applies without a restart.
    unload_unused_tools_post_compression: bool = UNLOAD_UNUSED_TOOLS_POST_COMPRESSION

    # BUG_0631 self-compression toggle (web UI "Self-Compression (same-agent, prefix-cache)").
    # When True AND the compression call carries a live engine (in-loop forced/fallback paths), L1
    # may summarize the discard window on the SAME instance (prefix-cache hit) instead of spawning a
    # separate Compressor (compression/self_compressor.py). Default is seeded from the
    # AGENT_CASCADE_SELF_COMPRESSION_ENABLED env var (False when unset) so documented env opt-in
    # works in pool-backed runs; a UI change overrides it live and persists. The consumer reads
    # pool.settings live (compression/core.py: _self_compression_enabled) so it applies without a
    # restart. When False — or when engine is None — the feature is fully inert and the existing
    # invoke_compression_agent path runs byte-for-byte.
    self_compression_enabled: bool = SELF_COMPRESSION_ENABLED

    # BUG_0631 companion — warm-prefix KV checkpoint (off by default). When True, AC saves a
    # dedicated ``L1ckp_<instance>`` checkpoint at the compression warning threshold and restores
    # it before the same-agent self-compression turn so the prefix cache hits the warm prefix.
    # Default seeded from AGENT_CASCADE_COMPRESSION_KV_PRECHECKPOINT (False when unset); a UI
    # change overrides it live and persists. Consumers read pool.settings live
    # (engine/compression_exec.py: _get_pool_setting). When False, no save/restore at all.
    # The L1ckp_ label does NOT match _cleanup_old_states' <instance>_ pattern and AC does no
    # cleanup here — the autoloader's eviction reaps old checkpoints; the file is kept for reuse.
    compression_kv_precheckpoint: bool = COMPRESSION_KV_PRECHECKPOINT

    # AUTOMATIC system-agent checkpoint toggle ONLY — NOT a global KV master switch.
    # Gates the engine's automatic slot-yield/sleep checkpoint saves & restores
    # (core.py kv_save_effectively_enabled). The manual Web UI / Telegram Save/Load
    # buttons do NOT read this: they gate on per-endpoint capability
    # (is_state_save_capable, state_ops.py) and work with this toggle off.
    # When False, automatic checkpoint save/restore is skipped (autoloader only).
    # Default-off: the engine's pressure planner handles state retention (demote-to-host);
    # users opt in explicitly via the Web UI / Telegram setting, and shell_cmd 'safe'
    # forces it on for its window via the _safe_mode_kv override.
    state_kv_save_enabled: bool = False

    # KV state-save gates: minimum seconds between successful saves per instance
    # (0 disables) and minimum context tokens worth persisting (0 disables;
    # unknown context — _last_actual_token_count <= 0 — always saves).
    state_save_cooldown_s: float = STATE_SAVE_COOLDOWN_S
    state_save_min_context_tokens: int = STATE_SAVE_MIN_CONTEXT_TOKENS

    # shell_cmd AUTO low-RAM guard floors (see state_ops.ram_vram_pressure + shell_cmd hook):
    # below the RAM floor AUTO forces safe mode; VRAM is advisory-only. Explicit 'sync'/'safe' win.
    safe_mode_auto_ram_floor_mb: int = SAFE_MODE_AUTO_RAM_FLOOR_MB   # HARD — force safe mode
    safe_mode_auto_vram_floor_mb: int = SAFE_MODE_AUTO_VRAM_FLOOR_MB  # ADVISORY — warn only

    # shell_cmd auto-async threshold (seconds): when execution_mode is omitted/'auto' and a
    # command's timeout exceeds this value, shell_cmd backgrounds it to async. 0 disables
    # auto-async entirely — long jobs then run blocking sync unless the caller explicitly
    # passes execution_mode='async'. Explicit execution_mode (sync/async/safe) always wins.
    # Read live by tools/custom/shell_cmd.py::_resolve_auto_async_threshold (BUG_0723).
    auto_async_timeout_threshold: int = AUTO_ASYNC_TIMEOUT_THRESHOLD

    # Streaming timeout settings (layered defense against stuck streams)
    stream_max_silence_seconds: float = STREAM_MAX_SILENCE_SECONDS  # Max seconds between chunks before considering stream stalled
    stream_max_total_seconds: float = STREAM_MAX_TOTAL_SECONDS  # Max total duration of a streaming response

    # Dismiss thread join timeout (seconds to wait for agent thread to stop cooperatively)
    dismiss_thread_join_timeout: float = DISMISS_THREAD_JOIN_TIMEOUT

    # Image caption mode — controls when images are auto-captioned before an LLM call.
    #   "auto"   (default) — skip captioning when the instance's active endpoint is already
    #                        vision-capable; otherwise full-caption all uncaptioned images
    #                        before running a text-only endpoint.
    #   "always" — always caption every new (uncaptioned) image, regardless of endpoint.
    #   "off"    — never caption; images stay uncaptioned (text-only endpoints strip them).
    # Invalid/unknown values are normalized to "auto" at read time.
    image_caption_mode: str = 'auto'

    # SQLite FTS5 log + knowledge index (log_index/). When False (default) no index
    # is built or queried — zero overhead. When True, read_logs' search mode and
    # /api/logs/search build the index incrementally on first use and query it.
    # Disabled by default; set enable_log_index to true in pool_settings.json to
    # opt in.
    enable_log_index: bool = False

    # Dead-file prune for log_index.db (BUG_0470): when True (default), drop index
    # rows whose source .jsonl / knowledge file no longer exists on disk and reset
    # their incremental cursor so a reappearing file re-scans from scratch. On-disk
    # logs stay fully searchable (near-zero fidelity loss).
    log_index_prune_dead_files: bool = True

    # DB size cap for log_index.db in MB (BUG_0470). 0 (default) = disabled. When
    # > 0, evict oldest-by-timestamp log_entries (bounded per pass) and fold the
    # WAL so freed rows and the -wal side-car are reclaimed. This bounds growth
    # but is not a hard cap — the main DB's free pages only return to the OS via
    # an offline VACUUM (separate follow-up). Opt-in only.
    log_index_max_db_mb: int = 0

    # When True, edit_file's tool-XML tag guard (_FORBIDDEN_FRAGMENTS) is bypassed,
    # allowing edits whose content legitimately mentions tool-call tag fragments
    # (e.g. documentation about the guard itself, bug reports quoting tag text).
    # Disabled by default; set allow_tool_xml_in_edits to true in pool_settings.json
    # to opt in.
    allow_tool_xml_in_edits: bool = False

    def to_dict(self) -> dict:
        """Serialize settings to a JSON-safe dictionary.

        Excludes sleeping_timeout (deprecated since 2026-08, agents stay SLEEPING until woken).
        """
        from dataclasses import asdict
        result = asdict(self)
        # sleeping_timeout is a handler-only key (settings_registry._HANDLER_ONLY_KEYS):
        # kept in the dataclass so handler coverage stays bidirectional, but excluded
        # from persisted output here.
        result.pop('sleeping_timeout', None)
        return result

    @classmethod
    def from_dict(cls, data: dict) -> 'PoolSettings':
        """Deserialize settings from a dictionary.

        Gracefully handles missing keys (uses defaults) and unknown keys (ignores).
        Uses dataclass __init__ with filtered kwargs for type safety.
        """
        try:
            # Filter to only known fields, let dataclass defaults fill gaps
            instance = cls()
            kwargs = {k: v for k, v in data.items() if hasattr(instance, k)}
            return cls(**kwargs)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Invalid pool_settings.json: {e}") from e
