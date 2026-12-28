"""
Agent Factory — Unified tool registration and agent loading.

All agents are loaded from their soul.md files as standard Agent instances
(capable of spawning sub-agents). The "main orchestrator" is just one more
agent with its own soul.md, not a special class. Tool availability is
controlled via the disabled_tools policy, not by which loader function was used.
"""

from agent_cascade.log import logger
from agent_cascade.prompts.dna import user_approval_system_notice
from agent_cascade.settings import DEFAULT_WORKSPACE
from agent_cascade.soul_loader import create_agent_from_soul
from agent_cascade.tools.code_interpreter import CodeInterpreter
from agent_cascade.tools.custom import (Calculate, CodeMap, CopyFile, DeleteFile, EditFile, ForgetLast, Grep,
                                        ListAgents, ListDir, LoadSkill, ProposeSkill, ReadFile, ReadLogs, ReIndent,
                                        ScanSkills, ShellCmd, SyntaxCheck)
from agent_cascade.tools.custom import SystemInfo as _SystemInfo
from agent_cascade.tools.custom import ViewImage, ViewMedia, WriteFile
from agent_cascade.tools.custom.compression_tools import CompressContext
from agent_cascade.tools.web_extractor import WebExtractor
from agent_cascade.tools.web_search import WebSearch


