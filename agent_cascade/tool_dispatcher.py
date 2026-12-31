"""
ToolDispatcher — tool execution and call_agent routing for the AgentCascade engine.

Handles all tool dispatch (generic tools, call_agent, call_cli_agent,
compress_context, dismiss_agent) and the holder-DMS bounded-tool marker.

Design Pattern: Lazy Initialization (same as AgentLifecycleManager, CompressionHandler)
- __init__ receives pool only
- set_engine() called after ExecutionEngine construction completes
- self.engine property raises RuntimeError if accessed before initialization
"""

import os
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, List, Optional, Tuple

if TYPE_CHECKING:
    from agent_cascade.execution_engine import ExecutionEngine
    from agent_cascade.agent_instance import AgentInstance

from agent_cascade.agent_instance import ACTIVE_STATES, is_quick_job_instance
from agent_cascade.api_router_pkg.normalization import normalize_api_base
from agent_cascade.exceptions import AgentTerminatedError, ToolArgumentValidationError
from agent_cascade.log import logger
from agent_cascade.slot_yield_utils import resolve_effective_slot_info, yield_caller_slot
from agent_cascade.steering_provenance import SENDER_KIND_AGENT, enqueue_steering_message
from agent_cascade import crash_forensics

# Tail-inclusive DMS shield margin for call_cli_agent: the enforced wall-clock is the CLI timeout
# PLUS the kill+persist teardown tail (_kill_container is capped at 15s), so the holder-DMS shield
# must outlive the whole span or a run that actually times out gets killed mid-teardown. Used by
# _resolve_cli_timeout / the call_cli_agent dispatch branch.
_CLI_AGENT_TEARDOWN_MARGIN_S = 20.0

# ── ToolDispatcher Class ─────────────────────────────────────────────────────


