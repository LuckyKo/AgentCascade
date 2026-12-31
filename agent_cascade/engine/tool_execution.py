"""Tool dispatch / execution cluster for the execution engine (Phase 1 module-split).

``ToolExecMixin`` holds the tool-execution and image-handling methods. Method bodies
are moved VERBATIM from ``agent_cascade/execution_engine.py``; only the class wrapper
and the imports needed by these methods were added. The mixin is composed into
``ExecutionEngine`` in :mod:`agent_cascade.engine.core`.
"""

from __future__ import annotations

import json
import os
import time
import traceback
from pathlib import Path
from typing import List, NamedTuple, Optional

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.error_reporting import TB_DEDUP, format_crash
from agent_cascade.exceptions import AgentTerminatedError, ToolArgumentValidationError
from agent_cascade.llm.schema import FUNCTION, Message
from agent_cascade.agents.message_sanitize import ORPHAN_TOOL_CALL_ID
from agent_cascade.log import logger
from agent_cascade.operation_manager import clear_current_instance_name, set_current_instance_name
from agent_cascade import settings as _ac_settings
# TOOL_TERMINATED_TEXT only pulls agent_cascade.settings at module load (snapshot's
# other imports are lazy), which the line above already loaded — no import cycle.
from agent_cascade.snapshot import TOOL_DETACHED_TEXT, TOOL_TERMINATED_TEXT
from agent_cascade.settings import (DEFAULT_TOOL_RESULT_MAX_CHARS, DEFAULT_WILD_READ_TRUNCATION_CHARS,
                                    UNTRUSTED_TOOL_OUTPUT_TAG)
from agent_cascade.tools.mcp_manager import MCPManager
from agent_cascade.utils.pool_validation import validate_message_pool


class DispatchResult(NamedTuple):
    """Outcome of a single dispatched tool call (see ``_dispatch_single_tool``).

    ``tool_result`` / ``tool_success`` are consumed by the orchestrator loop to build
    the FUNCTION result message. ``terminate_active`` is the latch state after the
    post-dispatch terminate check. The six batch markers are PER-CALL ("this call
    ran/reached call_agent / media_gen / guard"); the caller ORs them into the
    batch-accumulated flags that gate the deferred-restore safety net.
    """
    tool_result: str
    tool_success: bool
    terminate_active: bool
    ran_ca: bool
    reached_last_ca: bool
    ran_mg: bool
    reached_last_mg: bool
    ran_guard: bool
    reached_last_guard: bool


class _CallOutcome(NamedTuple):
    """Per-call result of ``_execute_one_detected_tool`` (one loop iteration of
    ``_execute_detected_tools``).

    ``action`` is ``'skip'`` when the message held no tool or a grouped leader already
    emitted this member's result (nothing further to do this iteration), ``'break'`` on
    a terminal stop (the caller exits the loop), or ``'continue'`` otherwise (the caller
    moves to the next message). The caller ORs ``used_any_tool`` and the six batch
    markers into the batch-accumulated flags and latches ``terminate_active`` from this
    result, so the deferred-restore safety net in the enclosing ``finally`` sees the
    batch-wide state. Non-dispatching iterations return all-False markers.
    """
    action: str
    used_any_tool: bool
    terminate_active: bool
    ran_ca: bool = False
    reached_last_ca: bool = False
    ran_mg: bool = False
    reached_last_mg: bool = False
    ran_guard: bool = False
    reached_last_guard: bool = False


class _ToolExecBatchCtx(NamedTuple):
    """Loop-invariant context for one ``_execute_detected_tools`` batch.

    Built once before the tool-call loop and shared by every call in the batch; nothing
    here changes mid-loop. Bundling it keeps the per-call helper signature readable. The
    mutable batch state (``executed_tools``, ``file_groups``, ``already_emitted``,
    ``closed_idx``, ``terminate_active``) is intentionally NOT here — it is passed to the
    helper directly because it is mutated across iterations.
    """
    instance: AgentInstance
    inst_name: str
    turn_output: List[Message]
    messages: List[Message]
    llm_messages: List[Message]
    response: List[Message]
    primary_template: object
    primary_disabled_tools: object
    primary_function_map: object
    tel: object
    ca_indices: set[int]
    mg_indices: set[int]
    guard_indices: set[int]


def _function_id_of(message) -> Optional[str]:
    """Extract ``function_id`` from an assistant message (dict- or object-shaped).

    ``_detect_tool`` (agent.py) accepts both dict-shaped and object-shaped
    messages, so every extraction site must handle both. This is the single
    source of truth for that extraction.
    """
    extra = message.get('extra', {}) if isinstance(message, dict) else (getattr(message, 'extra', None) or {})
    return extra.get('function_id')


def _answered_function_ids(instance) -> set:
    """Ids already answered by a ``function``/``tool`` result in ``instance.conversation``.

    Tolerates both the AC ``Message`` shape (id in ``extra['function_id']``) and the
    OpenAI-dict shape (``tool_call_id`` / ``id``). A tool call whose id is already
    answered must NOT receive a second result: two FUNCTION results for one tool_call_id
    is a hard OpenAI 400. This mirrors the pairing guard the boot/restore close already
    applies (``snapshot._inject_killed_tool_result``) so the live halt path is consistent.
    """
    ids = set()
    conversation = getattr(instance, 'conversation', None) or []
    for msg in conversation:
        is_dict = isinstance(msg, dict)
        role = msg.get('role') if is_dict else getattr(msg, 'role', None)
        if role not in ('function', 'tool'):
            continue
        extra = (msg.get('extra') if is_dict else getattr(msg, 'extra', None)) or {}
        for rid in (extra.get('function_id'),
                    msg.get('tool_call_id') if is_dict else getattr(msg, 'tool_call_id', None),
                    msg.get('id') if is_dict else getattr(msg, 'id', None)):
            if rid:
                ids.add(rid)
    return ids


# Tools whose STRING output is attacker-controllable (file/web/log/shell/code reads).
# v1 allowlist. web_search is a web fetch whose result string is attacker-controllable,
# so it is wrapped like web_extractor. Excluded: view_media/view_image (multimodal),
# list_dir (filenames only), calculate (pure arithmetic), call_agent (inter-agent), and
# every editor tool.
_UNTRUSTED_TOOLS: frozenset[str] = frozenset({
    'read_file', 'grep', 'web_extractor', 'web_search', 'read_logs', 'shell_cmd',
    'code_interpreter', 'call_cli_agent',
})

# Per-member cap for the full args sent to the security guard in a grouped edit batch.
# The guard should see the COMPLETE old_content/new_content of each edit: a truncated
# input is a security blind spot (a malicious tail past the cut would be invisible).
# The cap is a context-safety valve for pathological hunks, not a default: it only
# truncates a single field that exceeds it, and marks it so the guard is never
# silently shown a partial edit.
_MAX_EDIT_ARG_CHARS = 8000


def _edit_arg_for_guard(s: str, cap: int = _MAX_EDIT_ARG_CHARS) -> str:
    """Full edit-field content for the security guard. If a single field exceeds the
    safety cap, truncate and append a marker so the guard knows it is not seeing the
    whole field (and can be conservative about it)."""
    if len(s) <= cap:
        return s
    return s[:cap] + f'\n…[TRUNCATED, {len(s)} chars total]'


def _swap_identity_lost(pool, instance, inst_name: str) -> bool:
    """True when a stack swap has parked ``instance`` out of the live fleet.

    ``park_active_stack`` ends with ``_clear_pool_state``, which clears
    ``pool.instances``; the wedged instance an engine thread still holds is then no
    longer ``pool.instances[name]``, so its identity is lost. That is the DURABLE halt
    signal (a force-halted turn whose blocking tool unblocks only after the swap event
    latch and ``_halted_instances`` have been cleared still sees identity lost).

    Gated on ``ENABLE_STACK_SWAP`` read live, so the off-path short-circuits before
    touching the pool (M1 byte-identity). This mirrors the identity sub-condition of
    the run-loop turn-boundary gate (``engine/run_loop.py``): the gate stops the turn
    from resuming, while this predicate covers the window where a wedged tool
    completes between the gate check and the normal-completion FUNCTION append.
    """
    if not getattr(_ac_settings, 'ENABLE_STACK_SWAP', False):
        return False
    return instance is not getattr(pool, 'instances', {}).get(inst_name)


def _wrap_untrusted(tool_name: str, result):
    """Wrap a tool result in trust-boundary delimiters for the LLM-facing function
    message (OWASP LLM01). Returns result unchanged when the feature flag is off, the
    tool is not in the untrusted allowlist, or the result is not a string (multimodal
    / structured output). Reads the live ``settings.UNTRUSTED_TOOL_OUTPUT_WRAPPER``
    module global (single source of truth at runtime, written by
    engine/turn_setup.py each turn), so tests toggle it via monkeypatch on the
    ``agent_cascade.settings`` module.
    """
    if not _ac_settings.UNTRUSTED_TOOL_OUTPUT_WRAPPER:
        return result
    if tool_name not in _UNTRUSTED_TOOLS:
        return result
    if not isinstance(result, str):
        return result
    return f'<{UNTRUSTED_TOOL_OUTPUT_TAG}>\n{result}\n</{UNTRUSTED_TOOL_OUTPUT_TAG}>'


# Async control verbs that only inspect or terminate an ALREADY-RUNNING background task.
# They spawn nothing, consume no LLM/GPU slot, and must stay reachable while the pool is
# paused — otherwise a paused pool makes a stuck run both unobservable and un-abortable
# (a __status call sat in the pause gate for 5 minutes). __wait is deliberately
# excluded: it blocks by design and should honor the pause.
_PAUSE_EXEMPT_CONTROL_VERBS: frozenset[str] = frozenset({'__status', '__kill', '__ctrl_c'})


def _is_pause_exempt_control_call(tool_name: str, tool_args) -> bool:
    """True when the call is a status/kill/interrupt control verb for an async task.

    The verb travels in ``task`` for ``call_cli_agent`` and in ``command`` for
    ``shell_cmd``; both address an existing run via ``tool_id``. Args may be a dict
    or a JSON object string.
    """
    if tool_name not in ('call_cli_agent', 'shell_cmd'):
        return False
    args = tool_args
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (TypeError, ValueError):
            return False
    if not isinstance(args, dict) or args.get('tool_id') is None:
        return False
    verb = args.get('task') if tool_name == 'call_cli_agent' else args.get('command')
    return isinstance(verb, str) and verb.strip().lower() in _PAUSE_EXEMPT_CONTROL_VERBS


