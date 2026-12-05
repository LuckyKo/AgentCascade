"""
Child Agent Runner — Shared core logic for sync and async child agent execution.

Unifies the duplicated execution paths from tool_dispatcher.py, agent_pool.py,
and api_integration.py (root agent recovery).
"""

import re
import time

from agent_cascade.compression.helpers import extract_instance_output
from agent_cascade.utils.utils import extract_text_from_message
from agent_cascade.log import logger
from agent_cascade.shared_init import STABLE_SYSTEM_PROMPT_CLASSES
from agent_cascade.llm.schema import FUNCTION


class ChildAgentFailedError(Exception):
    """Raised when a sub-agent's only meaningful output is a system error
    or termination notice. Propagates through slots.py to async_tools.py
    so the parent receives [Background Tool Error] instead of [Background Tool Result]."""
    pass


class ChildAgentInterruptedBySwap(Exception):
    """BUG_0471: raised by run_child_core when a child's run was TRUNCATED — not
    completed — and has no real final answer to deliver. The refusal keys on the
    truncation MARKER alone (never on the shape of the child's output):

    * park-truncated (REOPEN): the park primitives (snapshot._force_halt_turn /
      _suspend_turn) stamped ``instance._park_truncated`` — this fires even when the
      child emitted progress prose before the park cut it, and even for a park-forced
      halt that lands in ``_halted_instances``; or
    * swap-gate-truncated: ``instance._run_interrupted_by_swap`` is set (the run-loop
      swap gate's clean-wind-down marker).

    Harvesting such a truncated run would close the parent's still-open ``call_agent``
    with a fake completion ("terminated with a tool result" WARNING / "[Agent 'X'
    Completed …]" wrapper) and lose the real answer. Raising instead leaves the
    parent's ``call_agent`` OPEN so the parked chain is continued on restore (see
    BUG_0471 corrected plan Change 3b). Dispatchers must NOT catch this as a generic
    failure — they re-raise so the parent winds down at its own swap gate."""
    pass


# AFK Admin [TASK]…[END] block parser. The AFK Admin prompt requires the final message to
# end with a [TASK]…[END] block; the dispatch extracts only that block and posts it to the
# root as a normal call_agent task. When no block is present, the whole final message is
# used as the task (the Admin skipped the block).
_AFK_TASK_BLOCK_RE = re.compile(r'\[TASK\]\s*(.*?)\s*\[END\]', re.DOTALL)


def _extract_task_block(output: str) -> str:
    """Extract the [TASK]…[END] block from an AFK Admin output.

    Returns the task text (the content between the markers, stripped). When no valid
    [TASK]…[END] block is present, falls back to the whole output (stripped) so the
    dispatch still posts a usable task. Empty output returns ''.

    Uses the LAST [TASK]…[END] block: the prompt contract requires the block to be the
    final element of the message, so any earlier literal `[TASK]…[END]` mentions in the
    Admin's prose (e.g. when it describes the format) are false positives. findall
    returns each block's inner text; the last is the real task.
    """
    if not output:
        return ''
    matches = _AFK_TASK_BLOCK_RE.findall(output)
    if matches:
        return matches[-1].strip()
    # No [TASK]…[END] block: the Admin skipped the block, or the block lives in a
    # different message than the one extracted (root-cause candidate A).
    # Log the (truncated) output for offline diagnosis, then fall back to the whole
    # message so the dispatch still posts a usable task.
    logger.warning(
        '[AFK-ADMIN] _extract_task_block: no [TASK] block in extracted text; '
        'whole-message fallback (possible BUG_0406 candidate-A). output=%.200r',
        output)
    return output.strip()


# ── Helper functions ────────────────────────────────────────────────────────


def _format_elapsed(elapsed_s: float) -> str:
    """Format elapsed seconds as 'Xm Ys' (>= 60s) or 'Ys' (< 60s)."""
    total = int(round(float(elapsed_s)))
    if total < 60:
        return f"{total}s"
    minutes, seconds = divmod(total, 60)
    return f"{minutes}m {seconds}s"


