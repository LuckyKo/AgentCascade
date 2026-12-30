"""Module-level pure/near-pure helper functions for the execution engine.

Moved VERBATIM from ``agent_cascade/execution_engine.py`` (Phase 1 of the
module-split refactor). These are free functions / a small enum that were at
module scope in the original file; they keep their names and bodies unchanged.
"""

from __future__ import annotations

import datetime
import json
import os
import re
from enum import Enum, auto
from pathlib import Path
from typing import Any, List, Optional

from agent_cascade import get_version
from agent_cascade.engine.system_prompt import (SECTION_ACTIVE_SKILLS, SESSION_METADATA_TRAILER,
                                                upsert_section)
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message
from agent_cascade.log import logger
from agent_cascade.prompts.dna import (available_agent_types_label, available_agents_header,
                                       available_deferred_core_header,
                                       available_mcp_servers_header, arg_caching_pool_text,
                                       no_agents_available)
from agent_cascade.shared_init import STABLE_SYSTEM_PROMPT_CLASSES
from agent_cascade.utils.utils import estimate_functions_tokens, msg_field, msg_set

# ── Constants (shared engine constants; true home is this module) ──────────────
# These were module-level in the original execution_engine.py. They are used by
# the helper functions below (_normalize_thinking_blocks, _is_incomplete_state),
# so their natural home is here. core.py re-imports them from this module (core
# already imports helpers, so no circular import is introduced).
MAX_TEXT_LENGTH_FOR_REGEX = 1_000_000  # Threshold to skip expensive regex ops

# ── Skill runtime-injection header (shared constant, D3) ──────────────────────
# The runtime ``load_skill`` tool injects a skill as a USER message whose content
# STARTS with this header followed by the exact skill name on the first line. It is
# the single source of truth for that header so the injector (tools/custom/
# load_skill.py) and the re-deriver below (rederive_loaded_skill_names) cannot drift
# apart. Keep it byte-identical to the header rendered by LoadSkill.call().
_SKILL_MSG_PREFIX = '## Loaded Skill: '


def _preferred_endpoint_id_for(instance) -> Optional[str]:
    """Read-only preferred endpoint id from the last ``llm_router.decide`` call.

    Returns the ``instance._preferred_endpoint_id`` memo written at the decide site
    (``llm_call.py``) — the exact ``tier.endpoint_id`` passed to
    ``call_with_fallback``. Re-deriving it from settings + ``routed_tier`` would
    diverge in score-strong / vision / token-fit / disabled branches, so never
    re-derive and never call ``decide`` here (it can arm sticky state). None when
    the memo is unset.
    """
    return getattr(instance, '_preferred_endpoint_id', None) or None


def _endpoint_cfg_label(cfg: dict) -> str:
    return (f"{cfg.get('model', 'unknown')}@"
            f"{cfg.get('api_base') or cfg.get('model_server', 'unknown')}")


def _inner_loop_endpoint_head(router, agent_type: str, inst_name: str,
                              preferred_endpoint_id: Optional[str] = None) -> Optional[str]:
    """Label the head of the instance's current endpoint chain as ``model@api_base``.

    Moves no cursor and commits no endpoint state (the router briefly takes its internal
    lock and may update its own log-dedup set), so calling this BEFORE
    ``advance_instance_endpoint`` yields the endpoint that just produced the loop, and
    calling it AFTER yields the one now selected for the next retry. Returns None on any
    failure (empty or unresolvable chain config, router without the method) so the caller
    can fall back to generic notice text — a surfacing helper must never break an LLM retry.

    BUG_0698 (BUG_0664-F2): generalization of compression's ``_compressor_endpoint_head``,
    parametrized by ``agent_type`` because the inner loop advances the AGENT's own cursor
    (resolved from ``instance.agent_class``), not a helper's state key. Hoisted from
    ``run_loop.py`` (BUG_0741 polish) so ``llm_call.py`` can reuse it without a
    mixin-to-mixin import; ``run_loop`` re-imports it from here.

    BUG_0743 residual: when ``preferred_endpoint_id`` is set and the instance cursor is
    0, ``call_with_fallback`` prepends that endpoint over the rotated chain, so the
    preferred endpoint's ``model@api_base`` is the head actually used. Mirror the gate
    in ``router.py``: cursor > 0 (prepend suppressed) or no preferred id → rotated
    chain head as before (default-off byte-identical).
    """
    try:
        if (preferred_endpoint_id and hasattr(router, '_lock')
                and hasattr(router, '_instance_endpoint_position')):
            with router._lock:
                _cursor = router._instance_endpoint_position.get(inst_name, 0)
            if _cursor <= 0:
                _pe_cfg = None
                _resolved_by_helper = False
                if hasattr(router, 'get_preferred_endpoint_cfg'):
                    _cand = router.get_preferred_endpoint_cfg(preferred_endpoint_id)
                    # Real router returns dict or None; a bare MagicMock returns a
                    # MagicMock, so fall back to get_endpoint in that case.
                    if isinstance(_cand, dict) or _cand is None:
                        _pe_cfg = _cand
                        _resolved_by_helper = True
                if not _resolved_by_helper:
                    _pe = router.get_endpoint(preferred_endpoint_id)
                    if _pe is not None and getattr(_pe, 'enabled', True):
                        _pe_cfg = _pe.to_llm_cfg()
                if _pe_cfg is not None:
                    return _endpoint_cfg_label(_pe_cfg)
                # Unknown or ineligible id -> router.py falls back to the
                # resolved chain unchanged.
        return _endpoint_cfg_label(
            router.get_endpoint_chain(agent_type, instance_name=inst_name)[0])
    except Exception as _head_exc:  # noqa: BLE001 — notice-only helper, never raise
        logger.debug(
            f"[INNER_LOOP] endpoint-chain head unresolved for '{inst_name}': {_head_exc}")
        return None


def rederive_loaded_skill_names(messages) -> List[str]:
    """Return the deduped, order-preserved names of skills already injected as USER messages.

    Matches USER-role messages whose content STARTS with the runtime-injection header
    ``'## Loaded Skill: <name>'`` (see load_skill.py). Only such messages are produced by
    the runtime load_skill tool; init-time skills live in the SYSTEM '## Active Skills'
    block and are intentionally excluded. The exact name is taken from the first line, so
    a skill ``a`` never matches a skill ``ab`` (no startswith prefix collision).

    Empty/None-safe: returns ``[]`` when nothing matches. Pure read — no mutation, no locks.
    """
    names = []
    for msg in messages or []:
        role = getattr(msg, 'role', None)
        content = getattr(msg, 'content', None)
        if role != USER or not isinstance(content, str):
            continue
        if content.startswith(_SKILL_MSG_PREFIX):
            name = content.split('\n', 1)[0][len(_SKILL_MSG_PREFIX):].strip()
            if name:
                names.append(name)
    return list(dict.fromkeys(names))


def _merge_loaded_skill_names(messages, resolved_names) -> Optional[List[str]]:
    """Merge prior (conversation-derived) skill names with this run's resolved skills.

    This is the chokepoint-A merge used by ``engine/core.py`` when an instance is (re)built —
    it recovers any runtime-injected skills already present in the restored conversation so a
    restore / external-load boundary does not drop them from ``_loaded_skill_names``. A
    brand-new instance has no such messages → prior == [] → returns exactly ``resolved_names``
    (or None when nothing resolved), byte-identical to the pre-fix behavior.

    Pure: reads only; order-preserving dedup via ``dict.fromkeys``.
    """
    prior = rederive_loaded_skill_names(messages)
    resolved = list(resolved_names) if resolved_names else []
    return list(dict.fromkeys(prior + resolved)) or None


# ── SleepAction Enum (Phase 3.1)
# ───────────────────────────────────────────────
class SleepAction(Enum):
    """Actions returned by _handle_sleeping_state() to control the main loop."""
    CONTINUE_LOOP = auto()  # Re-enter while loop (with possible yield)
    BREAK_LOOP = auto()  # Transitioned to COMPLETING/TERMINATED, exit while loop