class ToolExecMixin:
    """Mixin providing tool-execution and image-handling methods."""

    def _wait_until_resumed(self, inst_name: str, tool_name: str, tool_args) -> None:
        """Cooperatively wait while the pool is paused.

        Status/kill/interrupt control verbs for an already-running async task are exempt:
        they spawn nothing, use no LLM/GPU slot, and must stay reachable while paused
        (a __status call otherwise sat in this gate for five minutes).
        """
        if _is_pause_exempt_control_call(tool_name, tool_args):
            return
        while self.pool.is_paused():
            if self._is_terminal_stop(inst_name):
                break  # Terminal stop — exit pause-wait, will break at next _is_stopped check
            self.pool.wait_if_paused(timeout=1.0)

    def _execute_one_detected_tool(self, out, out_idx: int, ctx: '_ToolExecBatchCtx',
                                   executed_tools: list, file_groups: dict,
                                   already_emitted: set, closed_idx: set,
                                   terminate_active: bool) -> '_CallOutcome':
        """Execute a single detected tool call — the body of one
        ``_execute_detected_tools`` loop iteration — and report the per-call outcome
        for the caller to fold into the batch flags.

        The helper does NOT own the enclosing loop's control flow: a ``break``/``continue``
        in the original body is re-expressed as an ``action`` on the returned
        ``_CallOutcome`` ('break' for a terminal stop, 'continue' for a normal skip past
        this tool, 'skip' for no-tool / already-emitted) and the caller acts on it. The
        AgentTerminatedError raise propagates out unchanged. ``terminate_active`` is
        returned as its post-call latch value. Mutates ``executed_tools``,
        ``already_emitted``, and ``closed_idx`` in place (shared batch state).
        """
        instance = ctx.instance
        inst_name = ctx.inst_name
        use_tool, tool_name, tool_args, _ = self._detect_tool(out)
        if not use_tool:
            return _CallOutcome('skip', False, terminate_active)

        # Leader already emitted this member's result via the grouped batch path.
        if out_idx in already_emitted:
            return _CallOutcome('skip', False, terminate_active)

        # Cooperatively wait if paused — don't skip tool execution, just wait.
        # Status/kill/interrupt control verbs for an already-running async task
        # are exempt (see _wait_until_resumed).
        self._wait_until_resumed(inst_name, tool_name, tool_args)

        # Stop/halt check BEFORE tool execution (check before setting
        # used_any_tool)
        if self._is_terminal_stop(inst_name):
            return _CallOutcome('break', False, terminate_active)
        elif self._is_suspended_by_compression(inst_name):
            # Compression-halt is a suspension, not termination — wait, then retry this tool.
            logger.debug('tool exec suspended by compression - %s', inst_name)
            if not self._wait_for_compression_to_clear(inst_name):
                return _CallOutcome('break', False, terminate_active)  # Terminal stop during wait
            return _CallOutcome('continue', False, terminate_active)  # Resumed, re-enter tool dispatch loop with current tool

        # Additional check: raise AgentTerminatedError if this instance was terminated.
        # This allows sync children to propagate the signal up to their parent rather
        # than completing long-running tools after termination.
        inst = self.pool.get_instance(inst_name)
        if inst and inst.is_terminated:
            raise AgentTerminatedError(inst_name)

        # ── Disabled/Inexistent Tool Auto-Deny
        # ────────────────────────────
        # Defense-in-depth: check if tool is disabled BEFORE execution.
        # Disabled tools are still in function_map (only filtered from
        # active functions sent to LLM). If an agent generates a call for a
        # disabled tool, it gets auto-denied here.
        deny_reason = self._auto_deny_reason(
            ctx.primary_template, ctx.primary_disabled_tools, ctx.primary_function_map, tool_name)
        if deny_reason is not None:
            self._auto_deny_tool_call(
                instance, inst_name, out, tool_name, deny_reason, ctx.response, executed_tools)

            closed_idx.add(out_idx)  # denial closed this tool call's result
            return _CallOutcome('continue', True, terminate_active)  # Skip actual tool execution

        # ── terminate-tools: crash out the batch with markers ────────────────
        # Off-path-safe: _consume_terminate_tools short-circuits when no request
        # is pending (and degrades to False on mock/bare pools), so a normal run
        # is unchanged. When the signal is observed — the user pressed Terminate
        # while THIS batch is running — mark every still-open tool call with a
        # [TOOL TERMINATED] FUNCTION result and dispatch nothing further. The turn
        # then COMPLETES normally (no break, no run abort, instance stays RUNNING);
        # terminate_active latches so the cleared signal need not be read again.
        if terminate_active:
            # Already latched (loop-head or post-dispatch). The latch-edge scan
            # closed every still-open tool call in turn_output — a fixed list that
            # nothing opens later — so skip dispatch WITHOUT re-scanning. A
            # per-iteration re-walk of the now-closed batch is O(N^2) for no gain.
            return _CallOutcome('continue', False, terminate_active)
        if self._consume_terminate_tools(inst_name):
            terminate_active = True
            used = self._terminate_remaining_tools(
                instance, inst_name, ctx.turn_output, ctx.response,
                executed_tools, closed_idx) > 0
            return _CallOutcome('continue', used, terminate_active)

        # ── Multi-edit same-file grouping (engine-level) ────────────
        # A reducible same-file run collapses to one approval + N serial
        # edit_file applications (no rollback). Only the LEADER (whose index
        # is a dict key)
        # dispatches; it emits exactly N FUNCTION results (successes and any
        # failures), then continues so the loop never re-runs dispatch for the
        # members. file_groups empty → _group is None → no-op (single-edit path
        # unchanged).
        _group = file_groups.get(out_idx)
        if _group is not None:
            try:
                self._execute_file_mutation_batch(
                    instance, inst_name, _group, ctx.turn_output,
                    ctx.response, executed_tools, already_emitted)
            except Exception as _batch_err:
                # The batch executor is internally guarded and should never
                # propagate, but emit an error result for any member it left
                # un-emitted so no tool_call_id is orphaned (no API 400).
                for _m in _group:
                    if _m in already_emitted:
                        continue
                    self._emit_synthetic_fn_msg(
                        instance, ctx.turn_output[_m], _m,
                        f'Error: edit_file execution failed: {_batch_err}',
                        executed_tools, already_emitted, ctx.response, inst_name=inst_name)
            # The batch closed the leader + every member's FUNCTION
            # result (successes, failures, and the fallback above), so mark them
            # all closed — terminate markers must skip them.
            closed_idx.add(out_idx)
            closed_idx.update(_group)
            return _CallOutcome('continue', True, terminate_active)

        used = True

        # Extract function_id from the assistant message that had the tool call
        # BEFORE executing — critical: without it the LLM API can't match the
        # FUNCTION result to the tool call.
        function_id = _function_id_of(out)

        # Dispatch the single tool call: the telemetry span (start/end), the
        # dispatcher call + three failure modes, output caching, string-error
        # detection, MCP-usage tracking, result post-processing, and the
        # post-dispatch terminate latch all live in _dispatch_single_tool. The
        # per-call batch markers come back on the result and are ORed into the
        # batch-accumulated flags in the caller — those flags gate the deferred-restore
        # safety net in the enclosing try/finally.
        res = self._dispatch_single_tool(
            instance, inst_name, tool_name, tool_args, ctx.llm_messages, function_id,
            ctx.ca_indices, ctx.mg_indices, ctx.guard_indices, out_idx, ctx.tel, terminate_active)
        terminate_active = res.terminate_active
        ran_ca = res.ran_ca
        reached_last_ca = res.reached_last_ca
        ran_mg = res.ran_mg
        reached_last_mg = res.reached_last_mg
        ran_guard = res.ran_guard
        reached_last_guard = res.reached_last_guard
        tool_result = res.tool_result
        _tool_success = res.tool_success

        # Track compress_context execution and record telemetry
        if tool_name == 'compress_context':
            inst = self.pool.get_instance(inst_name)
            if inst:
                self._rebuild_working_set(ctx.messages, ctx.llm_messages, inst_name)
            # Item 10: Validate message pool after agent-triggered
            # compression
            conv = self.pool.get_conversation(inst_name)
            if conv and not validate_message_pool(conv, inst_name):
                logger.error(
                    f"[MSG POOL VALIDATION] Pool invalid after agent-triggered compression for '{inst_name}'")

        # Build function result message — include function_id and tool_success per
        # OpenAI spec.
        # Trust-boundary wrap (OWASP LLM01): _wrap_untrusted wraps the
        # already-post-processed result — truncation/warnings are applied first
        # by _postprocess_tool_result, so the delimiters add ~40 chars over
        # DEFAULT_TOOL_RESULT_MAX_CHARS. The same fn_msg reaches conv, the JSONL
        # log, and the UI response stream, so with the flag ON the <tag> markers
        # are visible to the user by design (explicit data framing).
        fn_msg = Message(
            role=FUNCTION,
            name=tool_name,
            content=_wrap_untrusted(tool_name, tool_result),
            extra={
                'function_id': function_id or ORPHAN_TOOL_CALL_ID,
                'tool_success': _tool_success,
            },
        )
        # STACK-SWAP late-result guard (D-KILLED, S4). If a swap parked this
        # instance while its tool was wedged past the grace window, park already
        # closed the call with the standard killed result
        # (snapshot._inject_killed_tool_result). Appending the real result now
        # would give two FUNCTION results sharing one function_id (invalid
        # replay). The run-loop identity gate stops the turn from resuming, but
        # the tool can still complete in the window between that check and this
        # append, so re-check identity here. No-op when identity is intact
        # (normal operation): the predicate short-circuits on ENABLE_STACK_SWAP.
        if _swap_identity_lost(self.pool, instance, inst_name):
            logger.info('[STACK_SWAP] %s discarding late real tool result for '
                        'function_id=%s (parked/swapped; killed close stands)',
                        inst_name, function_id or ORPHAN_TOOL_CALL_ID)
        else:
            self._append_and_log(instance, fn_msg)
            ctx.response.append(fn_msg)  # Stream tool result to UI (separate list for streaming)

        # Track executed tool for orphan handling
        executed_tools.append(tool_name)
        # This tool call's FUNCTION result is now closed.
        closed_idx.add(out_idx)
        # If a terminate fired DURING the blocking call above (post-dispatch latch),
        # mark every tool still open in this batch now, then let the loop continue
        # normally — remaining iterations just continue-skip (terminate_active is
        # latched and everything is closed), so the turn completes with [TOOL
        # TERMINATED] markers and no run abort. `used` is already True on this path,
        # so the count only carries the side effect of closing the remaining tools.
        if terminate_active:
            self._terminate_remaining_tools(
                instance, inst_name, ctx.turn_output, ctx.response,
                executed_tools, closed_idx)

        return _CallOutcome(
            'continue', used, terminate_active,
            ran_ca, reached_last_ca, ran_mg, reached_last_mg, ran_guard, reached_last_guard)

    def _execute_detected_tools(self, instance: AgentInstance, inst_name: str, turn_output: List[Message],
                                messages: List[Message], llm_messages: List[Message], response: List[Message]) -> bool:
        """Execute tools detected in turn output.

        Scans turn_output for tool calls, executes them with telemetry tracking,
        handles truncation and error detection, adds FUNCTION result messages to
        all working sets, and handles orphaned tool calls from early breaks.

        Args:
            instance: AgentInstance for execution context
            inst_name: Instance name for logging and halt checks
            turn_output: Messages to scan for tool calls
            messages: Full message set to append FUNCTION results
            llm_messages: LLM-formatted message set to append FUNCTION results
            response: Response list for streaming to UI

        Returns:
            True if any tools were executed, False otherwise
        """
        used_any_tool = False
        executed_tools = []  # Track which tools were actually executed (for orphan handling)
        # Multi-edit same-file grouping: leader-eager-emit bookkeeping. file_groups maps a
        # leader tool-call index to the ordered member indices of a reducible same-file run;
        # _already_emitted tracks indices whose FUNCTION result the leader already emitted,
        # so the loop skips them without re-running dispatch side effects. No groups → both
        # are inert and the single-edit path is unchanged.
        file_groups = self._scan_file_mutation_groups(turn_output, inst_name)
        _already_emitted = set()
        # Index set of tool calls whose FUNCTION result is already closed
        # (dispatched, auto-denied, grouped, or terminate-marker-emitted). The terminate
        # batch uses it to emit exactly one marker per still-open tool call — never a
        # double, never a miss — keeping the batch schema-valid. Stays empty unless a
        # terminate is observed, so the normal path is byte-identical.
        closed_idx = set()
        # One-shot latch: flipped once a terminate signal is observed this batch, so every
        # remaining tool is marked without re-reading the (already-cleared) pool signal.
        terminate_active = False

        # ── Resolve tool policy once (template, disabled tools, function map) ────────
        # Outside the loop. Template and disabled tool list don't change during the loop.
        # Shared with orphan handling via _resolve_tool_policy.
        _primary_template, _primary_disabled_tools, _primary_function_map = self._resolve_tool_policy(instance)

        # Telemetry collector (stable for the duration of this batch).
        _tel = self._telemetry()

        # ── Parallel-call_agent / media_gen batch detection (single source of truth) ───────
        # A parent may issue several call_agent (or media_gen) tool calls in ONE turn_output.
        # Their parent context is identical across the batch (no LLM generation between tool
        # calls), so only the FIRST needs to arm the parent save and only the LAST needs to swap
        # the parent model back in. turn_output is the complete, ordered tool-call list for this
        # turn, already in memory, so the batch structure is known STATICALLY — no runtime
        # in-flight counter. _scan_tool_batch_indices uses the SAME _detect_tool the loop uses
        # so the detector cannot diverge from what actually runs. is_first/is_last flags are
        # threaded per-call (never shared instance state) so nested/parallel agents stay correct.
        ca_indices, mg_indices, guard_indices = self._scan_tool_batch_indices(turn_output, inst_name)

        # Whether any call_agent actually ran in this batch — gates the safety net below so it never
        # fires for a batch that contained no call_agent (nothing was ever deferred).
        ran_ca = False
        # Control-flow marker (NOT a deferral flag): did the loop reach and process the batch's LAST
        # call_agent? If it did, the correct end-of-batch handling already happened (a SYNC last child ran
        # its full restore; an ASYNC last child intentionally leaves the label to self-heal at the next
        # _setup_turn). The safety net must therefore fire ONLY when this stayed False — i.e. the loop exited
        # early (terminal-stop break / AgentTerminatedError raise) before the last call_agent.
        reached_last_ca = False
        # Media-gen counterparts (same polarity as the call_agent markers above).
        ran_mg = False
        reached_last_mg = False
        # shell_cmd guard counterparts. ran_guard: a guard-needing shell_cmd actually ran
        # (only such calls save/defer; an auto-approved shell_cmd never arms the label).
        # reached_last_guard (control-flow marker, NOT a deferral flag): the loop reached and
        # dispatched the batch's LAST guard. If it did, that guard performed the full restore
        # (clearing the label), so the safety net must NOT fire. It fires only on an early exit
        # (terminal-stop break / AgentTerminatedError raise) before the last guard.
        ran_guard = False
        reached_last_guard = False
        # BUG_0575: per-instance control-flow marker armed by the SYNC last child's
        # _run_child_sync when it defers the parent KV restore to the engine's
        # post-batch dispatch (before or after the compression check depending on
        # self-compression). Cleared here so a stale value from a prior turn cannot
        # leak into this batch's deferred-restore decision (the flag is also cleared
        # on consumption below and on instance termination).
        instance._last_ca_sync_deferred_restore = False

        # The whole loop is wrapped in try/finally so the deferred restore is guaranteed to run on
        # EVERY exit path — including the terminal-stop break and the AgentTerminatedError raise, both
        # of which bypass the orphan-handling block that follows the loop.
        try:
            # Loop-invariant batch context, built once for the whole batch. Every tool
            # call in the batch shares these (nothing here changes mid-loop); the
            # mutable batch state (executed_tools / file_groups / _already_emitted /
            # closed_idx / terminate_active) is passed to the helper separately.
            ctx = _ToolExecBatchCtx(
                instance, inst_name, turn_output, messages, llm_messages, response,
                _primary_template, _primary_disabled_tools, _primary_function_map,
                _tel, ca_indices, mg_indices, guard_indices)
            for _out_idx, out in enumerate(turn_output):
                # One tool call per iteration; the per-call logic lives in
                # _execute_one_detected_tool. The helper never breaks/continues the
                # enclosing loop itself — it reports back an action and the caller
                # owns the control flow (see the action mapping on _CallOutcome).
                outcome = self._execute_one_detected_tool(
                    out, _out_idx, ctx, executed_tools, file_groups, _already_emitted,
                    closed_idx, terminate_active)
                # Fold the per-call batch markers into the batch-accumulated flags that
                # gate the deferred-restore safety net in the finally below. A skipped or
                # terminal iteration reports all-False markers, so the OR is a no-op.
                ran_ca = ran_ca or outcome.ran_ca
                reached_last_ca = reached_last_ca or outcome.reached_last_ca
                ran_mg = ran_mg or outcome.ran_mg
                reached_last_mg = reached_last_mg or outcome.reached_last_mg
                ran_guard = ran_guard or outcome.ran_guard
                reached_last_guard = reached_last_guard or outcome.reached_last_guard
                # terminate_active is a one-shot latch: read the helper's value back.
                terminate_active = outcome.terminate_active
                used_any_tool = used_any_tool or outcome.used_any_tool
                if outcome.action == 'break':
                    break

        finally:
            # Guarantee a still-pending deferred parent/KV restore is NOT lost when the batch
            # loop exits early (terminal-stop break / compression break / AgentTerminatedError raise),
            # all of which bypass the orphan-handling block below. The shell_cmd-guard net runs FIRST,
            # then the call_agent net, then the media_gen net; each gates on its ran_*/reached_last_*
            # markers plus a still-pending _state_label. Full gate rationale lives in
            # _run_deferred_state_restore_safety_nets.
            self._run_deferred_state_restore_safety_nets(
                instance, inst_name,
                ran_ca=ran_ca, reached_last_ca=reached_last_ca,
                ran_mg=ran_mg, reached_last_mg=reached_last_mg,
                ran_guard=ran_guard, reached_last_guard=reached_last_guard)

        # ── Handle orphaned tool calls from early break
        # ───────────────────────────────
        # If halt/stop was detected mid-loop, remaining tools in turn_output
        # don't have FUNCTION results. Add placeholder FUNCTION messages to prevent
        # API Error 400 (orphaned tool_call_id's). Runs only when the instance is
        # stopped; the placeholder batch is owned by _handle_orphaned_tool_calls.
        if self._is_stopped(inst_name):
            self._handle_orphaned_tool_calls(
                instance, inst_name, turn_output, executed_tools, response)

        # The SYNC last child's _run_child_sync re-acquired the slot but deferred the
        # parent KV restore to here (BUG_0575). Read-and-clear the one-shot marker so
        # it never double-fires; the restore is dispatched either before the proactive
        # compression check (self-compression ON) or after it (legacy compressor path).
        deferred_sync_restore_pending = bool(instance._last_ca_sync_deferred_restore)
        if deferred_sync_restore_pending:
            instance._last_ca_sync_deferred_restore = False
            if self._get_pool_setting('self_compression_enabled', _ac_settings.SELF_COMPRESSION_ENABLED):
                # Self-compression reuses this instance's cached working view on the
                # same endpoint: the proactive check can immediately issue the
                # self-compression LLM turn, so the parent KV must be restored BEFORE
                # the check or that turn cold-reprocesses the full context (BUG_0778
                # incident: 133,597-token reprocess / 295 s inside compression attempt
                # #11). The deferred restore is still "pending" here only because the
                # restore was deferred to this batch's end; it is always valid.
                # Slot is still held (the sync child's defer short-circuit re-acquired
                # it and never released), so skip_reacquire=True avoids re-entering
                # reacquire_for, which would log a misleading sticky-keep WARNING.
                self.reacquire_after_slot_yield(
                    instance, inst_name, 'pre-compression deferred call_agent',
                    tolerate_failure=True, respect_toggle=False, skip_reacquire=True)
                deferred_sync_restore_pending = False

        compression_actually_rebuilt_this_turn = False
        if used_any_tool:
            compression_actually_rebuilt_this_turn = self._proactive_compression_check(
                instance, messages, llm_messages, response, check_label='post-tool') or False

        # Legacy compressor path (self-compression OFF): compression spawns a separate
        # agent and would discard the parent KV, so restore only when compression did
        # NOT rebuild the working set this turn. A signalled-but-not-rebuilt compression
        # (cooldown, overfeeding, fast-fail) leaves the deferred KV valid, so restore it
        # here, before the next LLM call — _setup_turn runs once per run, not per turn,
        # so there is no same-run self-heal to rely on. The child must actually have
        # armed the marker (a SYNC last child; an ASYNC last child never arms it and
        # self-heals at the next _setup_turn).
        if deferred_sync_restore_pending and not compression_actually_rebuilt_this_turn:
            self.reacquire_after_slot_yield(
                instance, inst_name, 'post-compression deferred call_agent',
                tolerate_failure=True, respect_toggle=False, skip_reacquire=True)

        return used_any_tool

    def _resolve_dispatch_batch_flags(self, tool_name: str, out_idx: int, ca_indices: set[int],
                                      mg_indices: set[int], guard_indices: set[int]) -> tuple:
        """Return ``(is_first_ca, is_last_ca, is_first_vram, is_last_vram,
        is_first_guard, is_last_guard)`` for a single tool call.

        Batch positions are read from the pre-scanned index sets (single source of
        truth — never recomputed by the dispatcher). A single-member batch -> both
        members True -> byte-identical to the pre-batch behavior; non-batched tools and
        auto-approved tools (e.g. a shell_cmd not in guard_indices) fall through to the
        safe True/True default.
        """
        if tool_name == 'call_agent':
            is_first_ca, is_last_ca = self._batch_position(out_idx, ca_indices)
            return (is_first_ca, is_last_ca, True, True, True, True)
        if tool_name == 'media_gen':
            is_first_vram, is_last_vram = self._batch_position(out_idx, mg_indices)
            return (True, True, is_first_vram, is_last_vram, True, True)
        if tool_name == 'shell_cmd' and out_idx in guard_indices:
            is_first_guard, is_last_guard = self._batch_position(out_idx, guard_indices)
            return (True, True, True, True, is_first_guard, is_last_guard)
        return (True, True, True, True, True, True)

    def _dispatch_single_tool(self, instance: AgentInstance, inst_name: str, tool_name: str,
                              tool_args: dict, llm_messages: List[Message], function_id: Optional[str],
                              ca_indices: set[int], mg_indices: set[int], guard_indices: set[int],
                              out_idx: int, tel, terminate_active: bool) -> DispatchResult:
        """Dispatch one detected tool call, telemetry-wrapped, then latch any terminate.

        Wraps ``tool_dispatcher.execute_tool`` in the telemetry span (record start /
        record end), handles the dispatcher's three failure modes (termination,
        argument-validation, plumbing crash), caches oversized output, detects
        string-error results, tracks MCP usage, post-processes the result, and applies
        the post-dispatch terminate latch. The six batch markers are PER-CALL ("this
        call ran/reached call_agent / media_gen / guard") — the caller ORs them into the
        batch-accumulated flags that gate the deferred-restore safety net. Raises
        ``AgentTerminatedError`` to propagate a stop-check during execution; the
        enclosing ``_execute_detected_tools`` try/finally still runs the safety net.
        """
        # Track tool success/failure — needed for function_id matching and frontend
        # isToolFailure()
        _tool_success = True
        _tool_error = ''
        _dispatched = False  # execute_tool returned a result (set on normal-return path only)

        # Telemetry: record tool call start (non-blocking)
        if tel is not None:
            try:
                tel.record_tool_call_start(inst_name, tool_name)
            except Exception:
                pass

        # Bind tool_result before the try: the finally's _postprocess_tool_result call
        # references it unconditionally, and on the AgentTerminatedError re-raise path
        # execute_tool never binds it — an UnboundLocalError would mask the real error.
        tool_result = ''
        ran_ca = reached_last_ca = ran_mg = reached_last_mg = ran_guard = reached_last_guard = False

        try:
            # Set current instance name in thread-local for _resolve_path warnings
            set_current_instance_name(inst_name)
            # BUG_0471: bind the swap-interrupt exception lazily (matching child_runner's
            # cycle-avoidance convention) so the inner try can re-raise it ahead of Exception.
            from agent_cascade.child_runner import ChildAgentInterruptedBySwap

            try:
                # Delegate to ToolDispatcher. call_agent / media_gen / shell_cmd-guard
                # batch positions come from the pre-scanned index sets (single source of
                # truth). Single-member batch -> both flags True -> unchanged; everything
                # else falls through to the safe True/True default.
                ran_ca = tool_name == 'call_agent'
                ran_mg = tool_name == 'media_gen'
                ran_guard = tool_name == 'shell_cmd' and out_idx in guard_indices
                (is_first_ca, is_last_ca, is_first_vram, is_last_vram,
                 is_first_guard, is_last_guard) = self._resolve_dispatch_batch_flags(
                    tool_name, out_idx, ca_indices, mg_indices, guard_indices)
                # Control-flow markers (NOT deferral flags): set BEFORE dispatch so they
                # stand even if execute_tool aborts.
                reached_last_ca = ran_ca and is_last_ca
                reached_last_mg = ran_mg and is_last_vram
                reached_last_guard = ran_guard and is_last_guard
                tool_result = self.tool_dispatcher.execute_tool(instance,
                                                                tool_name,
                                                                tool_args,
                                                                llm_messages,
                                                                function_id=function_id,
                                                                is_first_ca=is_first_ca,
                                                                is_last_ca=is_last_ca,
                                                                is_first_vram=is_first_vram,
                                                                is_last_vram=is_last_vram,
                                                                is_first_guard=is_first_guard,
                                                                is_last_guard=is_last_guard)
                _dispatched = True
            except AgentTerminatedError:
                # Clean abort from a stop-check during execution. Record the termination in
                # telemetry (success=False, error='terminated') so the finally's end-event
                # reflects a failure, not a spurious success, then re-raise for the caller.
                _tool_success = False
                _tool_error = 'terminated'
                raise
            except ChildAgentInterruptedBySwap:
                # BUG_0471 (load-bearing): re-raise AHEAD of the broad except below, which would
                # turn it into a tool_result and re-materialize the call_agent close. See the
                # ChildAgentInterruptedBySwap docstring.
                _tool_success = False
                _tool_error = 'swap_interrupted'
                raise
            except ToolArgumentValidationError as e:
                # Argument-gate rejection (dispatcher arg-gate or a tool's validate_args):
                # render the self-diagnosing message verbatim as an ERROR result and carry
                # e.reason as the machine-readable failure. Ordered ahead of `except Exception`.
                tool_result = f'ERROR: {e}'
                _tool_success = False
                _tool_error = e.reason
                # BUG_0503: tool-arg parse/schema rejection is a model-capability fault —
                # escalate sticky so the NEXT turn runs strong. v1 escalates on any arg-gate
                # fault; if a non-escalating reason is ever added, gate it here.
                from agent_cascade import llm_router
                if getattr(self.pool.settings, 'tiered_routing_enabled', False):
                    instance.routed_tier = llm_router.STRONG
            except Exception as e:
                # R3: present dispatcher/plumbing crashes with the SAME shape as a tool crash
                # (agent.py:_call_tool) — one compact root-cause line at ERROR, full traceback
                # demoted to DEBUG and deduped per (root type+msg). The LLM-facing result stays
                # compact (no multi-frame stack) for consistency with the tool-crash path.
                tool_result = self._format_tool_dispatch_error(e, tool_name, inst_name)
                _tool_success = False
                _tool_error = str(e)
            # Cache full output (if exceeds threshold)
            if isinstance(tool_result, str):
                self._cache_tool_output(inst_name,
                                        tool_name,
                                        tool_result,
                                        threshold=self.pool.settings.cache_threshold_chars)

            # ── Post-execution success detection
            # ────────────────────────────────
            # Many tools return an error message as a string instead of raising an
            # exception. NOTE: first-line heuristics — false positives are possible.
            # Gates telemetry metrics and frontend tool status display only: it does
            # NOT gate MCP-use recording below, nor execution flow.
            if _tool_success and isinstance(tool_result, str):
                _tool_success, _tool_error = self._detect_tool_result_failure(tool_result)

            # Unmark an MCP tool for post-compression unload (see
            # settings.UNLOAD_UNUSED_TOOLS_POST_COMPRESSION). A call unmarks whenever
            # dispatch returned a result, even an error-first-line one;
            # dispatcher-exception / validation / termination paths set no flag and
            # unmark nothing. Unmarking is NOT gated by the knob — it is a GIL-atomic
            # set.discard bounded by the deferred-set size, and the hook (compression
            # handler) decides what to do with it. Only MCP (deferred) tools are
            # unmarked; core tools are never in the unload universe.
            if _dispatched and MCPManager.is_mcp_tool(tool_name):
                instance._mcp_tools_marked_for_unload.discard(tool_name)
        finally:
            # Telemetry: record tool call end (non-blocking, always called)
            if tel is not None:
                try:
                    tel.record_tool_call_end(
                        inst_name,
                        tool_name,
                        success=_tool_success,
                        result_chars=len(tool_result) if isinstance(tool_result, str) else 0,
                        error=_tool_error,
                        is_call_agent=(tool_name == 'call_agent'),
                    )
                except Exception:
                    pass

            # Assemble final tool result with consistent layout of warnings, output, and
            # truncation (always runs even on exceptions). Only post-process when a
            # compression handler is configured. tool_result is always bound here (init to
            # '' before the try), so this is safe on the AgentTerminatedError re-raise path.
            if self.compression_handler:
                tool_result = self._postprocess_tool_result(instance, inst_name, tool_name, tool_result)

            # Clear thread-local instance name after draining to prevent stale references
            # across concurrent calls
            clear_current_instance_name()

        # ── terminate-tools: overwrite the just-returned result ────────────────
        # The signal was set DURING this blocking call (the loop head checked and did not
        # see it). Replace the real tool output with the [TOOL TERMINATED] marker and force
        # success=False BEFORE the caller builds fn_msg. consume is check-and-clear, so the
        # caller's post-dispatch path marks the remaining tools.
        if not terminate_active and self._consume_terminate_tools(inst_name):
            terminate_active = True
            tool_result = self._terminate_marker_text(inst_name)
            _tool_success = False

        return DispatchResult(
            tool_result=tool_result,
            tool_success=_tool_success,
            terminate_active=terminate_active,
            ran_ca=ran_ca,
            reached_last_ca=reached_last_ca,
            ran_mg=ran_mg,
            reached_last_mg=reached_last_mg,
            ran_guard=ran_guard,
            reached_last_guard=reached_last_guard,
        )

    def _resolve_tool_policy(self, instance: AgentInstance) -> tuple[object, set[str], dict]:
        """Resolve ``(template, disabled_tools, function_map)`` for an instance.

        Shared by the primary tool loop and orphan handling. The disabled-tools
        resolver is imported lazily *inside* this helper so the existing patch target
        ``agent_cascade.utils.disabled_tools.resolve_disabled_tools_for_agent`` keeps
        intercepting. Returns ``(None, set(), {})`` when the agent has no template.
        """
        from agent_cascade.utils.disabled_tools import resolve_disabled_tools_for_agent

        template = self.pool.get_template(instance.agent_class)
        disabled_tools: set[str] = set()
        function_map: dict = {}
        if template:
            # Use the centralized resolver instead of duplicating inline logic
            agent_name = getattr(template, 'name', '') or ''
            agent_type = getattr(template, 'agent_type', '') or ''
            instance_override = getattr(instance, '_generate_cfg_override', None)
            template_cfg = (getattr(template.llm, 'generate_cfg', None) if getattr(
                template, 'llm', None) is not None else {})

            disabled_tools = resolve_disabled_tools_for_agent(
                instance_override=instance_override,
                template_cfg=template_cfg,
                agent_name=agent_name,
                agent_type=agent_type,
            )

            # Independent class-scoped security floor — the use-time counterpart of the
            # offered-schema gate in helpers._get_active_functions_from_template. Denies the
            # read-only oversight classes (Admin, Reviewer) at call time even when the mutable
            # _generate_cfg_override carrier was rebuilt/nulled without the floor. Falls back to
            # instance.agent_class when the template lacks agent_type, matching the helpers gate.
            # Class-scoped to 'admin' + 'reviewer'.
            floor_class = (agent_type or (getattr(instance, 'agent_class', '') or ''))
            from agent_cascade.utils.disabled_tools import apply_class_read_only_floor
            disabled_tools = apply_class_read_only_floor(disabled_tools, floor_class)

            function_map = getattr(template, 'function_map', {})
        return template, disabled_tools, function_map

    def _handle_orphaned_tool_calls(self, instance: AgentInstance, inst_name: str,
                                    turn_output: List[Message], executed_tools: List[str],
                                    response: List[Message]) -> None:
        """Add placeholder FUNCTION results for tool calls left orphaned by an early
        halt/stop, preventing API Error 400 from orphaned tool_call_ids.

        Called only when the instance is stopped (guarded by the caller). Holds
        ``instance._compression_lock`` for the whole placeholder batch (single acquisition
        around the loop AND the count warning), skips already-executed tool names, applies
        the same disabled/inexistent denial rules via ``_auto_deny_reason``, appends with
        ``_append_and_log(..., lock_held=True)``, streams to the UI ``response`` list,
        tracks each tool in ``executed_tools``, and logs the count of placeholders added.
        """
        executed_set = set(executed_tools)  # Convert to set for O(1) lookup
        tools_processed = 0

        # Resolve tool policy (shared with the primary loop) outside the
        # compression lock — template/disabled list don't change during the loop.
        _orphan_template, _orphan_disabled_tools, _orphan_function_map = self._resolve_tool_policy(instance)

        with instance._compression_lock:  # FIX #1: Batch lock acquisition for all placeholder appends
            # Ids that already have a real result, scanned under the lock so this batch is
            # atomic vs. any concurrent append (matches the boot/restore close's pairing
            # guard). Never inject a second result for an already-answered call.
            answered_ids = _answered_function_ids(instance)

            for out in turn_output:
                use_tool, tool_name, tool_args, _ = self._detect_tool(out)
                if not use_tool:
                    continue

                # Only add placeholder for tools that were NOT executed
                if tool_name in executed_set:
                    continue

                # A call_agent is a tracked, in-flight delegation: it either already has a
                # real result or will get one when the child completes. A killed-placeholder
                # for it is never correct (it would be a duplicate FUNCTION result -> 400),
                # so never close a call_agent with a placeholder here.
                if tool_name == 'call_agent':
                    continue

                # ── Disabled/Inexistent Tool Auto-Deny (orphan handling)
                # ────────
                # For unexecuted tools due to halt, check if they're disabled/inexistent.
                # If so, give proper denial message instead of generic "skipped" message.
                deny_reason = self._auto_deny_reason(
                    _orphan_template, _orphan_disabled_tools, _orphan_function_map, tool_name)
                if deny_reason is not None:
                    # Log the denial (matching primary loop pattern)
                    logger.info(f"Auto-denying tool '{tool_name}' for agent {inst_name} — tool is {deny_reason}.")

                # Extract function_id from the assistant message that had the tool call
                _orphan_function_id = _function_id_of(out)  # Use same pattern as primary loop

                # Duplicate guard: the call already has a real result (e.g. a call_agent
                # whose child returned before the halt), so appending a placeholder here
                # would emit a second FUNCTION result for the same id -> OpenAI 400. Skip.
                if _orphan_function_id and _orphan_function_id in answered_ids:
                    continue

                # Add placeholder FUNCTION result for unexecuted tool.
                # Use denial message if tool is disabled/inexistent, otherwise skip message.
                if deny_reason:
                    fn_content = f"Tool '{tool_name}' was auto-denied because it is {deny_reason} for this agent. This tool cannot be used."
                else:
                    fn_content = f"Tool execution skipped: instance {inst_name} was halted/stopped"

                # Telemetry: record tool call start and end (matching primary loop pattern)
                if (tel := self._telemetry()) is not None:
                    try:
                        tel.record_tool_call_start(inst_name, tool_name)
                        tel.record_tool_call_end(
                            inst_name,
                            tool_name,
                            success=False,
                            result_chars=len(fn_content),
                            truncated=False,
                            error=f"Tool {deny_reason}" if deny_reason else 'Skipped (halt/stop)',
                            is_call_agent=(tool_name == 'call_agent'),
                        )
                    except Exception:
                        pass

                fn_msg = Message(
                    role=FUNCTION,
                    name=tool_name,
                    content=fn_content,
                    extra={
                        'function_id': _orphan_function_id or ORPHAN_TOOL_CALL_ID,  # Use same pattern as primary loop
                        'tool_success': False,
                    },
                )
                self._append_and_log(instance, fn_msg, lock_held=True)
                response.append(fn_msg)  # Stream to UI (separate list for streaming)

                # Track as executed for consistency (matching primary loop pattern)
                executed_tools.append(tool_name)

                tools_processed += 1

            if tools_processed > 0:
                logger.warning(
                    f"Added {tools_processed} placeholder FUNCTION messages for unexecuted tools in {inst_name}")

    def _consume_terminate_tools(self, inst_name) -> bool:
        """Atomically consume the pool's terminate-tools signal for an instance.

        Best-effort by construction — terminate must never crash a turn — so this degrades
        to ``False`` when the pool does not implement ``consume_terminate_tools`` (mock /
        bare-harness / legacy pools) or the call raises. The ``is True`` identity check on
        the pool's return is deliberate: a MagicMock/test pool auto-fabricates a TRUTHY
        child mock, and only the real bool ``True`` singleton may open the terminate path
        (see .agent_lessons/magicmock-pool-setting-truthy-default.md). Off-path cost when
        no terminate is pending is a getattr + one short-circuiting call — negligible vs.
        the tool execution it guards.
        """
        consume = getattr(self.pool, 'consume_terminate_tools', None)
        if consume is None:
            return False
        try:
            return consume(inst_name) is True
        except Exception as e:  # best-effort: a pool error must never break the run
            logger.debug(f'consume_terminate_tools failed for {inst_name}: {e}')
            return False

    def _terminate_marker_text(self, inst_name) -> str:
        """Choose the marker text for an aborted tool result: the DETACHED variant naming the
        still-running PIDs when the user aborted with detach, else the terminated variant.

        Peeks the pool's non-consuming ``terminate_tools_mode`` and, for detach, its
        ``detached_process_pids`` — never consumes or clears either. Degrades to
        ``TOOL_TERMINATED_TEXT`` (today's marker) when the pool predates the mode API (mock /
        bare / legacy pools) or any peek raises, so the marker path can never break a turn.
        When the detach record carries no PID (a pure sync blocking-I/O tool exposes no
        handle), ``pid_list`` reads 'unknown' rather than a fabricated number."""
        peek_mode = getattr(self.pool, 'terminate_tools_mode', None)
        if peek_mode is None:
            return TOOL_TERMINATED_TEXT.format(inst_name=inst_name)
        try:
            if peek_mode(inst_name) != 'detach':
                return TOOL_TERMINATED_TEXT.format(inst_name=inst_name)
            get_pids = getattr(self.pool, 'detached_process_pids', None)
            pids = get_pids(inst_name) if get_pids is not None else []
            pid_list = ', '.join(str(p) for p in pids) if pids else 'unknown'
            return TOOL_DETACHED_TEXT.format(inst_name=inst_name, pid_list=pid_list)
        except Exception:  # noqa: BLE001 — the marker path must never break a turn
            return TOOL_TERMINATED_TEXT.format(inst_name=inst_name)

    def _terminate_remaining_tools(self, instance, inst_name, turn_output, response,
                                   executed_tools, closed_idx) -> int:
        """Emit a ``[TOOL TERMINATED]`` FUNCTION result for every tool call in
        ``turn_output`` that is still open, so an aborted batch stays schema-valid (no
        orphaned ``function_call`` -> no API 400 on replay) and the turn can complete.

        Index-based and idempotent: a tool index is skipped if it already appears in
        ``closed_idx`` (dispatched, auto-denied, grouped, or emitted by a prior call here),
        so repeated calls never double-emit and never miss. ``closed_idx`` is the single
        source of truth — every path that closes a tool call adds to it — so no separate
        emitted-set is needed. Mirrors ``_handle_orphaned_tool_calls``' FUNCTION shape but
        does NOT stop the run — the caller continues the turn normally. Returns the number
        of markers emitted.
        """
        emitted = 0
        for _idx, out in enumerate(turn_output):
            if _idx in closed_idx:
                continue
            use_tool, tool_name, _args, _extra = self._detect_tool(out)
            if not use_tool:
                continue
            self._emit_terminated_fn_msg(instance, out, tool_name, _idx, inst_name, response)
            executed_tools.append(tool_name)
            closed_idx.add(_idx)
            emitted += 1
        if emitted:
            logger.warning(f"Added {emitted} [TOOL TERMINATED] FUNCTION messages for aborted tools in {inst_name}")
        return emitted

    def _emit_terminated_fn_msg(self, instance, out, tool_name, idx, inst_name, response) -> None:
        """Append exactly one ``[TOOL TERMINATED]`` FUNCTION result for a tool
        call left open by a terminate request, closing its ``function_id`` so the batch
        stays schema-valid on replay.

        Same shape as the orphan placeholder (role/name/content + ``extra={function_id,
        tool_success: False}``) and the same exception-safety as ``_emit_synthetic_fn_msg``:
        the message is appended to the conversation and the UI ``response`` list even if
        building it, recording telemetry, or logging it fails — terminate must never crash
        the run. Unlike the orphan handler this is NOT gated on a halt/stop flag; it is the
        user-requested abort marker and the turn continues afterward.

        Not folded into a single shared helper with ``_handle_orphaned_tool_calls`` /
        ``_emit_synthetic_fn_msg`` despite the near-identical build/telemetry/append shape:
        the orphan handler holds ``instance._compression_lock`` across its whole batch and
        appends with ``lock_held=True`` using plain content, while the synthetic helper is
        hardcoded to ``'edit_file'`` and derives ``tool_success`` from a result-string
        heuristic. Unifying would couple this new path to those proven-path policies for no
        behavioral gain, so the consistent FUNCTION shape is shared by convention instead.
        """
        fn_content = self._terminate_marker_text(inst_name)
        # Extract function_id with the same pattern as the orphan/primary-loop path.
        function_id = _function_id_of(out)
        # Build defensively: even if the first construction raises, retry with the same
        # safe defaults so we always have a marker to append (no orphaned function_call).
        try:
            fn_msg = Message(
                role=FUNCTION,
                name=tool_name,
                content=_wrap_untrusted(tool_name, fn_content),
                extra={'function_id': function_id or ORPHAN_TOOL_CALL_ID, 'tool_success': False},
            )
        except Exception as build_err:
            logger.error(f'terminate marker build failed (idx={idx}): {format_crash(build_err)}')
            # Genuine fallback: drop the trust-boundary wrapper (the wrapper calls into the
            # feature-flag/allowlist path, the more fragile half of the build) and use plain
            # content — mirroring _handle_orphaned_tool_calls, which appends plain content.
            # A retry with identical args could re-raise on the same input; this cannot, so
            # we always have a marker to append and no function_call is orphaned.
            fn_msg = Message(
                role=FUNCTION,
                name=tool_name,
                content=fn_content,
                extra={'function_id': function_id or ORPHAN_TOOL_CALL_ID, 'tool_success': False},
            )
        # Telemetry: one start/end pair per emitted marker (never breaks the run).
        if (tel := self._telemetry()) is not None:
            try:
                tel.record_tool_call_start(inst_name, tool_name)
                tel.record_tool_call_end(
                    inst_name,
                    tool_name,
                    success=False,
                    result_chars=len(fn_content),
                    truncated=False,
                    error='Tool terminated by user request',
                    is_call_agent=(tool_name == 'call_agent'),
                )
            except Exception as tel_err:
                logger.debug(f'terminate marker telemetry failed (idx={idx}): {format_crash(tel_err)}')
        try:
            self._append_and_log(instance, fn_msg)
        except Exception as append_err:
            logger.error(f'terminate marker log append failed (idx={idx}): {format_crash(append_err)}')
        response.append(fn_msg)  # Stream to UI (separate list for streaming)

    def _run_deferred_state_restore_safety_nets(self, instance: AgentInstance, inst_name: str,
                                               ran_ca: bool, reached_last_ca: bool,
                                               ran_mg: bool, reached_last_mg: bool,
                                               ran_guard: bool, reached_last_guard: bool) -> None:
        """Run the deferred state-restore safety nets for a tool batch.

        Called from the loop's ``finally`` (after the loop, before orphan handling) so a
        still-pending deferred restore is NOT lost when the batch loop exits early. Nets run
        in this order: the shell_cmd-guard net FIRST, then the call_agent net, then the media_gen
        net (ordering matters: each net clears the shared ``_state_label`` on success, so a mixed
        batch performs exactly one restore regardless of which of the three nets fire).

        Bare-instance safety: neither net calls ``reacquire_after_slot_yield`` /
        ``_restore_held_slot_state`` unless its ``ran_*`` marker is true, so a batch that
        contained no call_agent / media_gen never touches slot machinery.
        """

        def _net(gate: bool, desc: str, action) -> None:
            """Run one safety net: if gate is true and _state_label is pending, execute action."""
            if not gate:
                return
            net_inst = self.pool.get_instance(inst_name) or instance
            if net_inst is None or getattr(net_inst, '_state_label', None) is None:
                return
            logger.debug(
                f"[STATE_RESTORE_SAFETY_NET] {inst_name} — batch exited before the last {desc}; "
                f"forcing the deferred restore")
            action(net_inst)

        # shell_cmd guard safety net (runs FIRST so it consumes the shared label before
        # the call_agent net in a mixed batch).
        _net(
            ran_guard and not reached_last_guard,
            'shell_cmd guard',
            lambda inst: self.reacquire_after_slot_yield(
                inst, inst_name, 'shell_cmd-guard safety net',
                tolerate_failure=True, respect_toggle=False),
        )

        # call_agent safety net: guarantee a still-pending deferred parent restore is NOT
        # LOST when the batch loop exits before the last call_agent. The flow-marker gate is
        # load-bearing here (an ASYNC last child intentionally leaves the label).
        _net(
            ran_ca and not reached_last_ca,
            'call_agent',
            lambda inst: self.reacquire_after_slot_yield(
                inst, inst_name, 'parallel-call-agent safety net',
                tolerate_failure=True, respect_toggle=False),
        )

        # media_gen safety net: the media_gen seam never releases the engine slot, so only
        # the deferred KV restore is needed. The label gate is load-bearing (the last call's
        # own restore clears _state_label on every success/skip path).
        if ran_mg and not reached_last_mg:
            mg_inst = self.pool.get_instance(inst_name) or instance
            if mg_inst is not None and getattr(mg_inst, '_state_label', None) is not None:
                from agent_cascade.state_ops import kv_save_label
                logger.debug(
                    f"[STATE_RESTORE_SAFETY_NET] {inst_name} — batch exited before the last media_gen; "
                    f"forcing the deferred KV restore")
                self._restore_held_slot_state(mg_inst, inst_name, label=kv_save_label(mg_inst))

    def _format_tool_dispatch_error(self, e: Exception, tool_name: str, inst_name: str) -> str:
        """Log/dedupe a dispatcher/plumbing crash and return the compact ``Error: ...`` string.

        R3: present dispatcher/plumbing crashes with the SAME shape as a tool crash
        (agent.py:_call_tool) — one compact root-cause line at ERROR, full traceback
        demoted to DEBUG and deduped per (root type+msg). The LLM-facing result stays
        compact (no multi-frame stack) for consistency with the tool-crash path.
        ``traceback.format_exc()`` still resolves the active exception because this is
        called from within the caller's ``except`` handler scope.
        """
        summary = format_crash(e)
        logger.error(f"Tool {tool_name} failed for {inst_name}: {summary}")
        if TB_DEDUP.should_log_full_tb(TB_DEDUP.get_tb_key(e)):
            logger.debug(f"Tool {tool_name} failed for {inst_name} — full traceback:\n"
                         f"{traceback.format_exc()}")
        return f"Error: {summary}"

    def _detect_tool_result_failure(self, tool_result: str) -> tuple[bool, str]:
        """Return ``(tool_success, tool_error)`` from the first-line error heuristic.

        Pure decision helper — does NOT log, cache, or mutate ``tool_result``. Scans the
        first non-blank line of the result; if it starts with a known error indicator
        or contains ``failed to``, reports the result as failed with a 500-char excerpt.
        A clean result returns ``(True, '')``.
        """
        first_line = ''
        for line in tool_result.split('\n'):
            stripped = line.strip()
            if stripped:
                first_line = stripped.lower()
                break
        error_indicators = [
            'error:', 'rejected by user:', 'rejected:', 'failed:', 'invalid:', 'permission denied:',
            'an error occurred', 'does not exist'
        ]
        if any(first_line.startswith(ind) for ind in error_indicators) or 'failed to' in first_line:
            return False, tool_result[:500]
        return True, ''

    def _postprocess_tool_result(self, instance: AgentInstance, inst_name: str, tool_name: str,
                                 tool_result: object) -> object:
        """Assemble the final tool result with a consistent layout of warnings, output,
        and truncation (truncation/drain post-processing).

        Called ONLY when a compression handler is present (the caller guards that check).
        ``tool_result`` is always bound at the call site (initialized to '' before the per-tool
        try), so this runs safely even on the AgentTerminatedError / early-raise paths. Resolves
        truncation params from config, gets ``base_dir`` from ``pool.operation_manager``, and
        uses agent-specific endpoint config (``api_router.get_llm_config`` with a ``pool.llm_cfg``
        fallback) for the vision capability check. Assembles via ``_assemble_tool_result``; on failure,
        logs and falls back to a thin drain chain (``_legacy_drain_tool_result``), coercing to a string so the
        result is never None. Returns the final result.
        """
        try:
            # Determine truncation params from config.
            # char_threshold: when to trigger (Wild Read Threshold)
            # char_limit: how much to keep after triggering (Wild Read Truncation)
            _llm_cfg = self.pool.llm_cfg or {}
            char_threshold = _llm_cfg.get('tool_result_max_chars', DEFAULT_TOOL_RESULT_MAX_CHARS)
            char_limit = _llm_cfg.get('wild_read_truncation_chars', DEFAULT_WILD_READ_TRUNCATION_CHARS)

            # Get base_dir from operation_manager for spillover path resolution
            om = getattr(self.pool, 'operation_manager', None)
            base_dir = getattr(om, 'base_dir', Path('.')) if om else Path('.')

            # Use agent-specific endpoint config for vision capability check.
            # self.pool.llm_cfg lacks model_type, causing ContentItem lists
            # to be stringified instead of properly rendered as images.
            if self.pool.api_router:
                agent_llm_cfg = self.pool.api_router.get_llm_config(instance.agent_class)
            else:
                agent_llm_cfg = self.pool.llm_cfg or {}

            tool_result = self.compression_handler._assemble_tool_result(
                instance,
                tool_result,
                char_limit=char_limit,
                instance_name=inst_name,
                tool_name=tool_name,
                base_dir=base_dir,
                llm_cfg=agent_llm_cfg,
                char_threshold=char_threshold,
            )
        except Exception as e:
            # Log the failure (was previously silent), then fall back to a thin drain
            # chain that still ensures warnings and notifications are delivered.
            logger.error(f"assemble_tool_result failed for '{inst_name}' (tool={tool_name}): {e}")
            try:
                tool_result = self.compression_handler._legacy_drain_tool_result(instance, tool_result)
            except Exception as drain_err:
                logger.error(f"Legacy drain also failed for '{inst_name}' (tool={tool_name}): {drain_err}")
                # Ensure we have something non-None to return
                if not isinstance(tool_result, str):
                    tool_result = str(tool_result) if tool_result is not None else ''
        return tool_result

    def _scan_tool_batch_indices(self, turn_output: List[Message],
                                 inst_name: str) -> tuple[List[int], List[int], List[int]]:
        """Return ``(ca_indices, mg_indices, guard_indices)`` — ordered indices of
        call_agent, media_gen, and *guard-needing* shell_cmd tool calls in ``turn_output``.

        Static parallel-batch detection (single source of truth): ``turn_output`` is
        the complete, ordered tool-call list for this turn, already in memory, so the
        batch structure is known up-front — no runtime in-flight counter. Uses the
        SAME ``_detect_tool`` the execution loop uses so the detector cannot diverge
        from what actually runs. One ``_detect_tool`` call per element, in order.

        ``guard_indices`` are the shell_cmd calls that WILL trigger the auto-security
        advisor (and therefore the advisor's KV save/restore): a shell_cmd counts as
        guard-needing iff the pool has ``auto_security`` on AND the command fails the
        safety predicate. This is the SAME predicate ``shell_cmd._execute_safe`` uses to
        decide whether to suppress its own safe-mode save (see shell_cmd.py:1280-1281), so
        the scan cannot diverge from the tool's own view. Guards AFTER the first
        ``compress_context`` in the batch are EXCLUDED (the run is rebuilt there, so their
        save/restore can't share this batch's KV): they get the full-save/full-restore
        default, the conservative (correct-but-unoptimized) choice. Any error while
        classifying a shell_cmd is treated as NOT guard-needing — a wrongly-skipped deferral
        is survivable (next-turn self-heal), a wrongly-forced deferral is not.
        """
        ca_indices = []
        mg_indices = []
        guard_indices = []
        # Truncate guard classification at the first compress_context: a compression rebuilds
        # the run, so guards at/after that index run in a fresh KV state and must own their
        # own save/restore. Tracked as a single bool set once, in order.
        compress_seen = False
        for _idx, _out in enumerate(turn_output):
            _use, _name, _args, _ = self._detect_tool(_out)
            if not _use:
                continue
            if _name == 'call_agent':
                ca_indices.append(_idx)
            elif _name == 'media_gen':
                mg_indices.append(_idx)
            elif _name == 'compress_context':
                compress_seen = True
            elif _name == 'shell_cmd':
                if not compress_seen and self._shell_cmd_will_need_guard(_args, inst_name, inst_name):
                    guard_indices.append(_idx)
        return ca_indices, mg_indices, guard_indices

    def _shell_cmd_will_need_guard(self, tool_args, agent_name: str, inst_name: str = None) -> bool:
        """Whether a shell_cmd call will trigger the auto-security advisor's KV seam.

        Mirrors ``shell_cmd._execute_safe``'s ``advisor_will_run`` predicate (shell_cmd.py
        1280-1281): ``auto_security`` is on AND the command is NOT judged safe. Conservative
        on any error (returns False → the tool does its own full save/restore, never a wrong
        deferral). Evaluated once at scan time as the single source of truth for the batch;
        the dispatch loop reads only the resulting indices via ``_batch_position``.

        PLAN Finding 3: the runtime gate judges the PLACEHOLDER-RESOLVED command/cwd (the
        dispatch loop resolves ``{...}`` refs before ``execute_shell_command``), so the scan
        resolves them the SAME way before classifying. If resolution is unavailable it falls
        back to the raw args (conservative and identical to the pre-finding behavior). The
        resolved cwd is passed raw and let ``evaluate_shell_command_safety`` self-resolve it
        (shell.py:1136-1142) — exactly what the runtime gate does — so no cwd-resolution path
        is duplicated here.
        """
        try:
            pool = self.pool
            if not bool(getattr(pool, 'auto_security', True)):
                return False
            operation_manager = getattr(pool, 'operation_manager', None)
            if operation_manager is None:
                return False
            args = tool_args if isinstance(tool_args, dict) else {}
            # Resolve {placeholder} refs the same way _execute_tool does, so the scan and the
            # runtime gate see the same command. Any failure keeps the raw args (conservative).
            if inst_name is not None:
                try:
                    resolved = self._resolve_placeholders(tool_args, inst_name, 'shell_cmd')
                    if isinstance(resolved, dict):
                        args = resolved
                except Exception:
                    pass
            command = args.get('command')
            if not command:
                return False
            cwd = args.get('cwd', '.')
            is_safe, _ = operation_manager.evaluate_shell_command_safety(command, cwd, agent_name)
            return not bool(is_safe)
        except Exception:
            # Cannot classify — treat as NOT guard-needing so the tool keeps its own
            # full save/restore (safe), rather than a deferral that might be wrong.
            return False

    def _batch_position(self, out_idx: int, indices: List[int]) -> tuple[bool, bool]:
        """Return ``(is_first, is_last)`` for ``out_idx`` within a batch's index list.

        Called only from inside the matching call_agent/media_gen/shell_cmd branch, where
        ``indices`` is non-empty by construction (the current tool's own index is in the
        list) — never call with an empty list (would raise IndexError).
        """
        return (out_idx == indices[0]), (out_idx == indices[-1])

    def _auto_deny_reason(self, template: object, disabled_tools: set[str], function_map: dict,
                          tool_name: str) -> Optional[str]:
        """Return the auto-deny reason for a tool call, or ``None`` if it is allowed.

        Encapsulates the FULL guard (``template`` present AND the tool is disabled or
        absent from ``function_map``) plus the three-branch reason chain in the existing
        order. Returns ``None`` unless the guard matches — callers branch on the returned
        reason; do NOT treat this as only the inner chain, or every tool absent from an
        empty ``function_map`` would be denied.
        """
        if not (template and (tool_name in disabled_tools or tool_name not in function_map)):
            return None
        if tool_name in disabled_tools and tool_name not in function_map:
            return 'disabled and absent'
        elif tool_name in disabled_tools:
            return 'disabled'
        else:
            return 'not available'

    def _auto_deny_tool_call(self, instance: AgentInstance, inst_name: str, out: Message, tool_name: str,
                             deny_reason: str, response: List[Message],
                             executed_tools: List[str]) -> None:
        """Build and append the auto-deny FUNCTION result for a disabled/absent tool.

        Records telemetry (start+end, success=False), builds the denial message with
        the caller's ``function_id``, appends via ``_append_and_log``, streams to the
        UI ``response`` list, and tracks the tool as processed for orphan handling.
        ``used_any_tool`` is set by the CALLER after this returns (post-append timing).
        """
        logger.info(f"Auto-denying tool '{tool_name}' for agent {inst_name} — tool is {deny_reason}.")
        tool_result = f"Tool '{tool_name}' was auto-denied because it is {deny_reason} for this agent. This tool cannot be used."

        # Extract function_id from the assistant message that had the tool call
        function_id = _function_id_of(out)

        # Telemetry: record tool call start and end for auto-denied tools
        if (tel := self._telemetry()) is not None:
            try:
                tel.record_tool_call_start(inst_name, tool_name)
                tel.record_tool_call_end(
                    inst_name,
                    tool_name,
                    success=False,
                    result_chars=len(tool_result),
                    truncated=False,
                    error=f"Tool {deny_reason}",
                    is_call_agent=(tool_name == 'call_agent'),
                )
            except Exception:
                pass

        # Build function result message with denial — include function_id per OpenAI spec
        fn_msg = Message(
            role=FUNCTION,
            name=tool_name,
            content=tool_result,
            extra={
                'function_id': function_id or ORPHAN_TOOL_CALL_ID,
                'tool_success': False,
            },
        )
        self._append_and_log(instance, fn_msg)
        response.append(fn_msg)  # Stream denial to UI (separate list for streaming)

        # Track as executed for orphan handling (it was processed, just denied)
        executed_tools.append(tool_name)

    @staticmethod
    def _has_media(messages):
        """Check if any message contains image, audio, or video content."""
        for msg in messages:
            items = msg.content if isinstance(msg.content, list) else []
            for item in items:
                for field in ('image', 'audio', 'video'):
                    val = item.get(field) if isinstance(item, dict) else getattr(item, field, None)
                    if val:
                        return True
        return False

    def _ensure_media_captions(self, messages, agent_type=None, instance_name=None):
        """Generate captions for uncaptioned image/audio/video using the caption endpoint.

        Captions are stored as metadata on ContentItem so they survive when falling
        back to endpoints that lack that modality. This is called before LLM calls that
        may route through a non-capable endpoint.

        Args:
            instance_name: Owning instance name (sticky slot plan change #12): enables
                side-call slot participation (acquire-or-keep, never drop) and the
                autoloader KV guard inside caption_media().
        """
        router = getattr(self.pool, 'api_router', None)
        if router and hasattr(router, 'caption_media'):
            return router.caption_media(messages,
                                        modalities=('image', 'audio', 'video'),
                                        agent_type=agent_type,
                                        instance_name=instance_name)
        return messages

    _MAX_BATCH_GROUP_SIZE = 10  # max reducible same-file edits grouped per run; excess fall back per-call.

    def _scan_edit_reducible(self, tool_args, inst_name) -> Optional[str]:
        """Return the normcase path key when ``tool_args`` is a reducible single-occurrence
        exact/heuristic ``edit_file`` call, else ``None`` (caller falls back to the per-call
        path). delete_and_insert, occurrence=-1, occurrence>1 and whole-file rewrites never
        group. Placeholder resolution is run conservatively and a failure bails to None.

        ``tool_args`` arrives as a JSON string on live LLM output (the raw
        function_call.arguments field); normalize to a dict before the field checks,
        mirroring the dispatcher's json.loads. A non-dict payload bails to None."""
        if isinstance(tool_args, str):
            try:
                tool_args = json.loads(tool_args)
            except (ValueError, TypeError):
                return None
        if not isinstance(tool_args, dict):
            return None
        mode = tool_args.get('match_mode', 'exact')
        if mode not in ('exact', 'heuristic', 'heuristic_agnostic'):
            return None
        occ = tool_args.get('occurrence')
        if occ is not None and occ not in (1, '1'):
            return None
        path = tool_args.get('path')
        if not isinstance(path, str) or not path.strip():
            return None
        resolved = self._resolve_placeholders(tool_args, inst_name, 'edit_file')
        if not isinstance(resolved, dict):
            return None
        rpath = resolved.get('path')
        if not isinstance(rpath, str) or not rpath.strip():
            return None
        return os.path.normcase(rpath.strip())

    def _scan_file_mutation_groups(self, turn_output, inst_name) -> dict:
        """Return ``{leader_index: [member_indices]}`` for runs of >=2 consecutive reducible
        ``edit_file`` calls that resolve to the same path. A run breaks on any non-edit_file
        tool, a different-path edit, a non-reducible edit, or compression — so the leader's
        eager emit never reorders FUNCTION results relative to an interleaved call (API
        correctness). Members beyond ``_MAX_BATCH_GROUP_SIZE`` fall back to the per-call path."""
        groups = {}
        run = []  # [(idx, path_key)]

        def _flush():
            if len(run) >= 2:
                members = [idx for idx, _ in run[:self._MAX_BATCH_GROUP_SIZE]]
                groups[members[0]] = members
            run.clear()

        for idx, out in enumerate(turn_output):
            use_tool, tool_name, tool_args, _ = self._detect_tool(out)
            if not use_tool:
                continue
            if tool_name == 'compress_context':
                _flush()
                continue
            if tool_name != 'edit_file':
                _flush()
                continue
            path_key = self._scan_edit_reducible(tool_args, inst_name)
            if path_key is None:
                _flush()
                continue
            if run and run[-1][1] != path_key:
                _flush()
            run.append((idx, path_key))
        _flush()
        return groups

    def _emit_synthetic_fn_msg(self, instance, out, idx, result_str, executed_tools,
                               already_emitted, response, *, inst_name,
                               latency_ms: float = 0.0) -> None:
        """Emit one FUNCTION result for a grouped edit_file call, mirroring the per-call
        ``fn_msg`` construction (role/name/content/extra + append/log + response stream +
        bookkeeping). The leader uses it for both successes and rollbacks so the batch emits
        exactly ``N`` results.

        Also records exactly one ``tool_call`` telemetry event per emitted member (the grouped
        path never reaches the per-call start/end hooks in the dispatch loop). Success comes
        from the SAME result-string heuristic that sets ``extra['tool_success']``, so the
        message flag and the telemetry counter can never disagree. ``latency_ms`` is the real
        per-member duration captured by the batch; paths that never ran an edit (reject,
        malformed batch, emit failure) default to 0.

        Exception-safe by construction: the result message is always appended to
        ``response`` and the bookkeeping (``executed_tools`` / ``already_emitted``) always
        runs, even if building the message, appending it to the conversation log, or the
        telemetry call fails. Marking ``already_emitted`` unconditionally is what stops the
        batch's error handler from re-attempting (and re-failing on) the same member — a
        per-member emit failure can never abort the run or crash the dispatch loop. A
        best-effort "execution failed" result stands in when the real message cannot be
        built."""
        function_id = _function_id_of(out)
        result_chars = len(result_str) if isinstance(result_str, str) else 0
        success, tool_error = True, ''
        try:
            if isinstance(result_str, str):
                success, tool_error = self._detect_tool_result_failure(result_str)
            fn_msg = Message(
                role=FUNCTION,
                name='edit_file',
                content=_wrap_untrusted('edit_file', result_str),
                extra={
                    'function_id': function_id or ORPHAN_TOOL_CALL_ID,
                    'tool_success': success,
                },
            )
        except Exception as build_err:
            # The real result message couldn't be built; emit a minimal failure result so
            # this call still gets a response and the batch keeps moving.
            logger.error(f'grouped edit_file result build failed (idx={idx}): {format_crash(build_err)}')
            success, tool_error = False, format_crash(build_err)
            fn_msg = Message(
                role=FUNCTION,
                name='edit_file',
                content=_wrap_untrusted('edit_file',
                                        f'Error: edit_file execution failed: {format_crash(build_err)}'),
                extra={'function_id': function_id or ORPHAN_TOOL_CALL_ID, 'tool_success': False},
            )
        # Telemetry must never break the batch: log-and-swallow like the per-call hooks.
        try:
            tel = self._telemetry()
            if tel is not None:
                tel.record_tool_call_start(inst_name, 'edit_file')
                tel.record_tool_call_end(
                    inst_name,
                    'edit_file',
                    success=success,
                    result_chars=result_chars,
                    error=tool_error,
                    latency_ms=latency_ms,
                )
        except Exception as tel_err:
            logger.debug(f'grouped edit_file telemetry failed (idx={idx}): {format_crash(tel_err)}')
        # A conversation-log append error must not stop the result from reaching the
        # response stream or the bookkeeping, so it is logged and swallowed.
        try:
            self._append_and_log(instance, fn_msg)
        except Exception as append_err:
            logger.error(f'grouped edit_file fn_msg log append failed (idx={idx}): {format_crash(append_err)}')
        response.append(fn_msg)
        executed_tools.append('edit_file')
        already_emitted.add(idx)

    def _execute_file_mutation_batch(self, instance, inst_name, group_indices, turn_output,
                                     response, executed_tools, already_emitted) -> None:
        """Run a grouped edit_file batch: parse members, ONE approval for the whole group,
        then apply each member SERIALLY through the existing single-edit ``edit_file``
        path (each call ``pre_approved=True`` so it skips only the per-member gate the
        group decision above already cleared — the memory-vault screen, concurrent-write
        guard, backup, and ownership still run per member). Each member keeps its own
        ``edit_file`` feedback; a later member failing does not roll back earlier ones.
        Emits exactly ``len(group_indices)`` FUNCTION results. The whole body is guarded so
        that if anything raises before all N are emitted, the handler emits an error result
        for every still-un-emitted member — guaranteeing the emit-exactly-N invariant (no
        orphaned tool_call_ids, hence no API 400 on the next turn)."""
        n = len(group_indices)
        try:
            op_manager = getattr(self.pool, 'operation_manager', None)
            if op_manager is None:
                raise RuntimeError('operation_manager unavailable for grouped edit batch')
            specs = []
            path_str = None
            justifications = []
            members = []
            for idx in group_indices:
                _, _, raw_args, _ = self._detect_tool(turn_output[idx])
                resolved = self._resolve_placeholders(raw_args, inst_name, 'edit_file')
                if not isinstance(resolved, dict):
                    raise ValueError('unresolvable edit arguments')
                oc = resolved.get('old_content')
                nc = resolved.get('new_content')
                if not isinstance(oc, str) or not isinstance(nc, str):
                    raise ValueError('old_content/new_content must be strings')
                pth = resolved.get('path')
                if not isinstance(pth, str) or not pth.strip():
                    raise ValueError('edit path missing')
                if path_str is None:
                    path_str = pth.strip()
                elif pth.strip() != path_str:
                    raise ValueError('batch members target different paths')
                specs.append((oc, nc, resolved.get('match_mode', 'exact')))
                j = resolved.get('justification')
                if isinstance(j, str) and j.strip():
                    justifications.append(j.strip())
                members.append({'idx': idx, 'mode': resolved.get('match_mode', 'exact'),
                                'old_content': _edit_arg_for_guard(oc),
                                'new_content': _edit_arg_for_guard(nc)})
            if len(specs) != n:
                raise ValueError('spec/member count mismatch')
            justification = ' | '.join(justifications)

            # One approval for the whole batch. tool_args['justification'] feeds the WebUI
            # header + Telegram "Reason:"; description is the numbered per-edit summary
            # (Telegram body + advisor + audit); tool_args['batch'] holds the per-edit args —
            # full, unless a single field exceeds _MAX_EDIT_ARG_CHARS (then capped + marked).
            tool_args = {
                'path': path_str,
                'match_mode': specs[0][2],
                'batch_size': n,
                'batch': members,
                'justification': f'approve applies all {n} edits (serially, no rollback); reject applies none',
            }
            lines = [f'Multi-edit ({n} serial edit_file calls) to: {path_str}',
                     'Approving applies ALL edits (serially, no rollback); rejecting applies NONE.']
            for i, (oc, nc, mode) in enumerate(specs, 1):
                lines.append(f'  {i}. ({mode}) {oc[:80]!r} -> {nc[:80]!r}')
            description = '\n'.join(lines)

            approval_reason = ''
            approved = True
            # Real per-member duration (ms) for telemetry; 0 for members that never ran an
            # edit (reject / batch aborted before this member).
            member_latency_ms = [0.0] * n
            if not op_manager._is_auto_approved(path_str, inst_name):
                approved, reason = op_manager.request_user_approval(
                    agent_name=inst_name, tool_name='edit_file',
                    tool_args=tool_args, description=description)
                if not approved:
                    results = [f'REJECTED: {reason}'] * n
                else:
                    approval_reason = reason
            if approved:
                # Apply each member serially through the single-edit path. pre_approved=True
                # skips only the per-member approval gate the group decision already cleared.
                results = []
                for i, (oc, nc, mode) in enumerate(specs):
                    started = time.perf_counter()
                    try:
                        results.append(op_manager.edit_file(
                            path=path_str, agent_name=inst_name,
                            old_content=oc, new_content=nc, match_mode=mode,
                            justification=justification, pre_approved=True))
                    finally:
                        member_latency_ms[i] = (time.perf_counter() - started) * 1000
            # Surface the approver's (security guard's) decision on the lead result so the
            # model sees WHY the batch was approved, not just the caller's justification.
            if results and approval_reason:
                results[0] = f'Approval ({inst_name}): {approval_reason}\n' + results[0]

            if not isinstance(results, (list, tuple)) or len(results) != n:
                results = [str(results)] * n  # defensive; every path above sets exactly N
            for idx, res, latency_ms in zip(group_indices, results, member_latency_ms):
                if idx in already_emitted:
                    continue
                self._emit_synthetic_fn_msg(instance, turn_output[idx], idx, res,
                                            executed_tools, already_emitted, response,
                                            inst_name=inst_name, latency_ms=latency_ms)
        except Exception as e:
            summary = format_crash(e)
            logger.error(f'Grouped edit_file batch failed for {inst_name}: {summary}')
            if TB_DEDUP.should_log_full_tb(TB_DEDUP.get_tb_key(e)):
                logger.debug('Grouped edit_file batch traceback:\n' + traceback.format_exc())
            for idx in group_indices:
                if idx in already_emitted:
                    continue
                self._emit_synthetic_fn_msg(
                    instance, turn_output[idx], idx,
                    f'Error: edit_file execution failed: {summary}',
                    executed_tools, already_emitted, response, inst_name=inst_name)