def _sum_subtree_tokens_and_cost(pool, inst) -> tuple[int, float]:
    """Sum generated (completion-only) tokens + cost over *inst* + every descendant.

    ``inst`` may be an instance object OR an instance-name string — both resolve to
    the same subtree root name, so a pre-run baseline can be captured by name.

    Returns ``(generated_tokens, total_cost)``. Walks the per-instance
    ``_child_instances`` tree (names) resolved via the pool, cycle-safe (``seen``
    guard). Exact when no descendant is dismissed mid-run: dismissal prunes the
    child's name from every parent's ``_child_instances`` (pool/lifecycle.py), so a
    dismissed descendant — and its whole subtree — is never reached and drops out of
    the sum. The walk can therefore only ever UNDER-count, never inflate. Cost sums
    priced instances only (``None`` = unpriced → 0.0), so an all-unpriced subtree
    yields 0.0. Returns ``(0, 0.0)`` when telemetry is unavailable.
    """
    telem = getattr(pool, 'telemetry', None) if pool is not None else None
    if telem is None:
        return (0, 0.0)
    root = inst if isinstance(inst, str) else (getattr(inst, 'instance_name', '') or '')
    if not root:
        return (0, 0.0)
    generated = 0
    cost = 0.0
    seen = set()
    frontier = [root]
    while frontier:
        name = frontier.pop()
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            generated += int(telem.get_instance_generated_tokens(name))
        except Exception:
            pass  # telemetry must never break result formatting
        try:
            c = telem.get_instance_cost(name)
            if c:
                cost += c
        except Exception:
            pass
        child_inst = pool.get_instance(name) if pool is not None else None
        if child_inst is not None:
            for c2 in list(getattr(child_inst, '_child_instances', []) or []):
                if c2 not in seen:
                    frontier.append(c2)
    return (generated, cost)


def _format_result(
    instance_name: str,
    result: str,
    was_terminated: bool = False,
    was_stopped: bool = False,
    prefix: str = 'Agent',
    elapsed_s: float = None,
    generated_tokens: int = None,
    total_cost: float = None,
) -> str:
    """Format child agent result string with explicit prefix.

    When both ``elapsed_s`` and ``generated_tokens`` are supplied (the Completed branch of
    ``run_child_core``), the completion tag is enriched to
    ``[Agent 'X' Completed in 3m 12s, generated: 4,210 tok, cost: $0.0042]:`` — generated is
    the child's completion-only token total INCLUDING all its sub-agents; cost is the
    summed per-instance cost (omitted when nothing in the subtree was priced). Omitting
    them keeps the legacy bare ``Completed]:`` shape for any other caller.
    """
    if was_stopped:
        return f"[{prefix} '{instance_name}' Stopped]: Execution was stopped by user.\n{result}"
    elif was_terminated:
        return f"[{prefix} '{instance_name}' Terminated]:\n{result}"
    else:
        suffix = ''
        if elapsed_s is not None and generated_tokens is not None:
            suffix = f" in {_format_elapsed(elapsed_s)}, generated: {generated_tokens:,} tok"
            if total_cost and total_cost > 0:
                cost_str = f"${total_cost:,.4f}".rstrip('0').rstrip('.')
                # A sub-display-precision cost (e.g. $0.00004) would render "$0" —
                # omit it rather than show a misleading zero (repo "no $0" intent).
                if cost_str != '$0':
                    suffix += f", cost: {cost_str}"
        return f"[{prefix} '{instance_name}' Completed{suffix}]:\n{result}"


def _check_status(pool, instance_name: str) -> tuple[bool, bool]:
    """Check if an agent was stopped/halted or terminated.

    Returns:
        (was_stopped_by_user, was_terminated) tuple.

    Note: Compression-halt is NOT treated as user stop — it's a transient
    suspension that clears automatically via resume_all_instances(). Only
    pool.stopped (global user stop) and manual halt count as 'stopped'.
    """
    stop_flag = pool.stopped
    # Only count MANUAL halt (in _halted_instances but NOT in _compression_halted)
    # as "stopped". Compression-halt is transient.
    was_manual_halt = (instance_name in pool._halted_instances and instance_name not in pool._compression_halted)

    # Check both the set (authoritative while in pool) and the instance flag (durable after removal)
    was_terminated = instance_name in pool.terminated_instances

    # Also check the instance object directly if still accessible
    inst = pool.get_instance(instance_name)
    if inst:
        was_terminated = was_terminated or inst.is_terminated

    return (stop_flag or was_manual_halt), was_terminated