# Fraction of the deferred (MCP) set that, once exceeded by an instance's discovered tail,
# is worth a warning (0.5 = half). The deferred-tool token win erodes as more deferred
# tools are unlocked; off-state: an empty deferred set skips the check entirely.
_MCP_DISCOVERY_WARN_FRACTION = 0.5


def order_offered_tool_names(func_map: dict, disabled: set, instance=None, *,
                             deferred_core=frozenset()) -> list:
    """Order the tool NAMES this agent should be offered, with deferred tools omitted.

    Three-part deterministic assembly — the single source of truth for the offered set:
      1. ``core`` — non-deferred names not disabled, SORTED by name. Deferred membership is
         ``is_deferred_tool`` = MCPManager.is_mcp_tool ∪ ``deferred_core`` (the BUG_0552
         opt-in core list from tool_deferral.deferred_core_tools; default empty => MCP-only,
         byte-identical to pre-BUG_0552). Unchanged core ordering keeps the prompt prefix
         byte-stable across turns (helpers sort-for-KV-cache invariant).
      2. ``discovered`` tail — deferred names this ``instance`` has unlocked, in the
         instance's append order (NEVER re-sorted), each still present in ``func_map``,
         not hard-disabled and not HIDDEN_OFFERED_TOOLS. Read-only wrt the instance list:
         the dispatcher thread is the sole writer (tool_search appends), the main loop
         reads (F5 — no lock).
      3. Undiscovered deferred names are omitted entirely (the token win).

    Hard-disable precedence holds for both parts: a discovered name later hard-disabled (a
    per-tool UI toggle or the ``__all_mcp_tools__`` sentinel) is dropped — discovery never
    overrides a hard disable. The ``__all_mcp_tools__`` sentinel is EXPANDED here (not by the
    callers): when present it disables every deferred MCP tool in ``func_map`` (MCP-ONLY —
    core deferral is deliberately outside that sentinel's contract, BUG_0552). Doing the
    fold in the single source of truth means no caller (``agent._get_active_functions``,
    ``_get_active_functions_from_template``, ReAct Seam D) can silently skip it. When
    ``instance`` is None (class/template-level UI builders) there is no discovered tail — only
    core is offered, which is exactly the per-agent tool-toggle view.
    """
    from agent_cascade.tools.mcp_manager import MCPManager
    from agent_cascade.tools.tool_deferral import is_deferred_tool
    from agent_cascade.constants import HIDDEN_OFFERED_TOOLS

    deferred = {name for name in func_map if is_deferred_tool(name, deferred_core=deferred_core)}
    # Expand the __all_mcp_tools__ sentinel to its MCP members ONLY (the deferred names
    # present in func_map). Deferred membership == MCPManager._registered_tool_names, so this
    # matches the member set the old per-caller fold used. ``disabled`` is rebinding, not
    # in-place, so the caller's set is never mutated.
    if '__all_mcp_tools__' in disabled:
        disabled = disabled | {name for name in func_map if MCPManager.is_mcp_tool(name)}

    # HIDDEN_OFFERED_TOOLS are registered/callable but never advertised to the model
    # (deprecated shims). Applied to the core list below AND the discovered tail, so a
    # deprecated name can never ride in via discovery either.
    offered = [
        name for name in sorted(func_map)
        if name not in deferred and name not in disabled and name not in HIDDEN_OFFERED_TOOLS
    ]

    if instance is not None:
        discovered = getattr(instance, '_discovered_mcp_tools', None) or []
        # Names unloaded after a post-consolidation sweep (see settings.
        # UNLOAD_UNUSED_TOOLS_POST_COMPRESSION). This is a separate axis from discovery —
        # ``_discovered_mcp_tools`` is never mutated — so re-unlock is just popping a name out of
        # this list. Read as a SET here for O(1) membership (the per-name guard below runs once per
        # discovered tool); the instance field itself stays a list (session re-derive preserves order).
        # Read-only wrt the instance (compression/core.py + session re-derive are the only writers;
        # the offer path never writes).
        unloaded = set(getattr(instance, '_unloaded_mcp_tools', None) or [])
        seen = set(offered)
        unlocked = 0
        for name in discovered:
            # ``in func_map`` prunes tools whose server disconnected since discovery.
            # ``not in unloaded`` drops names unloaded after the last consolidation — placed AFTER
            # the existing guards so a hard disable or the ``__all_mcp_tools__`` sentinel (folded
            # into ``disabled`` above) always wins precedence; unload is inert when they exclude a
            # name anyway.
            if (name in deferred and name in func_map and name not in disabled
                    and name not in HIDDEN_OFFERED_TOOLS and name not in unloaded
                    and name not in seen):
                offered.append(name)
                seen.add(name)
                unlocked += 1
        if deferred and unlocked > _MCP_DISCOVERY_WARN_FRACTION * len(deferred):
            # Warn once per crossing: re-arm when the tail drops back at/below
            # the fraction (e.g. post-consolidation unload), else this fires on
            # every prompt build for the life of the instance.
            if not getattr(instance, '_deferred_tail_warned', False):
                instance._deferred_tail_warned = True  # type: ignore[attr-defined]
                logger.warning(
                    f"[{getattr(instance, 'instance_name', 'UNKNOWN')}] discovered deferred tail "
                    f"({unlocked}/{len(deferred)}) exceeds {_MCP_DISCOVERY_WARN_FRACTION:.0%} of the deferred "
                    f"set — the deferred-tool token win is largely eroded for this instance.")
        elif getattr(instance, '_deferred_tail_warned', False):
            instance._deferred_tail_warned = False  # type: ignore[attr-defined]

    return offered


def order_offered_tool_functions(func_map: dict, disabled: set, instance=None, *,
                                 deferred_core=frozenset()) -> list:
    """Function schemas for the names in ``order_offered_tool_names`` (see that function)."""
    return [func_map[name].function
            for name in order_offered_tool_names(func_map, disabled, instance,
                                                 deferred_core=deferred_core)]


def _resolve_effective_disabled_tools(template, instance=None, pool=None) -> set:
    """Resolve the effective disabled-tools set for a template/instance/pool triple.

    Single source of truth for disabled resolution on enforcement surfaces:
    resolver (instance override > template cfg > class defaults) ∪ live UI per-agent map
    (skipped for ``_exclusive_disabled_tools`` advisors/security) ∪ class read-only floor.
    ``order_offered_tool_names``'s caller and the BUG_0552 deferred-core consumers
    (prompt resources block, tool_search catalog/search) must all use THIS function so
    they agree on the disabled set — otherwise advertised/unlockable/omitted can drift.
    """
    # Centralized disabled_tools resolution — see
    # agent_cascade.utils.disabled_tools
    from agent_cascade.utils.disabled_tools import (resolve_disabled_tools_for_agent,
                                                    apply_class_read_only_floor)
    from agent_cascade.tools.tool_deferral import agent_identity

    # Gather inputs for the centralized resolver
    instance_override = (getattr(instance, '_generate_cfg_override', None) if instance is not None else None)
    template_cfg = (getattr(template.llm, 'generate_cfg', None) or {}
                    if getattr(template, 'llm', None) is not None else {})

    agent_name, agent_type = agent_identity(template, instance)

    disabled = resolve_disabled_tools_for_agent(
        instance_override=instance_override,
        template_cfg=template_cfg,
        agent_name=agent_name,
        agent_type=agent_type,
    )

    # Check live pool config for real-time tool updates.
    # System-launched Security advisors (guard / skill advisor) carry _exclusive_disabled_tools, so
    # their tool set must not be widened by the UI per-agent map — the resolver above already applied
    # their fixed settings.ADVISOR_AGENT_DISABLED_TOOLS override. All other agents keep live UI
    # propagation.
    # This union is the enforcement gate for the OFFERED-TOOL schema. The use-time denial gate
    # (engine/tool_execution._resolve_tool_policy) never reads the UI map, so it needs no flag; the
    # Agent._get_active_functions / _get_disabled_tool_names resolvers are display/legacy views
    # (UI tool list, system_info, fncall path) and are NOT an enforcement path.
    if (pool is not None and hasattr(pool, 'get_ui_disabled_tools_for_agent')
            and not getattr(instance, '_exclusive_disabled_tools', False)):
        live_disabled = pool.get_ui_disabled_tools_for_agent(agent_name, agent_type)
        disabled |= set(live_disabled or [])

    # Independent class-scoped security floor. The read-only oversight floor (Admin, Reviewer)
    # must hold even when the mutable _generate_cfg_override carrier is rebuilt or nulled without
    # it: run_loop pops disabled_tools on a final turn and state_builder._apply_ui_config re-bakes
    # the override without the floor, so the one-shot merge in system_agent can be lost before this
    # gate reads it. This union re-applies the floor from the already-resolved agent_type/class
    # every call, so enforcement no longer depends on the carrier surviving. Class-scoped to
    # 'admin' + 'reviewer'.
    disabled = apply_class_read_only_floor(disabled, agent_type)
    return disabled