def register_standard_tools(agent, agent_pool, agent_name: str):
    """
    Register the standard tool suite on an agent instance.

    Tool availability is driven by AVAILABLE_TOOLS in dna.py — edit that list to
    add/remove tools system-wide. Per-agent enable/disable is handled via the UI
    disabled_tools settings (applied at runtime by _get_active_functions_from_template).

    This is the SINGLE place where tool instances are created and wired
    to their agent_pool / agent_name.

    Args:
        agent: The agent to register tools on.
        agent_pool: The AgentPool instance (for file ops and approvals).
        agent_name: The role name (e.g. 'orchestrator', 'coder').
    """
    from agent_cascade.prompts.dna import AVAILABLE_TOOLS
    from agent_cascade.tools._agent_instance_proxy import _AgentInstanceFunctionProxy

    # ── Tool factory: maps tool name → (instance, needs_pool, needs_name) ──────
    # needs_pool  = set agent_pool attribute on the tool instance
    # needs_name  = set agent_name attribute on the tool instance
    tools_to_register = {}

    for tool_name in AVAILABLE_TOOLS:
        if tool_name == 'call_agent':
            tools_to_register[tool_name] = (_AgentInstanceFunctionProxy(tool_name), False, False)
        elif tool_name == 'send_message':
            from agent_cascade.tools.custom.send_message import SendMessage
            tools_to_register[tool_name] = (SendMessage(agent_pool=agent_pool), False, False)
        elif tool_name == 'dismiss_agent':
            tools_to_register[tool_name] = (_AgentInstanceFunctionProxy(tool_name), False, False)
        elif tool_name == 'call_cli_agent':
            tools_to_register[tool_name] = (_AgentInstanceFunctionProxy(tool_name), False, False)
        elif tool_name == 'read_file':
            t = ReadFile()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'view_image':
            t = ViewImage()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'view_media':
            t = ViewMedia()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'image_gen':
            from agent_cascade.tools.image_gen import ImageGen
            t = ImageGen()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'media_gen':
            from agent_cascade.tools.media_gen import MediaGen
            t = MediaGen()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'list_dir':
            t = ListDir()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'grep':
            t = Grep()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'write_file':
            t = WriteFile()
            tools_to_register[tool_name] = (t, True, True)
        elif tool_name == 'edit_file':
            t = EditFile()
            tools_to_register[tool_name] = (t, True, True)
        elif tool_name == 're_indent':
            t = ReIndent()
            tools_to_register[tool_name] = (t, True, True)
        elif tool_name == 'delete_file':
            t = DeleteFile()
            tools_to_register[tool_name] = (t, True, True)
        elif tool_name == 'copy_file':
            t = CopyFile()
            tools_to_register[tool_name] = (t, True, True)
        elif tool_name == 'compress_context':
            t = CompressContext()
            tools_to_register[tool_name] = (t, True, True)
        elif tool_name == 'shell_cmd':
            t = ShellCmd()
            tools_to_register[tool_name] = (t, True, True)
        elif tool_name == 'read_logs':
            t = ReadLogs()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'code_map':
            t = CodeMap()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'forget_last':
            # Hidden tool: registered here but intentionally excluded from AVAILABLE_TOOLS in dna.py.
            t = ForgetLast()
            tools_to_register[tool_name] = (t, True, True)
        elif tool_name == 'code_interpreter':
            # Code interpreter needs special setup with operation_manager
            try:
                om = agent_pool.operation_manager
                if om is not None:
                    code_cfg = {'work_dir': str(om.base_dir)}
                    if hasattr(om, 'extra_work_folders_ro') and om.extra_work_folders_ro:
                        code_cfg['extra_work_folders_ro'] = [str(p) for p in om.extra_work_folders_ro]
                    if hasattr(om, 'extra_work_folders_rw') and om.extra_work_folders_rw:
                        code_cfg['extra_work_folders_rw'] = [str(p) for p in om.extra_work_folders_rw]
                    if not code_cfg.get('extra_work_folders_ro') and not code_cfg.get('extra_work_folders_rw'):
                        logger.debug('CodeInterpreter: No extra work folders configured (RO/RW)')
                    t = CodeInterpreter(cfg=code_cfg)
                    t._operation_manager = om
                    tools_to_register[tool_name] = (t, False, False)
                else:
                    logger.warning('Skipping CodeInterpreter for agent %s: operation_manager is None', agent_name)
            except Exception as e:
                logger.warning(f"Failed to load CodeInterpreter for agent {agent_name}: {e}")
        elif tool_name == 'web_search':
            tools_to_register[tool_name] = (WebSearch(), False, False)
        elif tool_name == 'web_extractor':
            tools_to_register[tool_name] = (WebExtractor(cfg={'work_dir': DEFAULT_WORKSPACE}), False, False)
        elif tool_name == 'system_info':
            tools_to_register[tool_name] = (_SystemInfo(agent_pool=agent_pool), False, False)
        elif tool_name == 'calculate':
            tools_to_register[tool_name] = (Calculate(), False, False)
        elif tool_name == 'syntax_check':
            t = SyntaxCheck()
            tools_to_register[tool_name] = (t, True, False)
        elif tool_name == 'scan_skills':
            t = ScanSkills(agent_pool=agent_pool)
            tools_to_register[tool_name] = (t, False, False)
        elif tool_name == 'propose_skill':
            t = ProposeSkill(agent_pool=agent_pool)
            tools_to_register[tool_name] = (t, False, False)
        elif tool_name == 'load_skill':
            t = LoadSkill(agent_pool=agent_pool)
            tools_to_register[tool_name] = (t, False, False)
        elif tool_name == 'tool_search':
            from agent_cascade.tools.search_tools.tool_search import ToolSearch
            tools_to_register[tool_name] = (ToolSearch(), False, False)
        else:
            logger.debug("Unknown tool '%s' in AVAILABLE_TOOLS — skipping", tool_name)

    # Soft-deprecated redirect stub. 'list_agents' is registered here (NOT via
    # AVAILABLE_TOOLS) so it stays in function_map and callable — stale calls from
    # older prompts/soul files resolve to the redirect notice and
    # test_unified_system.test_orchestrator_has_core_tools keeps passing. It is kept
    # OUT of the model's offered set via constants.HIDDEN_OFFERED_TOOLS (subtracted in
    # engine.helpers.order_offered_tool_names). Delete this line together with the
    # ListAgents class at hard removal (Step 3).
    tools_to_register['list_agents'] = (ListAgents(agent_pool=agent_pool), False, False)

    # Wire up all registered tools into the agent's function_map
    for name, (instance, needs_pool, needs_name) in tools_to_register.items():
        if instance is not None:
            if needs_pool and hasattr(instance, 'agent_pool'):
                instance.agent_pool = agent_pool
            if needs_name and hasattr(instance, 'agent_name'):
                instance.agent_name = agent_name
            agent.function_map[name] = instance

    # GGE bridge tool (Phase 4 tweak 3): only when a bridge is configured. Loaded from
    # GGE_SCENE_TOOL_PATH (the GGE-side gge_ac/tools/gge_scene.py) so AC core stays
    # GGE-agnostic; the @register_tool decorator registers it in TOOL_REGISTRY.
    # Executing point: after the AVAILABLE_TOOLS loop above, not a declaration.
    import os as _os
    if _os.getenv('GGE_BRIDGE_URL'):
        _scene_path = _os.getenv('GGE_SCENE_TOOL_PATH')
        if _scene_path:
            try:
                import importlib.util as _ilu
                _spec = _ilu.spec_from_file_location('gge_scene_tool', _scene_path)
                _mod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                from agent_cascade.tools.base import TOOL_REGISTRY
                _cls = TOOL_REGISTRY.get('gge_scene') or getattr(_mod, 'GgeSceneTool', None)
                if _cls is not None:
                    agent.function_map['gge_scene'] = _cls()
                else:
                    logger.warning('gge_scene: no GgeSceneTool registered from %s', _scene_path)
            except Exception as e:  # noqa: BLE001
                logger.warning('gge_scene registration failed (%s): %s', _scene_path, e)
        else:
            logger.debug('GGE_BRIDGE_URL set but GGE_SCENE_TOOL_PATH unset — gge_scene skipped')

    # ── User approval system notice ──
    agent.system_message += user_approval_system_notice