def _resolve_child_log_path(pool, instance_name: str) -> tuple[str, bool]:
    """Best-effort resolve a child's JSONL log file path.

    Uses the same source of truth as list_agents / dismiss (pool.instance_loggers), so the
    parent can reload the child from the exact file dismiss_agent would have listed. Returns
    ``(path, is_exact)``; when the logger cannot be resolved, ``is_exact`` is False and the
    path is a searchable hint (the caller keeps that line last so truncation drops it first).
    """
    try:
        loggers = getattr(pool, 'instance_loggers', None)
        if loggers and hasattr(loggers, 'get'):
            logger_inst = loggers.get(instance_name)
            if logger_inst and getattr(logger_inst, 'log_path', None):
                return (str(logger_inst.log_path), True)
    except Exception:
        pass
    return (f"logs/ (search for '{instance_name}' in AgentWorkspace/logs/)", False)


def _last_step_hint(conv, instance_name: str) -> str:
    """One-line "last completed step" hint derived from the child's conversation tail.

    Prefers the last tool-call the child attempted, else the last assistant text (truncated).
    Reads the live conv, which is the same content the JSONL log tail holds — no extra file IO.
    """
    if not conv:
        return ''

    def _role(m):
        v = m.get('role', '') if isinstance(m, dict) else getattr(m, 'role', '')
        return str(v).lower()

    def _tool_names(m):
        is_dict = isinstance(m, dict)
        names = []
        tc = m.get('tool_calls') if is_dict else getattr(m, 'tool_calls', None)
        if isinstance(tc, list):
            for call in tc:
                nm = None
                fn = call.get('function') if isinstance(call, dict) else getattr(call, 'function', None)
                if isinstance(fn, dict):
                    nm = fn.get('name')
                elif fn is not None:
                    nm = getattr(fn, 'name', None)
                if not nm:
                    nm = call.get('name') if isinstance(call, dict) else getattr(call, 'name', None)
                if nm:
                    names.append(str(nm))
        fc = m.get('function_call') if is_dict else getattr(m, 'function_call', None)
        if fc is not None:
            nm = fc.get('name') if isinstance(fc, dict) else getattr(fc, 'name', None)
            if nm:
                names.append(str(nm))
        return names

    def _text(m):
        is_dict = isinstance(m, dict)
        c = m.get('content') if is_dict else getattr(m, 'content', '')
        if isinstance(c, str):
            return c.strip()
        if isinstance(c, list):
            parts = []
            for it in c:
                if isinstance(it, dict):
                    t = it.get('text', '')
                    if isinstance(t, str):
                        parts.append(t)
            return ' '.join(parts).strip()
        return ''

    for m in reversed(conv):
        if _role(m) == 'assistant':
            names = _tool_names(m)
            if names:
                uniq = sorted(set(names))
                return f"tool call(s): {', '.join(uniq)}"
            txt = _text(m)
            if txt:
                snippet = txt.replace('\n', ' ').strip()
                return f"last assistant note: {snippet[:120]!r}"
    return ''