def _get_active_functions_from_template(template, instance=None, pool=None) -> list:
    """
    Build the list of active function schemas from a template's function_map,
    filtering out any tools disabled via the template's LLM generate_cfg.

    Uses the centralized disabled_tools resolver for all resolution logic.
    Defense-in-depth (Security/Compressor defaults) is built into the resolver.

    Also reads from agent_pool._ui_disabled_tools for real-time tool assignment
    updates from the UI settings panel when pool is provided.

    Args:
        template: The agent template with function_map and llm.generate_cfg.
        instance: Optional AgentInstance — if provided, its _generate_cfg_override
                  takes precedence over the template config for disabled_tools.
        pool: Optional AgentPool — if provided, live UI disabled_tools are read
              from it for real-time tool assignment updates (highest priority).

    Returns:
        List of active function schema dicts (tool definitions for the LLM).
    """
    inst_name = getattr(instance, 'instance_name', 'UNKNOWN') if instance else 'NO_INSTANCE'

    disabled = _resolve_effective_disabled_tools(template, instance, pool)

    # Defensive: template.function_map may be None for templates without tools
    func_map = getattr(template, 'function_map', None)
    if not func_map:
        logger.info(f"[{inst_name}] _get_active_functions_from_template: No function_map, returning empty list")
        return []

    # BUG_0552 core deferral. INERT unless this agent actually has tool_search enabled:
    # an agent without the unlock path must keep every core tool offered (not stranded).
    # deferred_core is resolved with the SAME disabled set as the enforcement gate and the
    # SAME canonical agent_identity, so offer/prompt/catalog cannot drift (ticket invariants).
    deferred_core = frozenset()
    if 'tool_search' in func_map and 'tool_search' not in disabled:
        from agent_cascade.tools.tool_deferral import deferred_core_tools, agent_identity
        agent_name, agent_type = agent_identity(template, instance)
        deferred_core = deferred_core_tools(agent_name, agent_type, disabled=disabled)

    # Deferral-aware assembly (single source of truth for the offered set): sorted core
    # first (unchanged -> stable prefix) + this instance's discovered tail in discovery
    # order, minus hard-disabled. The __all_mcp_tools__ sentinel is expanded INSIDE
    # order_offered_tool_names, so it is not repeated here (DRY + no caller can skip it).
    # Undiscovered deferred tools are omitted. See order_offered_tool_names().
    return order_offered_tool_functions(func_map, disabled, instance, deferred_core=deferred_core)


def estimate_instance_tool_schema_tokens(instance, pool=None) -> int:
    """Estimate tokens of the tool schemas actually sent for *instance*.

    The ``tools=`` payload is not part of the conversation, so
    ``get_history_stats()`` / ``get_message_stats()`` cannot see it. Context-usage
    displays and compression readouts therefore need this separate term to match
    the payload the API receives (and the count used by the pre-send checks).

    Resolution mirrors the LLM call (``_get_active_functions_from_template``), so
    per-agent tool assignment and UI tool toggles are honored. The result is cached
    on the instance by (template identity, active function count, sorted names) so
    streaming state ticks do not re-serialize/tokenize the same schemas.

    Fail-soft: returns 0 when the instance/pool/template is unavailable or anything
    goes wrong — a display estimate must never break a state tick or a compression
    decision.
    """
    if instance is None or pool is None:
        return 0
    try:
        get_template = getattr(pool, 'get_template', None)
        template = get_template(getattr(instance, 'agent_class', None)) if callable(get_template) else None
        if template is None:
            return 0

        functions = _get_active_functions_from_template(template, instance, pool=pool)
        key = (
            id(template),
            getattr(template, 'name', ''),
            len(functions),
            tuple(sorted(str(f.get('name', '')) for f in functions if isinstance(f, dict))),
        )
        if (getattr(instance, '_cached_tool_schema_key', None) == key
                and hasattr(instance, '_cached_tool_schema_tokens')):
            return instance._cached_tool_schema_tokens

        tokens = estimate_functions_tokens(functions)
        instance._cached_tool_schema_key = key
        instance._cached_tool_schema_tokens = tokens
        return tokens
    except Exception as e:
        logger.debug(
            f"Tool-schema token estimate failed for "
            f"{getattr(instance, 'instance_name', 'UNKNOWN')}: {e}")
        return 0


def _make_token_count_callback(instance):
    """Create a callback for capturing token counts from llm/base.py (Force Compression Fix)."""

    def _on_token_count(all_tokens: int, available_token: int, max_tokens: int):
        """Callback invoked by llm/base.py after computing token counts."""
        instance._last_actual_token_count = all_tokens
        # Always update with actual max_tokens from base.py — this is the
        # ground truth
        if max_tokens > 0:  # Defensive validation
            instance._allocated_max_input_tokens = max_tokens

    return _on_token_count


def _make_usage_callback(instance, telemetry_collector):
    """Create a callback for capturing response token usage from LLM streaming layer."""

    def _on_usage(prompt_tokens: int, completion_tokens: int, details=None):
        """Called by streaming layer when usage data arrives from API."""
        # Update compression tracking with ground-truth prompt tokens
        instance._last_actual_token_count = prompt_tokens

        # Record in telemetry (non-blocking) — use same defensive pattern as _telemetry() helper
        if telemetry_collector is not None:
            try:
                tel_name = instance.instance_name
                telemetry_collector.record_token_usage(tel_name, prompt_tokens, completion_tokens, details)
            except Exception as e:
                logger.debug('Telemetry usage callback error for %s: %s', instance.instance_name, e)

    return _on_usage


def _invalidate_token_cache(instance):
    """Invalidate all token count caches after conversation mutation."""
    instance._last_actual_token_count = 0
    instance._last_token_count_conversation_length = -1


# ── Message Normalization Helpers (Phase 2 Task 2.2)
# ────────────────────────────
def _normalize_gemma_thought_tags(msg):
    """Normalize Gemma <|channel>thought tags into reasoning_content.

    Modifies msg in-place to extract thought content into reasoning_content field,
    preventing history pollution from raw thinking tags.

    Args:
        msg: Message dict or object with 'content' and 'reasoning_content' fields

    Returns:
        None (modifies msg in-place)
    """
    content = msg_field(msg, 'content', '')
    if not msg_field(msg, 'function_call') and isinstance(content, str) and '<|channel>thought' in content.lower():
        match = re.search(r'^\s*<\|channel>thought\n?([\s\S]*?)(?:\n?<\|channel>|$)', content, re.IGNORECASE)
        if match:
            reasoning_text = match.group(1).strip()
            cleaned_content = re.sub(r'^\s*<\|channel>thought\n?[\s\S]*?(?:\n?<\|channel>|$)',
                                     '',
                                     content,
                                     count=1,
                                     flags=re.IGNORECASE).strip()
            msg_set(msg, 'reasoning_content', reasoning_text)
            msg_set(msg, 'content', cleaned_content)