def load_agent(agent_pool, agent_name: str, llm_cfg: dict = None):
    """
    Load any agent (including the orchestrator) from its soul.md.

    Every agent is a standard Agent instance — fully capable of spawning and
    managing sub-agents. The "main orchestrator" is just another agent
    whose soul.md gives it a supervisor personality.

    Args:
        agent_pool: The AgentPool instance.
        agent_name: The agent's role name (e.g. 'orchestrator', 'coder').
        llm_cfg: LLM config used when APIRouter is not active.

    Returns:
        Fully configured Agent instance with tools registered.
    """
    import copy

    # Ensure each agent gets its own distinct LLM instance config
    # to avoid state bleed across parallel threads.
    if agent_pool.api_router is not None:
        agent_llm_cfg = agent_pool.api_router.get_llm_config(agent_name)
    else:
        agent_llm_cfg = llm_cfg or agent_pool.llm_cfg

    # Validate that we have a usable LLM config before proceeding
    if agent_llm_cfg is None:
        raise ValueError(f"No LLM configuration available for agent '{agent_name}'. "
                         'Pass llm_cfg to load_agent() or provide it when constructing AgentPool.')

    # Deepcopy to prevent shared references in the LLM object tree
    agent_llm_cfg = copy.deepcopy(agent_llm_cfg)

    soul_path = agent_pool.agents_dir / f'{agent_name}_soul.md'

    if soul_path.exists():
        agent, config = create_agent_from_soul(
            agent_llm_cfg,
            str(soul_path),
            role_name=agent_name,
        )
    else:
        # Fallback: no soul.md — create with a generic prompt
        from agent_cascade.agents import Assistant

        config = {}
        system_prompt = _default_agent_prompt(agent_pool, agent_name)
        agent = Assistant(
            llm=agent_llm_cfg,
            name=agent_name.replace('_', ' ').title(),
            description=f"{agent_name.replace('_', ' ').title()} agent",
            system_message=system_prompt,
            function_list=[],
        )
        agent.agent_type = agent_name.replace('_',
                                              ' ').title()  # Mirrors main branch — needed for disabled_tools lookup
        agent.agent_configs = {agent_name: config}
        agent.base_system_message = system_prompt

    # ── Full tool suite (same for every agent) ──
    register_standard_tools(agent, agent_pool, agent_name)

    return agent


# ── Convenience wrappers ────────────────────────────────────────────────────────


def load_orchestrator_agent(agent_pool, llm_cfg: dict):
    """Load the orchestrator agent. Delegates to load_agent('orchestrator')."""
    return load_agent(agent_pool, 'orchestrator', llm_cfg)


def load_agent_template(agent_pool, agent_name: str, llm_cfg: dict):
    """Load an agent template. Delegates to load_agent()."""
    return load_agent(agent_pool, agent_name, llm_cfg)


def _default_agent_prompt(agent_pool, agent_name: str) -> str:
    """Fallback system prompt when no soul.md exists."""
    prompt = f"""You are {agent_name.replace('_', ' ').title()}, an AI assistant that can coordinate with specialized agent instances.

Available sub-agents:
"""
    for name in agent_pool.list_agents():
        info = agent_pool.get_agent_info(name)
        if info:
            prompt += f"\n- **{info['name']}**: {info['tagline']}"

    prompt += """

Tools:
- call_agent: Delegate tasks to a specialized sub-agent
- dismiss_agent: Clear a sub-agent's conversation context
- system_info(help="agents"): List agent classes with their taglines and active tools

Example of delegating a task:
{"name": "call_agent", "arguments": {"agent_class": "coder", "instance_name": "worker1", "task": "Write a script"}}
"""
    return prompt
