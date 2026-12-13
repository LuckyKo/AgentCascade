# BUG_0552 — Single source of truth for deferred CORE-tool membership.
#
# MCP tools have always been deferred behind ``tool_search``. BUG_0552 extends
# deferral to a small set of *core* tools (``dna.DEFERRED_TOOLS``) whose schema is
# expensive and whose use is rare, so paying for it on every LLM call is wasted
# tokens. A deferred core tool is omitted from the offered ``functions=`` set until
# ``tool_search`` unlocks it, exactly like an MCP tool.
#
# The critical property of this module: there must be exactly ONE place that decides
# "is tool X deferred for this agent". Before BUG_0552 the predicate was MCP-only and
# hardcoded at three independent consumers (offer path, the resources-block prompt,
# and tool_search's catalog/search). They must all agree, or a name can be advertised
# but never unlockable, or unlockable but never advertised — the exact failure this
# feature is meant to prevent. All three now call ``deferred_core_tools`` /
# ``is_deferred_tool`` with values from the SAME canonical ``agent_identity`` and the
# SAME effective-disabled set.
#
# See .agent_lessons/bug0552-deferral-three-consumer-seams.md and the BUG_0552 ticket.
from __future__ import annotations

import os

from agent_cascade.log import _AppLoggerProxy

logger = _AppLoggerProxy()

# Never deferrable: the discovery machinery itself plus the agent-spawn primitives.
# If ``tool_search`` could itself be deferred it would have no unlock path; if
# ``call_agent`` / ``dismiss_agent`` were deferred, an agent could not manage its
# sub-agents. A configured name in this set is ignored (with a one-shot warning).
PROTECTED_DEFERRED_TOOLS: frozenset[str] = frozenset({
    'tool_search', 'call_agent', 'dismiss_agent',
})

# Kill-switch (documented rollback): set AGENT_CASCADE_DEFERRED_CORE_TOOLS to a falsy
# token to defer nothing, restoring "all core tools always offered". Cached once —
# restart to change it (this is a prefix-stability feature; runtime flipping would
# bust every KV cache). Read lazily so tests can reset it via _reset_env_cache().
_TRUTHY = {'1', 'true', 'yes', 'on', ''}
_env_disabled_cache: 'bool | None' = None
_warned: set[str] = set()


def _reset_env_cache() -> None:
    """Reset the cached kill-switch + warn-once state (test isolation hook)."""
    global _env_disabled_cache
    _env_disabled_cache = None
    _warned.clear()


def _deferred_core_env_off() -> bool:
    global _env_disabled_cache
    if _env_disabled_cache is None:
        raw = os.environ.get('AGENT_CASCADE_DEFERRED_CORE_TOOLS', '1')
        _env_disabled_cache = raw.strip().lower() not in _TRUTHY
    return _env_disabled_cache


def agent_identity(template, instance=None) -> tuple[str, str]:
    """Canonical ``(agent_name, agent_type)`` for deferred/disabled resolution.

    Mirrors the extraction previously inlined in
    ``engine.helpers._get_active_functions_from_template``: read the template's
    ``name``/``agent_type``, falling back to ``instance.agent_class`` when the
    template lacks ``agent_type`` (defense-in-depth for dynamically loaded agents).
    Every consumer MUST route through here so the three deferred-set consumers
    resolve the identical class key (anti-drift).
    """
    agent_name = getattr(template, 'name', '') or ''
    agent_type = getattr(template, 'agent_type', '') or ''
    if not isinstance(agent_type, str):
        agent_type = ''
    if not agent_type and instance is not None:
        iac = getattr(instance, 'agent_class', None)
        if iac:
            agent_type = iac
    return agent_name, agent_type


def deferred_core_tools(agent_name: str = '', agent_type: str = '', pool=None, *,
                        disabled=None) -> frozenset[str]:
    """Effective per-agent set of deferred core tools.

    ``dna.DEFERRED_TOOLS`` minus this agent's disabled tools minus the PROTECTED set
    minus ``HIDDEN_OFFERED_TOOLS``. Only tools *enabled* for the class can be deferred
    (disabled/absent wins over deferred); protected names are never deferrable.

    Args:
        agent_name: Template/display name of the agent.
        agent_type: Agent type/class token.
        pool: Optional AgentPool — used only as the disabled source when ``disabled``
              is not supplied (reads the live UI per-agent map).
        disabled: Optional already-resolved disabled set for the agent. When given, it
              is used verbatim so the three consumers stay in lockstep with the
              enforcement gate (the offer path passes its own resolved set). When None,
              falls back to the pool's live UI-disabled map (for lightweight UI callers).

    Returns:
        A frozenset of core tool names eligible for deferral (before func_map scoping —
        callers intersect with their own ``function_map``). Always empty when the
        kill-switch is off, the list is empty, or every candidate is filtered out.
    """
    if _deferred_core_env_off():
        return frozenset()

    from agent_cascade.prompts.dna import DEFERRED_TOOLS
    if not DEFERRED_TOOLS:
        return frozenset()

    from agent_cascade.constants import HIDDEN_OFFERED_TOOLS

    if disabled is None:
        disabled = _disabled_from_pool_ui(agent_name, agent_type, pool)

    for name in DEFERRED_TOOLS:
        if name in PROTECTED_DEFERRED_TOOLS or name in HIDDEN_OFFERED_TOOLS:
            if name not in _warned:
                _warned.add(name)
                logger.warning(
                    'DEFERRED_TOOLS contains %r, which is %s and cannot be deferred — '
                    'ignoring it (see tool_deferral.PROTECTED_DEFERRED_TOOLS / '
                    'constants.HIDDEN_OFFERED_TOOLS).',
                    name,
                    'protected (the discovery/spawn path)' if name in PROTECTED_DEFERRED_TOOLS
                    else 'hidden/deprecated',
                )

    return frozenset(
        name for name in DEFERRED_TOOLS
        if name not in PROTECTED_DEFERRED_TOOLS
        and name not in HIDDEN_OFFERED_TOOLS
        and name not in disabled
    )


def _disabled_from_pool_ui(agent_name: str, agent_type: str, pool) -> set:
    """Live per-class UI-disabled set (the ``pool._ui_disabled_tools`` view).

    Used only when ``deferred_core_tools`` is called without a pre-resolved ``disabled``
    (UI/legacy views). The three load-bearing consumers pass their own resolved set.
    """
    if pool is None or not hasattr(pool, 'get_ui_disabled_tools_for_agent'):
        return set()
    return set(pool.get_ui_disabled_tools_for_agent(agent_name, agent_type) or [])


def is_deferred_tool(name: str, *, deferred_core) -> bool:
    """Deferred membership = MCP ∪ ``deferred_core``.

    Callers pass the agent's ``deferred_core`` (computed once per offer/build) — do NOT
    re-resolve per site, and do not call with a class-blind set on the prompt path.
    """
    from agent_cascade.tools.mcp_manager import MCPManager
    return MCPManager.is_mcp_tool(name) or name in deferred_core