def _normalize_thinking_blocks(text):
    """Strip thinking blocks from the START of text to prevent tag pollution.

    Removes <thinking>...</thinking> and <thought>...</thought> tags that appear
    at the beginning of the text. Uses start-anchored regex to avoid corrupting
    content inside JSON string values (e.g., tool arguments containing tag-like text).

    TODO: Consider consolidating with strip_thinking_blocks from thinking_block.py.
    Currently kept separate because reasoning_content normalization needs
    start-anchored behavior only.

    Args:
        text: Raw text that may contain thinking tags at the start

    Returns:
        Cleaned text with leading thinking blocks removed
    """
    # Early return for non-strings and very long texts to avoid expensive regex operations
    if not isinstance(text, str):
        return text
    if len(text) > MAX_TEXT_LENGTH_FOR_REGEX:
        return text
    # Remove standard think blocks at start only (anchored with ^)
    cleaned = re.sub(r'^\s*<thinking>.*?</thinking>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Also remove <thought> blocks (common variant)
    cleaned = re.sub(r'^\s*<thought>.*?</thought>', '', cleaned, flags=re.DOTALL | re.IGNORECASE)
    return cleaned


# ── Embedded Tool Call Detection Constants ────────────────────────────
# LLMs sometimes leak tool call formats into reasoning/content text.
# These patterns detect and extract them before they cause infinite loops.
# Qwen format: ✿FUNCTION✿: name ... ✿ARGS✿: args
# Lookahead stops at next Qwen markers, PEG <function= tags, and </function>
_EMBEDDED_TOOL_QWEN_RE = re.compile(
    r'✿FUNCTION✿\s*:\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\n?\s*'
    r'✿ARGS✿\s*:\s*([\s\S]*?)(?=\s*✿FUNCTION✿|\s*✿RETURN✿|\s*<function=|\s*$)', re.IGNORECASE)

# PEG-native format: <function=name>...<parameter>args</parameter>...</function>
_EMBEDDED_TOOL_PEG_RE = re.compile(r'<function=(\w+)>([\s\S]*?)</function>', re.IGNORECASE)

_EMBEDDED_TOOL_PEG_PARAM_RE = re.compile(r'<parameter>([\s\S]*?)</parameter>', re.IGNORECASE)


def _extract_tool_calls_from_text(text):
    """Extract tool calls from reasoning/content text.

    LLMs sometimes embed tool calls inside reasoning blocks instead of
    using proper function_call attributes. This extracts them.

    Returns all matches found. Callers (e.g. _detect_tool, _check_for_tool_calls_in_output)
    typically only use the first match (calls[0]) to execute a single tool per turn.

    Args:
        text: Raw text that may contain embedded tool call markers

    Returns:
        List of (name, args) tuples, empty if none found.
    """
    if not isinstance(text, str) or not text:
        return []
    results = []
    # Try Qwen format first
    for m in _EMBEDDED_TOOL_QWEN_RE.finditer(text):
        name, args = m.group(1).strip(), m.group(2).strip()
        if name:
            results.append((name, args))
    if results:
        return results
    # Fall back to peg-native format
    for m in _EMBEDDED_TOOL_PEG_RE.finditer(text):
        name = m.group(1).strip()
        body = m.group(2).strip()
        # Extract <parameter> content if present, otherwise use full body
        pm = _EMBEDDED_TOOL_PEG_PARAM_RE.search(body)
        args = pm.group(1).strip() if pm else body
        # Skip if args contain nested <function= tags (incomplete extraction)
        if name and args and '<function=' not in args:
            results.append((name, args))
    return results


def _check_message_truncation(msg):
    """Check if message was truncated (finish_reason == 'length').

    Args:
        msg: Message to check

    Returns:
        True if message indicates truncation, False otherwise
    """
    extra = msg_field(msg, 'extra')
    # Type safety check: ensure extra is a dict before calling .get()
    return extra is not None and isinstance(extra, dict) and extra.get('finish_reason') == 'length'


def _extract_text_content(msg: Message) -> str:
    """Return ``msg``'s text content, normalizing content-block lists to plain text.

    Multimodal turns carry ``content`` as a list of blocks; only ``type == 'text'``
    blocks are joined. Non-str, non-list content is coerced with ``str()``.
    Shared by :func:`_is_incomplete_state` and the completion classifier's
    ``_last_assistant_text`` so the content-shape idiom lives in exactly one place.
    """
    content = msg_field(msg, 'content', '') or ''
    if isinstance(content, list):
        return ' '.join(
            item.get('text', '') for item in content
            if isinstance(item, dict) and item.get('type') == 'text'
        ).strip()
    return content if isinstance(content, str) else str(content).strip()


def _extract_direct_text_content(msg: Message) -> str:
    """Return direct text content without the tool-call fallback.

    Reads ``content`` as a string or as a list of ``text`` fields, deliberately
    ignoring every other content shape. This is the shared shape used by
    Telegram stream pushes and the memory-hint query builder; neither may leak
    tool-call descriptions into user-visible or recall text.
    """
    content = msg.get('content') if isinstance(msg, dict) else getattr(msg, 'content', None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        frags = []
        for part in content:
            text = part.get('text') if isinstance(part, dict) else getattr(part, 'text', None)
            if isinstance(text, str) and text.strip():
                frags.append(text.strip())
        return ' '.join(frags).strip()
    return ''


def _is_incomplete_state(turn_output: List[Message]) -> str | None:
    """Check if the latest LLM response indicates a malformed/incomplete output.

    Detects three cases of malformed messages (dump and continue):
    1. Reasoning-only block: has reasoning but no content and no tool calls
    2. Incomplete tool call: arguments are not a valid JSON object
    3. Empty output: no reasoning, no content, no tool calls

    Only checks the last assistant message (the one sent back to the caller).

    Args:
        turn_output: Messages from the latest LLM response

    Returns:
        A string describing the case ("reasoning-only", "broken-json", "empty-output")
        if incomplete, or None if the output looks complete.
    """

    # Find the last assistant message in reverse order
    for msg in reversed(turn_output):
        role = msg_field(msg, 'role', '')
        if role != ASSISTANT:
            continue

        # Check reasoning/thinking content
        reasoning = (msg_field(msg, 'reasoning_content') or msg_field(msg, 'thought') or '')
        has_reasoning = isinstance(reasoning, str) and len(reasoning.strip()) > 1

        # Check tool calls
        func_call = msg_field(msg, 'function_call')
        has_tool_call = bool(func_call)

        # Check text content
        content = _extract_text_content(msg)
        has_text = bool(content.strip())

        # Malformed message detection — any of these means incomplete output:
        # 1. Reasoning-only block: reasoning, nothing else
        # 2. Incomplete tool call: tool call with broken JSON arguments
        # 3. Empty output: nothing at all
        # 1 and 3 differ only by has_reasoning and both require no tool call, so they
        # share one guard; disjoint from 2 (which requires a tool call).
        if not has_text and not has_tool_call:
            return 'reasoning-only' if has_reasoning else 'empty-output'

        if has_tool_call:
            # ``function_call`` is a plain dict in restored/hand-built histories but a
            # pydantic ``FunctionCall`` on live LLM output. Read both shapes; using
            # ``func_call.get`` only for dicts silently skipped the live shape and let
            # truncated arguments (e.g. ``'{'``) be committed.
            args = msg_field(func_call, 'arguments', '')
            if args and isinstance(args, str):
                # Parse rather than counting braces: a valid argument value can contain
                # unbalanced braces/brackets inside a JSON string (e.g. a shell command
                # echoing "{"), and that must not look like a truncated tool call.
                try:
                    parsed_args = json.loads(args)
                except (TypeError, ValueError):
                    return 'broken-json'
                if not isinstance(parsed_args, dict):
                    return 'broken-json'

        break  # Only check the last assistant message

    return None


# MCP server surfacing (BUG_0535) — surfaced in the resources block's
# "### Available MCP Servers" subsection. Pure helpers: they read only
# config/mcp_servers.json + (best-effort) the MCPManager singleton, never
# engine/pool state, so _build_resources_block stays free of pool coupling.
_MCP_TOOL_NAME_FALLBACK_MAX = 8   # cap to bound prompt bloat in the tool-name fallback


def _mcp_servers_path() -> Path:
    """Resolved path to config/mcp_servers.json.

    Module-level (mirrors tools/custom/system_info.py::_mcp_servers_path) so tests
    can monkeypatch it. The path honors the AGENT_CASCADE_CONFIG_DIR override via
    ``settings.resolve_config_dir()``, defaulting to the project config/ dir.
    """
    from agent_cascade.settings import resolve_config_dir
    return resolve_config_dir() / 'mcp_servers.json'


def _tool_names_fallback(mgr, server_name: str) -> list[str]:
    """Sorted tool names for `server_name` from the MCPManager singleton.

    Uses the existing lock-safe accessor ``MCPManager._server_tool_names`` (unions
    stub + live tools, so it works for parked or connected servers). Returns [] when
    the manager is unavailable or raises — this is best-effort, never propagated.
    """
    if mgr is None:
        return []
    try:
        names = mgr._server_tool_names(server_name)
    except Exception:   # noqa: BLE001 — best-effort, mirrors api_server mcp-status path
        return []
    return sorted(names)   # deterministic order; caller caps at _MCP_TOOL_NAME_FALLBACK_MAX


def _collect_enabled_mcp_lines() -> list[str]:
    """Return formatted '- **<name>**: <desc>' lines for each ENABLED MCP server.

    Enabled set comes solely from config/mcp_servers.json ('enabled' flag; absent
    == True, matching mcp_manager/validator/api_server/system_info). The enabled
    set is NEVER derived from connection state. Description per server falls back:
    config description (stripped) -> first _MCP_TOOL_NAME_FALLBACK_MAX tool names
    -> '(no description)'. Fail-soft: missing/unreadable/invalid config -> [].
    Sorted for deterministic prompt bytes (KV-cache friendly).
    """
    try:
        with open(_mcp_servers_path(), 'r', encoding='utf-8') as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(cfg, dict):
        return []

    # Lazily probe MCPManager once, only used for the tool-name fallback.
    # Function-local + try/except mirrors api_server.py (mcp package absent /
    # manager uninitialized must never break the prompt build).
    mgr = None
    try:
        from agent_cascade.tools.mcp_manager import MCPManager
        mgr = MCPManager()
    except Exception:   # noqa: BLE001 — best-effort
        mgr = None

    lines: list[str] = []
    for name, spec in sorted(cfg.items()):
        if not isinstance(spec, dict) or not spec.get('enabled', True):
            continue   # skip disabled; absent 'enabled' == enabled (convention)
        desc = spec.get('description')
        desc = desc.strip() if isinstance(desc, str) else ''
        if desc:
            text = desc
        else:
            names = _tool_names_fallback(mgr, name)
            text = ', '.join(names[:_MCP_TOOL_NAME_FALLBACK_MAX]) if names else '(no description)'
        lines.append(f"- **{name}**: {text}\n")
    return lines


def _build_resources_block(pool, template, instance=None) -> str:
    """Build the '## AVAILABLE AGENTS' block reflecting current disabled_tools.

    This is used both during initial injection and to refresh the block when
    disabled_tools changes at runtime (e.g., user toggles tools via UI).

    Args:
        pool: The AgentPool instance (needed to list available agent types).
        template: The agent template with function_map and llm.generate_cfg.
        instance: Optional AgentInstance — if provided, its _generate_cfg_override
                  takes precedence over the template config for disabled_tools.

    Returns:
        A string containing the full resources block, or empty string if no template.
    """
    if not template or not hasattr(template, 'function_map') or template.function_map is None:
        return ''

    content_parts = []

    # Get active functions — single source of truth for disabled_tools
    # resolution.
    # _get_active_functions_from_template reads instance override, template
    # config,
    # AND live pool config for real-time tool assignment updates.
    active_functions = _get_active_functions_from_template(template, instance, pool=pool)
    disabled_tools = set(template.function_map.keys()) - {f['name'] for f in active_functions}

    can_call_agents = 'call_agent' in template.function_map and 'call_agent' not in disabled_tools
    # "registered AND not disabled" — a tool absent from function_map yields False, same
    # two-part pattern as can_call_agents above.
    can_use_tool_search = 'tool_search' in template.function_map and 'tool_search' not in disabled_tools

    # List available agent types only if this agent can call other agents
    if can_call_agents:
        content_parts.append(available_agent_types_label)
        has_agents = False
        templates_dict = getattr(pool, 'templates', {})
        for name in sorted(templates_dict.keys()):
            if name != getattr(template, 'agent_class', None):
                agent_obj = templates_dict[name]
                tagline = getattr(agent_obj, 'description', 'No description provided')
                content_parts.append(f"- **{name}**: {tagline}\n")
                has_agents = True
        if not has_agents:
            content_parts.append(no_agents_available)

    # Append Argument Caching Pool instructions only if the feature is enabled
    cache_enabled = getattr(getattr(pool, 'settings', None), 'cache_pool_enabled', True)
    if cache_enabled:
        content_parts.append(arg_caching_pool_text)

    # MCP servers enabled in config (single source of truth). Purely additive:
    # returns [] when nothing enabled, so the whole subsection is omitted. Shown only
    # when the agent can actually use tool_search to discover those tools — listing
    # MCP servers to an agent that cannot load them is noise.
    mcp_lines = _collect_enabled_mcp_lines()
    if mcp_lines and can_use_tool_search:
        content_parts.append(available_mcp_servers_header)
        content_parts.extend(mcp_lines)

    # BUG_0552 deferred-core-tools subsection. Same gating as MCP servers: listing
    # unlockable tools to an agent that cannot unlock them is noise (inert without
    # tool_search). Source = the ONE resolver over the SAME canonical identity +
    # disabled set the offer path uses, intersected with this template's function_map.
    # Stable across turns — derived from DEFERRED_TOOLS minus disabled, never from
    # per-instance unlock state (a mid-session unlock must not re-shrink the list).
    from agent_cascade.tools.tool_deferral import agent_identity, deferred_core_tools, truncate_catalog_desc
    _dc_name, _dc_type = agent_identity(template, instance)
    _deferred_names = sorted(
        set(template.function_map) & deferred_core_tools(
            _dc_name, _dc_type,
            disabled=_resolve_effective_disabled_tools(template, instance, pool)))
    if _deferred_names and can_use_tool_search:
        content_parts.append(available_deferred_core_header)
        for name in _deferred_names:
            desc = (template.function_map[name].function.get('description', '') or '').strip()
            content_parts.append(f"- **{name}**: {truncate_catalog_desc(desc)}\n")

    # The '## AVAILABLE AGENTS' header is not decoration — it is the SECTION ANCHOR the
    # placement engine (turn_setup.upsert_section / has_section) uses to find and update
    # this block. Stripping the header while still returning content (cache-pool text is
    # emitted for every agent, cache_pool_enabled defaults True) means has_section never
    # matches, so first-injection re-inserts the block every turn (prompt grows + KV bust).
    # So the whole block is gated on can_call_agents: no call_agent -> nothing to anchor,
    # return '' (no header, no misplaced wrapper). When can_call_agents is True the agent
    # types label is already appended above, so content_parts is never empty — no separate
    # empty-content check needed. See lesson available-agents-header-is-upsert-section-anchor.
    if not can_call_agents:
        return ''

    return available_agents_header + ''.join(content_parts)


_SELF_AUG_SKILL_NAME = 'self-augmentation'


def _order_self_augmentation_first(loaded_skills: list) -> list:
    """Return a list with ``self-augmentation`` entries moved to the front.

    Self-augmentation is appended LAST at block-assembly time but must never be evicted by
    the count/char caps in ``_build_skills_block`` / ``_inject_skills_to_system_message``,
    which prune from the tail (BUG_0247). Promoting it to the front makes "keep the leading
    entries" and "stop on overflow" preserve it without special-casing. Only ``(name, body)``
    tuples — the form self-augmentation is always injected as — are matched; plain strings and
    all other entries keep their relative order.
    """
    front, rest = [], []
    for item in loaded_skills:
        if isinstance(item, tuple) and len(item) == 2 and str(item[0]).lower() == _SELF_AUG_SKILL_NAME:
            front.append(item)
        else:
            rest.append(item)
    return front + rest if front else loaded_skills


def _cap_skill_pairs(pairs, max_skills, protected_names=None):
    """Cap a ``(name, body)`` pair list to ``max_skills`` without dropping protected skills.

    Protected skills (the class's always-load list) are kept ALL, in original
    order, even when they alone exceed the cap — an always-load entry is a
    per-class guarantee, not a hint. Non-protected pairs fill the remaining
    budget in original order. ``protected_names=None`` preserves the legacy
    behaviour (self-augmentation promoted first, then ``[:max]``). ``max <= 0``
    or a list already within budget passes through unchanged.
    """
    if max_skills <= 0 or len(pairs) <= max_skills:
        return list(pairs)
    if not protected_names:
        return _order_self_augmentation_first(list(pairs))[:max_skills]
    protected = {str(n).lower() for n in protected_names}
    kept, rest = [], []
    for p in pairs:
        if isinstance(p, tuple) and len(p) == 2 and str(p[0]).lower() in protected:
            kept.append(p)
        else:
            rest.append(p)
    budget = max(0, max_skills - len(kept))
    return kept + rest[:budget]


def mark_resident_skill_names(instance, kept_skills):
    """Record the kept-after-cap skill names as the instance's RESIDENT set (BUG_0618).

    Assigns ``instance._resident_skill_names`` to the lowercased names of the ``(name, body)``
    tuples actually kept in the ``## Active Skills`` block (plain-string entries have no name and
    are skipped). ASSIGNED, never unioned, so skills that fell out of the ``[:max_skills]`` cap are
    dropped from the set — that is what stops them silently re-appearing on the next rebuild. Only
    acts on an ``AgentInstance`` (ignores a bare ``Message`` passed during creation and ``None``);
    best-effort, never raises.
    """
    if instance is None or not hasattr(instance, '_resident_skill_names'):
        return
    try:
        instance._resident_skill_names = {
            str(item[0]).lower() for item in kept_skills
            if isinstance(item, tuple) and len(item) == 2
        }
    except Exception:  # noqa: BLE001 — best-effort residency marker, never break assembly
        logger.debug('[SKILLS] failed to mark resident skill names', exc_info=True)


def _build_skills_block(loaded_skills: list) -> str:
    """Build the skills section for system prompt injection.

    Formats a markdown block containing full instructions from loaded skills.
    Each skill's instructions are wrapped in a clearly labeled section so the
    agent knows which expertise applies to its current task.

    Args:
        loaded_skills: List of either ``(name, body)`` tuples (preferred — labels the
            section with the skill's real name, e.g. "### Skill docker-best-practices")
            or plain instruction strings (backward compat — labeled positionally as
            "### Skill 1", "### Skill 2", ...).

    Returns:
        Formatted markdown block, or empty string if no skills loaded.
    """
    if not loaded_skills:
        return ''

    ordered = _order_self_augmentation_first(loaded_skills)

    parts = ['\n\n## Active Skills']
    for idx, item in enumerate(ordered, 1):
        if isinstance(item, tuple) and len(item) == 2:
            name, body = item
            part = f"\n### Skill {name}\n{body}"
        else:
            # Backward compat: plain string without a name -> positional label.
            part = f"\n### Skill {idx}\n{item}"
        parts.append(part)

    logger.debug('[SKILLS] Built skills block: %d skill(s)', len(ordered))
    return '\n'.join(parts)


def _inject_skills_to_system_message(pool, instance_or_sysmsg, skills_to_inject=None, protected_names=None):
    """Inject given skills into a system message.

    General-purpose helper used by both main agent and sub-agent paths to inject
    skill instructions into a system message. Checks for existing '## Active Skills'
    block to avoid duplicate injection. ``protected_names`` exempts those skills
    from the session count cap (always-load skills pass their own names).

    Accepts either:
      - an AgentInstance with conversation[0] as the system message, or
      - a Message object directly (used during instance creation before conversation exists).

    Args:
        pool: AgentPool providing skill_manager and settings.
        instance_or_sysmsg: Either an AgentInstance or a Message object whose content is modified in-place.
        skills_to_inject: Optional list of ``(name, body)`` tuples (or plain instruction
            strings for backward compat) to inject. If None or empty, nothing is injected
            (returns False).

    Returns:
        True if skills were injected, False otherwise.
        Safe to call multiple times (checks for existing '## Active Skills' block).
    """
    if not skills_to_inject:
        return False

    # BUG_0247 knob 2: hard count ceiling on the static per-session block. The block is built
    # once at spawn and never rebuilt (idempotency guard below), so this is the only cap that
    # covers the uncapped explicit-list and advisor paths that MAX_AUTO_SKILLS_PER_CALL misses.
    # Promote self-augmentation to the front FIRST so truncating to the leading entries can never
    # drop it. Read the env-backed module constant directly (not pool.settings): these knobs are
    # not UI-runtime-tunable, and this keeps them patchable via agent_cascade.settings (and avoids
    # a MagicMock pool.settings returning a truthy non-int).
    from agent_cascade.settings import MAX_ACTIVE_SKILLS_PER_SESSION
    max_skills = int(MAX_ACTIVE_SKILLS_PER_SESSION or 0)  # 0 = count cap disabled
    if max_skills > 0 and len(skills_to_inject) > max_skills:
        skills_to_inject = _cap_skill_pairs(list(skills_to_inject), max_skills, protected_names)

    # Support both AgentInstance and direct Message object
    from agent_cascade.agent_instance import AgentInstance
    if isinstance(instance_or_sysmsg, AgentInstance):
        if not instance_or_sysmsg.conversation:
            return False
        sys_msg = instance_or_sysmsg.conversation[0]
        # BUG_0618: record the kept-after-cap set as resident so skills truncated out above are
        # dropped from the resident set and do not re-appear on the next rebuild.
        mark_resident_skill_names(instance_or_sysmsg, skills_to_inject)
    else:
        sys_msg = instance_or_sysmsg

    # Idempotency guard: skip injection if '## Active Skills' already exists.
    # This is acceptable for self-augmentation because it's a static skill — once injected
    # into a session's system message, its content doesn't change, so re-injection is redundant.
    # Tolerates heading variants (case/whitespace/trailing text) so a malformed or
    # user-edited heading can't bypass the guard and cause duplicate injection.
    if (sys_msg.role != SYSTEM or re.search(r'^##\s+Active\s+Skills', sys_msg.content, re.MULTILINE | re.IGNORECASE)):
        return False

    skills_block = _build_skills_block(skills_to_inject)

    # Single insert-or-replace primitive (engine.system_prompt). Appending keeps the
    # canonical order — AVAILABLE AGENTS → Active Skills — because resources are
    # inserted before this section; the idempotency guard above handles a block that
    # is already present.
    sys_msg.content = upsert_section(sys_msg.content, SECTION_ACTIVE_SKILLS, skills_block)

    # Log with appropriate identifier
    if isinstance(instance_or_sysmsg, AgentInstance):
        logger.info(
            f"[SKILLS] Injected {len(skills_to_inject)} skill(s) into instance '{instance_or_sysmsg.instance_name}' system message"
        )
    else:
        logger.info(f"[SKILLS] Injected {len(skills_to_inject)} skill(s) into system message")

    return True


def _collect_always_load_skills(pool, skill_manager, agent_class) -> list:
    """Resolve an agent class's always-load skills into (name, body) pairs for injection.

    Single source of truth for the load step: reads the per-class always-load list via
    pool.get_ui_auto_load_skills_for_agent (an absent class -> DEFAULT_AUTO_LOAD_SKILLS; a
    present-but-empty list -> []), loads each body, and drops names whose body is missing
    (a skill removed from the registry after it was configured, which is a no-op at
    injection time).

    Shared by BOTH always-load injection paths so the load/skip logic lives in one place:
    engine/system_agent._prepare_child_system_message (fresh child) and
    _inject_self_augmentation_skill below (runner / session-restore). The AUTO per-call cap
    (MAX_AUTO_SKILLS_PER_CALL) is applied ONLY to keyword-matched AUTO skills inside
    skill_manager.match_skills and is deliberately NOT applied here — a user-configured
    always-load entry is never silently dropped by the auto-match cap.

    Does NOT call skill_manager._ensure_discovered(); each caller keeps its own discovery
    timing so behavior stays byte-for-byte identical to the two inlined loops it replaces.
    Returns pairs in always-load order (a fresh list; empty when nothing loads).
    """
    collected = []
    for _name in pool.get_ui_auto_load_skills_for_agent(agent_class):
        _body = skill_manager.load_full_instructions(_name)
        if not _body:
            # A skill removed from the registry after being configured — skip it.
            logger.debug("[SKILLS] always-load '%s' body not found in registry; skipping", _name)
            continue
        collected.append((_name, _body))
    return collected


def _always_load_source_label(skill_name: str) -> str:
    """Telemetry source label for an always-load skill.

    self-augmentation keeps its own source name (the existing action-rate / evolution
    exclusion keys off that exact label); every other always-load member is 'auto-load'."""
    return 'self-augmentation' if skill_name == 'self-augmentation' else 'auto-load'


def _inject_self_augmentation_skill(pool, instance) -> bool:
    """Inject the per-class always-load skills into an instance's system message.

    The always-load list for an agent class (default: ['self-augmentation']) is read via
    pool.get_ui_auto_load_skills_for_agent — Self-Augmentation is now just a member of that
    list and can be turned off per class. It must be injected on the runner and session-restore
    paths (independent of AUTO vs. an explicit load_skill list) so agents can bootstrap their
    own capability expansion; on session restore, only the always-load skills are injected (no
    AUTO matching against stale history); new agents spawned with fresh tasks get full AUTO
    matching in engine/system_agent._prepare_child_system_message.

    The function name is kept (heavily patch-tested) even though it now injects the full
    always-load list rather than only Self-Augmentation.

    Args:
        pool: AgentPool instance providing skill_manager, settings, and the always-load accessor.
        instance: AgentInstance whose system message may be modified in-place.

    Returns:
        True if any always-load skill was injected, False otherwise.
        Safe to call multiple times (checks for existing '## Active Skills' block).
    """
    from agent_cascade.settings import DEFAULT_LOAD_SKILL_MODE, LOAD_SKILL_NONE

    load_skill_value = getattr(pool.settings, 'default_load_skill_mode', DEFAULT_LOAD_SKILL_MODE)
    if isinstance(load_skill_value, str):
        load_skill_value_upper = load_skill_value.strip().upper()
    else:
        load_skill_value_upper = 'AUTO'

    skill_manager = getattr(pool, 'skill_manager', None)
    if not skill_manager:
        logger.debug('[SKILLS] _inject_self_augmentation_skill: no skill_manager on pool, skipping')
        return False
    if load_skill_value_upper == LOAD_SKILL_NONE:
        logger.debug(
            '[SKILLS] _inject_self_augmentation_skill: default_load_skill_mode is NONE (skills disabled), skipping')
        return False

    # Always-load skills for THIS class (Self-Augmentation is now just a member; per-class
    # on/off). Read ONLY via the shared accessor so both injection paths resolve through one
    # implementation. An absent class → DEFAULT_AUTO_LOAD_SKILLS; a present-but-empty list →
    # no always-load skills for this class.
    skill_manager._ensure_discovered()
    skills_to_inject = _collect_always_load_skills(pool, skill_manager, instance.agent_class)
    loaded_names = [name for name, _body in skills_to_inject]

    if not skills_to_inject:
        logger.debug('[SKILLS] _inject_self_augmentation_skill: no always-load skill bodies for class %r; '
                     'nothing to inject', instance.agent_class)
        return False

    # Every skill collected here is always-load for this class: protect all
    # of them from the session count cap so a class with N always-load skills
    # gets all N, not the first MAX_ACTIVE_SKILLS_PER_SESSION.
    injected = _inject_skills_to_system_message(pool, instance, skills_to_inject, protected_names=loaded_names)

    # Seed the reflection list so the root/main agent's "Skills loaded this run" is
    # accurate: every always-load skill IS in its system message on every path that reaches
    # here. This must run even when `injected` is False — on session restore the system
    # message already carries '## Active Skills', so _inject_skills_to_system_message's
    # idempotency guard skips (returns False) yet the skills are still active and must be
    # listed. Preserve any existing names and dedupe; runtime load_skill loads append later.
    try:
        # Build a fresh list (don't mutate the existing one in case it's shared),
        # preserving order — same pattern as load_skill.py. Fold in names re-derived from
        # the conversation so a restored instance (whose history already holds prior
        # runtime-injected skill user-messages) doesn't lose them on re-seed. Fresh create
        # has no such messages → prior == [] → byte-identical to before this change.
        existing = instance._loaded_skill_names or []
        prior = rederive_loaded_skill_names(instance.conversation)
        instance._loaded_skill_names = list(dict.fromkeys(prior + existing + loaded_names))
    except Exception as e:
        logger.debug('[SKILLS] _inject_self_augmentation_skill: failed to seed _loaded_skill_names: %s', e)

    # Telemetry: capture the always-load skills for the restore/runner paths. The fresh-init
    # path records them in core.py (_create_and_run_agent) instead — these are mutually
    # exclusive code paths, so each injection is counted exactly once. Only record when
    # injection actually happened (idempotency guard may have skipped). self-augmentation
    # keeps its own source label so the existing telemetry / action-rate exclusion behavior
    # is unchanged; the others are labeled 'auto-load'.
    if injected:
        _tel = getattr(pool, 'telemetry', None)
        if _tel is not None:
            for _n in loaded_names:
                _tel.record_skills_loaded(instance.agent_class, [_n], _always_load_source_label(_n))
    return injected


def _get_supervisor_log_filename(pool: Any, supervisor_name: str) -> Optional[str]:
    """Get the log filename for a supervisor instance by name.

    Returns None if any step fails; never raises exceptions.
    """
    log_path = _get_supervisor_log_path(pool, supervisor_name)
    return os.path.basename(log_path) if log_path else None


def _get_supervisor_log_path(pool: Any, supervisor_name: str) -> Optional[str]:
    """Get the FULL log path for a supervisor instance by name.

    Returns None if any step fails; never raises exceptions. Used by the Security
    run-identity block (which needs the absolute path so it can read the caller's logs
    directly); :func:`_get_supervisor_log_filename` derives the bare filename from this.
    """
    loggers = getattr(pool, 'instance_loggers', None)
    if not loggers:
        return None
    logger_inst = loggers.get(supervisor_name)
    if not logger_inst:
        return None
    log_path = getattr(logger_inst, 'log_path', None)
    if not log_path:
        return None
    return str(log_path)


def _with_run_identity(pool: Any, task_msg: Message, caller: str) -> Message:
    """Inline the supervisor's FULL log path into the Context line for Security.

    (Replaces the v2 "## Run Identity" appended block.) The system prompt must stay
    byte-identical across checks for KV-cache prefix reuse, but Security's soul grants it
    "read caller's logs directly" (Security_soul.md:121) — so the path is carried in
    conversation[1] instead.

    The transformation is a REWRITE of the ``Context: ...`` prefix, not an append: the
    message length is unchanged, so conversation[1] keeps the same shape for a fresh and a
    reused instance. Only the supervisor's FULL log path is inlined; Security is short and
    non-compressive, so its own log path is still omitted entirely.
    """
    sup_log = _get_supervisor_log_path(pool, caller) or 'N/A'
    content = task_msg.content

    # Anchor on the EXACT sentence build_task_message emits (lifecycle_manager.py:329-335).
    # We know `caller`, so we can match the full sentence including its terminator instead of
    # scanning for a period. This is period-landing-proof: a caller name containing '.'
    # (e.g. 'John.Doe') can never cause a mid-name insertion, because we only match the
    # literal 'This is a message from John.Doe.' — the dot we land on is unambiguously the
    # sentence terminator.
    sentence = f'This is a message from {caller}.'
    idx = content.find(sentence)
    if idx == -1:
        # Defensive: never mangle a message we don't recognise (best-effort, mirrors the
        # 'N/A' fallback above). Leave the content untouched.
        return task_msg
    cut = idx + len(sentence)
    rebuilt = content[:cut] + f' (log path {sup_log})' + content[cut:]
    return Message(role=task_msg.role, content=rebuilt)


# The '- System:' header line, anchored so only the version token is replaced.
# Group 1 preserves the ' — <per-session timestamp>' suffix verbatim. re.MULTILINE
# so the '^'/'$' bind to the single line, not the whole block.
_SYSTEM_VERSION_RE = re.compile(r'^- System: AgentCascade v[\d.]+( — .*)$', re.MULTILINE)


def refresh_system_version_line(content: str) -> str:
    """Re-stamp only the version token of the '- System:' line to the live version.

    The per-session timestamp (the `` — <ts>`` suffix) is preserved untouched:
    version is a live attribute, the timestamp is a session-start fact. Idempotent
    and KV-safe: byte-identical when the running version already matches, and a
    no-op when the line is absent or content is not a string. Mirrors the identity
    self-heal pattern in lifecycle_manager.
    """
    if not isinstance(content, str) or not content:
        return content
    return _SYSTEM_VERSION_RE.sub(
        lambda m: f"- System: AgentCascade v{get_version()}{m.group(1)}", content)


def _build_session_metadata(pool, instance) -> str:
    """Build the '## Session Metadata' section reflecting current workspace state.

    Used for initial injection on the first _setup_turn of a live instance.
    (todo 134: per-turn refresh into a frozen prompt was removed — the block is
    built once and then immutable with the rest of conversation[0].)

    Reads workspace configuration from the operation_manager (the live source of truth)
    rather than logger metadata, which is never updated when UI settings change.
    Falls back to logger metadata if operation_manager is unavailable.

    Args:
        pool: The AgentPool instance (needed to get logger metadata).
        instance: The agent instance whose metadata to build.

    Returns:
        A string containing the full Session Metadata section, or empty string on failure.
    """
    inst_name = instance.instance_name

    # V2 metadata fix: for stable system-agent classes the per-run identity lines (Supervisor
    # name+log filename, own log path) are NOT emitted into conversation[0] so it stays
    # byte-identical across checks (KV-cache prefix). Security gets them relocated into its task
    # message; Compressor gets none. See STABLE_SYSTEM_PROMPT_CLASSES (shared_init.py).
    stable = instance.agent_class.lower() in STABLE_SYSTEM_PROMPT_CLASSES

    meta_lines = ['## Session Metadata']

    # M1 (V2 metadata fix): the run-identity lines — the Supervisor block, the own-log-path
    # lookup that feeds it, and the '- Your log Path:' append — are emitted ONLY for non-stable
    # classes. They live in ONE unified `if not stable:` region below so a future edit cannot
    # reintroduce one volatile line via a second guard. For stable classes (Security/Compressor)
    # conversation[0] stays byte-identical across checks, which is the whole point of reuse.
    # The System / Working Dir / Extra Paths lines and the trailer are emitted for ALL classes.
    # Line order for non-stable classes matches the pre-V2 layout exactly:
    #   ## Session Metadata → Supervisor → System → Working Dir → Extra Paths → Your log Path → trailer

    # Shared preamble (all classes): System line + om-based workspace read + emit.
    # The stable/non-stable split below only adds the volatile Supervisor block,
    # logger fallback, and 'Your log Path' line for non-stable classes.
    ts = getattr(instance, 'system_started_at', None)
    if not isinstance(ts, str) or not ts:
        ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    meta_lines.append(f"- System: AgentCascade v{get_version()} — {ts}")

    working_dir = 'Unknown'
    extra_ro: list[str] = []
    extra_rw: list[str] = []
    try:
        om = getattr(pool, 'operation_manager', None)
        if om is not None:
            working_dir = str(getattr(om, 'base_dir', 'Unknown'))
            # Sort paths for deterministic output (KV cache prefix across retries)
            extra_ro = sorted([str(p) for p in getattr(om, 'extra_work_folders_ro', [])])
            extra_rw = sorted([str(p) for p in getattr(om, 'extra_work_folders_rw', [])])
    except Exception as e:
        logger.debug('Session metadata build failed: %s', e)
        working_dir = os.getcwd() if hasattr(os, 'getcwd') else 'Unknown'

    # BUG_0455: a restored session must show the folders IT was saved with, not the current
    # global operation_manager folders (the global can diverge from this session's saved set).
    # The stashed folder snapshot is applied AFTER the logger fallback below so it always wins
    # (the fallback can clobber the live-OM values when om is None). isinstance(dict) guard:
    # fresh instances have _saved_work_folders=None and MagicMock test doubles have an auto-attr
    # that is not a dict, so both fall through to the live OM.
    saved_folders = getattr(instance, '_saved_work_folders', None)

    if not stable:
        # Root agent only knows its supervisor is the user; sub-agents get their caller as supervisor.
        if instance.parent_instance is None:
            meta_lines.append('- Supervisor: User')
        else:
            supervisor = instance.parent_instance
            log_filename = _get_supervisor_log_filename(pool, supervisor)
            if log_filename:
                # The instance name is the resolvable identifier (send_message matches on it);
                # the filename is a log reference only. Label it "(log: …)" so it is not pasted
                # as the identifier (BUG_0094).
                meta_lines.append(f"- Supervisor: {supervisor} (log: {log_filename})")
            else:
                meta_lines.append(f"- Supervisor: {supervisor}")

        # Logger fallback: if operation_manager was unavailable, read from logger metadata.
        # Also fetch log_path for the per-run identity line (non-stable only).
        # Pre-initialised so the log-path line degrades to 'N/A' if pool.get_logger() fails.
        log_path = 'N/A'
        try:
            log_inst = pool.get_logger(inst_name, instance.agent_class)
            log_path = getattr(log_inst, 'log_path', 'Unknown')
            if om is None:
                working_dir = log_inst.data['metadata'].get('working_dir', 'Unknown')
                extra_ro = sorted(log_inst.data['metadata'].get('extra_work_folders_ro', []))
                extra_rw = sorted(log_inst.data['metadata'].get('extra_work_folders_rw', []))
        except (AttributeError, KeyError) as e:
            logger.debug('Logger metadata access failed for %s: %s', inst_name, e)

        # The per-run identity line must stay out of conversation[0] for stable classes.
        meta_lines.append(f"- Your log Path: {log_path}")

    # BUG_0455 / BUG_0530: the stashed folder snapshot is the authoritative set for THIS
    # session. Applied AFTER the logger fallback so it always wins — the fallback can
    # clobber the live-OM values when om is None, and the live OM can narrow after the
    # instance was created. This also carries a session's paths forward through a soul
    # refresh (the refresh stashes them from the existing prompt).
    if isinstance(saved_folders, dict):
        extra_ro = sorted(str(p) for p in saved_folders.get('ro', []))
        extra_rw = sorted(str(p) for p in saved_folders.get('rw', []))

    # Shared emit (all classes): Working Dir + Extra Paths.
    meta_lines.append(f"- Working Dir: {working_dir}")
    if extra_ro:
        meta_lines.append(f"- Extra Paths (Read-Only): {', '.join(extra_ro)}")
    if extra_rw:
        meta_lines.append(f"- Extra Paths (Read-Write): {', '.join(extra_rw)}")

    meta_lines.append(SESSION_METADATA_TRAILER)

    return '\n'.join(meta_lines)