class ToolDispatcher:
    """Dispatches tool calls to appropriate handlers.

    This class handles:
    - Tool execution routing (execute_tool -> _handle_* methods)
    - call_agent sync/async paths (_run_child_sync, _run_child_async)
    - dismiss_agent logic
    - compress_context delegation to CompressionHandler

    Usage:
        dispatcher = ToolDispatcher(pool)
        engine.tool_dispatcher.set_engine(engine)  # Two-phase init
        result = dispatcher.execute_tool(instance, tool_name, args, ...)
    """

    def __init__(self, pool):
        """Initialize with pool reference only (lazy engine initialization).

        Args:
            pool: AgentPool for template lookup and agent management
        """
        self.pool = pool
        self._engine = None  # Lazy initialization

    @property
    def engine(self) -> 'ExecutionEngine':
        """Get engine reference, raising RuntimeError if not set."""
        if self._engine is None:
            raise RuntimeError('ToolDispatcher._engine not set — call set_engine() first')
        return self._engine

    def set_engine(self, engine: 'ExecutionEngine') -> None:
        """Set engine reference after all handlers constructed (two-phase init)."""
        self._engine = engine

    # ── State Save/Restore Helpers ────────────────────────────────────────────

    def _save_parent_state_before_delegation(self, instance: 'AgentInstance') -> 'KvSaveResult':
        """Save the parent's state before delegating via call_agent.

        Returns a classified :class:`state_ops.KvSaveResult` (BUG_0481): the caller logs a
        WARNING on a genuine ``failed`` save (best-effort — a failure never blocks the
        child, which just starts cold) and stays quiet on ``skipped`` (not applicable).
        Never raises.
        """
        from agent_cascade.state_ops import KvSaveResult, save_instance_state_result

        try:
            return save_instance_state_result(instance)
        except Exception as e:
            logger.warning('[STATE_SAVE] Exception saving state for %s: %s', instance.instance_name, e)
            return KvSaveResult(False, 'failed', str(e), 'transient')

    # ── Session Name Resolution ───────────────────────────────────────────────

    def _resolve_session_name(self, instance: 'AgentInstance') -> str:
        """Get the session name (root instance name) for an agent instance.

        Walks up the parent chain to find the root instance (no parent).
        The root instance's name is the session name used for shared resources
        like code interpreter containers.
        """
        current = instance
        for _ in range(10):  # Max nesting depth guard (AGENT_MAX_NESTING_DEPTH is 10)
            if current.parent_instance is None:
                break
            parent_inst = self.pool.get_instance(current.parent_instance)
            if parent_inst is None:
                break
            current = parent_inst
        return current.instance_name

    # ── Slot Key Computation ─────────────────────────────────────────────────

    def _compute_slot_key(self, agent_class: str, instance_name: Optional[str] = None) -> Optional[str]:
        """Compute the scheduler pool key for an agent class (cursor-aware).

        Uses the same cursor-aware effective slot resolution as slot acquisition
        (``get_effective_slot_info`` with a chain-head fallback) and keeps the
        normalized scheduler key space: ``'_shared_sequential_slot_'`` for conc=0,
        otherwise ``normalize_api_base(api_base)``. When a resolved dict carries
        ``needs_slot`` but no usable ``slot_key``, the key is reconstructed from
        ``is_sequential``/``concurrency_limit``/``api_base``; when no resolver produces a
        usable dict (minimal routers, or malformed slot-info), the legacy accessors are
        consulted as the final fallback.

        Args:
            agent_class: The agent class name.
            instance_name: Optional instance name whose endpoint cursor rotates the chain.

        Returns:
            Slot key string (or None when the effective endpoint needs no slot).
        """
        router = self.pool.api_router
        if not router:
            return 'unknown'

        slot_info = resolve_effective_slot_info(router, agent_class, instance_name=instance_name)
        if slot_info is not None:
            if not slot_info.get('needs_slot'):
                return None
            slot_key = slot_info.get('slot_key')
            if slot_key:
                return slot_key
            if slot_info.get('is_sequential') or slot_info.get('concurrency_limit') == 0:
                return '_shared_sequential_slot_'
            concurrency = slot_info.get('concurrency_limit')
            api_base = slot_info.get('api_base') or ''
            if isinstance(concurrency, int) and concurrency > 0 and api_base:
                return normalize_api_base(api_base)

        # Minimal-router fallback (legacy accessors only).
        concurrency = router.get_effective_concurrency(agent_class)
        llm_cfg = router.get_llm_config(agent_class)
        api_base = llm_cfg.get('api_base') or llm_cfg.get('model_server', 'unknown')

        is_sequential = (concurrency == 0)
        return '_shared_sequential_slot_' if is_sequential else normalize_api_base(api_base)

    # ── Holder-DMS Bound Resolution (t292) ────────────────────────────────────

    def _dms_cap_bound(self) -> float:
        """Settings fallback cap for a marker whose tool declares no finite bound.

        Guarantees every carried marker bound is finite, so the DMS can still terminate a
        genuine wedge past it (never an infinite escape hatch).
        """
        return float(getattr(self.pool.settings, 'holder_dms_max_bound_s', 900.0) or 900.0)

    def _resolve_cli_timeout(self, resolved) -> Tuple[int, bool]:
        """Effective call_cli_agent wall-clock timeout (seconds), shared by the DMS marker (bound) and
        the handler (enforced timeout) so the two can never drift. Mirrors the original `or` semantics:
        a falsy/omitted 'timeout' falls back to settings.cli_agent_timeout. Returns (value, ok); ok is
        False when a present, non-falsy 'timeout' is non-numeric OR ints to a value < 1 (the value then
        falls back to the settings default — the handler rejects the call; the marker just uses value as
        a safe bound)."""
        default = getattr(self.pool.settings, 'cli_agent_timeout', 1800)
        raw = resolved.get('timeout') or default
        try:
            t = int(raw)
        except (TypeError, ValueError):
            return int(default), False
        return t, t >= 1

    def _validate_tool_args(self, tool_obj, tool_name: str, args) -> None:
        """Tool-argument dispatch gate.

        Validates ``args`` against ``tool_obj``'s schema BEFORE execution. Gated by the
        ``TOOL_ARG_VALIDATION_ENFORCED`` kill-switch; MCP tools additionally honor
        ``TOOL_ARG_VALIDATION_MCP``. A tool may opt out via ``arg_gate`` ('skip' = never gate,
        'lenient' = log a rejection but don't raise). A schema-invalid tool (jsonschema.SchemaError)
        is logged and skipped (the tool is broken, not the caller). On an enforce rejection we raise
        ``ToolArgumentValidationError`` (D2: log + telemetry only, no result-text note).
        """
        from agent_cascade import settings
        from agent_cascade.tools.mcp_manager import MCPManager
        import jsonschema

        if not settings.TOOL_ARG_VALIDATION_ENFORCED or tool_obj is None:
            return
        gate = getattr(tool_obj, 'arg_gate', 'enforce')
        if gate == 'skip':
            return
        if settings.TOOL_ARG_VALIDATION_MCP is False and MCPManager.is_mcp_tool(tool_name):
            return
        params = getattr(tool_obj, 'parameters', None)
        if not isinstance(params, (dict, list)) or not params:
            return
        try:
            tool_obj.validate_args(args)
            return
        except jsonschema.SchemaError as e:
            logger.warning('[arg-gate] %s schema invalid, skipping gate: %s', tool_name, e)
            return
        except jsonschema.ValidationError as e:
            err = ToolArgumentValidationError(f"invalid parameters for tool '{tool_name}': {e.message}", tool_name=tool_name, reason='type_mismatch', received=args)
        except ToolArgumentValidationError as e:
            err = e
        if gate == 'lenient':
            logger.warning('[arg-gate] %s lenient arg rejection (logged only): %s', tool_name, err)
            return
        logger.info('[arg-gate] %s rejected: reason=%s', tool_name, err.reason)  # D2 log+telemetry
        raise err

    def _resolve_dms_bound(self, tool_obj, tool_name: str, resolved, instance) -> float:
        """Resolve a sync tool's DMS bound at the dispatch boundary (t292).

        Prefers the tool's own config-driven ``dms_bound()``; falls back to the settings cap
        when the tool declares no finite bound or ``dms_bound()`` raises. The returned bound is
        always finite so the carried marker can never shield a holder forever.
        """
        if tool_obj is not None:
            try:
                bound = tool_obj.dms_bound(resolved, instance)
            except Exception as e:
                logger.debug('[dms_bound] %s.dms_bound() raised: %s — using cap', tool_name, e)
                bound = None
            if bound is not None:
                return float(bound)
        return self._dms_cap_bound()

    @contextmanager
    def _bounded_blocking_tool(self, instance: 'AgentInstance', tool_name: str, bound: float):
        """Mark the instance as inside a bounded blocking tool (holder-DMS exclusion).

        Saves and restores the prior _in_blocking_tool value, re-stamps
        last_activity on exit. Used by call_cli_agent, compress_context,
        generic tools, and the lazy-MCP pre-flight.
        """
        prev = instance._in_blocking_tool
        instance._in_blocking_tool = (tool_name, time.monotonic(), bound)
        try:
            yield
        finally:
            instance._in_blocking_tool = prev
            self.pool._mark_activity(instance.instance_name)

    # ── Main Tool Execution Entry Point ──────────────────────────────────────

    def execute_tool(self,
                     instance: 'AgentInstance',
                     tool_name: str,
                     tool_args: Any,
                     llm_messages: List[Any],
                     function_id: Optional[str] = None,
                     is_first_ca: bool = True,
                     is_last_ca: bool = True,
                     is_first_vram: bool = True,
                     is_last_vram: bool = True,
                     is_first_guard: bool = True,
                     is_last_guard: bool = True) -> str:
        """Execute a tool by name.

        This is the main routing method that dispatches to appropriate handlers:
        - call_agent → handle_call_agent()
        - dismiss_agent → handle_dismiss_agent()
        - compress_context → CompressionHandler.handle_compress_tool()
        - Generic tools → template._call_tool()

        Args:
            instance: The agent calling the tool
            tool_name: Name of the tool to execute
            tool_args: Arguments for the tool (str or dict)
            llm_messages: Current conversation messages
            function_id: The LLM's tool_call_id for this tool call (optional)
            is_first_ca, is_last_ca, is_first_vram, is_last_vram, is_first_guard, is_last_guard: batch-position
                flags computed once by the dispatch loop; default True = unchanged single-call behavior.

        Returns:
            Tool execution result as a string
        """
        # Resolve placeholders once (shared by all branches); the generic branch
        # may early-return on a failed parse without caching.
        resolved = self.engine._resolve_placeholders(tool_args, instance.instance_name, tool_name)

        if tool_name == 'call_agent':
            if resolved is None:
                logger.warning('_resolve_placeholders returned None for %s', instance.instance_name)
            result = self.handle_call_agent(resolved, llm_messages, instance, function_id=function_id,
                                            is_first_ca=is_first_ca, is_last_ca=is_last_ca)
            logger.debug('handle_call_agent returned type=%s', type(result).__name__)
            self.engine._cache_tool_args(instance.instance_name, tool_name, resolved)
            return result
        elif tool_name == 'dismiss_agent':
            result = self.handle_dismiss_agent(resolved, instance)
            self.engine._cache_tool_args(instance.instance_name, tool_name, resolved)
            return result
        elif tool_name == 'call_cli_agent':
            # call_cli_agent (sync) blocks the holder for up to the CLI timeout (the container is
            # hard-killed at that bound), so mark it as a legitimately-bounded blocking tool — same
            # defect class as compress_context (t292) — so the holder-side DMS does not terminate a
            # holder mid-run. Bound = effective timeout + _CLI_AGENT_TEARDOWN_MARGIN_S (tail-inclusive:
            # a run that times out is still blocked in _kill_container/_persist_log); deliberately NOT
            # capped at holder_dms_max_bound_s. Async launches return fast; cleared in finally.
            cli_timeout, _ = self._resolve_cli_timeout(resolved)
            cli_bound = float(cli_timeout) + _CLI_AGENT_TEARDOWN_MARGIN_S
            with self._bounded_blocking_tool(instance, 'call_cli_agent', cli_bound):
                result = self.handle_call_cli_agent(resolved, instance)
            self.engine._cache_tool_args(instance.instance_name, tool_name, resolved)
            return result
        elif tool_name == 'compress_context':
            # compress_context runs synchronously inline (compression/handler.py) and does NOT set
            # _llm_call_active on the holder, so a long forced compression is otherwise DMS-vulnerable
            # (plan t292 — same defect class). Mark it with the settings cap (compression is bounded by
            # its own LLM call, not a tool-declared bound) and clear in finally.
            with self._bounded_blocking_tool(instance, 'compress_context', self._dms_cap_bound()):
                result = self.engine.compression_handler.handle_compress_tool(resolved, instance, instance.instance_name)
            self.engine._cache_tool_args(instance.instance_name, tool_name, resolved)
            return result
        else:
            # Standard tool execution via template's function_map
            template = self.pool.get_template(instance.agent_class)
            if not template:
                raise ValueError(f"No template for agent class {instance.agent_class}")

            # ── Lazy MCP on-use connect: connect a parked server BEFORE its
            # tool is invoked. _call_tool re-reads function_map, so replacing the stub with the
            # live tool here is picked up in THIS same call. This is the mandatory correctness
            # backstop: a session reload re-offers previously discovered MCP tools with NO
            # tool_search this session, so the tool_search unlock trigger alone is insufficient.
            # Self-gated on the knob + best-effort: a failed/timeout connect leaves the stub, which
            # returns the graceful 'disconnected' error (no wedge, no turn kill).
            self._maybe_lazy_connect_mcp(instance, tool_name)

            # tool_obj resolved UP FRONT so the arg-gate can run on it even when the
            # placeholder pass failed to parse (resolved is None → gate the RAW string).
            tool_obj = getattr(template, 'function_map', {}).get(tool_name)

            # ── Tool-argument dispatch gate ──
            # Validate arguments BEFORE execution. On a successful parse we gate the resolved dict;
            # on a failed parse (resolved is None) we gate the RAW tool_args string, which restores
            # the truncation/brace-balance precheck and its self-diagnosing message. A gate
            # rejection raises ToolArgumentValidationError, caught by tool_execution's dedicated
            # except-clause → 'ERROR: ...' + tool_success=False. Only if the gate somehow PASSES
            # on the raw string do we fall through to today's generic JSON error below.
            self._validate_tool_args(tool_obj, tool_name, tool_args if resolved is None else resolved)
            if resolved is None:
                return f"Error: Invalid JSON arguments for tool '{tool_name}'."

            # ── Holder-DMS bounded-tool exclusion (t292): SINGLE WRITER at the dispatch boundary ──
            # Every generic sync tool flows through this one branch. Mark the holder as mid a
            # legitimately-bounded sync tool so the holder-side DMS excludes it while
            # (now - start) < bound. The bound is the tool's config-driven dms_bound(); tools that
            # declare no finite bound fall back to the settings cap so an unbounded marker can never
            # shield forever. Set BEFORE the call, cleared in finally (ALWAYS, even on exception) —
            # this replaces the scattered per-tool marker sites (shell/media/image) that were
            # AttributeError-prone. The marker exists ONLY while actually inside _call_tool, so it
            # never fires between LLM attempts (the retry-loop wedge stays terminated).
            bound = self._resolve_dms_bound(tool_obj, tool_name, resolved, instance)
            with self._bounded_blocking_tool(instance, tool_name, bound):
                result = template._call_tool(
                    tool_name,
                    resolved,
                    agent_instance_name=instance.instance_name,
                    agent_obj=self.engine,
                    messages=llm_messages,
                    session_name=self._resolve_session_name(instance),
                    is_first_vram=is_first_vram,
                    is_last_vram=is_last_vram,
                    is_first_guard=is_first_guard,
                    is_last_guard=is_last_guard,
                )
            self.engine._cache_tool_args(instance.instance_name, tool_name, resolved)
            return result

    def _maybe_lazy_connect_mcp(self, instance, tool_name: str) -> None:
        """Pre-flight for lazy MCP connect: ensure a parked server is connected before use.

        If `tool_name` is an MCP tool whose server is currently PARKED, connect that server
        (bounded, single-flight via MCPManager.ensure_connected) before `_call_tool` runs, so
        the live tool replaces the stub in function_map in this same call (fncall_agent
        re-reads function_map at call time). Wrapped in its OWN `_in_blocking_tool` bound,
        derived from the SAME connect timeout (mcp_manager.lazy_connect_dms_bound) so the
        holder is never DMS-terminated mid-connect-tail — that would wedge the turn (the
        coupling the directive calls out). Self-gated on settings.MCP_LAZY_CONNECT: with the
        kill-switch off this is a no-op, so the eager path is untouched.

        Best-effort: NEVER raises into the dispatcher — any failure leaves the stub in place,
        and `_call_tool` returns the graceful 'MCP server disconnected' error instead of
        killing the turn.
        """
        from agent_cascade import settings
        if not settings.MCP_LAZY_CONNECT:
            return
        from agent_cascade.tools.mcp_manager import MCPManager, lazy_connect_dms_bound
        try:
            if not MCPManager.is_mcp_tool(tool_name):
                return
            mgr = MCPManager()
            server = mgr.server_for_tool(tool_name)
            if server is None or not mgr.is_parked(server):
                return  # not an MCP tool / unknown server / already connected/connecting/off
            bound = lazy_connect_dms_bound()
            with self._bounded_blocking_tool(instance, f'mcp:{server}', bound):
                connected = mgr.ensure_connected(server, pool=self.pool)
            if not connected:
                logger.debug('[lazy-mcp] on-use connect of %r failed (degrading to stub error)', server)
        except Exception as e:  # noqa: BLE001 — pre-flight must never break the tool call
            logger.debug('[lazy-mcp] pre-flight connect for %r failed: %s', tool_name, e)

    # ── call_cli_agent Handler ───────────────────────────────────────────────

    def _resolve_cli_rw_path(self, path: str, instance: 'AgentInstance') -> str:
        """Validate one ``call_cli_agent`` host path as RW-allowed (single source of truth).

        Allowed = the agent's default workspace or one of its extra RW paths; a read-only path
        or any path outside the agent's allowed base raises ``ValueError``.
        """
        op_manager = getattr(self.pool, 'operation_manager', None)
        return str(op_manager._resolve_path(path, mode='rw',
                                            instance_name=instance.instance_name))

    @staticmethod
    def _coerce_extra_cli_paths(raw: Any) -> list[str]:
        """Normalize the optional ``extra_paths`` arg to a list of non-empty host-path strings."""
        if raw is None:
            return []
        if isinstance(raw, str):
            import json
            raw = json.loads(raw)
        if not isinstance(raw, list):
            raise ValueError("'extra_paths' must be a JSON array of host paths.")
        paths = []
        for p in raw:
            if not isinstance(p, str) or not p.strip():
                raise ValueError("'extra_paths' entries must be non-empty strings.")
            paths.append(p)
        return paths

    def handle_call_cli_agent(self, resolved: dict, instance: 'AgentInstance') -> str:
        """Run ONE external AI coding CLI one-shot, with full gating. Additive; never
        touches slot/KV machinery (unlike call_agent). Gating order (plan §3.4/§5):
        registry → nesting → workspace → posture/timeout → preflight → approval →
        spawn. The returned string is returned UNWRAPPED — the
        universal `_UNTRUSTED_TOOLS` wrap site (tool_execution._wrap_untrusted) trusts it.
        """
        from agent_cascade.engine.cli_agent_adapters import HarnessNotFoundError, get_adapter
        from agent_cascade.engine.cli_agent_runner import (
            cli_agent_status, run_cli_agent, prepare_cli_agent_run, format_cli_result_message, CliAgentResult)
        import json

        # Status/introspection short-circuit: never spawns, ignores harness/task, returns a
        # per-harness readiness snapshot. Placed first so a status-only call (schema now has
        # required=[]) does not trip the harness/task validation below.
        if resolved.get('status'):
            return json.dumps(cli_agent_status(self.pool), indent=2)

        # Background-run control: a launched run addressed by tool_id. Routed BEFORE the
        # harness/task validation because control calls carry no harness — the verb travels in
        # 'task' (__status / __kill). Results are returned to the dispatcher and trust-wrapped
        # there, so the tracker's get_status/kill_task deliberately do NOT wrap them.
        tool_id = resolved.get('tool_id')
        if tool_id is not None:
            tracker = getattr(self.pool, '_cli_agent_tracker', None)
            if tracker is None:
                return 'Error: no background call_cli_agent runs are available to control.'
            try:
                tid = int(tool_id)
            except (TypeError, ValueError):
                return "Error: 'tool_id' must be an integer Tool ID from a launched run."
            verb = (resolved.get('task') or '').strip().lower()
            if verb == '__kill':
                return tracker.kill_task(instance.instance_name, tid)
            if verb == '__status':
                return tracker.get_status(instance.instance_name, tid)
            return ("Guidance: when 'tool_id' is set, 'task' must be '__status' (check status/output) "
                    "or '__kill' (terminate the run). To launch a new run, omit 'tool_id'.")

        harness = resolved.get('harness')
        task = resolved.get('task')
        if not isinstance(harness, str) or not isinstance(task, str) or not task.strip():
            return "Error: call_cli_agent requires a 'harness' and a non-empty 'task' (or status=True)."

        # 1. Registry resolution (unknown harness never reaches the gating path).
        try:
            adapter = get_adapter(harness)
        except HarnessNotFoundError as e:
            return f"Error: {e}"

        # 2. Nesting-depth guard (same primitive as call_agent).
        caller_depth = getattr(self.pool.get_instance(instance.instance_name), '_nest_depth', 0)
        if err := self._check_nesting_depth(instance, caller_depth + 1):
            return err

        # 3. Workspace resolution — must stay within the agent's RW-allowed base. Each optional
        #    extra path is validated exactly like the primary; duplicates of the primary are
        #    dropped (same realpath) so a host dir is never double-mounted.
        op_manager = getattr(self.pool, 'operation_manager', None)
        workspace = resolved.get('workspace') or getattr(self.pool.settings, 'default_workspace', None)
        if not workspace:
            return 'Error: call_cli_agent could not resolve a workspace.'
        try:
            ws_path = self._resolve_cli_rw_path(workspace, instance)
        except ValueError as e:
            return f"Error: workspace not permitted: {e}"
        try:
            extra_inputs = self._coerce_extra_cli_paths(resolved.get('extra_paths'))
        except ValueError as e:
            return f"Error: invalid extra_paths: {e}"
        extra_ws_paths = []
        primary_real = os.path.realpath(ws_path)
        for extra in extra_inputs:
            try:
                extra_path = self._resolve_cli_rw_path(extra, instance)
            except ValueError as e:
                return f"Error: extra path not permitted: {e}"
            if os.path.realpath(extra_path) == primary_real:
                continue
            extra_ws_paths.append(extra_path)

        # 4. Posture + timeout (Phase 0: only the default-safe 'acceptEdits' posture). The posture
        #    is a fixed constant — the deprecated caller-facing 'permission_posture' argument was
        #    removed from the LLM-facing schema (token waste); internal posture→flags resolution
        #    (resolve_posture_flags) is unchanged.
        posture = 'acceptEdits'
        timeout, timeout_ok = self._resolve_cli_timeout(resolved)
        if not timeout_ok:
            return "Error: 'timeout' must be a positive integer (seconds)."

        # 5. Preflight — presence probe BEFORE approval, so we never prompt for a
        #    harness that is not installed (cheaper than a wasted approval round-trip).
        if not adapter.preflight():
            return f"Harness CLI for '{harness}' is not installed on the host; nothing was spawned."

        # 6. User approval (skipped when the path is already auto-approved for this agent).
        if op_manager is not None and not op_manager._is_auto_approved(ws_path, instance.instance_name):
            approved, reason = op_manager.request_user_approval(
                agent_name=instance.instance_name, tool_name='call_cli_agent',
                tool_args=resolved,
                description=f"Run external CLI '{harness}' one-shot in workspace '{ws_path}'.")
            if not approved:
                return f"User denied call_cli_agent: {reason}"

        # 7. Async launch: run the shared post-gate prep, then hand to the background tracker.
        #    The gates above (registry/nesting/workspace/posture/timeout/preflight/approval)
        #    have already been evaluated synchronously, so async and sync share identical
        #    authorization. Only the actual spawn differs (background vs. blocking).
        #    Default is async: external CLIs are background-friendly, so a launch returns a
        #    Tool ID immediately and the completion is auto-delivered (pass execution_mode="sync"
        #    to block inline).
        execution_mode = resolved.get('execution_mode') or 'async'
        if execution_mode == 'async':
            tracker = getattr(self.pool, '_cli_agent_tracker', None)
            if tracker is None:
                return 'Error: async execution is unavailable (no cli agent tracker on this pool).'
            try:
                prepared = prepare_cli_agent_run(adapter=adapter, harness=harness, task=task,
                                                 workspace=ws_path, permission_posture=posture,
                                                 pool=self.pool, caller_name=instance.instance_name,
                                                 extra_paths=extra_ws_paths,
                                                 model=resolved.get('model'))
            except HarnessNotFoundError as e:  # preflight race / direct-runner edge
                return f"Error: {e}"
            except Exception as e:  # noqa: BLE001
                logger.exception('call_cli_agent async prepare failed for %s', harness)
                return f"Error: call_cli_agent ({harness}) failed to prepare: {e}"
            if prepared.early_result is not None:  # decided without spawning (e.g. harness disabled)
                return format_cli_result_message(harness, prepared.early_result)
            try:
                tool_id, pid, completed_early, rc, log_path, early_out = tracker.launch(
                    agent_name=instance.instance_name, docker_cmd=prepared.docker_cmd,
                    container_name=prepared.container_name, clean_env=prepared.clean_env,
                    timeout=timeout, caller_name=instance.instance_name, harness=harness,
                    requested_posture=posture, cap=prepared.cap)
            except ValueError as e:  # per-agent async-run cap reached (inherited launch guard)
                return f"Error: {e}"
            except Exception as e:  # noqa: BLE001
                logger.exception('call_cli_agent async launch failed for %s', harness)
                return f"Error: call_cli_agent ({harness}) failed to launch: {e}"
            if completed_early:  # finished inside the launch poll window — deliver inline
                result = CliAgentResult(stdout='\n'.join(early_out or []), stderr='',
                                        exit_code=rc if rc is not None else 0, timed_out=False,
                                        log_path=log_path, requested_posture=posture)
                return format_cli_result_message(harness, result)
            return (f"⟨call_cli_agent launched⟩ Tool ID: {tool_id}\n"
                    f"harness={harness} PID={pid or 'pending'} — running in the background "
                    f"(completion-only, no heartbeats).\n"
                    f"Check: call_cli_agent(execution_mode=\"async\", tool_id={tool_id}, task=\"__status\"). "
                    f"Kill: same with task=\"__kill\".")

        # 8-10. Spawn one-shot, capture, persist, return (runner owns timeout/teardown).
        try:
            result = run_cli_agent(adapter=adapter, task=task, workspace=ws_path,
                                   permission_posture=posture, timeout=timeout,
                                   pool=self.pool, caller_name=instance.instance_name,
                                   extra_paths=extra_ws_paths,
                                   model=resolved.get('model'))
        except HarnessNotFoundError as e:  # preflight race / direct-runner edge
            return f"Error: {e}"
        except Exception as e:  # noqa: BLE001 — a failed spawn must not crash the caller turn
            logger.exception('call_cli_agent run failed for %s', harness)
            return f"Error: call_cli_agent ({harness}) failed: {e}"

        return format_cli_result_message(harness, result)

    # ── call_agent Handlers ──────────────────────────────────────────────────

    def handle_call_agent(self,
                          args: Any,
                          messages: List[Any],
                          instance: 'AgentInstance',
                          function_id: Optional[str] = None,
                          is_first_ca: bool = True,
                          is_last_ca: bool = True) -> str:
        """Handle call_agent tool call.

        Routes a child agent invocation through the sync/async dispatch path.

        This method orchestrates the entire call_agent flow:
        1. Validates arguments via _validate_call_agent_args()
        2. Rejects self-calls (case-insensitive) and identity-mismatched resurrections
        3. Clones stacked non-self duplicate names; checks class mismatch on existing instances
        4. Checks nesting depth via _check_nesting_depth()
        5. Routes to sync or async path based on slot collision detection

        Args:
            args: Tool arguments (instance_name, agent_class, task)
            messages: Caller's conversation messages
            instance: The calling agent instance
            function_id: The LLM's tool_call_id for this async call (optional)

        Returns:
            Result string from the called agent or error message
        """
        caller_name = instance.instance_name

        # Validate call_agent arguments (agent_class, instance_name, task, etc.)
        instance_name, agent_class, error = self._validate_call_agent_args(args, caller_name)
        if error:
            return error

        # Resolve the canonical target name (case-insensitive match against pool).
        target_canonical = self.pool._resolve_instance_name(instance_name)
        caller_ci = caller_name.strip().lower()

        # Self-call guard — an agent calling itself writes into its own log file
        # ({agent_class}_{instance_name}_{ts}.jsonl), corrupting logs and state.
        # This is a hallucination/misuse, so reject outright (unconditional — even if
        # the caller is currently active/stacked). Replaces the old P2 self-clone.
        if target_canonical.lower() == caller_ci:
            logger.warning("Self-call guard rejected: %s tried to call itself as '%s'", caller_name, instance_name)
            return (f"Error: Cannot call_agent yourself ('{caller_name}'). "
                    f"Use a different instance name.")

        # ── Active Instance → deliver as MESSAGE (todo.md #141) ────────────────
        # An existing ACTIVE instance (RUNNING/SLEEPING/COMPLETING) cannot be re-entered:
        # spawning a second instance under the same name corrupts its log/state. The old
        # behaviour REJECTED here and told the LLM to retry with '{name}_child', which is
        # how duplicate child agents got spawned. Instead, deliver the task as a message to
        # the live instance — identical to what the send_message tool does. The target drains
        # its own queue mid-run (engine/core.py:2036 post-LLM, :2620 post-tool) and wakes from
        # SLEEPING on any queued message (engine/core.py:3205), so this is genuinely
        # fire-and-forget with no caller wake-up.
        #
        # Placement matters: this MUST run BEFORE the P2 stacked-name clone below, which
        # renames `instance_name` to '{name}_child{N}' when the target is on the execution
        # stack — i.e. exactly when it is ACTIVE. Running after P2 would make the lookup miss
        # the live instance and spawn the shadow child silently.
        task_text = str(args.get('task') or '').strip()
        # target_canonical is guaranteed non-empty (see _resolve_instance_name), so no fallback needed.
        active_inst = self.pool.get_instance(target_canonical)
        if active_inst is not None:
            with active_inst._state_lock:
                active_state = active_inst.state
            # Only message when there is an actual task to deliver. _validate_call_agent_args
            # does NOT validate `task`, so an empty/whitespace task falls through to the normal
            # spawn flow (current behaviour preserved) instead of enqueueing a blank message.
            if active_state in ACTIVE_STATES and task_text:
                actual_class = getattr(active_inst, 'agent_class', 'unknown') or 'unknown'
                logger.info('call_agent → messaging active instance %s (state=%s, class=%s; '
                            "requested class '%s' ignored — no spawn)",
                            target_canonical, active_state.name, actual_class, agent_class)
                # Enqueue OUTSIDE any _pool_lock (enqueue_message has its own queue lock),
                # matching send_message.py:129-130. State was read under _state_lock above.
                tagged = f"[MESSAGE from {caller_name}]: {task_text}"
                enqueue_steering_message(
                    self.pool, target_canonical, tagged,
                    sender=caller_name, sender_kind=SENDER_KIND_AGENT)
                return f"Message sent successfully to '{target_canonical}'. It will be delivered on their next turn."

        # P2: Stacked-name cloning — if the target name is already in the execution stack
        # (a non-self duplicate), clone to {name}_child{N} to avoid state corruption.
        # Self-calls are rejected above, so this only sees other agents' duplicates.
        with self.pool._execution._state_lock:
            if any(n == instance_name for n, _depth in self.pool._execution.active_stack):
                count = sum(1 for n, _depth in self.pool._execution.active_stack if n == instance_name)
                original_instance = instance_name
                instance_name = f"{instance_name}_child{count}"
                logger.debug('Stacked duplicate - cloning %s to %s', original_instance, instance_name)

        # P5: Resurrection identity-mismatch guard — reject when an existing instance
        # under the resolved canonical name has a persisted identity that differs from
        # the request on either dimension (case-insensitive):
        #   - requested name is a case-only variant of the canonical name, OR
        #   - requested agent_class differs from the existing instance's class.
        existing = self.pool.instances.get(target_canonical)
        if existing is not None:
            # Use the ORIGINAL requested name (not the P2-renamed `instance_name`, which may
            # have become a _child{N} clone for stacked duplicates — that must NOT count as a
            # variant). A case-only NAME variant means the request differs from the canonical
            # spelling but matches it case-insensitively; reject it so we never silently
            # resurrect an idle/terminated instance under a shifted name. Class mismatch is
            # compared case-insensitively.
            orig_req_name = (args.get('instance_name') or '').strip()
            have_class_ci = (getattr(existing, 'agent_class', '') or '').strip().lower()
            req_class_ci = agent_class.strip().lower()
            name_variant = (orig_req_name != target_canonical and orig_req_name.lower() == target_canonical.lower())
            class_mismatch = bool(have_class_ci and req_class_ci and have_class_ci != req_class_ci)
            if name_variant or class_mismatch:
                logger.warning("Resurrection guard rejected: %s requested '%s'/%s but '%s' exists as '%s'", caller_name,
                               instance_name, agent_class, target_canonical, have_class_ci)
                return (f"Error: Agent '{target_canonical}' already exists as '{have_class_ci or 'unknown class'}'. "
                        f"Requested identity ('{orig_req_name}' / '{agent_class}') does not match. "
                        f"Use a different instance name.")

        # Unknown-class guard — reject an agent_class that has no registered template.
        # get_template() does case-insensitive fallback (exact → lowercase → titlecase),
        # so a valid class is always found; a genuinely unknown class returns None and
        # would otherwise crash deep in lifecycle_manager.build_system_message() with a
        # bare "No template for agent class" error. Surface the valid classes instead.
        if self.pool.get_template(agent_class) is None:
            available = sorted(self.pool.list_agents())
            logger.warning("Unknown agent_class rejected: %s requested '%s'; available=%s", caller_name, agent_class,
                           available)
            if not available:
                return f"Error: Unknown agent_class '{agent_class}'. No agent classes are registered."
            return (f"Error: Unknown agent_class '{agent_class}'. "
                    f"Available classes: {', '.join(available)}. "
                    f"Use one of these or check your spelling.")

        # Check nesting depth limit
        caller_depth = 0
        if caller_inst := self.pool.get_instance(instance.instance_name):
            caller_depth = getattr(caller_inst, '_nest_depth', 0)
        child_depth = caller_depth + 1

        depth_error = self._check_nesting_depth(instance, child_depth)
        if depth_error:
            return depth_error

        # Save parent's state before delegating via call_agent.
        # Best-effort — silent on failure, never blocks execution.
        # NOTE: NOT gated by the State KV Save/Restore toggle — that toggle only
        # controls system-agent yield sites (Security Guard / Compressor). Normal
        # agent save/restore always runs.
        #
        # Parallel-call_agent batch optimization (plan §10.2): when a parent issues several
        # call_agent calls in ONE turn, its context is identical across them, so only the FIRST
        # needs to arm the parent save. Non-first children skip it — the stable label (instance_name)
        # from the first save is still pending and still correct, and re-saving a model the previous
        # child evicted would be a wasted multi-GB POST. is_first_ca/is_last_ca are computed ONCE by the
        # dispatch loop (single source of truth) and threaded per-call, never recomputed here.
        if is_first_ca:
            # Best-effort parent KV save (a warm-context optimization, not a requirement):
            # a failure never blocks the child (it starts cold). Log a WARNING on a
            # genuine failure so an operator can explain a cold child; `skipped`
            # (not applicable) stays quiet.
            _save_res = self._save_parent_state_before_delegation(instance)
            if _save_res.status == 'failed':
                logger.warning('[KV_SWAP_UNSAVED] %s — parent KV save failed (%s); child proceeds cold',
                               instance.instance_name, _save_res.reason)

        # ── Slot Collision Detection (Target Architecture) ────────────────
        # Determine whether A calling B requires sync or async execution based on
        # slot pool membership, not just "does A hold a slot".
        #
        # Rules:
        # 1. If child needs no slot (conc=-1): always ASYNC, even if caller holds a slot
        # 2. If B uses conc=0 (shared sequential pool): always SYNC
        #    - Only one agent can use the shared sequential slot at a time
        # 3. If A holds no slot: ASYNC is safe (A doesn't block anything)
        # 4. If A holds a parallel slot (conc>0) and B uses a DIFFERENT slot pool:
        #    - ASYNC: A keeps its slot, B acquires its own in engine.run()
        # 5. If B would need the SAME slot pool as A (same api_base with limited conc):
        #    - SYNC: A releases, B acquires that slot, runs to completion
        #
        # NOTE: There is no "inherit caller's slot" rule — every agent meters against its own
        # cursor-aware effective endpoint pool (single FIFO slot system). A child with no own
        # endpoints resolves to its own (default) pool via get_effective_slot_info, and the
        # collision check below aligns with the normalized key space actual acquisition uses.

        caller_slot_holder = caller_inst
        router = self.pool.api_router

        # Get child's slot info (resolved against the child's cursor-aware effective pool)
        child_slot_info = (
            resolve_effective_slot_info(router, agent_class, instance_name=instance_name)
            if router else None
        )

        # Case 1: Child needs no slot (conc=-1) → always ASYNC, caller_holds_slot forced False
        if not child_slot_info or not child_slot_info.get('needs_slot'):
            caller_holds_slot = False
        else:
            # Case 2: Child uses conc=0 (shared sequential pool) → always SYNC
            if child_slot_info['is_sequential']:
                caller_holds_slot = True  # Force sync for sequential child
            else:
                # Check if caller holds a slot
                # Locks are deliberately released before router calls to avoid nested locking.
                caller_holds_slot = False
                if caller_slot_holder and hasattr(caller_slot_holder, '_state_lock'):
                    with caller_slot_holder._state_lock:
                        if caller_slot_holder._slot_release is not None:
                            caller_holds_slot = True

                # Case 3: Caller holds no slot → ASYNC is safe (handled by else branch below)

                if caller_holds_slot:
                    # Case 4/5: Caller holds a slot. Check for pool collision in the
                    # same normalized slot-key space acquisition uses.
                    caller_slot_key = getattr(caller_slot_holder, '_slot_key', None)
                    if not caller_slot_key:
                        caller_slot_key = self._compute_slot_key(
                            caller_slot_holder.agent_class,
                            instance_name=getattr(caller_slot_holder, 'instance_name', None),
                        )

                    child_slot_key = child_slot_info.get('slot_key')
                    if child_slot_key is None:
                        child_slot_key = self._compute_slot_key(
                            agent_class, instance_name=instance_name
                        )

                    caller_norm = (
                        normalize_api_base(caller_slot_key)
                        if isinstance(caller_slot_key, str) else caller_slot_key
                    )
                    child_norm = (
                        normalize_api_base(child_slot_key)
                        if isinstance(child_slot_key, str) else child_slot_key
                    )

                    # Case 5: Same slot pool → collision → SYNC
                    if caller_norm == child_norm:
                        caller_holds_slot = True  # Keep sync path (collision detected)
                    else:
                        # Case 4: Different slot pools → no collision → ASYNC is safe
                        caller_holds_slot = False

                # Sync/async decision: depends ONLY on whether the DIRECT caller holds a
                # slot and the child needs the SAME slot pool. An A→B(async)→C scenario is
                # handled by C simply waiting in the FIFO queue (bounded wait + timeout).

        # UI toggle "Allow Parallel Agents" (PoolSettings.allow_parallel_agents). When off,
        # force SYNC for every dispatch regardless of slot analysis. Read live from
        # pool.settings so the toggle applies without restart. Do NOT hoist to __init__
        # or a module constant — that would make it a no-op until restart.
        if not getattr(self.pool.settings, 'allow_parallel_agents', True):
            caller_holds_slot = True

        if caller_holds_slot:
            return self._run_child_sync(agent_class, instance_name, args, caller_slot_holder, caller_name, child_depth,
                                        is_last_ca=is_last_ca)
        else:
            return self._run_child_async(caller_name, function_id, agent_class, instance_name, args, child_depth)

    def handle_dismiss_agent(self, args: Any, instance: 'AgentInstance') -> str:
        """Handle dismiss_agent tool call.

        Dismisses a sub-agent instance, ending its current task.

        Removes another agent from the pool. Prevents dismissing self or supervisor.
        You can only dismiss your own children, or if you are a root orchestrator (no parent),
        you can dismiss any agent.
        Supports both single-instance dismissal and bulk dismissal of all idle agents.

        Args:
            args: Tool arguments (instance_name, all_idle)
            instance: The calling agent instance

        Returns:
            Human-readable string with embedded [status=...] tag, agent info, and optional log path
        """
        if args is None:
            # JSON parsing failed in _resolve_placeholders — return error
            return '[status=error] Invalid JSON arguments.'

        target_name = (args.get('instance_name') or '').strip()
        all_idle = args.get('all_idle', False)

        # ── Helper: capture log_path before dismissal removes the logger ──
        def _capture_log_path(name: str) -> Optional[str]:
            try:
                logger_inst = self.pool.instance_loggers.get(name)
                if logger_inst:
                    return getattr(logger_inst, 'log_path', None)
            except Exception as e:
                logger.debug(f"Log path lookup failed for instance '{name}' (non-critical): {e}")
            return None

        # Import here to avoid circular imports at module level
        from agent_cascade.agent_instance import AgentState

        # ── Bulk dismissal of all idle agents ──
        if all_idle:
            active_set = {name for name, _depth in self.pool.active_stack}
            # Snapshot instance list to avoid concurrent modification during iteration
            all_instances = list(self.pool.instances.keys())

            dismissed = []  # list of (agent_name, log_path_or_None) tuples
            for inst_name in all_instances:
                inst_obj = self.pool.instances.get(inst_name)
                if inst_obj is None:
                    continue
                # Skip the session root orchestrator(s) — no parent means top-level.
                # BUG_0505: quick-job instances (job-quick_*) are also parentless
                # (solo) but SHOULD be dismissible, so exclude that prefix here too
                # (keeps this in sync with idle_manager._is_idle).
                if inst_obj.parent_instance is None and not is_quick_job_instance(inst_name):
                    continue
                # Skip agents already in SLEEPING state (not idle, just resting)
                if inst_obj.state == AgentState.SLEEPING:
                    continue
                # Skip halted agents (intentionally paused, e.g., during compression)
                if self.pool.is_instance_halted(inst_name):
                    continue
                # Skip actively running agents
                if inst_name in active_set:
                    continue

                # Capture log path before dismissal removes the logger
                log_path = _capture_log_path(inst_name)

                self.pool.dismiss_instance(inst_name)
                dismissed.append((inst_name, log_path))

            if not dismissed:
                return '[status=no_idle_agents] No idle agents found to dismiss.'

            # Build human-readable summary with per-agent log paths
            agent_names = ', '.join(name for name, _ in dismissed)
            lines = [f"[status=dismissed_all_idle] Successfully dismissed {len(dismissed)} idle agents: {agent_names}"]
            for name, lp in dismissed:
                if lp is not None:
                    lines.append(f"  {name} → {lp}")
            return '\n'.join(lines)

        # ── Single-instance dismissal ──
        if not target_name:
            return "[status=error] Please provide 'instance_name' or set 'all_idle' to true."

        # Don't allow dismissing self or the root agent
        if target_name == instance.instance_name:
            return f"[status=error] Cannot dismiss yourself ({target_name})."
        if instance.parent_instance and target_name == instance.parent_instance:
            return f"[status=error] Cannot dismiss your supervisor ({target_name})."

        # Ownership check: only allow dismissing your own children, or root orchestrator can dismiss anyone
        target_inst = self.pool.get_instance(target_name)
        if target_inst:
            is_own_child = (target_inst.parent_instance == instance.instance_name)
            # Quick-job solo instances are parentless like the session root, but must
            # NOT inherit its dismiss-anything authority — they can only dismiss their
            # own children (BUG_0505 follow-up). The real root orchestrator keeps the privilege.
            is_root_dismissing = (instance.parent_instance is None
                                  and not is_quick_job_instance(instance.instance_name))

            if not is_own_child and not is_root_dismissing:
                return f"[status=error] Cannot dismiss '{target_name}' — you can only dismiss your own children. " \
                       f"(Target's parent is '{target_inst.parent_instance or 'root'}')"

        # Check existence before dismissing
        if target_name not in self.pool.instance_conversations:
            return f"[status=not_found] Instance '{target_name}' not found — no agent by that name is currently active."

        # Capture log path before dismissal removes the logger
        log_path = _capture_log_path(target_name)

        self.pool.dismiss_instance(target_name)

        # Build clean human-readable response
        lines = [f"[status=dismissed] Agent '{target_name}' dismissed successfully."]
        if log_path is not None:
            lines.append(f"Log file: {log_path}")
        return '\n'.join(lines)

    # ── call_agent Sub-Methods (extracted from ExecutionEngine._handle_call_agent) ───────────

    def _run_child_sync(self, agent_class: str, instance_name: str, args: Any, caller_slot_holder: 'AgentInstance',
                        caller_name: str, child_depth: int, is_last_ca: bool = True) -> str:
        """Run child agent synchronously (caller holds slot).

        Thin wrapper around child_runner.run_child_core() that handles
        slot management unique to the sync path.

        This method:
        1. Releases caller's slot
        2. Calls run_child_core() for unified execution logic
        3. Re-acquires caller's slot (and restores its KV) via the shared
           engine.reacquire_after_slot_yield() helper (finally block)
        4. Returns result_string from step 2

        Args:
            agent_class, instance_name, args, caller_slot_holder, caller_name, child_depth

        Returns:
            Result string from child agent
        """
        from agent_cascade.child_runner import (
            ChildAgentFailedError,
            ChildAgentInterruptedBySwap,
            run_child_core,
        )

        sync_path_start = time.monotonic()

        # Release the caller's slot so the child can acquire it inside engine.run().
        # Routed through the shared three-path helper (slot_yield_utils.yield_caller_slot),
        # the same vetted pattern used by Security/Compressor yields: a normal yield when
        # the caller holds a live _slot_release, a force-release when the callback was
        # cleared but the pool still lists the caller as a holder (leaked/phantom permit),
        # and a skip when there is nothing to yield. save_fn is None deliberately:
        # _save_parent_state_before_delegation already persisted the parent KV earlier in
        # dispatch, so passing a save callback here would double-save. The swap proceeds
        # regardless of that save's outcome — KV state is a best-effort warm-context
        # optimization, so a failed save never blocks the child (it just starts cold).
        _yielded = yield_caller_slot(
            self.pool, self.engine, caller_slot_holder, caller_name,
            log_prefix='SLOT_SYNC_YIELD',
            release_reason='sync child',
            before_action=f"sync child '{instance_name}'",
        )

        try:
            # Unified core execution — handles loop detection, status checks, formatting
            result = run_child_core(
                engine=self.engine,
                pool=self.pool,
                agent_class=agent_class,
                instance_name=instance_name,
                args=args,
                caller_name=caller_name,
                child_depth=child_depth,
                prefix='Agent',
            )

            # Additive output-contract validation: only runs when the caller passed
            # `expect`; otherwise behavior is byte-identical. Validates the child's
            # final text against that agent class's schema, re-prompting ONCE on
            # failure. Fully try/except'd so a contract bug never breaks delegation.
            expect = args.get('expect') if isinstance(args, dict) else None
            if expect:
                try:
                    import json as _json
                    from dataclasses import asdict as _asdict
                    from agent_cascade.tools import contracts

                    schema = contracts.CONTRACTS.get(expect)
                    if schema is not None and schema.output_schema is not None:
                        valid, _err, parsed = contracts.validate_response(result, schema.output_schema)
                        if not valid:
                            reprompt_args = dict(args)
                            reprompt_args['task'] = contracts.build_reprompt(schema.output_schema)
                            result = run_child_core(
                                engine=self.engine,
                                pool=self.pool,
                                agent_class=agent_class,
                                instance_name=instance_name,
                                args=reprompt_args,
                                caller_name=caller_name,
                                child_depth=child_depth,
                                prefix='Agent',
                            )
                            valid, _err, parsed = contracts.validate_response(result, schema.output_schema)
                        if valid:
                            result += '\n\n[CONTRACT OK] structured_output: ' + _json.dumps(
                                _asdict(parsed), ensure_ascii=False, default=str)
                        else:
                            result += f"\n\n[CONTRACT VIOLATION] {_err}"
                except (ChildAgentInterruptedBySwap, ChildAgentFailedError):
                    raise
                except Exception as _ce:
                    logger.debug('call_agent contract validation skipped for %s: %s', instance_name, _ce)

            # Save child's state before restoring parent (state save/restore flow step 4).
            try:
                from agent_cascade.state_ops import save_instance_state
                child_inst = self.pool.get_instance(instance_name)
                if child_inst:
                    save_instance_state(child_inst)
            except Exception as e:
                logger.debug('Failed to save child state for %s: %s', instance_name, e)

            logger.debug(
                f"[SLOT_SYNC_CHILD_COMPLETE] Sync child '{instance_name}' completed in {time.monotonic() - sync_path_start:.2f}s"
            )
            return result

        except ChildAgentInterruptedBySwap:
            # BUG_0471: re-raise, do NOT convert to a result string (would close the parent's
            # open call_agent). See ChildAgentInterruptedBySwap; the finally still re-acquires
            # the caller slot, as in the AgentTerminatedError path below.
            raise

        except AgentTerminatedError as e:
            # Clean abort from termination — don't log as error, return dismiss notice.
            logger.debug(f"[DISMISSAL] Sync child '{e.instance_name}' aborted due to termination")
            return f"[Agent '{instance_name}' Terminated]: Agent was terminated before completing."

        except Exception as e:
            # Catch all exceptions and return formatted error string.
            # Loop detection is handled inline inside engine.run().
            logger.error(f"Sync child '{instance_name}' failed: {e}")
            # C-fix-3 (plan §3 C): format_crash walks to the ROOT cause, so a slot-queue
            # timeout that the scheduler re-wrapped still surfaces the holder name and the
            # quiet duration. Bare str(e) would show only the outer wrap message, leaving
            # the parent with a "[Agent 'X' Failed]" and no explanation — the silent
            # idle on a conc=0 pool this replaces. pool/slots.py:136 already did this.
            from agent_cascade.error_reporting import format_crash
            return f"[Agent '{instance_name}' Failed]:\n{format_crash(e)}"

        finally:
            # Re-acquisition is gated on whether the slot was actually yielded above. On
            # the yielded path, re-acquire via the shared helper: bounded FIFO re-take plus
            # KV restore onto the endpoint the caller ACTUALLY holds (never the stale
            # _last_endpoint_config), clearing the orphaned label on every skip path.
            # tolerate_failure=False preserves today's raise-on-hard-failure semantics;
            # respect_toggle=False: this is a NORMAL-delegation return (parent -> sync child
            # -> parent), NOT a system-agent yield, so its warm-cache restore must always run
            # regardless of the State KV Save/Restore UI toggle (that toggle only gates
            # Security/Compressor yields). The save side
            # (_save_parent_state_before_delegation) is already ungated.
            #
            # Parallel-call_agent batch optimization: only the LAST child of a SYNC batch
            # needs to swap the parent model back in. A non-last child re-acquires its slot
            # (keeping FIFO permit accounting and the next child's _slot_release gate intact)
            # but DEFERS the KV restore via defer_kv_restore=True, leaving _state_label
            # pending so the LAST child's restore consumes it. BUG_0575: even the last child
            # now DEFERS — it re-acquires the slot but hands the actual KV restore to the
            # engine's post-batch dispatch (engine/tool_execution.py): with self-compression
            # ON it restores BEFORE the post-tool compression check (the same-agent
            # compression turn needs the restored prefix); with self-compression OFF it
            # restores after the check only when compression did NOT actually rebuild the
            # working set (a confirmed rebuild discards the just-restored KV). It arms
            # caller_slot_holder._last_ca_sync_deferred_restore so exactly one deferred
            # restore is dispatched. A mid-batch early exit still self-heals at the next
            # _setup_turn; an ASYNC last child never runs this branch, so it leaves the label
            # pending for self-heal as before. is_last_ca is decided by BATCH POSITION
            # (computed once by the dispatch loop), NOT by which child actually ran.
            if _yielded:
                logger.debug(f"[SLOT_SYNC_REACQUIRE] Attempting to re-acquire slot for '{caller_name}' after sync child")
                if is_last_ca:
                    # Forensic coarse bracket: the last child runs the slot re-acquire (the
                    # KV restore is deferred to the engine post-check, so the restore chain
                    # itself is bracketed there). Isolates a death in reacquire_for.
                    crash_forensics.mark('SLOT_REACQUIRE_RESTORE_ENTER',
                                         caller=caller_name, child=instance_name)
                    self.engine.reacquire_after_slot_yield(
                        caller_slot_holder, caller_name, 'sync child', tolerate_failure=False, respect_toggle=False,
                        defer_kv_restore=True)
                    # BUG_0575: tell the engine this SYNC last child deferred its KV restore
                    # to the post-batch dispatch (pre- or post-compression check depending on
                    # self-compression). Read-and-cleared there.
                    caller_slot_holder._last_ca_sync_deferred_restore = True
                    crash_forensics.mark('SLOT_REACQUIRE_RESTORE_COMPLETE', caller=caller_name)
                else:
                    self.engine.reacquire_after_slot_yield(
                        caller_slot_holder, caller_name, 'sync child', tolerate_failure=False, respect_toggle=False,
                        defer_kv_restore=True)
                logger.debug(f"[SLOT_SYNC_REACQUIRED] Re-acquired slot for '{caller_name}'. "
                             f"Total SYNC path elapsed: {time.monotonic() - sync_path_start:.2f}s")
            else:
                # Nothing was yielded (skip path, or the force-release did not take), so the
                # parent owns no slot to re-acquire — re-acquiring anyway could self-deadlock
                # on a phantom-held permit. Re-stamp activity so a long child run does not
                # leave the parent looking wedged to the holder-DMS; any pending _state_label
                # self-heals at the next _setup_turn.
                self.pool._mark_activity(caller_name)
                logger.debug(f"[SLOT_SYNC_REACQUIRE] no yield for '{caller_name}' — "
                             f"no re-acquire; activity re-stamped")

    def _run_child_async(self, caller_name: str, function_id: Optional[str], agent_class: str, instance_name: str,
                         args: dict, child_depth: int) -> str:
        """Run child agent asynchronously via register_async_call.

        Registers the child in the pool and returns immediately.

        Args:
            caller_name, function_id, agent_class, instance_name, args, child_depth

        Returns:
            Async confirmation message
        """
        logger.debug('Taking ASYNC path - %s calls %s/%s at depth %d', caller_name, instance_name, agent_class,
                     child_depth)

        # Register and launch agent asynchronously via AsyncToolRegistry.
        self.pool.register_async_call(
            instance_name=caller_name,
            function_id=function_id,
            agent_class=agent_class,
            child_instance_name=instance_name,
            args=args,
            caller=caller_name,
            nest_depth=child_depth,
        )

        logger.debug('ASYNC - %s launched by %s', instance_name, caller_name)

        # Get the logger to include the resolved log path in the response
        try:
            # BUG_0478: parent_instance stamps this child as a subagent (root-only session
            # files); supervisor fixes the stale 'System' default this site used to leave.
            child_logger = self.pool.get_logger(instance_name, agent_class,
                                                base_metadata={'supervisor': caller_name,
                                                               'parent_instance': caller_name})
            # BUG_0691: carry the FULL resolved path, not just the basename — a caller given
            # only the filename still has to pattern-match logs/ to reload the child.
            return f"Agent '{instance_name}' ({child_logger.log_path}) launched asynchronously. You can continue working or stop, you will be woken up when the result is available."
        except Exception as e:
            logger.error(f"Failed to get logger for async agent {instance_name}: {e}")
            return f"Agent '{instance_name}' launched asynchronously. You can continue working or stop, you will be woken up when the result is available."

    def _reacquire_caller_slot(self, slot_holder: 'AgentInstance', slot_holder_name: str, context_label: str) -> bool:
        """Re-acquire caller's concurrency slot after a sync child completes.

        Delegates to ExecutionEngine.reacquire_for() for the actual FIFO acquire.
        """
        return self.engine.reacquire_for(slot_holder, slot_holder_name, context_label)

    def _validate_call_agent_args(self, args: Any,
                                  caller_name: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Validate call_agent tool arguments.

        Checks agent_class existence, instance_name format, and task presence.

        Args:
            args: Tool arguments dictionary
            caller_name: Caller instance name for error messages

        Returns:
            Tuple of (instance_name, agent_class, error_message)
            error_message is None if validation passed
        """
        if args is None:
            logger.warning('call_agent early exit - %s (args is None)', caller_name)
            return None, None, 'Error: Invalid JSON arguments.'

        instance_name = (args.get('instance_name') or '').strip()
        agent_class = (args.get('agent_class') or '').strip().lower()

        if not instance_name:
            logger.warning("call_agent early exit - %s missing instance_name='%s' or agent_class='%s'", caller_name,
                           instance_name, agent_class)
            if not agent_class:
                err_msg = 'Error: call_agent requires instance_name and agent_class.'
            else:
                err_msg = 'Error: call_agent requires instance_name.'
            return instance_name, agent_class, err_msg

        # agent_class is required only to START a NEW instance (see the call_agent schema).
        # Continuing an existing instance continues its session — ACTIVE targets take the
        # message path (handle_call_agent :320-335) which ignores the requested class, and
        # IDLE/TERMINATED targets take the reuse path (lifecycle_manager :193-215) which
        # preserves the conversation. For either, an omitted agent_class is valid because
        # the instance already carries the only coherent class: derive it. That is exactly
        # equivalent to the caller re-sending the class by hand — the documented contract
        # ("continued regardless of agent_class") with no new ambiguity.
        # A name that does not exist genuinely needs a class for the spawn, so keep the
        # rejection (and its exact message). (self.pool may be None in validation-only
        # contexts → no existing instance → still rejected.)
        if not agent_class:
            derived_class = self._existing_instance_class_in_pool(instance_name)
            if derived_class:
                logger.debug(
                    "call_agent - %s omitted agent_class for existing instance '%s'; using its class '%s'",
                    caller_name, instance_name, derived_class)
                agent_class = derived_class
            else:
                logger.warning("call_agent early exit - %s missing agent_class for instance_name='%s'", caller_name,
                               instance_name)
                return instance_name, agent_class, 'Error: call_agent requires agent_class.'

        # token_budget (cost/token-budget Slice 2): optional, must be a positive int
        # when present. Enforced here so an invalid value never reaches instance wiring.
        if 'token_budget' in args and args['token_budget'] is not None:
            requested_tok = args['token_budget']
            if not isinstance(requested_tok, int) or isinstance(requested_tok, bool) or requested_tok < 1:
                logger.warning('call_agent early exit - %s invalid token_budget=%r', caller_name, requested_tok)
                return instance_name, agent_class, 'Error: call_agent token_budget must be a positive integer.'

        return instance_name, agent_class, None

    def _existing_instance_class_in_pool(self, instance_name: str) -> str:
        """Return the stored agent_class of an existing pool instance, else ''.

        Used by _validate_call_agent_args when the caller omits agent_class: if the name
        already resolves to an instance, that instance's own class is the only coherent
        choice (the ACTIVE message path ignores the requested class; the IDLE/TERMINATED
        reuse path and the spawn path both need a class). Mirrors handle_call_agent's
        canonical-name resolution (resolve canonical → get_instance) and normalizes case
        exactly like a caller-supplied class. Returns '' when no pool is wired, the name
        does not resolve, or the instance carries no class — callers must treat that as
        "no existing instance" and keep the original rejection.

        No state lock is taken: ``agent_class`` is immutable after construction (unlike
        ``state``, which the previous ACTIVE-only helper had to read under ``_state_lock``).
        """
        if self.pool is None:
            return ''
        try:
            canonical = self.pool._resolve_instance_name(instance_name)
            inst = self.pool.get_instance(canonical)
            if inst is None:
                return ''
            return (getattr(inst, 'agent_class', '') or '').strip().lower()
        except Exception:
            return ''

    def _check_nesting_depth(self, instance: 'AgentInstance', child_depth: int) -> Optional[str]:
        """Check if nesting depth limit exceeded.

        Returns an error string if the child would exceed MAX_NESTING_DEPTH, else None.

        Args:
            instance: Caller agent instance
            child_depth: Proposed depth for child

        Returns:
            Error message if depth exceeded, None otherwise
        """
        from agent_cascade.settings import (EFFORT_LEVEL_DEFAULT, EFFORT_NESTED_CAPS,
                                            effective_effort_level)
        # Effort notch further bounds nested depth. 'ultra' (notch None) defers to the
        # server ceiling; low/med/high take min(server, notch) so a tighter server cap wins.
        # The notch is resolved for the CALLER instance (a per-dispatch auto-effort override
        # must agree with the run's turn clamp and budgeting gate).
        ps = getattr(self.pool, 'settings', None)
        server_cap = getattr(ps, 'max_nesting_depth', 10)
        notch = EFFORT_NESTED_CAPS.get(
            effective_effort_level(getattr(ps, 'effort_level', EFFORT_LEVEL_DEFAULT), instance))
        max_depth = server_cap if notch is None else min(server_cap, notch)
        caller_name = instance.instance_name
        logger.debug('call_agent nesting - %s depth=%d/%d', caller_name, child_depth, max_depth)
        if child_depth > max_depth:
            logger.warning('call_agent depth exceeded - %s at depth %d (max=%d)', caller_name, child_depth, max_depth)
            return (f"Error: Nesting depth limit ({max_depth}) exceeded. "
                    f"The caller '{instance.instance_name}' is at depth {child_depth - 1}. "
                    f"Cannot create agent at depth {child_depth}.")
        return None

    # ── Tool Result Truncation ───────────────────────────────────────────────

    # Note: truncate_tool_result and _write_spillover_file removed -
    # tools already handle their own truncation for wild reads.

    # Note: LLM call helper methods (for example, _make_retrying_message)
    # remain in ExecutionEngine because _execute_llm_call_with_retry() still
    # owns them.
