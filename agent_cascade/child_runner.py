"""
Child Agent Runner — Shared core logic for sync and async child agent execution.

Unifies the duplicated execution paths from tool_dispatcher.py, agent_pool.py,
and api_integration.py (root agent recovery).
"""

import json
import time
from typing import Optional

from agent_cascade.compression.helpers import extract_instance_output
from agent_cascade.utils.utils import extract_text_from_message
from agent_cascade.log import logger
from agent_cascade.shared_init import STABLE_SYSTEM_PROMPT_CLASSES
from agent_cascade.llm.schema import FUNCTION
from agent_cascade.steering_provenance import (
    begin_child_steering_capture,
    end_child_steering_capture,
    format_steering_failure_summary,
    format_steering_notice,
)


class ChildAgentFailedError(Exception):
    """Raised when a sub-agent's only meaningful output is a system error
    or termination notice. Propagates through slots.py to async_tools.py
    so the parent receives [Background Tool Error] instead of [Background Tool Result]."""
    pass


class ChildAgentInterruptedBySwap(Exception):
    """BUG_0483 (§10): raised by run_child_core when a child's run was TRUNCATED at the
    park/swap barrier — not completed — and has no real final answer to deliver. The
    refusal keys on the ONE durable barrier trace ``instance._park_state_before`` (an
    ``AgentState`` stamp written by the park primitives via
    ``snapshot._stamp_pre_park_state`` and by the run-loop swap gate; ``isinstance``-
    checked so a MagicMock double cannot fire it):

    * park-truncated: the park primitives (snapshot._force_halt_turn / _suspend_turn)
      stamped the pre-park state — this fires even when the child emitted progress prose
      before the park cut it, and even for a park-forced halt that lands in
      ``_halted_instances``; or
    * swap-gate-truncated: the run-loop swap gate's clean-wind-down stamp.

    Harvesting such a truncated run would close the parent's still-open ``call_agent``
    with a fake completion ("terminated with a tool result" WARNING / "[Agent 'X'
    Completed …]" wrapper) and lose the real answer. Raising instead leaves the parent's
    ``call_agent`` OPEN so the parked chain is continued on restore, and the re-drive
    driver's failure delivery (BUG_0483 A5, ``park_resume``) closes it against a dead
    child instead of hanging. Dispatchers must NOT catch this as a generic failure —
    they re-raise so the parent winds down at its own swap gate."""
    pass


# AFK Admin JSON task-block parser. The AFK Admin prompt requires the final message to
# end with a JSON block ({"task": ...}); the dispatch extracts only that block's task
# field and posts it to the root as a normal call_agent task. When no valid block is
# present, the whole final message is used as the task (the Admin skipped the block).
# Fenced ```json and bare {...} blocks are both accepted.
def _find_task_json(output: str) -> Optional[str]:
    """Return the stripped ``task`` of the LAST valid JSON task block in *output*.

    Scans every ``{`` with ``JSONDecoder.raw_decode`` (fenced or bare), so unclosed /
    imbalanced prose JSON fails to parse and is ignored (BUG_0722 analogue), and a
    prose mention of the format earlier in the message never hijacks the result:
    only a parseable JSON object with a non-empty string ``task`` field counts, and
    the last such block wins. Returns None when no valid task block is present.
    """
    if not output:
        return None
    decoder = json.JSONDecoder()
    result = None
    for idx, ch in enumerate(output):
        if ch != '{':
            continue
        try:
            parsed, _end = decoder.raw_decode(output, idx)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            task = parsed.get('task')
            if isinstance(task, str) and task.strip():
                result = task.strip()
    return result