def _termination_reason(pool, instance_name: str, inst, was_stopped: bool, result: str) -> str:
    """Best-effort human description of why the child stopped, from state observable at failure time.

    Deliberately conservative: it never claims a cause it cannot see. The most reliable signal
    is the turn-budget marker the engine injects on budget exhaustion; otherwise it infers from
    the instance turn counters, pool stop/halt/compression sets, and defaults to an honest
    "no explicit reason" note that still points the parent to the log.
    """
    from agent_cascade.settings import DEFAULT_MAX_TURNS

    markers = result or ''
    hit_turns_marker = '[Turn limit reached' in markers

    # Defensive numeric reads: a bare MagicMock instance auto-creates attributes that are
    # not ints, so only accept real int values and otherwise fall back to defaults
    # (test-mock-interface-parity gotcha).
    cur = 0
    eff = DEFAULT_MAX_TURNS
    if inst is not None:
        cur_val = getattr(inst, '_current_turn', 0)
        if isinstance(cur_val, int) and not isinstance(cur_val, bool):
            cur = cur_val
        mt = getattr(inst, 'max_turns', None)
        if isinstance(mt, int) and not isinstance(mt, bool) and mt > 0:
            eff = mt
    hit_turn_budget = bool(cur) and cur >= eff

    comp = False
    try:
        comp = instance_name in getattr(pool, '_compression_halted', set())
    except Exception:
        comp = False

    # Loop-recovery exhaustion is the most specific, actionable cause — check it
    # first. The loop detector records a machine-readable reason on the instance
    # (agent_instance._terminated_reason) before terminating it. Strict isinstance guard:
    # a bare MagicMock instance auto-creates truthy attributes, so a mock inst must still
    # fall through to the honest default (test-mock-interface-parity gotcha).
    loop_reason = getattr(inst, '_terminated_reason', None) if inst is not None else None
    if isinstance(loop_reason, str) and loop_reason:
        return f'loop-stuck: {loop_reason}.'

    if hit_turns_marker or hit_turn_budget:
        return f'hit its turn budget (reached turn {cur} of {eff}).'
    if was_stopped:
        return 'stopped by user (global stop or manual halt).'
    if comp:
        return 'suspended by context/compression handling.'
    return ('terminated with no explicit reason recorded '
            '(likely user cancellation or infrastructure teardown).')


def _failure_detail(pool, instance_name: str, inst, conv, reason: str) -> str:
    """Compose the enriched detail block appended to a ChildAgentFailedError message.

    The base message stays an exact prefix (so callers and `match=` assertions keep working);
    this is only additional recoverable context the parent can act on.

    Line order is truncation-aware: async_tools.py delivers this through
    error_reporting.format_crash, which collapses newlines and cuts at MAX_MSG_CHARS=160.
    Reason comes first (always survives), then the last-step hint, and the log path LAST so a
    truncated parent still sees the cause + partial work before losing the recovery pointer.
    """
    reason_line = f'Reason: {reason}'[:200]
    step = _last_step_hint(conv, instance_name)
    lines = [reason_line]
    if step:
        lines.append(f'Last completed step: {step}')
    log_path, is_exact = _resolve_child_log_path(pool, instance_name)
    if is_exact:
        lines.append(f'Recover the child from its log: {log_path}')
    else:
        # Unresolvable path — keep it short and last so truncation drops it first.
        lines.append(f'Child log: search logs/ for "{instance_name}"')
    return '\n'.join(lines)


def _determine_force_fresh(agent_class: str) -> bool:
    """Return True for 'security' and 'compressor' classes that need fresh state."""
    return agent_class.lower() in STABLE_SYSTEM_PROMPT_CLASSES


# ── Core runner function ────────────────────────────────────────────────────