def _extract_task_block(output: str) -> str:
    """Extract the JSON task block from an AFK Admin output.

    Returns the stripped ``task`` field of the last valid JSON task block. When no
    valid block is present, falls back to the whole output (stripped) so the dispatch
    still posts a usable task. Empty output returns ''.
    """
    if not output:
        return ''
    task = _find_task_json(output)
    if task is not None:
        return task
    # No valid JSON task block: the Admin skipped the block, or the block lives in a
    # different message than the one extracted (root-cause candidate A).
    # Log the (truncated) output for offline diagnosis, then fall back to the whole
    # message so the dispatch still posts a usable task.
    logger.warning(
        '[AFK-ADMIN] no JSON task block in extracted text; '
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


def _completion_generated_tokens(after_generated, baseline_generated, after_own, own_baseline):
    """Per-call generated tokens with a monotonic own-output floor (BUG_0590).

    The subtree delta can go negative when the child's ``_child_instances``
    tree shrinks between the baseline and post-read (instance-reuse
    ``.clear()``, mid-run dismissal) — clamping a real-output child to 0.
    The child's own lifetime accumulator is monotonic (never reset in
    process), so its per-run delta is a floor on the child's real output.

    Pure function over four ints so it is unit-testable without a pool.
    When telemetry is absent both own values are 0, so the floor is 0 and
    the result equals the bare subtree delta (byte-identical to the old
    ``max(0, after_generated - baseline_generated)``).
    """
    subtree_delta = max(0, after_generated - baseline_generated)
    own_delta = max(0, after_own - own_baseline)
    return max(subtree_delta, own_delta)


def _format_result(
    instance_name: str,
    result: str,
    was_terminated: bool = False,
    was_stopped: bool = False,
    prefix: str = 'Agent',
    elapsed_s: float = None,
    generated_tokens: int = None,
    total_cost: float = None,
    incl_subagents: bool = False,
    log_path: Optional[str] = None,
    steering_notice: Optional[str] = None,
) -> str:
    """Format child agent result string with explicit prefix.

    When both ``elapsed_s`` and ``generated_tokens`` are supplied (the Completed branch of
    ``run_child_core``), the completion tag is enriched to
    ``[Agent 'X' Completed in 3m 12s, generated: 4,210 tok, cost: $0.0042]:`` — generated is
    the child's completion-only token total (model-side output: visible reply + reasoning +
    tool-call JSON), INCLUDING all its sub-agents when ``incl_subagents`` is true; cost is
    the summed per-instance cost (omitted when nothing in the subtree was priced). Omitting
    them keeps the legacy bare ``Completed]:`` shape for any other caller.

    When ``log_path`` is supplied (the resolved exact JSONL path, per BUG_0691), a trailing
    ``Log: <path>`` line is appended AFTER the result body on every branch (Completed /
    Stopped / Terminated) so the parent can reload the child without a discovery call. The
    path is resolved as an exact match upstream and callers must omit it when unresolved, so
    no search-hint noise leaks onto the success path. Omitting ``log_path`` leaves the output
    byte-identical to before (existing string-pinned callers keep working).
    """
    if was_stopped:
        text = f"[{prefix} '{instance_name}' Stopped]: Execution was stopped by user.\n{result}"
    elif was_terminated:
        text = f"[{prefix} '{instance_name}' Terminated]:\n{result}"
    else:
        suffix = ''
        if elapsed_s is not None and generated_tokens is not None:
            suffix = f" in {_format_elapsed(elapsed_s)}, generated: {generated_tokens:,} tok"
            if incl_subagents:
                suffix += ' (incl. sub-agents)'
            if total_cost and total_cost > 0:
                cost_str = f"${total_cost:,.4f}".rstrip('0').rstrip('.')
                # A sub-display-precision cost (e.g. $0.00004) would render "$0" —
                # omit it rather than show a misleading zero (repo "no $0" intent).
                if cost_str != '$0':
                    suffix += f", cost: {cost_str}"
        text = f"[{prefix} '{instance_name}' Completed{suffix}]:\n{result}"
    if steering_notice:
        text += f"\n\n{steering_notice}"
    if log_path:
        text += f"\nLog: {log_path}"
    return text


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


def _failure_detail(pool, instance_name: str, inst, conv, reason: str,
                    steering_events=None) -> str:
    """Compose the enriched detail block appended to a ChildAgentFailedError message.

    The base message stays an exact prefix (so callers and `match=` assertions keep working);
    this is only additional recoverable context the parent can act on.

    Line order is truncation-aware: async_tools.py delivers this through
    error_reporting.format_crash, which collapses newlines and cuts at MAX_MSG_CHARS=160.
    Reason comes first (always survives), then an external-steering summary when present,
    then the last-step hint, and the log path LAST so a truncated parent still sees the cause
    + partial work before losing the recovery pointer.
    """
    reason_line = f'Reason: {reason}'[:200]
    step = _last_step_hint(conv, instance_name)
    lines = [reason_line]
    steering_summary = format_steering_failure_summary(steering_events)
    if steering_summary:
        lines.append(steering_summary)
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
    # BUG_0590: also capture the child's OWN lifetime generated-token accumulator
    # baseline. Its per-run delta is a monotonic floor applied at the post-read, so a
    # shrinking _child_instances tree (reuse .clear() / mid-run dismissal) cannot clamp
    # a real-output child to 0. Best-effort: telemetry must never break result
    # formatting, so a missing/half-built collector yields own_baseline=0 (floor 0).
    _telem = getattr(pool, 'telemetry', None) if pool is not None else None
    try:
        own_baseline = int(_telem.get_instance_generated_tokens(instance_name)) if _telem is not None else 0
    except Exception:  # noqa: BLE001 - observability must not fail the run
        own_baseline = 0
    # BUG_0752: capture external steering injected into this child during the run.
    # Ends in finally so exceptions never leak an active capture entry.
    steering_token = begin_child_steering_capture(pool, instance_name)
    try:
        inst, conv = engine._create_and_run_agent(
            agent_class,
            instance_name,
            args,
            caller_name,
            child_depth,
            force_fresh=force_fresh,
        )
    finally:
        steering_events = end_child_steering_capture(pool, instance_name, steering_token)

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

    # BUG_0483 (§10) harvest guard: do NOT harvest a TRUNCATED child as completed —
    # raising leaves the parent's still-open call_agent intact for restore continuation
    # instead of closing it with extract_instance_output's fallback body (the fake
    # "[Agent 'X' Completed …]" wrapper / "terminated with a tool result" WARNING) and
    # losing the real answer. The ONE durable "was live at the barrier" trace is
    # _park_state_before (stamped by the park primitives via
    # snapshot._stamp_pre_park_state and by the run-loop swap gate, both
    # ENABLE_STACK_SWAP-gated). The refusal keys on the stamp ALONE — never on the shape
    # or presence of the child's output: a progress-prose child must not defeat it.
    # isinstance(AgentState): production stamps an AgentState or leaves None, so a
    # MagicMock double (auto-attribute) does NOT fire the guard — a bare truthiness
    # check would raise here for any mock-backed instance and break the AFK/system-error
    # harvest paths. No was_stopped/was_terminated exemption: a park force-halt lands in
    # _halted_instances (so _check_status reads was_stopped=True) and the stamp is only
    # ever written at the barrier — a genuinely dead child is covered by the re-drive
    # driver's A5 failure delivery closing the parent's open call_agent on restore,
    # never by silently harvesting a fake completion here.
    from agent_cascade.agent_instance import AgentState
    if isinstance(getattr(inst, '_park_state_before', None), AgentState):
        logger.info(
            f"{prefix} child '{instance_name}' was truncated at the barrier "
            f"(pre-park state stamped) — not harvesting; "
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
                                reason=result.strip(), steering_events=steering_events)
        raise ChildAgentFailedError(f"Sub-agent '{instance_name}' failed: {result.strip()}\n{detail}")
    # Termination is also a failure for the parent (child didn't produce useful output)
    if was_terminated and result:
        # Base message kept an exact prefix so callers/match assertions still pass; the
        # detail adds reason + log path + last-step hint.
        reason = _termination_reason(pool, instance_name, inst, was_stopped, result)
        detail = _failure_detail(pool, instance_name, inst, conv, reason=reason,
                                 steering_events=steering_events)
        raise ChildAgentFailedError(f"Sub-agent '{instance_name}' was terminated.\n{detail}")

    # Slice 3: enrich the completion tag with elapsed time, the child's generated
    # (completion-only) tokens and total cost — INCLUDING all sub-agents (walked
    # recursively via _child_instances).
    _after_generated, _after_cost = _sum_subtree_tokens_and_cost(pool, instance_name)
    try:
        after_own = int(_telem.get_instance_generated_tokens(instance_name)) if _telem is not None else 0
    except Exception:  # noqa: BLE001 - observability must not fail the run
        after_own = 0
    # BUG_0590: floor the subtree delta with the child's own per-run output so a
    # shrinking tree (baseline walked a bigger tree than the post-read) cannot clamp
    # a report-producing child to 0. Intact-tree case is unchanged (floor ≤ subtree).
    generated_tokens = _completion_generated_tokens(
        _after_generated, baseline_generated, after_own, own_baseline)
    total_cost = max(0.0, _after_cost - baseline_cost)
    elapsed_s = time.monotonic() - _child_start

    # BUG_0508 G3: persist the structured delegation record at the single natural choke point
    # (subtree delta + elapsed already in scope). Placed before the extract_task early-return
    # so both the AFK-Admin and normal completion paths are recorded. Best-effort: telemetry
    # must never break result formatting (same contract as _sum_subtree_tokens_and_cost), so
    # a missing/half-built telemetry object is skipped silently. This is the clean-success
    # branch; Rejected/Failed/terminated/interrupted runs return or raise earlier and are not
    # emitted here.
    telem = getattr(pool, 'telemetry', None) if pool is not None else None
    if telem is not None and hasattr(telem, 'record_call_agent_completion'):
        try:
            telem.record_call_agent_completion(
                trace_id=getattr(inst, 'trace_id', '') or '',
                instance_name=instance_name,
                agent_class=agent_class,
                parent_instance=caller_name or '',
                duration_ms=elapsed_s * 1000.0,
                generated_tokens=generated_tokens,
                cost=total_cost,
                status='completed',
            )
        except Exception as e:  # noqa: BLE001 - observability must not fail the run
            logger.warning(f"{prefix} telemetry completion record failed for {instance_name}: {e}")

    if extract_task:
        # AFK Admin path: the Admin's final message is normally the block-bearing one
        # (the prompt contract requires the JSON task block to be the last element).
        # conv is guaranteed non-empty here (run_child_core returns early above when conv
        # is empty), so conv[-1] is safe. Do NOT use extract_instance_output's general
        # backwards-search fallback, which can pick an earlier message WITHOUT the block
        # when messages[-1] is a tool result (root-cause A).
        #
        # BUG_0462: an auto-skill reflection EXTENDS the run, so conv[-1] is then
        # reflection history, not the Admin's task-bearing message — a trailing
        # reflection silently displaced the task. The task message is the
        # pre-reflection snapshot captured at trigger time, which is set for THIS run
        # only (reset at every run start). Prefer it on a clean (non-dirty) run: a
        # reflection can legitimately echo the JSON task format, so testing
        # conv[-1] for a block would still mistake the reflection for the task. On a
        # dirty (last-turn tool-call) stop the snapshot may be a mid-run progress note,
        # so use it only when it actually carries a JSON task block; otherwise keep
        # conv[-1].
        last_text = extract_text_from_message(conv[-1], add_upload_info=False).strip()
        snap = getattr(inst, '_auto_skill_task_output', None)
        dirty = getattr(inst, '_auto_skill_dirty_stop', False)
        if isinstance(snap, str) and snap.strip():
            if _find_task_json(snap) is not None or not dirty:
                last_text = snap.strip()
        return _extract_task_block(last_text)
    # BUG_0691: carry the child's resolved JSONL path so the parent can reload it without a
    # discovery call. Pass it ONLY when exact — an unresolvable search-hint string would add
    # noise to the success path, so it is dropped (the failure path already handles both arms
    # via _failure_detail). Best-effort: path resolution must never break result formatting.
    try:
        child_log_path, log_exact = _resolve_child_log_path(pool, instance_name)
    except Exception:  # noqa: BLE001 - observability must not fail the run
        child_log_path, log_exact = None, False
    steering_notice = format_steering_notice(
        instance_name, steering_events, child_log_path, log_exact)
    return _format_result(
        instance_name=instance_name,
        result=result,
        was_terminated=was_terminated,
        was_stopped=was_stopped,
        prefix=prefix,
        elapsed_s=elapsed_s,
        generated_tokens=generated_tokens,
        total_cost=total_cost,
        incl_subagents=bool(getattr(inst, '_child_instances', None)),
        log_path=child_log_path if log_exact else None,
        steering_notice=steering_notice or None,
    )