def run_child_core(
    engine,  # ExecutionEngine instance
    pool,  # AgentPool instance
    agent_class: str,
    instance_name: str,
    args: dict,
    caller_name: str,
    child_depth: int,
    force_fresh: bool = False,
    prefix: str = 'Agent',
    max_auto_retries: int = 3,
    extract_task: bool = False,
) -> str:
    """Core child agent execution logic shared by sync and async paths.

    Handles the entire lifecycle: creation, loop detection with inline rollback
    (handled inside engine.run()), status checking, and result formatting.
    Returns a formatted result string. When ``extract_task=True`` the [TASK]…[END] block
    is extracted from the result (falling back to the whole result when no block is
    present) — used by the AFK-Admin direct-run dispatch so only the task reaches the
    root, wrapped as a normal call_agent task. If the run extended into an auto-skill
    reflection, the block is taken from the pre-reflection task snapshot instead of the
    reflection tail (BUG_0462).

    Args:
        max_auto_retries: Kept for backward compatibility (no longer used; rollback
            happens inline inside engine.run() up to 3 times).

    Raises:
        Exception: Only truly unexpected errors propagate. Loop detection is
        handled inline inside engine.run().
    """
    if not force_fresh:
        force_fresh = _determine_force_fresh(agent_class)

    _child_start = time.monotonic()  # Slice 3: elapsed for the completion message
    # Capture the pre-run subtree baseline so the completion tag reports
    # the PER-CALL delta (this call's generated tokens/cost), not the instance's
    # lifetime total (call_agent reuses instances by name, so the accumulator
    # persists across calls). Fresh instances read 0 here.
    baseline_generated, baseline_cost = _sum_subtree_tokens_and_cost(pool, instance_name)
    try:
        inst, conv = engine._create_and_run_agent(
            agent_class,
            instance_name,
            args,
            caller_name,
            child_depth,
            force_fresh=force_fresh,
        )
    except (KeyboardInterrupt, SystemExit):
        # Never swallow user interrupts or explicit exits
        raise

    # Check for null results before doing anything else.
    # When inst is None but conv has content, it's a structured rejection
    # (e.g., Skill Advisor DENY) — surface the message instead of a generic error.
    if inst is None or not conv:
        if inst is None and conv:
            # Structured rejection: the engine returned an explanatory message
            # without creating an instance (e.g., advisor denied the delegation).
            rejection_msg = extract_instance_output(conv, instance_name) or ''
            if rejection_msg:
                logger.warning(f"{prefix} path REJECTED - {instance_name}: {rejection_msg[:200]}")
                return f"[{prefix} '{instance_name}' Rejected]: {rejection_msg}"
        logger.warning(f"{prefix} path FAILED - {instance_name} "
                       f"creation returned inst={inst}, conv={bool(conv)}")
        return f"[{prefix} '{instance_name}' Failed]: Internal error — agent creation returned no output."

    # Check stopped/terminated/halted status
    was_stopped, was_terminated = _check_status(pool, instance_name)

    # BUG_0471 Change 2 + REOPEN: do NOT harvest a TRUNCATED child as completed — raising
    # leaves the parent's still-open call_agent intact for restore continuation instead of
    # closing it with extract_instance_output's fallback body (the fake "[Agent 'X' Completed
    # …]" wrapper / "terminated with a tool result" WARNING) and losing the real answer.
    # A child is truncated (NOT completed) when EITHER marker is set, REGARDLESS of progress
    # prose — the refusal must key on the marker ALONE, not on the absence of prose:
    #   (a) park-truncated: the park primitives (snapshot._force_halt_turn / _suspend_turn)
    #       stamped _park_truncated (the force-halt sub-case of a park);
    #   (b) swap-gate-truncated: the clean-wind-down sub-case — park_active_stack latches the
    #       turn-boundary swap event, and the run-loop gate (run_loop.py, gated on
    #       _pending_swap_event) sets _run_interrupted_by_swap when the in-thread child's
    #       loop breaks at its next boundary. This is the REOPEN case: a park's clean
    #       wind-down sets the swap flag (NOT _park_truncated), and a progress-prose child
    #       defeats any no-prose predicate — so keying on the marker alone is what closes it.
    # Guard (BUG_0471 POLISH #1): a USER-stopped or TERMINATED child is dead — restore will
    # never continue it — so the SWAP leg must NOT raise for it (that would strand the parent
    # on an open call_agent against a dead child). Fall through to the
    # was_terminated/was_stopped ChildAgentFailedError dismiss path below.
    # A PARK-forced halt is exempt from that exclusion: it stamps _park_truncated, and that
    # marker is written ONLY by the park primitives (snapshot._mark_park_truncated via
    # _force_halt_turn/_suspend_turn, itself ENABLE_STACK_SWAP-gated) — a user /stop never
    # reaches it, so `_park_truncated is True` unambiguously means "the park truncated this
    # child", which outranks the halted-set membership the force-halt itself added.
    # Strict `is True`: the markers are only ever set to the literal True/False in
    # production, so a MagicMock test double (whose getattr returns a truthy mock, not
    # False) does NOT fire a leg — a bare truthiness check would raise here for any
    # mock-backed instance and break the AFK/system-error harvest paths.
    _park_truncated = getattr(inst, '_park_truncated', False) is True
    _swap_truncated = getattr(inst, '_run_interrupted_by_swap', False) is True
    if _park_truncated or (not (was_stopped or was_terminated) and _swap_truncated):
        logger.info(
            f"{prefix} child '{instance_name}' was truncated "
            f"(park={_park_truncated} swap={_swap_truncated}) — not harvesting; "
            f"parent call_agent left open for restore continuation."
        )
        raise ChildAgentInterruptedBySwap(instance_name)

    # Extract and format result. Passing the live instance lets an auto-skill
    # extended run return its pre-reflection task output snapshot instead of the
    # reflection-tail message (plan §3.3); non-auto-skill runs are unaffected.
    result = extract_instance_output(conv, instance_name, was_terminated=was_terminated, pool=pool, instance=inst)

    # Detect if the child's only output is a system error or termination notice.
    # Check the RAW output BEFORE _format_result wraps it in "[Agent 'name' Completed]:".
    # Verified: llm_call.py produces "[SYSTEM ERROR: <msg>]" for every fatal/timeout path.
    if result and result.strip().startswith('[SYSTEM ERROR'):
        # The system-error text IS the cause; still append the log path + last step so the
        # parent can recover partial work without guessing.
        detail = _failure_detail(pool, instance_name, inst, conv,
                                reason=result.strip())
        raise ChildAgentFailedError(f"Sub-agent '{instance_name}' failed: {result.strip()}\n{detail}")
    # Termination is also a failure for the parent (child didn't produce useful output)
    if was_terminated and result:
        # Base message kept an exact prefix so callers/match assertions still pass; the
        # detail adds reason + log path + last-step hint.
        reason = _termination_reason(pool, instance_name, inst, was_stopped, result)
        detail = _failure_detail(pool, instance_name, inst, conv, reason=reason)
        raise ChildAgentFailedError(f"Sub-agent '{instance_name}' was terminated.\n{detail}")

    # Slice 3: enrich the completion tag with elapsed time, the child's generated
    # (completion-only) tokens and total cost — INCLUDING all sub-agents (walked
    # recursively via _child_instances).
    _after_generated, _after_cost = _sum_subtree_tokens_and_cost(pool, instance_name)
    generated_tokens = max(0, _after_generated - baseline_generated)
    total_cost = max(0.0, _after_cost - baseline_cost)
    elapsed_s = time.monotonic() - _child_start
    if extract_task:
        # AFK Admin path: the Admin's final message is normally the block-bearing one
        # (the prompt contract requires the [TASK]…[END] block to be the last element).
        # conv is guaranteed non-empty here (run_child_core returns early above when conv
        # is empty), so conv[-1] is safe. Do NOT use extract_instance_output's general
        # backwards-search fallback, which can pick an earlier message WITHOUT the block
        # when messages[-1] is a tool result (root-cause A).
        #
        # BUG_0462: an auto-skill reflection EXTENDS the run, so conv[-1] is then
        # reflection history, not the Admin's task-bearing message — a trailing
        # reflection silently displaced the [TASK]. The task message is the
        # pre-reflection snapshot captured at trigger time, which is set for THIS run
        # only (reset at every run start). Prefer it on a clean (non-dirty) run: a
        # reflection can legitimately echo the "[TASK]…[END]" format, so testing
        # conv[-1] for a block would still mistake the reflection for the task. On a
        # dirty (last-turn tool-call) stop the snapshot may be a mid-run progress note,
        # so use it only when it actually carries a block; otherwise keep conv[-1].
        last_text = extract_text_from_message(conv[-1], add_upload_info=False).strip()
        snap = getattr(inst, '_auto_skill_task_output', None)
        dirty = getattr(inst, '_auto_skill_dirty_stop', False)
        if isinstance(snap, str) and snap.strip():
            if _AFK_TASK_BLOCK_RE.search(snap) or not dirty:
                last_text = snap.strip()
        return _extract_task_block(last_text)
    return _format_result(
        instance_name=instance_name,
        result=result,
        was_terminated=was_terminated,
        was_stopped=was_stopped,
        prefix=prefix,
        elapsed_s=elapsed_s,
        generated_tokens=generated_tokens,
        total_cost=total_cost,
    )
