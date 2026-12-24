"""Run-loop orchestration for the execution engine (Phase 5 split).

``RunLoopMixin`` owns the main generator entry point and its phase helpers:
preflight/slot acquisition, turn setup, budget warnings, the LLM streaming
phase, response processing, post-turn checks, and final cleanup. Method bodies
are moved verbatim from :mod:`agent_cascade.engine.core`; the only call-site
change is reading the auto-skill extra-turn budget through the shared
``_get_auto_skill_extra_turns`` accessor.
"""

from __future__ import annotations

import threading
import time
from enum import Enum, auto
from typing import Iterator, List, Optional, Tuple, Union

from agent_cascade.agent_instance import AgentInstance, AgentState
from agent_cascade.engine.helpers import SleepAction
from agent_cascade.engine.telegram_stream import _tg_push_final
from agent_cascade.exceptions import (AgentTerminatedError, CharacterRunDetected, ContextWindowExceeded,
                                      MaxTokenExceeded)
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, Message
from agent_cascade.log import logger
from agent_cascade.budget_words import budget_allocation_notice, budget_limit_notice, budget_message
from agent_cascade import settings as _ac_settings
from agent_cascade.tool_loop_detect import _fc_info as _tool_call_info
from agent_cascade.settings import (DEFAULT_TOKEN_BUDGET, EFFORT_LEVEL_DEFAULT, SOFT_TURN_LIMIT,
                                    SOFT_TURN_LIMIT_WARNING_INTERVAL,
                                    effective_effort_level, effective_turn_cap,
                                    soft_ceiling_for_run)
from agent_cascade.tool_utils import clear_truncation_state
from agent_cascade.utils.streaming import (current_stream_reader_done, reset_stream_reader_done,
                                           stream_reader_in_flight)
from agent_cascade.utils.utils import msg_field

SLEEPING_LOOP_BACKOFF = 0.1  # Seconds to sleep when re-entering loop from SLEEPING state
_COMPRESSION_WAIT_TIMEOUT = 1.0  # Seconds to wait per iteration when suspended by compression


class _RunAction(Enum):
    """Control-flow result returned by the extracted run-loop phase helpers."""
    PROCEED = auto()
    CONTINUE_LOOP = auto()
    BREAK_LOOP = auto()


def _inner_loop_endpoint_head(router, agent_type: str, inst_name: str) -> Optional[str]:
    """Label the head of the instance's current endpoint chain as ``model@api_base``.

    Moves no cursor and commits no endpoint state (the router briefly takes its internal
    lock and may update its own log-dedup set), so calling this BEFORE
    ``advance_instance_endpoint`` yields the endpoint that just produced the loop, and
    calling it AFTER yields the one now selected for the next retry. Returns None on any
    failure (empty or unresolvable chain config, router without the method) so the caller
    can fall back to generic notice text — a surfacing helper must never break an LLM retry.

    BUG_0698 (BUG_0664-F2): generalization of compression's ``_compressor_endpoint_head``,
    parametrized by ``agent_type`` because the inner loop advances the AGENT's own cursor
    (resolved from ``instance.agent_class``), not a helper's state key.
    """
    try:
        cfg = router.get_endpoint_chain(agent_type, instance_name=inst_name)[0]
        return (
            f"{cfg.get('model', 'unknown')}@"
            f"{cfg.get('api_base') or cfg.get('model_server', 'unknown')}")
    except Exception as _head_exc:  # noqa: BLE001 — notice-only helper, never raise
        logger.debug(
            f"[INNER_LOOP] endpoint-chain head unresolved for '{inst_name}': {_head_exc}")
        return None


def _notify_inner_loop_endpoint_switch(pool, instance: 'AgentInstance',
                                       from_ep: Optional[str], to_ep: Optional[str],
                                       reason: str) -> None:
    """BUG_0698 (BUG_0664-F2): surface an inner-loop cursor-advance endpoint switch to the agent.

    BUG_0664's failover record sits on ``call_with_fallback``'s success path gated on a call
    landing OFF the chain head, so it structurally never covers this path: advancing the cursor
    places the new endpoint AT chain head, so the next retry lands at ``cfg_idx == 0``. A
    strong-signal inner-loop detection (max-token / context-window / character-run) therefore
    swapped the agent's serving endpoint/model mid-turn with no agent-facing signal at all — only
    a console ``[INNER_LOOP]`` line that scrolls past.

    Unlike the compressor switch (BUG_0697), this IS the agent's own call abandoning its assigned
    endpoint, so — matching BUG_0664's canonical record shape — it:
      * increments ``instance._endpoint_failover_count`` and records ``instance._last_endpoint_failover``
        so ``system_info``'s "Endpoint Health" block reflects the switch; and
      * INCLUDES ``ENDPOINT_FAILOVER_HEALTH_HINT`` (the block it points at does show this switch).
    This is the deliberate own-call-vs-helper distinction the two sibling tickets converge on: the
    compressor helper omits both because a helper rotating which model compresses is NOT the
    supervised agent falling off head. The reason string carries the detection reason so the
    recorded entry is self-documenting.

    Pushes ONE notice onto the canonical ``_tool_warnings`` queue for the agent itself
    (``instance.instance_name``), reusing the router's failover vocabulary verbatim.

    Never raises. A chain-resolution failure (``from_ep``/``to_ep`` is None) degrades to generic
    text and still emits; any other failure is logged at DEBUG and skipped — the caller's retry
    loop and cursor advance must be unaffected either way. The caller must invoke this WITHOUT the
    router lock held (``_queue_tool_warning`` takes ``inst._compression_lock``); the inner-loop
    advance site holds no router lock, preserving the lock-ordering invariant.
    """
    try:
        # Lazy import: reuse the single failover vocabulary verbatim and keep the module graph
        # decoupled (same house pattern as router.py's own emit and the compressor helper).
        from agent_cascade.api_router_pkg.router import (
            ENDPOINT_FAILOVER_ACTIVE_LABEL, ENDPOINT_FAILOVER_FAILED_LABEL,
            ENDPOINT_FAILOVER_HEALTH_HINT, ENDPOINT_FAILOVER_WARNING_PREFIX)

        inst_name = instance.instance_name
        _fo_ts = time.strftime('%Y-%m-%d %H:%M', time.localtime())
        if from_ep and to_ep:
            _fo_transition = f"{from_ep} -> {to_ep} : {reason} @ {_fo_ts}"
            _fo_suffix = (
                f"{ENDPOINT_FAILOVER_FAILED_LABEL} {from_ep} -> "
                f"{ENDPOINT_FAILOVER_ACTIVE_LABEL} {to_ep}")
        else:
            # Chain resolution failed — still report the switch, just without endpoint names.
            _fo_transition = f"advanced to the next endpoint : {reason} @ {_fo_ts}"
            _fo_suffix = 'advanced to the next endpoint'
        # Canonical record fields (BUG_0664 shape) so system_info reflects the switch.
        _fo_count = getattr(instance, '_endpoint_failover_count', 0) + 1
        instance._endpoint_failover_count = _fo_count
        instance._last_endpoint_failover = _fo_transition
        _fo_warning = (
            f"{ENDPOINT_FAILOVER_WARNING_PREFIX} {_fo_suffix} : {reason} @ {_fo_ts} "
            f"(failovers this run: {_fo_count}); {ENDPOINT_FAILOVER_HEALTH_HINT}")
        from agent_cascade.operation_manager.path_security import _queue_tool_warning
        _queue_tool_warning(pool, inst_name, _fo_warning)
    except Exception as _ns_exc:  # noqa: BLE001 — surfacing must never affect the retry loop
        logger.debug(
            f"[INNER_LOOP] endpoint-switch notice skipped for "
            f"'{getattr(instance, 'instance_name', '?')}': {_ns_exc}")


class RunLoopMixin:
    """Main turn-loop orchestration and phase dispatch."""

    def _effort_level(self, instance=None) -> str:
        """Live effort notch for this run: the per-instance auto override when set,
        else this agent's pool dial (UI-editable, no restart)."""
        return effective_effort_level(self._get_pool_setting('effort_level', EFFORT_LEVEL_DEFAULT),
                                      instance)

    def _effort_max_turns(self, requested, instance=None) -> int:
        """Clamp a run's turn budget by the active effort notch.

        ``requested`` is the instance's own per-run bound (instance.max_turns, or None).
        'ultra' returns ``requested or DEFAULT_MAX_TURNS`` (behavior unchanged — the pool
        max_turns is already written onto instance.max_turns upstream, so it is not
        re-applied here); low/med/high additionally clamp it down to the notch. Passes
        ``instance`` so a per-dispatch auto-effort override selects the notch."""
        return effective_turn_cap(requested, self._effort_level(instance))

    def run(self, instance: AgentInstance) -> Iterator[Union[List[Message], tuple[List[Message], bool], None]]:
        """Execute the agent's turn loop as a generator yielding state updates.

        This is THE execution entry point for ALL agents. No separate paths
        for any agent type. The root agent is just the first instance
        created in the pool.

        Args:
            instance: The AgentInstance to execute.

        Yields:
            Union[List[Message], tuple[List[Message], bool]]: Either a list of messages,
                or a tuple of (messages_list, is_streaming_bool) during LLM streaming phases.
                Consumers should unpack tuples before extending conversations to avoid bool leaks.
        """
        # BUG_0344 (Fix B1): clear any stale reader-done signal left by a prior run on this
        # thread before starting. Without this a run that opens no stream could read a
        # previous abandoned run's still-parked Event and falsely defer its own release.
        reset_stream_reader_done()
        self._run_preflight(instance)
        # Initialize variables before try block to handle exceptions during
        # _setup_turn
        messages = None
        llm_messages = None
        response = None
        early_exit = False  # Set True on empty-conversation early exit so the finally block does not double-drain the queue.
        try:
            # BUG_0471: lazily bind the swap-interrupt exception (matching child_runner's
            # cycle-avoidance convention) so the clean-exit handler below can reference it.
            from agent_cascade.child_runner import ChildAgentInterruptedBySwap
            if not self._run_acquire_initial_slot(instance):
                return

            messages, llm_messages, response = self._run_turn_setup(instance)
            if not messages:
                early_exit = True
                return

            # Per-run turn ceiling clamped by the active effort notch. 'ultra' keeps the
            # historic `instance.max_turns or DEFAULT_MAX_TURNS`; low/med/high clamp it
            # down to the notch. The soft ceiling below is bounded by the same notch.
            max_turns = self._effort_max_turns(instance.max_turns, instance)
            turns_available = max_turns
            # Number of turns available for THIS run, frozen at start. The
            # last-turn/turn-limit messages must only fire when the run had > 1 turn
            # available; max_turns is mutable (auto-skill reflection extends it), so
            # it cannot answer that question at injection time.
            initial_turns_available = turns_available
            # Soft turn limit: snapshot the pool toggle for this run. When
            # ON, the loop may continue past max_turns while still emitting the normal
            # budget warnings; SOFT_TURN_LIMIT_ABSOLUTE_MAX is the safety ceiling (never
            # below the configured hard cap). Default OFF preserves the hard stop.
            soft_turn_limit = bool(self._get_pool_setting('soft_turn_limit', SOFT_TURN_LIMIT))
            # The effort notch is a hard per-run ceiling ONLY when soft is OFF. When
            # soft_turn_limit is ON the user has explicitly asked to respect the soft limit
            # at ALL effort levels, so the soft ceiling is the absolute max (never notch-
            # collapsed) — otherwise the notch would silently override the user's
            # soft-limit choice by hard-stopping the run at the notch.
            soft_limit_absolute_cap = soft_ceiling_for_run(
                initial_turns_available, self._effort_level(instance), soft_turn_limit)
            # Over-limit warning bookkeeping (only used when soft_turn_limit is ON).
            _soft_limit_last_warn_past = 0
            inst_name = instance.instance_name
            turns_90pct = max(2, int(max_turns * 0.1))  # 90% threshold, min 2 to avoid collision with final turn
            turns_50pct = max(3, int(max_turns * 0.5))  # 50% mid-point warning, min 3 to avoid overlap with 90%/final
            # Start False; set True during the auto-skill reflection extension (Phase 5) to
            # suppress the 50%/90% budget warnings for the fresh reflection turns (reset block below).
            _suppress_budget_warnings = False
            # ── Tokens mode (cost/token-budget Slice 2) ─────────────────────────
            # Additive second budget: when a token_budget is set (per-instance or
            # pool setting), budget warnings are driven by the cumulative generated-token
            # accumulator instead of the turn count. 0/None = disabled → these instance
            # attributes are NEVER set and the turns path below stays byte-identical.
            # The hard-cut toggle is REUSED from soft_turn_limit; no new toggle.
            _token_budget = int(getattr(instance, 'token_budget', 0) or self._get_pool_setting('token_budget', DEFAULT_TOKEN_BUDGET) or 0)
            if _token_budget > 0:
                _tel = self._telemetry()
                # Per-run baseline: this run's budget is measured from its own start,
                # not the whole session (the accumulator is session-lifetime). The
                # budget counts COMPLETION-ONLY tokens, so the baseline is the
                # generated-token view (prompt re-reads must not spend the budget).
                instance._token_budget = _token_budget
                instance._token_baseline = _tel.get_instance_generated_tokens(inst_name) if _tel is not None else 0
                instance._token_warned_50 = False
                instance._token_warned_90 = False
                instance._token_final_fired = False
                instance._token_last_warn_past = 0

            while turns_available > 0 or (soft_turn_limit and
                                          max_turns - turns_available < soft_limit_absolute_cap):
                # ── STACK-SWAP TURN-BOUNDARY / IDENTITY GATE ──────────────────
                # park_active_stack sets pool._pending_swap_event to wind the fleet
                # down for a swap. Honour it at the turn boundary — before any turn
                # state is set — so an in-flight turn finishes its current turn cleanly
                # (work preserved) and exits here. The identity check is the DURABLE
                # halt: a force-halted turn whose blocking tool only unblocks minutes
                # later (after _halted_instances was cleared and activate cleared the
                # latch) must NOT resume into the now-different fleet, so it breaks when
                # its instance is no longer the live object registered in pool.instances.
                # Both gates are skipped when ENABLE_STACK_SWAP is off (M1 byte-identity);
                # ENABLE_STACK_SWAP is read live (not import-time) so a runtime flip works.
                if _ac_settings.ENABLE_STACK_SWAP:
                    _swap_pending = getattr(self.pool, '_pending_swap_event', None)
                    _identity_lost = instance is not getattr(self.pool, 'instances', {}).get(inst_name)
                    # BUG_0483 A1 (§9.4): a park/swap barrier is owned (capture/clear
                    # window) — wind down at the boundary instead of racing the clear.
                    # Strict `is True`: a MagicMock pool default must not read as held.
                    _swap_busy = getattr(self.pool, '_swap_in_progress', False) is True
                    if ((_swap_pending is not None and _swap_pending.is_set())
                            or _identity_lost or _swap_busy):
                        logger.debug('[STACK_SWAP] %s stopping at turn boundary '
                                     '(swap pending, identity lost, or barrier busy)', inst_name)
                        # BUG_0483 (§10): stamp the ONE durable "was live at the barrier"
                        # trace (_park_state_before — the marker trio is deleted) so the
                        # capture's park_state derivation flags this member REISSUE and
                        # run_child_core refuses to harvest the truncated run as a
                        # completion (see ChildAgentInterruptedBySwap). Gated by the
                        # ENABLE_STACK_SWAP wrapper at this gate, so flag-off is inert.
                        # Hand-stamped rather than via snapshot._stamp_pre_park_state:
                        # this gate is already inside the ENABLE_STACK_SWAP check and
                        # ``instance`` is the live, writable loop object — the helper's
                        # flag re-check and never-abort guard exist for the park/capture
                        # path, where the instance may be detached.
                        instance._park_state_before = instance.state
                        break

                # Track current turn on instance for system_info tool access
                instance._current_turn = max_turns - turns_available + 1

                # ── CADENCE SNAPSHOT (control-plane only, kv=None) ───────────────
                # The root agent takes a periodic fleet snapshot every
                # SNAPSHOT_CADENCE_TURNS turns. Children are skipped (only the root
                # owns the stack); maybe_autosave_on_cadence does the remaining gating
                # (ENABLE_STACK_SWAP + autosave + lock) and never writes KV.
                if (_ac_settings.ENABLE_STACK_SWAP
                        and _ac_settings.SNAPSHOT_CADENCE_TURNS > 0
                        and instance._current_turn % _ac_settings.SNAPSHOT_CADENCE_TURNS == 0
                        and getattr(instance, 'parent_instance', None) is None):
                    try:
                        from agent_cascade.snapshot import maybe_autosave_on_cadence
                        maybe_autosave_on_cadence(self.pool, inst_name, instance._current_turn)
                    except Exception:  # a cadence save must never fail a run
                        pass

                # Flag to track if we disabled tools this iteration (for safe
                # cleanup)
                final_turn_tools_disabled = False

                # ── SLEEPING STATE GUARD ────────────────────────────────────
                # Agents wake on ANY queued message (user messages or async tool results).
                # Both types now use the same message_queue; unified wakeup simplifies flow.
                if instance.state == AgentState.SLEEPING:
                    action, yield_value = self._handle_sleeping_state(instance, messages, llm_messages, response)
                    if yield_value is not None:
                        yield yield_value
                        if action == SleepAction.CONTINUE_LOOP:
                            time.sleep(SLEEPING_LOOP_BACKOFF)  # Prevent tight loop when no results available yet
                            continue
                    if action == SleepAction.BREAK_LOOP:
                        break
                    # Otherwise CONTINUE_LOOP — continue to next iteration

                # ── Phase 2: Pre-LLM Checks ────────────────────────────────
                # Stop/halt checks, async message injection, compression
                # check/force, loop detection
                # logger.debug(f"[PRE_LLM_CHECK] Checking
                # stop/halt/async/compression for {inst_name}")
                # Wrap turns_available in a mutable container so _pre_llm_checks can decrement it
                # when a "real cycle" occurs (rollback, compression, async injection).
                _turns = [turns_available]
                if self._pre_llm_checks(instance, messages, llm_messages, response, _turns):
                    logger.debug(f"[PRE_LLM_CHECK] Condition met, continuing loop")
                    yield response
                    if self._check_stop_conditions(instance):
                        break
                    turns_available = _turns[0]  # Sync back after possible decrement
                    continue

                final_turn_tools_disabled, _soft_limit_last_warn_past = self._run_budget_warnings(
                    instance, llm_messages, turns_available, max_turns, initial_turns_available,
                    soft_turn_limit, turns_50pct, turns_90pct, _suppress_budget_warnings,
                    _soft_limit_last_warn_past,
                    token_mode=bool(getattr(instance, '_token_budget', 0) > 0))

                # Change 2 gate signal (todo149): True exactly when turns_available was 1 at the
                # top of this iteration (i.e. this is the last turn of the ORIGINAL budget).
                # Computed BEFORE _consume_turn so it reflects the pre-decrement value. It can
                # never be true mid-run (mid-run turns have turns_available > 1 here). After an
                # extension resets turns_available to AUTO_SKILL_EXTRA_TURNS, a later `== 1` is
                # the REFLECTION's last turn — but by then _auto_skill_proposed is set, so
                # _auto_skill_gates_met returns False and it cannot re-fire (one-shot).
                _is_last_original_turn = (turns_available == 1)
                turns_available = self._consume_turn(instance, turns_available)

                action, turn_output = yield from self._run_llm_phase(instance, llm_messages, response)
                if action == _RunAction.BREAK_LOOP:
                    break
                if action == _RunAction.CONTINUE_LOOP:
                    continue

                action, max_turns, turns_available, _suppress_budget_warnings = \
                    yield from self._run_response_phase(
                        instance, messages, llm_messages, response, turn_output,
                        final_turn_tools_disabled, _is_last_original_turn, max_turns,
                        turns_available, _suppress_budget_warnings)
                if action == _RunAction.CONTINUE_LOOP:
                    continue
                action, max_turns, turns_available, _suppress_budget_warnings = \
                    yield from self._run_post_turn(
                        instance, messages, llm_messages, response, max_turns,
                        turns_available, _suppress_budget_warnings)
                if action == _RunAction.CONTINUE_LOOP:
                    continue
                if action == _RunAction.BREAK_LOOP:
                    break

            self._run_turn_limit_notice(
                instance, response, turns_available, max_turns,
                initial_turns_available, soft_turn_limit, soft_limit_absolute_cap)

        except AgentTerminatedError:
            # Clean abort from termination during tool execution or slot acquire.
            # Don't log as error, don't yield error message — just exit cleanly.
            logger.debug(f"[DISMISSAL] Aborting run() for {instance.instance_name}: terminated")
        except ChildAgentInterruptedBySwap:
            # BUG_0471 Change 2: a nested sync child truncated at the swap gate left THIS
            # parent's call_agent unanswered. Exit cleanly (no error log, no yield) so run()'s
            # finally finalizes with the open call intact — mirrors AgentTerminatedError above.
            logger.debug(f"[BUG_0471] Aborting run() for {instance.instance_name}: child "
                         f"interrupted by swap; call_agent left open for restore continuation")
            # BUG_0471 Fix A: flag so _run_finalize lands SLEEPING (waiting), not IDLE — the
            # ancestor has real work behind its open call_agent. ENABLE_STACK_SWAP-gated, so
            # the marker is never set when swap is off → flag-off byte-identity.
            if _ac_settings.ENABLE_STACK_SWAP:
                instance._preserve_waiting_ancestor = True
        except Exception as e:
            # C4 fix: Catch unhandled exceptions — log and yield error state
            logger.error('EXCEPTION - %s: %s: %s', instance.instance_name, type(e).__name__, e, exc_info=True)
            error_msg = Message(role=ASSISTANT, content=f"[SYSTEM ERROR: {e}]")
            yield [error_msg]
        finally:
            self._run_finalize(instance, early_exit)
            # BUG_0710: run-end rebalance trigger (no wall-clock timer). Runs
            # after _run_finalize (state transitioned; slot released or deferred
            # by _run_finalize itself); pool-level cooldown throttles fan-out.
            # Best-effort: never raise into the finally.
            try:
                self.pool.maybe_rebalance_after_run(instance, early_exit=early_exit)
            except Exception:  # noqa: BLE001
                logger.debug('[BUG_0710] post-run rebalance trigger failed (non-critical)', exc_info=True)
            # BUG_0711: emit pure-audit reflect_skipped markers for any loaded skill the
            # reflection-extension budget never rated. Best-effort: never raise into the finally.
            try:
                self._audit_reflection_skipped(instance)
            except Exception:  # noqa: BLE001
                logger.debug('[BUG_0711] reflection-skipped audit failed (non-critical)', exc_info=True)

    def _audit_reflection_skipped(self, instance) -> None:
        """BUG_0711: after the reflection-extension budget ends, record a PURE-AUDIT
        reflect_skipped marker for each loaded skill the reflection pass never rated.

        The baseline snapshot is taken when the reflection extension fires (auto_skill). Here the
        run's final rating counts are compared: a skill whose count did not increase across the
        reflection budget was never rated by that reflection. This NEVER writes a rating and is
        NEVER read by classify/the candidate gate — it closes the best-effort → auditable producer
        gap only. Single-shot: the baseline is cleared FIRST (on every exit path) so a reused
        instance never re-audits a stale snapshot.
        """
        # Baseline lives on the engine (shared mixin self) keyed by id(instance) — AgentInstance
        # is __slots__. Pop first (claim-and-clear before any work) so a reused instance id can
        # never re-audit a stale snapshot.
        _store = getattr(self, '_b0711_rating_baseline', None)
        baseline = _store.pop(id(instance), None) if isinstance(_store, dict) else None
        if not baseline:
            return
        skill_manager = getattr(self.pool, 'skill_manager', None)
        if skill_manager is None or not hasattr(skill_manager, 'record_reflect_skipped'):
            return
        current = skill_manager.snapshot_rating_counts(list(baseline))
        rater = getattr(instance, 'instance_name', '') or ''
        for nm, base_count in baseline.items():
            if int(current.get(nm, 0)) == int(base_count):
                skill_manager.record_reflect_skipped(nm, rater=rater)

    def _run_response_phase(self, instance: AgentInstance, messages: List[Message], llm_messages: List[Message],
                            response: List[Message], turn_output: List[Message], final_turn_tools_disabled: bool,
                            is_last_original_turn: bool, max_turns: int, turns_available: int,
                            suppress_budget_warnings: bool) -> Iterator[Tuple[_RunAction, int, int, bool]]:
        """Process this turn's response and tool-call continuation.

        Returns ``(action, max_turns, turns_available, suppress_budget_warnings)``.
        """
        # Clean up last-turn tool disabling only if we set it this
        # iteration
        if final_turn_tools_disabled:
            if hasattr(instance, '_generate_cfg_override') and isinstance(instance._generate_cfg_override,
                                                                          dict):
                instance._generate_cfg_override.pop('disabled_tools', None)

        # ── Memory-Hint trigger (feature: memory_hint) ────────────────
        # Phase-3/Phase-4 boundary: turn_output is fully populated here. Best-effort;
        # never blocks, never mutates the turn budget. Hints ride the tool-warning
        # queue (NO user-message injection — plan §0 / R1). When inline mode is on this
        # also returns + stashes a completion handle for the post-Phase-4 peek below.
        self._maybe_submit_memory_hint(instance, turn_output)

        # logger.debug(f"[LLM_DONE] {inst_name} got {len(turn_output)}
        # messages from LLM")
        # ── Phase 4: Response Processing and Tool Execution ─────────
        tool_turn = self._process_response(instance, turn_output, messages, llm_messages, response)

        # BUG_0382 §4: opportunistic, NON-BLOCKING same-turn SYSTEM-note attach. This is
        # the peek that closes the overlap window opened at the submit hook above: if the
        # worker finished the hint during Phase 4, it lands now (same turn, as a SYSTEM
        # note — never a user message); otherwise it defers to the next turn unchanged.
        # There is NO wait/join/sleep; best-effort and never raises into the loop.
        self._maybe_attach_inline_memory_hint(instance, messages, llm_messages)

        if tool_turn:
            # NOTE: auto-continue deliberately does NOT reset turns_available — the
            # per-iteration decrement (turns_available -= 1) already ran before this
            # LLM call, so every auto-continue consumes exactly one real turn and
            # max_turns stays a hard budget.
            # Change 2 (todo149): if THIS was the last turn of the original budget and the
            # cheap gates pass, grant the auto-skill reflection extension INSTEAD of letting
            # the loop exit on an exhausted budget. _process_response has ALREADY committed
            # the assistant tool-call + FUNCTION result before returning, so the reflection
            # prompt injected by _try_auto_skill_extension lands AFTER the FUNCTION message
            # (order: assistant tool-call → FUNCTION result → user reflection-prompt). A
            # tool-call turn `continue`s here and NEVER reaches Phase 5 in the same iteration,
            # so this path and the natural-completion path cannot double-fire; the one-shot
            # _auto_skill_proposed flag (checked inside _try_auto_skill_extension →
            # _auto_skill_gates_met) also guarantees at most one extension per run. On a
            # FAILED trigger (gates pass but auto_skill_qualifies returns no prompt) this
            # condition is False and control falls through to the normal `yield; continue`
            # below, so the loop exits on the exhausted budget with no flag poisoning.
            if is_last_original_turn and \
                    self._try_auto_skill_extension(
                        instance, messages, llm_messages,
                        loaded_skill_names=getattr(instance, '_loaded_skill_names', None)):
                # Change 3 marker (todo149): the run did not end on a clean no-tool answer
                # before reflecting → extract_instance_output must return the LAST reflection
                # message, not the pre-reflection snapshot.
                instance._auto_skill_dirty_stop = True
                max_turns = self._grant_auto_skill_extension(instance)
                suppress_budget_warnings = True
                turns_available = self._get_auto_skill_extra_turns()
                yield response
                return (_RunAction.CONTINUE_LOOP, max_turns, turns_available,
                        suppress_budget_warnings)
            # logger.debug("tool used - %s looping",
            # instance.instance_name)
            yield response
            return (_RunAction.CONTINUE_LOOP, max_turns, turns_available,
                    suppress_budget_warnings)
        return _RunAction.PROCEED, max_turns, turns_available, suppress_budget_warnings

    def _run_post_turn(self, instance: AgentInstance, messages: List[Message], llm_messages: List[Message],
                       response: List[Message], max_turns: int, turns_available: int,
                       suppress_budget_warnings: bool) -> Iterator[Tuple[_RunAction, int, int, bool]]:
        """Run post-turn completion checks and the natural-completion reflection trigger.

        Returns ``(action, max_turns, turns_available, suppress_budget_warnings)``.
        """
        # ── Phase 5: Post-Turn Checks ───────────────────────────────
        completed = self._post_turn_checks(instance, messages, llm_messages, response)
        if not completed:
            # _post_turn_checks breaks on four paths (stop ×2, stall, genuine
            # completion); only the last may reflect. _is_genuine_completion
            # excludes stop/stall so a stopped or stalled agent never triggers.
            if self._is_genuine_completion(instance, response):
                # TG-STREAM F2: push the final answer NOW, at stream time —
                # this no-tool assistant turn IS the natural end, and its committed text
                # lives in `response` (no history lookback). Observed BEFORE/independently
                # of _try_auto_skill_extension: the old `and` short-circuit only fired when
                # reflection qualified, so a run that completed without reflecting never
                # pushed. Phase is keyed on instance._auto_skill_proposed — False here means
                # 'pre' (this is the pre-extension answer); after the extension fires below,
                # the reflection's own final turn reaches this same point with the flag set
                # and pushes 'post'. See _tg_push_final for dedup/retry semantics.
                _tg_push_final(instance, response, self.pool,
                               phase='post' if getattr(instance, '_auto_skill_proposed', False) else 'pre')
                if self._try_auto_skill_extension(
                        instance, messages, llm_messages,
                        loaded_skill_names=getattr(instance, '_loaded_skill_names', None)):
                    # Trigger fired (natural completion): grant AUTO_SKILL_EXTRA_TURNS fresh
                    # turns for the reflection. Instance-state mutations are shared with the
                    # Phase-4 tool-call path via _grant_auto_skill_extension; the loop-local
                    # reset + yield/continue stay here (run() frame locals).
                    max_turns = self._grant_auto_skill_extension(instance)
                    # 50%/90% warnings apply to the ORIGINAL budget, already exhausted here.
                    # The reflection is a fresh phase (turns_available counts down from
                    # AUTO_SKILL_EXTRA_TURNS while max_turns is extended), so those thresholds
                    # are meaningless and would print misleading "N remaining out of {extended}"
                    # messages. Suppress them; the final-turn warning (==1) still fires on the
                    # reflection's last turn.
                    suppress_budget_warnings = True
                    # NOTE: this trigger fires at Phase 5 (natural completion), i.e. AFTER
                    # _consume_turn has already decremented turns_available for the triggering
                    # turn — so the reset is exactly AUTO_SKILL_EXTRA_TURNS (NOT +1). The old
                    # budget-exhaustion design fired BEFORE _consume_turn, which is why its
                    # reset carried a +1; that no longer applies at this call site.
                    turns_available = self._get_auto_skill_extra_turns()
                    yield response
                    return (_RunAction.CONTINUE_LOOP, max_turns, turns_available,
                            suppress_budget_warnings)  # run the reflection turns
            return (_RunAction.BREAK_LOOP, max_turns, turns_available,
                    suppress_budget_warnings)
        return _RunAction.PROCEED, max_turns, turns_available, suppress_budget_warnings

    def _tokens_consumed_this_run(self, instance: AgentInstance) -> int:
        """Completion-only (generated) tokens produced by this run so far.

        The token budget bounds what the agent PRODUCES, so it is measured on the
        ``generated_tokens`` accumulator (session-lifetime, hence the per-run
        baseline subtraction captured at run start). Prompt/input tokens are
        deliberately excluded: every turn re-sends the whole context, so charging
        them would let a large context exhaust the budget before the agent
        generated anything meaningful. Returns 0 when telemetry is unavailable.
        """
        tel = self._telemetry()
        generated = tel.get_instance_generated_tokens(instance.instance_name) if tel is not None else 0
        return int(generated) - int(getattr(instance, '_token_baseline', 0) or 0)

    def _run_token_budget_warnings(self, instance: AgentInstance, llm_messages: List[Message],
                                   soft_turn_limit: bool) -> Tuple[bool, int]:
        """Tokens-mode budget warnings, driven by the generated-token accumulator.

        Mirrors ``_run_budget_warnings`` (50%/90%/final/soft-overage, same hard-cut
        toggle via ``soft_turn_limit``) but counts GENERATED (completion-only)
        tokens for this run (accumulator minus per-run baseline) instead of turns.
        Wording comes from ``budget_message`` with ``unit='tokens'``; the ``$``
        overlay is shown only when the instance's endpoint is priced
        (``get_instance_cost`` returns it). Only reached when ``token_budget`` is
        set, so the turns path is untouched.
        """
        final_turn_tools_disabled = False
        last_warn_past = getattr(instance, '_token_last_warn_past', 0)
        budget = int(getattr(instance, '_token_budget', 0) or 0)
        if budget <= 0:
            return final_turn_tools_disabled, last_warn_past

        tel = self._telemetry()
        name = instance.instance_name
        consumed = self._tokens_consumed_this_run(instance)
        remaining = budget - consumed
        cost = tel.get_instance_cost(name) if tel is not None else None
        tok_50 = int(budget * 0.5)
        tok_90 = int(budget * 0.1)

        # 50% then 90% — each once. Both may fire on the same iteration if a single
        # turn's generation jumps past both thresholds (same as turns-mode behaviour).
        if not getattr(instance, '_token_warned_50', False) and remaining <= tok_50:
            instance._token_warned_50 = True
            warn_msg = budget_message('halfway', 'tokens', remaining=max(remaining, 0), total=budget, cost=cost)
            self._append_and_log_to_llm(instance, self._make_user_message(warn_msg), llm_messages)
        if not getattr(instance, '_token_warned_90', False) and remaining <= tok_90:
            instance._token_warned_90 = True
            warn_msg = budget_message('approaching', 'tokens', remaining=max(remaining, 0), total=budget, cost=cost)
            self._append_and_log_to_llm(instance, self._make_user_message(warn_msg), llm_messages)

        # Budget exhausted: warn once, and (hard mode) disable all tools exactly as
        # the turns path does on its final turn.
        if remaining <= 0 and not getattr(instance, '_token_final_fired', False):
            instance._token_final_fired = True
            kind = 'final_soft' if soft_turn_limit else 'final_hard'
            final_msg = self._make_user_message(budget_message(kind, 'tokens'))
            self._append_and_log_to_llm(instance, final_msg, llm_messages)
            # No auto-skill / final-turn deferral here, unlike turns-mode's
            # `if not _auto_skill_will_extend` guard: a reflection extension grants
            # extra TURNS (and would only consume MORE tokens), so in tokens mode
            # there is no pending fresh-budget signal to defer to — once the token
            # budget is spent the cut is immediate (hard mode only).
            if not soft_turn_limit:
                template = self.pool.get_template(instance.agent_class)
                if template and hasattr(template, 'function_map'):
                    all_tools = list(template.function_map.keys())
                    if all_tools:
                        if not hasattr(instance, '_generate_cfg_override') or instance._generate_cfg_override is None:
                            instance._generate_cfg_override = {}
                        instance._generate_cfg_override['disabled_tools'] = all_tools
                        final_turn_tools_disabled = True

        # Soft mode: keep nudging every interval past the token budget.
        if soft_turn_limit and remaining < 0:
            past = -remaining
            if past - last_warn_past >= SOFT_TURN_LIMIT_WARNING_INTERVAL:
                over_msg = self._make_user_message(
                    budget_message('over_limit', 'tokens', past=past, total=budget, cost=cost))
                self._append_and_log_to_llm(instance, over_msg, llm_messages)
                instance._token_last_warn_past = past
                last_warn_past = past
        return final_turn_tools_disabled, last_warn_past

    def _run_budget_warnings(self, instance: AgentInstance, llm_messages: List[Message], turns_available: int,
                             max_turns: int, initial_turns_available: int, soft_turn_limit: bool,
                             turns_50pct: int, turns_90pct: int, suppress_budget_warnings: bool,
                             soft_limit_last_warn_past: int, token_mode: bool = False) -> Tuple[bool, int]:
        """Emit 50%/90%/final/soft-overage warnings for the current turn.

        Returns ``(final_turn_tools_disabled, soft_limit_last_warn_past)``.
        """
        # Tokens mode drives the counter from the token accumulator instead of turns.
        # Only taken when token_budget is set; the turns path below is byte-identical.
        if token_mode:
            return self._run_token_budget_warnings(instance, llm_messages, soft_turn_limit)
        final_turn_tools_disabled = False
        # Turn limit warnings (50%, 90%, final) — one-time only, emitted as SEPARATE USER messages.
        # Checked BEFORE decrement so max_turns=1 agents still get the final warning.
        # Each threshold fires at most once (exact integer equality + single-step decrement).
        # Pattern: _make_user_message → _append_and_log_to_llm, which appends to
        # conversation + JSONL log and mirrors into llm_messages exactly once.
        # NOTE: these are NOT added to the local `messages` list because _setup_turn()
        # runs ONCE per run (not per iteration); loop detection/compression thus see a view
        # that omits them — same as the final-turn warning. Bounded (<=2 messages) and does
        # not affect LLM context, which uses llm_messages.
        if not suppress_budget_warnings and turns_available == turns_50pct:
            warn_msg = budget_message('halfway', 'turns', remaining=turns_available, total=max_turns)
            warn_user = self._make_user_message(warn_msg)
            self._append_and_log_to_llm(instance, warn_user, llm_messages)
        if not suppress_budget_warnings and turns_available == turns_90pct:
            warn_msg = budget_message('approaching', 'turns', remaining=turns_available, total=max_turns)
            warn_user = self._make_user_message(warn_msg)
            self._append_and_log_to_llm(instance, warn_user, llm_messages)
        if turns_available == 1:
            # If the auto-skill reflection extension is going to fire, keep tools enabled:
            # disabling them changes the request function schema -> KV full reprocess, and
            # the extension would force a second one on the first reflection turn. Keeping
            # tools on keeps the prefix stable so this "last turn" behaves like a normal
            # mid-run turn. (The trigger itself fires later at Phase 5; these cheap gates
            # are fully knowable here, before the LLM call.)
            _auto_skill_will_extend = self._auto_skill_gates_met(instance)

            # Final-turn handling for a run that is genuinely ending on its last
            # turn. The auto-skill reflection trigger no longer lives here — it
            # now fires at the natural-completion point (Phase 5, below), which is
            # reached only when _post_turn_checks reports completion. So this block
            # always applies to non-extended runs: warn and disable tools so the
            # agent is forced to deliver a final answer on its last turn.
            # Final turn warning: insert as a separate user message
            # (not inline) so it's treated as a distinct conversational
            # turn, not appended to the last message.
            # Muted for single-turn runs: this is their only turn and
            # tools are being disabled below regardless, so the warning
            # adds no information — just noise in the transcript.
            # BUG_0140: gate on the run-start turn count, not max_turns
            # (which auto-skill reflection may have extended mid-run).
            # Change 1 (todo149): always warn on the final turn regardless of
            # _auto_skill_will_extend — when gates pass a reflection extension may be
            # granted this turn, and hiding the "you are out of turns" signal would be
            # misleading. The tool-disable gate below (core.py:909) is UNCHANGED, so
            # tools stay enabled in the gates-pass case; the "tools have been disabled"
            # clause is then slightly inaccurate but acceptable (all assertions match on
            # the '[SYSTEM WARNING: Final turn' prefix).
            if initial_turns_available > 1:
                if soft_turn_limit:
                    final_msg = self._make_user_message(budget_message('final_soft', 'turns'))
                else:
                    final_msg = self._make_user_message(budget_message('final_hard', 'turns'))
                self._append_and_log_to_llm(instance, final_msg, llm_messages)

            # Disable ALL tools on the last turn so agent is forced to
            # return a final answer. Soft turn-limit mode deliberately keeps
            # tools enabled — forcing a text-only answer here would stop the
            # run at the hard cap, which is exactly what the toggle disables.
            if not _auto_skill_will_extend and not soft_turn_limit:
                template = self.pool.get_template(instance.agent_class)
                if template and hasattr(template, 'function_map'):
                    all_tools = list(template.function_map.keys())
                    if all_tools:
                        if not hasattr(instance,
                                       '_generate_cfg_override') or instance._generate_cfg_override is None:
                            instance._generate_cfg_override = {}
                        instance._generate_cfg_override['disabled_tools'] = all_tools
                        final_turn_tools_disabled = True

        # Soft turn limit: keep nudging the agent every N turns past max_turns.
        # `turns_past_limit` counts the turn currently about to run: the first
        # over-budget turn is 1, the fifth is 5, etc. Using `last_warn_past`
        # (instead of exact modulo) guarantees a warning even if a pre-LLM
        # real-cycle check consumes several turns before this block runs.
        if soft_turn_limit and turns_available <= 0:
            turns_past_limit = 1 - turns_available
            if turns_past_limit - soft_limit_last_warn_past >= SOFT_TURN_LIMIT_WARNING_INTERVAL:
                over_msg = self._make_user_message(
                    budget_message('over_limit', 'turns', past=turns_past_limit, total=max_turns))
                self._append_and_log_to_llm(instance, over_msg, llm_messages)
                soft_limit_last_warn_past = turns_past_limit
        elif turns_available > 0:
            # A fresh budget (including an auto-skill reflection reset) gets its
            # own 5-turn overage cadence.
            soft_limit_last_warn_past = 0
        return final_turn_tools_disabled, soft_limit_last_warn_past

    def _run_llm_phase(self, instance: AgentInstance, llm_messages: List[Message],
                       response: List[Message]) -> Iterator[Tuple[_RunAction, List[Message]]]:
        """Drive the LLM call and streaming loop for one turn.

        Yields the same streaming/termination tuples as before and returns
        ``(action, turn_output)`` so the caller can apply main-loop control.
        """
        inst_name = instance.instance_name
        # ── Phase 3: LLM Call with Injection Points ────────────────
        # logger.debug(f"[LLM_CALL_START] Calling LLM for {inst_name}
        # with {len(llm_messages)} messages")
        turn_output = []
        partial_msgs = []  # Initialize to avoid undefined reference on early break
        stream_tick = 0  # Counter for periodic termination checks during streaming
        terminated_during_stream = False  # Track if we already yielded a termination result inside the loop

        gen = self._call_llm_with_injection(instance, llm_messages)
        try:
            for msg in gen:
                if msg is None:
                    # Yield current partial conversation state to
                    # trigger streaming broadcast in
                    # run_agent_thread_unified.
                    # We combine persisted history (response),
                    # committed turn messages (turn_output),
                    # and currently streaming partial messages
                    # (instance._streaming_responses)
                    # to provide a complete "current view" for activity
                    # banners and UI rendering.
                    with instance._compression_lock:
                        partial_msgs = list(instance._streaming_responses)

                    stream_tick += 1
                    if (result := self._check_stream_termination(stream_tick, inst_name, response, turn_output,
                                                                 partial_msgs)) is not None:
                        yield result
                        terminated_during_stream = True
                        break

                    yield (response + turn_output + partial_msgs, True)
                    continue
                # FIX BOOL_LEAK: Validate message type before appending
                # to prevent bool/list leak
                if isinstance(msg, (Message, dict)):
                    # Endpoint recovery: [RETRYING] messages are
                    # transient UI notifications only — don't add to
                    # conversation history
                    content = msg_field(msg, 'content', '')
                    is_retrying_msg = isinstance(content, str) and content.startswith('[RETRYING]')

                    stream_tick += 1
                    if (result := self._check_stream_termination(stream_tick, inst_name, response, turn_output,
                                                                 partial_msgs)) is not None:
                        yield result
                        terminated_during_stream = True
                        break

                    # Yield for UI visibility (even transient messages)
                    # Retry notifications show only the retry message;
                    # normal messages show with streaming state
                    if is_retrying_msg:
                        yield (response + turn_output + [msg], True)
                    else:
                        yield (response + turn_output + partial_msgs, True)

                    # Only append to turn_output if it's a real message
                    # (not transient retry notification)
                    if not is_retrying_msg:
                        turn_output.append(msg)
                else:
                    logger.warning(
                        f"[MSG_VALIDATION] Skipping non-Message in LLM response for {instance.instance_name}: type={type(msg).__name__}, value={str(msg)[:100]}"
                    )
        finally:
            gen.close()  # Ensure generator cleanup on early break (prevents resource leak)

        # Check generation change (old run superseded by newer one)
        # alongside stop
        if not terminated_during_stream:
            if self._is_terminal_stop(instance.instance_name):
                logger.debug('terminal stop - %s', instance.instance_name)
                yield response
                return _RunAction.BREAK_LOOP, turn_output
            elif self._is_suspended_by_compression(instance.instance_name):
                # Compression-halt is a suspension, not termination — wait cooperatively.
                logger.debug('suspended by compression, waiting - %s', instance.instance_name)
                if not self._wait_for_compression_to_clear(instance.instance_name):
                    yield response
                    return _RunAction.BREAK_LOOP, turn_output  # Terminal stop during wait
                yield response
                return _RunAction.CONTINUE_LOOP, turn_output  # Resumed (compression done)
        return _RunAction.PROCEED, turn_output

    def _run_preflight(self, instance: AgentInstance) -> None:
        """Prepare run state and generation before entering the guarded loop."""
        # Every run starts with a clean turn-consumed flag so the first budget
        # consumption of this run counts as exactly one user turn in telemetry.
        # Set BEFORE any early-exit path so a stale flag can never suppress it.
        instance._turn_consumed = False
        # Transition to RUNNING state (replaces is_active=True)
        with instance._state_lock:
            if instance.state == AgentState.IDLE:
                instance._transition(AgentState.RUNNING)
            else:
                # BUG_0359 (diagnostic): a boot-restored root that is not cleanly IDLE is
                # rejected here — log the state so the next restart distinguishes the
                # (a)/(b)/(c) candidates.
                logger.debug(
                    '[RUN_PREFLIGHT] %s rejected at IDLE→RUNNING entry guard: state=%s '
                    '(boot_kv_restore_pending=%s)',
                    instance.instance_name, instance.state.name,
                    getattr(instance, '_boot_kv_restore_pending', False))
                # Safety net: If we reach here, the L1 session_lock guard in
                # api_server.py
                # failed to prevent a race condition. Raise to surface the bug
                # instead of
                # silent return.
                raise RuntimeError(f"[BUG] {instance.instance_name} entered engine.run() in state "
                                   f"{instance.state.name} — should be IDLE. L1 race guard failed!")
        self._current_instance = instance  # Fix #2: set for token count cache lookups

        # Capture run generation to detect if a newer execution has superseded
        # this one.
        # When user clicks Stop then Resume, pool._run_generation is
        # incremented and
        # the old thread exits here instead of continuing with stale state.
        # NOTE: The shared ExecutionEngine's _my_generation can be overwritten
        # by sub-agents
        # via _create_and_run_agent(). However, pool.stopped provides
        # defense-in-depth,
        # so even if _my_generation is clobbered, the stop signal will still be
        # detected.
        self._my_generation = self.pool._run_generation

        # Task provenance for propose_skill's Tier-2 self-match (BUG_0123). Capture it at run
        # START: the last USER message here is the task this run is working on, while later
        # engine notices and the reflection prompt are also USER-role messages and would be
        # picked up if the trigger captured it lazily.
        instance._auto_skill_source_task = self._last_user_task_text(instance)

        # Clear truncation state at the start of each agent turn to prevent
        # stale markers
        clear_truncation_state()
        instance._loop_rollback_count = 0
        # Per-run loop-detection state: _current_turn restarts at 1 each run, so a
        # stale _fuzzy_warn_last_turn from the previous run would yield a negative
        # turn delta (silently throttling new-run warnings) and a stale
        # _fuzzy_escalation_armed could misfire escalation. Mirror the compression
        # cooldown reset in engine/llm_call.py::_pre_llm_checks.
        instance._fuzzy_warn_armed = True
        instance._fuzzy_escalation_armed = False
        instance._fuzzy_warn_last_turn = -10**9
        # Sticky slot plan change #7: a non-None _slot_release at run() entry means a
        # previous run leaked its permit without going through a release point. The
        # original implementation CLEARED it without releasing, which converted a
        # recoverable leak into a PERMANENT zombie holder (the SlotHolder stays in
        # pool._running, keyed by instance_name — only a release carrying the matching
        # acquisition_id can remove it, and that callback was just discarded).
        # Correct behavior: release it, then continue. The helper logs a loud
        # [SLOT_STALE_PERMIT] WARNING when it actually found one — reaching here is
        # always an upstream bug and must stay greppable.
        self._discard_stale_permit(instance, instance.instance_name,
                                   context='run() entry stale permit', action='drop-stale-guard')
        instance._compression_suspended_at = 0.0  # Reset per-run suspension marker (BUG-4/8 exit-finally)
        # BUG_0471 POLISH: _run_finalize READS _preserve_waiting_ancestor unconditionally, so the
        # run-start reset must ALSO be unconditional. A live ENABLE_STACK_SWAP ON->OFF toggle on a
        # persisted instance would otherwise leave a stale True and mis-finalize a later run to
        # SLEEPING. Setting it False is inert when swap is off (nothing ever sets it True then).
        instance._preserve_waiting_ancestor = False
        # The park primitives and the run-loop swap gate STAMP _park_state_before (the
        # pre-park state the capture records as the envelope state and every barrier trace
        # reads), but the capture-side READ is freeze-gated — so a live freeze ON->OFF
        # toggle would let a stale stamp from an earlier park feed a later capture. Reset
        # unconditionally, like the _preserve_waiting_ancestor reset above; inert when the
        # flag is off (nothing ever stamps it then, and the field already defaults to None).
        instance._park_state_before = None

    def _run_acquire_initial_slot(self, instance: AgentInstance) -> bool:
        """Check for a terminal stop and acquire the initial concurrency slot.

        Returns False when the run must exit immediately; the caller's finally
        still performs the normal IDLE/state cleanup.
        """
        if self._is_terminal_stop(instance.instance_name):
            return False  # Terminal stop — don't start work (exit finally → IDLE)

        self._acquire_slot_with_logging(instance, 'initial')

        # Exit if stopped after slot acquire — prevents stale slot reuse post-stop
        if self._is_terminal_stop(instance.instance_name):
            self._release_slot(instance, instance.instance_name, action='drop-exit')
            return False  # Terminal stop — release slot and exit (exit finally → IDLE)
        return True

    def _run_turn_setup(self, instance: AgentInstance):
        """Run ``_setup_turn`` plus the empty-conversation drain/re-entry safety net.

        Returns ``(messages, llm_messages, response)`` or ``(None, None, None)``
        for the documented early-exit path.
        """
        # ── Phase 1: Setup ─────────────────────────────────────────────
        # Telemetry: record turn start (non-blocking)
        if (tel := self._telemetry()) is not None:
            try:
                template = self.pool.get_template(instance.agent_class)
                model = getattr(getattr(template, 'llm', None), 'model', '') or ''
                cfg = getattr(getattr(template, 'llm', None), 'generate_cfg', None) or {}
                llm_cfg = getattr(getattr(template, 'llm', None), 'cfg', None) or {}
                api_base = llm_cfg.get('api_base', '') or llm_cfg.get('model_server', '') or ''
                sys_prompt = ''
                if template:
                    try:
                        m0_msgs = instance.conversation[:1]
                        for m in m0_msgs:
                            c = msg_field(m, 'content', '')
                            if isinstance(c, str):
                                sys_prompt = c
                                break
                    except Exception:
                        pass
                tools_list = None
                if template and hasattr(template, 'function_map'):
                    tools_list = sorted(template.function_map.keys())
                fp = tel.fingerprint_config(
                    model=model,
                    generate_cfg=cfg,
                    system_prompt=sys_prompt,
                    tools=tools_list,
                    api_base=api_base,
                )
                desc = tel.describe_config(model=model, generate_cfg=cfg, tools=tools_list, api_base=api_base)
                tel.record_turn_start(instance.instance_name,
                                      config_fingerprint=fp,
                                      config_description=desc,
                                      agent_class=instance.agent_class)
            except Exception:
                pass

        messages, llm_messages, response = self._setup_turn(instance)
        # _setup_turn's documented contract (see its docstring) is to return
        # (None, None, None) on the empty-conversation early exit, so guard the
        # debug log against None — calling len() here crashed the early-exit path.
        logger.debug(
            f"[TURN_DONE] Got messages={len(messages) if messages is not None else 'None'}, "
            f"llm_messages={len(llm_messages) if llm_messages is not None else 'None'}"
        )
        if not messages:
            # Safety: drain any queued user messages before exiting, so
            # they aren't lost.
            # Safe to append directly: on the re-entry path below we
            # re-run _setup_turn, which rebuilds from instance.conversation
            # under the compression lock and therefore sees these; on the
            # true early-exit path the turn is abandoned and the cached
            # lists are never used again.
            # This prevents reintroducing the silent cache rebuild bug from
            # Fix 1.
            inst_name = instance.instance_name
            queued = self.pool.drain_queue(inst_name)
            drained_count = 0
            for item in queued:
                msg = self._make_user_message(item)
                # Handle both string and list (multimodal) content types
                if isinstance(msg.content, list):
                    if not msg.content:
                        continue
                elif not msg.content.strip():
                    continue
                try:
                    self._append_and_log(instance, msg)
                    drained_count += 1
                except Exception as e:
                    logger.error(f"Failed to append queued message for {inst_name}: {e}")

            # ── Tail sync check after early-exit logging (design doc §5.2
            # — D1 fix) ──
            if queued and getattr(self.pool.settings, 'tail_sync_check_enabled', True):
                try:
                    from agent_cascade.logger.tail_sync_check import check_and_log as _check_tail
                    with instance._compression_lock:
                        conv = instance.conversation
                    log_inst = self.pool.get_logger(inst_name, instance.agent_class)
                    _check_tail(inst_name, conv, log_inst.log_path, context='early_exit')
                except Exception:
                    pass  # Non-critical check

            # ── Empty-conversation re-entry (defense-in-depth) ────────────
            # If we drained real user messages into an empty conversation,
            # re-run _setup_turn so the LLM actually sees them this turn.
            # Without this, the early exit consumed the message and returned
            # without any LLM call — the user had to send a second message.
            # Upstream cause: run_agent_unified.py does not seed a system
            # message when none is available, so the conversation can be
            # empty on the first turn. Do not remove this as redundant —
            # it is the safety net for any empty-conversation early exit.
            if drained_count > 0:
                logger.info(
                    '[EARLY_EXIT_REENTRY] %s: drained %d msg(s) into empty conversation, re-entering turn',
                    inst_name, drained_count,
                )
                messages, llm_messages, response = self._setup_turn(instance)

            if not messages:
                # No re-entry (or re-entry still empty) — original early exit.
                logger.debug('early exit - %s (_setup_turn returned empty)', inst_name)
                # Turn-end telemetry is handled by the run() finally (BUG_0127),
                # so every exit path is covered exactly once.
                return None, None, None
        return messages, llm_messages, response

    def _run_turn_limit_notice(self, instance: AgentInstance, response: List[Message], turns_available: int,
                               max_turns: int, initial_turns_available: int, soft_turn_limit: bool,
                               soft_limit_absolute_cap: int) -> None:
        """Append the turn-limit notice after a normal loop exit."""
        inst_name = instance.instance_name
        # ── Cleanup: Turn limit reached ────────────────────────────────
        # Muted for single-turn runs: their single turn IS the complete task,
        # so there is no "incomplete" state — the notice would be pure noise.
        # BUG_0140: use the run-start turn count (max_turns may have been
        # extended mid-run by auto-skill reflection).
        # BUG_0141: in soft mode there is no max_turns hard stop, so this notice
        # is only correct when the absolute safety ceiling stopped the run.
        soft_limit_hard_stop = (
            soft_turn_limit and turns_available <= 0
            and (max_turns - turns_available) >= soft_limit_absolute_cap)
        if soft_limit_hard_stop:
            logger.warning('[SOFT_TURN_LIMIT] %s hit the absolute safety cap (%d turns)',
                           inst_name, soft_limit_absolute_cap)
        if turns_available <= 0 and ((not soft_turn_limit and initial_turns_available > 1)
                                     or soft_limit_hard_stop):
            # Inject turn limit notice into the LAST assistant message
            # content
            # instead of appending a new message. This ensures
            # extract_instance_output()
            # (which reads messages[-1]) returns the agent's actual output
            # with the warning.
            turn_notice = budget_limit_notice(
                'tokens' if getattr(instance, '_token_budget', 0) > 0 else 'turns')
            notice_appended = False
            if instance.conversation:
                # Find the last assistant message with text content and
                # append the notice
                for msg in reversed(instance.conversation):
                    msg_role = msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '')
                    if msg_role != ASSISTANT:
                        continue
                    # Try to append to text content
                    if isinstance(msg, dict):
                        content = msg.get('content', '')
                        if isinstance(content, list):
                            for item in content:
                                if isinstance(item, dict) and item.get('type') == 'text':
                                    item['text'] = item['text'] + turn_notice
                                    notice_appended = True
                                    break
                        elif isinstance(content, str):
                            msg['content'] = content + turn_notice
                            notice_appended = True
                    else:
                        content = getattr(msg, 'content', '')
                        if isinstance(content, list):
                            for item in content:
                                if isinstance(item, dict) and item.get('type') == 'text':
                                    item['text'] = item['text'] + turn_notice
                                    notice_appended = True
                                    break
                        elif isinstance(content, str):
                            msg.content = content + turn_notice
                            notice_appended = True
                    if notice_appended:
                        break
                # Fallback: if no assistant message with text found, append
                # a new one
                if not notice_appended:
                    msg = Message(role=ASSISTANT, content=turn_notice)
                    self._append_and_log(instance, msg)
            # Also append to response so UI streams the notice
            response_msg = Message(role=ASSISTANT, content=turn_notice)
            response.append(response_msg)

    def _run_finalize(self, instance: AgentInstance, early_exit: bool) -> None:
        """Run the ``run()`` finally cleanup: telemetry, queue/slot, sync, and state."""
        # C4 fix: Always clean up — transition to IDLE regardless of how we
        # exit

        # ── Telemetry: close the turn exactly once, on every exit path ──────
        # normal completion, unhandled exception, AgentTerminatedError and
        # GeneratorExit (consumer abandoned the generator). Config/agent-class
        # attribution of every LLM/tool event created during the turn depends
        # on this pop, so skipping it makes the whole final turn invisible in
        # both tables, not just its duration (BUG_0127). record_turn_end is
        # idempotent (it pops), and is a no-op when run() exited via the two
        # pre-start terminal-stop returns above.
        if (tel := self._telemetry()) is not None:
            try:
                tel.record_turn_end(instance.instance_name)
            except Exception:
                pass

        # R6 (locked): restore the pre-trigger turn budget so a triggered run's
        # extended max_turns does NOT leak into this instance's NEXT run. The
        # snapshot is taken at trigger time (see _try_auto_skill_extension block);
        # when no trigger fired the attribute is absent and nothing happens.
        if getattr(instance, '_auto_skill_orig_max_turns', None) is not None:
            instance.max_turns = instance._auto_skill_orig_max_turns

        # BUG_0416 Lever 2 (B1, default OFF): flush any tool warnings (memory hints) that
        # were queued this run but never drained into a tool result — the dominant delivery
        # loss (a text-only final turn has no drain opportunity). Surfaced as a SYSTEM-role
        # note on the persistent conversation so the NEXT run's model call sees it (R1).
        # Gated OFF by default → method never called → byte-identical to today. Placed here
        # (run()'s finally) so it runs on every exit path and never races an in-flight turn.
        if _ac_settings.MEMORY_HINT_SURFACE_ON_TEXT_TURN:
            handler = getattr(self, 'compression_handler', None)
            if handler is not None:
                try:
                    handler._drain_tool_warnings_into_system_note(instance)
                except Exception as e:  # noqa: BLE001 — best-effort flush, never break finalize
                    logger.debug('[MEMORY_HINT] finalize system-note flush failed for %s: %s',
                                 getattr(instance, 'instance_name', '?'), e)

        inst_name = instance.instance_name
        suspended_this_run = getattr(instance, '_compression_suspended_at', 0.0) > 0.0
        terminated = self._is_terminal_stop(inst_name)
        # TG-STREAM F3/D3: a terminal stop skips Phase 5 entirely, so the
        # final-answer push never fires — if the first-output push already went out but no
        # final one did, say so explicitly (the user got an early update, not the answer).
        if terminated and getattr(instance, '_tg_first_pushed', False) \
                and getattr(instance, '_tg_final_pushed_phase', None) is None:
            logger.info('[TG-PUSH] run stopped before final push for %s (first-output push sent, '
                        'final answer not delivered)', inst_name)
        outstanding = self.pool.has_pending(inst_name) or self.pool.has_messages(inst_name)

        # BUG-8 FIX: preserve wakeups ONLY when a suspension-driven exit left real
        # work behind. Normal completions and terminal stops behave exactly as before.
        # BUG_0471 Fix A: a swap-interrupted ancestor (Change 2 clean-exit set the marker)
        # has real work behind it — its open call_agent — even though nothing is queued, so
        # it must preserve to SLEEPING (waiting), NOT collapse to IDLE. The marker is set
        # only under ENABLE_STACK_SWAP at the swap gate, so the left term is False on every
        # existing path → inert flag-off and for any run without a swap break.
        preserve = getattr(instance, '_preserve_waiting_ancestor', False) or (
            suspended_this_run and not terminated and outstanding)

        # Early-exit (empty conversation) runs already drained the message queue
        # in their safety drain — draining again here would silently discard any
        # user message enqueued between the two drains (e.g. the first message of
        # a session after server restart). Skip the exit-finally cleanup entirely
        # for those runs: clear_pending is also unnecessary since no LLM call ran.
        if early_exit:
            logger.debug('early-exit drain already handled — skipping exit-finally queue drain for %s', inst_name)

        elif not preserve:
            if hasattr(self.pool, '_async_registry'):
                try:
                    self.pool._async_registry.clear_pending(instance.instance_name)
                except Exception:
                    pass  # Non-critical cleanup
            # Drain the user-message queue only when the run ended for a TERMINAL reason
            # (Stop / dismissal / superseded run): those queued messages are stale by intent
            # and must not start a new run. On a NORMAL completion a queued message is not
            # stale — it simply arrived after the last turn's drain point — so it must stay
            # queued for the caller's follow-up run (api_server._retrigger_stranded_message).
            # Draining it here silently lost the user's message and left the AFK idle nudge
            # blocked forever on has_messages (BUG_0434).
            if terminated and hasattr(self.pool, 'drain_queue'):
                try:
                    self.pool.drain_queue(instance.instance_name)
                except Exception:
                    pass  # Non-critical cleanup

        # FIX Critical
        with instance._compression_lock:
            if instance._continue_saved_msg is not None:
                logger.debug(
                    f"[CONTINUE_FIX] Continue saved message not merged (merge path skipped) for {instance.instance_name}. "
                    f"Content is in conversation; this is expected on early exit.")
                instance._continue_saved_msg = None

        # Release concurrency slot on exit if still held (using helper
        # method FIX Mi3). Structured drop-exit event (change #10c).
        #
        # BUG_0344 (Fix B1): an abandoned run (its generator closed by a caller timeout /
        # GeneratorExit) can reach here while its LLM stream's daemon reader is STILL parked
        # reading the endpoint. Releasing now frees the shared sequential endpoint slot while
        # that orphan reader still reads it, letting a FRESH compressor re-hit the endpoint
        # (the overlapping-retry hazard). ``_llm_call_active`` is the WRONG signal here: on the
        # reported first-token-stall path Fix A's lowered total guard raises StreamStalledError,
        # which llm_call's retry handler catches and stamps 'end' — clearing the flag BEFORE
        # this finally runs. So we defer on the authoritative reader-completion Event instead.
        # Defer the release to a bounded background thread that waits on that Event, so the
        # endpoint stays BUSY (permit + ``_instance_held_endpoint`` held) until the orphan
        # reader truly ends (releases in ms) and the endpoint recovers (flag cleared). Inert
        # for a normally quiesced exit (Event set or absent) and for a terminal/terminated run.
        _reader_done = current_stream_reader_done()
        if self._should_defer_drop_exit(terminated, _reader_done):
            self._defer_drop_exit_release(instance, inst_name, _reader_done)
        else:
            self._release_slot(instance, instance.instance_name, action='drop-exit')

        # FIX LogAppendFixer: Final sync to ensure all messages in
        # conversation are logged
        # This catches any injected messages that weren't followed by an
        # LLM call triggering _process_response() sync
        try:
            inst_name = instance.instance_name
            agent_class = instance.agent_class
            log_inst = self.pool.get_logger(inst_name, agent_class)

            already_logged_count = len(log_inst.data.get('history', []))
            with instance._compression_lock:
                conv_len = len(instance.conversation)

            # Only sync if there's a mismatch (defensive check to avoid
            # redundant logging)
            if already_logged_count < conv_len:
                logger.debug(
                    f"[FINAL_SYNC] {inst_name}: Catching up {conv_len - already_logged_count} unlogged messages "
                    f"(logged={already_logged_count}, conversation={conv_len})")
                with instance._compression_lock:
                    conv = list(instance.conversation)
                    # Catch-all: messages are already in conversation; only
                    # JSONL needs catching up.
                    for msg in conv[already_logged_count:]:
                        if isinstance(msg, Message) or (isinstance(msg, dict) and 'role' in msg):
                            log_inst.log_message(msg)

                    # ── Tail sync check after final sync (design doc §5.2
                    # — D1 fix) ──
                    if getattr(self.pool.settings, 'tail_sync_check_enabled', True):
                        from agent_cascade.logger.tail_sync_check import check_and_log as _check_tail
                        _check_tail(inst_name, conv, log_inst.log_path, context='final_sync')
        except Exception as e:
            logger.debug(
                f"Final sync to JSONL failed for {getattr(instance, 'instance_name', 'unknown')} (non-critical): {e}"
            )

        # Session autosave: the log is complete, and a save is a manifest — safe to take
        # even if siblings are still running.
        try:
            from agent_cascade.snapshot import maybe_autosave_on_task_end
            maybe_autosave_on_task_end(self.pool, inst_name)
        except Exception:  # autosave must never fail a run
            pass

        self._finalize_state_transition(instance, preserve)

    @staticmethod
    def _should_defer_drop_exit(terminated: bool, reader_done: Optional[threading.Event]) -> bool:
        """BUG_0344 (Fix B1): should this run's drop-exit slot release be deferred?

        True ONLY when the run was abandoned while its LLM stream's daemon reader was still
        reading the endpoint — i.e. ``reader_done`` (the reader-completion Event published by
        :func:`agent_cascade.utils.streaming.watch_stream`) is present and not yet set. This
        is the authoritative orphan-alive signal: ``_llm_call_active`` is NOT used here,
        because Fix A raises ``StreamStalledError`` on the reported first-token-stall path
        and llm_call's retry handler stamps 'end' (clearing the flag) BEFORE this finally
        runs — so the flag is the wrong signal and would let the deferral never fire. A
        terminal/terminated run is excluded (termination's slot-freeing is owned by the stop
        path). Inert (False) for a normally quiesced exit (Event set or absent) and for any
        run that never opened a stream (``current_stream_reader_done()`` is None), so no
        already-working reuse path is diverted.
        """
        if terminated:
            return False
        return stream_reader_in_flight(reader_done)

    def _defer_drop_exit_release(self, instance: AgentInstance, inst_name: str,
                                 reader_done: threading.Event) -> None:
        """BUG_0344 (Fix B1): defer a drop-exit slot release until the orphan reader ends.

        Called from :meth:`_run_finalize` when the run was abandoned while its LLM stream's
        daemon reader was still reading the endpoint (``reader_done`` unset, not a terminal
        stop). The reader-completion Event is attached to the instance as the single source
        of truth for the cross-thread reuse gate (Gate 4 / Gate 5 in ``system_agent`` skip
        reclaim / reuse while it is unset), and a bounded daemon performs the release once
        that Event is set:

        - When the reader finishes (the normal first-token-stall path, ~budget + transport),
          the release fires within milliseconds of it ending — not after a fixed wedge.
        - A hard cap (``HTTP_READ_TIMEOUT`` + margin, the real upper bound on how long a
          parked read can live) bounds the endpoint-BUSY window so a truly stuck reader
          cannot wedge the endpoint for the process lifetime; on cap the Event is force-set
          so the reuse gate recovers.

        Release-once is guaranteed by ``release_slot_permit``'s atomic capture-nullify-release
        (idempotent, returns False when nothing is held), so this needs NO ``_slot_release``
        pre-check — polling first is exactly the TOCTOU :meth:`_discard_stale_permit` forbids.
        ``_llm_call_active`` is cleared immediately before the release so the warm instance
        is not permanently poisoned against reuse; clearing while the permit is still held
        cannot race with a live run (the instance is not reusable until the permit frees).
        """
        # Cross-thread single source of truth: the reuse gate reads this same Event.
        # NOTE (single-stream assumption): ``current_stream_reader_done()`` tracks only the
        # most recent stream's reader-Done Event per thread. Correct for the reported
        # single-call compressor path (one LLM stream per abandoned run); a run interleaving
        # several concurrent streams would defer on the last one only.
        instance._stream_reader_done = reader_done

        def _release_later() -> None:
            cap = _ac_settings.HTTP_READ_TIMEOUT + 5.0
            logger.info(
                '[SLOTPOOL] %s: deferring drop-exit slot release (LLM reader still in flight '
                'at run exit); waiting on reader-completion, bounded by %.0fs before forced release',
                inst_name, cap)
            # stdlib primitive: wait blocks until the Event is set or cap elapses; returns
            # False ONLY on timeout (the reader never unwound past the idle-read backstop).
            if not reader_done.wait(cap):
                # Reader never unwound (transport wedged past the idle-read backstop). Force
                # the completion signal so the endpoint and the warm instance recover.
                logger.warning(
                    '[SLOTPOOL] %s: LLM reader still in flight after %.0fs cap; forcing '
                    'completion + release', inst_name, cap)
                reader_done.set()
            instance._llm_call_active = False
            self._release_slot(instance, inst_name, action='drop-exit-deferred')
            # Permit is now free: clear the cross-thread signal so a later run (or a stale
            # reuse probe) cannot read the completed reader Event as 'still in flight'.
            instance._stream_reader_done = None

        threading.Thread(target=_release_later,
                         name=f'slot-deferred-release-{inst_name}',
                         daemon=True).start()

    def _finalize_state_transition(self, instance, preserve: bool) -> None:
        """Move the instance to IDLE/SLEEPING at the end of a run (shared-state tail of _run_finalize).

        BUG_0308 (fix B) generation gate: a DMS-wedged root's engine thread can be left abandoned
        while parked inside a blocking tool (``terminate_instance`` abandons it un-joined — BUG_0244)
        and reach run finalization only AFTER the instance was terminated and re-armed by a FRESH run.
        That fresh run bumped ``pool._run_generation`` (run_agent_unified.py bumps it before a fresh
        run reaches re-arm — "signal old threads they've been superseded... exit when it changes") and
        now OWNS the instance. If this thread's generation no longer matches the pool's, writing
        IDLE/SLEEPING here would clobber the live run's RUNNING state and let a later message start a
        genuinely concurrent run through the ``_run_preflight`` L1 guard. A superseded thread must never
        mutate shared run state — exactly the contract ``_is_terminal_stop`` already enforces for the run
        body. Inert otherwise: a fresh ExecutionEngine is built per invocation (runner.py) so a live
        run's generation always matches. Terminate does not bump generation, so an abandoned terminated
        thread's own finalize stays gen-match; and the Stop handler force-transitions active instances to
        IDLE BEFORE bumping generation, so on the Stop path the instance is already IDLE and the
        transition is a no-op in both old and new code. Byte-identical for normal, terminated, and Stop
        runs.
        """
        # BUG_0359: a transient advisor run is exempt from the generation-supersede gate —
        # an unrelated real run bumping pool._run_generation must not silently abort a
        # background read-only advisor. Normal (non-advisor) runs keep the gate: on a gen
        # mismatch they leave shared state to the live run.
        advisor_run = getattr(self, '_is_advisor_run', False)
        if not advisor_run and self._my_generation != self.pool._run_generation:
            logger.debug('EXIT - %s: superseded (gen %s != %s); leaving shared state to the live run',
                         instance.instance_name, self._my_generation, self.pool._run_generation)
            return
        with instance._state_lock:
            current_state = instance.state
            if current_state in (AgentState.RUNNING, AgentState.SLEEPING, AgentState.COMPLETING):
                # Mark activity at task completion so idle timer starts
                # from when agent becomes idle, not from creation
                self.pool._mark_activity(instance.instance_name)
                # BUG-4 FIX: exiting with preserved outstanding work → SLEEPING
                # (idle-checker protected; agents wake from queued messages in
                # either state). Everything else → IDLE as before.
                target = AgentState.SLEEPING if preserve else AgentState.IDLE
                instance._transition(target)
                if preserve:
                    instance.sleeping_since = time.monotonic()
                logger.debug('EXIT - %s %s→%s%s', instance.instance_name, current_state.name, target.name,
                             ' [suspension-preserved]' if preserve else '')

    def _is_terminal_stop(self, inst_name: str) -> bool:
        """Check if this instance has a TERMINAL stop condition (cannot resume).

        Returns True only for conditions that mean execution must end permanently:
        - Global pool stop (user clicked Stop)
        - Generation mismatch (superseded by newer run)
        - Instance terminated

        Does NOT return True for compression-halt or manual halt — those are suspendable.
        """
        global_stop = self.pool.stopped
        # BUG_0359: relax the generation-mismatch term for transient advisor runs — an
        # unrelated real run's gen bump must not terminate a background read-only advisor.
        # global_stop and inst_terminated stay intact for everyone (advisors included).
        advisor_run = getattr(self, '_is_advisor_run', False)
        gen_mismatch = (not advisor_run) and (self._my_generation != self.pool._run_generation)
        inst_terminated = self.pool.is_instance_terminated(inst_name)
        result = global_stop or gen_mismatch or inst_terminated
        return result

    def _is_suspended_by_compression(self, inst_name: str) -> bool:
        """Check if this instance is suspended by a compression halt.

        Returns True only when the instance is tracked in ``pool._compression_halted`` —
        i.e. it was halted via the pool's public ``halt_all_instances()`` (manual /
        programmatic callers and tests). Forced compression itself no longer halts any
        sibling (t151b: the Compressor is a pure FIFO citizen bounded by QUEUE_WAIT_TIMEOUT),
        so this set is now populated only by explicit halt_all_instances() calls. These
        agents should wait cooperatively and resume automatically when
        resume_all_instances() clears the flag.
        """
        return inst_name in self.pool._compression_halted

    def _wait_for_compression_to_clear(self, inst_name: str) -> bool:
        """Wait cooperatively while suspended by compression-halt.

        Compression-halt is a suspension, not termination — agents resume
        automatically once forced compression completes and clears the flag.

        BUG-1 FIX: yields the endpoint slot before blocking so other agents
        (including the Compressor required to clear this halt) can acquire it,
        then re-acquires via the standard bounded-FIFO path after resume.
        Without this, a slot-holding agent frozen mid-run starves the whole
        conc=0 pool for up to QUEUE_WAIT_TIMEOUT (circular-wait deadlock).

        Returns:
            True if compression cleared (agent should continue normally).
            False if a terminal stop occurred during wait (agent must exit).
        """
        instance = self.pool.get_instance(inst_name)

        # ── BUG-1 FIX: yield the slot before blocking on the halt flag ──────
        # Save KV state BEFORE release (matches sleep-transition ordering) so
        # our context survives while other agents share the conc=0 pool.
        if instance is not None:
            from agent_cascade.state_ops import save_instance_state
            with instance._state_lock:
                instance._compression_suspended_at = time.monotonic()  # BUG-4/8 marker
                save_instance_state(instance)
            self._release_slot(instance, inst_name, 'compression_halt', action='drop-handoff')

        try:
            # Wake on the per-instance resume Event instead of blind-polling. resume_
            # instances_by_names sets this Event the instant it drops the name from
            # _compression_halted, so a parked turn loop leaves at once rather than waiting
            # out a poll tick — a slow poll risks a generation-mismatch terminal stop and can
            # strand the stream (live repro). _COMPRESSION_WAIT_TIMEOUT stays as a bounded
            # backstop: a stream whose Event is never signalled still re-checks the halt flag
            # instead of blocking forever. Names halted WITHOUT an Event (halt_all_instances)
            # get None here and fall through to the sleep tick — unchanged behavior. (The old
            # pool.wait_if_paused() waited on the GLOBAL _paused event, which returns instantly
            # under a per-instance halt → a 100%-CPU hot loop; hence the per-instance signal.)
            while self._is_suspended_by_compression(inst_name):
                if self._is_terminal_stop(inst_name):
                    return False  # Terminal stop — cannot resume; slot stays released (exit finally re-releases idempotently)
                wake = getattr(self.pool, '_compression_wake_events', {}).get(inst_name)
                if wake is not None:
                    wake.wait(_COMPRESSION_WAIT_TIMEOUT)
                else:
                    time.sleep(_COMPRESSION_WAIT_TIMEOUT)
        finally:
            if not self._is_terminal_stop(inst_name):
                # Same re-acquire idiom as the tool_dispatcher sync-child path:
                # reacquire_for handles no-slot endpoints, bounded FIFO wait, and
                # (since the sticky-slot change) re-raises on hard scheduler failure.
                # Restore KV ONLY AFTER successful re-acquisition to avoid evicting
                # another agent's model.
                #
                # SANCTIONED EXCEPTION to the "no ungated state" rule (documented):
                # this is the ONLY place in the codebase where a slotless state is
                # tolerated. It's a system path — if re-acquisition fails here (hard
                # scheduler failure raised, OR reacquire_for returning False for a
                # missing router), a stuck compression-resume is worse than a degraded
                # one, so we swallow it and let compression resume WITHOUT re-acquiring
                # its slot. Every other reacquire_for caller lets the exception propagate.
                try:
                    ok = self.reacquire_for(instance, inst_name, context='after_compression_resume')
                except Exception as e:
                    logger.error(
                        f"[SLOT_REACQUIRE_DEGRADED] compression-resume for '{inst_name}' "
                        f"failed to re-acquire its slot (pool={getattr(instance, '_slot_key', None) if instance else 'unknown'}); "
                        f"continuing WITHOUT a re-acquired slot (sanctioned degrade): {e}",
                        exc_info=True,
                    )
                    ok = False
                if ok and instance is not None:
                    # Gate on ACTUAL slot ownership (ok=True also covers the no-slot /
                    # unlimited case where _slot_release is None), and target the held
                    # endpoint — never the stale _last_endpoint_config (eviction safety,
                    # same rationale as the _setup_turn gate).
                    if instance._slot_release is not None:
                        self._restore_held_slot_state(instance, inst_name)
        return True  # Compression cleared — safe to continue

    def _check_stop_conditions(self, instance: AgentInstance) -> bool:
        """Check if we should skip the LLM call due to stop conditions.

        Only returns True for terminal stops — compression-halt agents should
        wait and retry rather than skipping the LLM call permanently.

        Extracted from _pre_llm_checks() - Phase 3.8

        Args:
            instance: Current agent instance

        Returns:
            True if any stop condition met (skip LLM call), False otherwise.
        """
        inst_name = instance.instance_name
        return self._is_terminal_stop(inst_name)

    def _is_stopped(self, inst_name: str) -> bool:
        """Check if execution should stop for this instance.

        Legacy name kept for backward compatibility at call sites that only need
        a boolean 'should I stop now'. Returns True for terminal stops OR any halt.

        IMPORTANT: Callers that break/return on this check must distinguish between
        terminal stops (break permanently) and compression-halt (wait then resume).
        Use _is_terminal_stop() and _is_suspended_by_compression() directly at those sites.

        Note: Does NOT include pause — pause is handled separately via cooperative
        wait loops (e.g. `while self.pool.is_paused(): time.sleep(0.1)`).
        Pause should not interrupt execution; it should just wait and resume.

        Args:
            inst_name: Instance name to check halt/termination status

        Returns:
            True if any stop condition met, False otherwise.
        """
        return (self._is_terminal_stop(inst_name) or inst_name in self.pool._halted_instances)

    def _check_stream_termination(self, stream_tick: int, inst_name: str, response: List[Message],
                                  turn_output: List[Message],
                                  partial_msgs: List[Message]) -> Optional[Tuple[List[Message], bool]]:
        """Check for termination every N ticks during LLM streaming.

        Shared helper to avoid duplicating the 20-tick check pattern across multiple
        yield paths in the streaming loop. Returns (messages, is_streaming) tuple
        ready to yield, or signals a break via returning early.

        Args:
            stream_tick: Current tick counter (incremented each loop iteration)
            inst_name: Instance name for stop checks and logging
            response: Accumulated persistent response messages
            turn_output: Messages accumulated this turn (not yet committed to response)
            partial_msgs: Currently streaming partial responses

        Returns:
            Tuple of (messages_list, is_streaming_bool) ready to yield.
            Returns (response + turn_output + partial_msgs, False) if stop detected.
            Returns None if no stop detected (caller should continue normally).
        """
        if stream_tick % 20 == 0:
            stopped = self._is_terminal_stop(inst_name)
            if stopped:
                logger.debug('[TERMINATE] Stopped mid-stream after %d ticks - %s', stream_tick, inst_name)
                return (response + turn_output + partial_msgs, False)
        return None

    def _inject_async_messages(self, instance: AgentInstance, messages: List[Message], llm_messages: List[Message],
                               response: List[Message]) -> bool:
        """Drain and inject user messages and async results that arrived during LLM call.

        Extracted from _pre_llm_checks() - Phase 3.8

        Also invalidates LLM preprocessing cache after queue injection for fresh processing.

        Args:
            instance: Current agent instance
            messages, llm_messages, response: Working message sets

        Returns:
            True if any messages were injected (need to re-process), False otherwise.
        """
        inst_name = instance.instance_name

        # Drain user messages from queue (includes async results — single queue now)
        if self._drain_and_inject(
                instance,
                inst_name,
                messages,
                llm_messages,
                response,
        ):
            # Invalidate LLM preprocessing cache after queue injection for fresh processing
            self._clear_llm_preprocess_cache(instance, inst_name)
            return True

        return False

    def _handle_inner_loop_detection(self, instance: AgentInstance, e: Exception, retry_count: int,
                                     loop_retry_count: int, _max_attempts: int) -> None:
        """Handle inner-loop detection (CharacterRunDetected/MaxTokenExceeded).

        Advances endpoint cursor when appropriate and checks loop budget exhaustion.
        Counters are NOT incremented here — they were already incremented by
        _abort_stream before the exception was raised.

        Dual counter semantics:
        - retry_count: shared budget counter for all retries (general + inner-loop)
        - loop_retry_count: tracks inner-loop-specific retries for observability
        Both draw from the same _max_attempts budget pool.

        Args:
            instance: Agent instance making the call
            e: The CharacterRunDetected or MaxTokenExceeded exception
            retry_count: Current shared retry counter (already incremented by _abort_stream)
            loop_retry_count: Current inner-loop-specific counter (already incremented by _abort_stream)
            _max_attempts: Maximum retry attempts from pool settings

        Raises:
            CharacterRunDetected: if retry budget exhausted (defense-in-depth check)
        """
        inst_name = instance.instance_name

        # Record inner-loop detection in telemetry (non-blocking — must never break the LLM call path).
        _det_reason = getattr(e, 'detection_reason', str(e)) or str(e)
        if (tel := self._telemetry()) is not None:
            try:
                tel.record_loop_detected(inst_name,
                                         reason=_det_reason,
                                         auto_rolled_back=False,
                                         pop_count=0,
                                         loop_type='inner')
            except Exception:
                pass

        # Check dedicated loop retry budget — fail fast if exhausted (_max_attempts from pool.settings.retry_max_attempts)
        # Note: generator already checks this before raising, so this is defense-in-depth.
        # Raising here matches original inline behavior for this edge case.
        if isinstance(e, CharacterRunDetected) and loop_retry_count >= _max_attempts:
            last_reason = getattr(e, 'detection_reason', str(e))
            raise CharacterRunDetected(
                f"inner_loop_exhausted: retried {_max_attempts} times, "
                f"giving up — last reason: {last_reason}",
                detection_reason=last_reason,
            )

        # Advance endpoint cursor only on character-run or max-token
        # detection so the next retry starts from a different endpoint
        # in the chain. Other detection types (sentence, ngram, block,
        # entropy, max-chars) should retry the same endpoint — they are
        # weaker signals. This is the "kick to next endpoint" mechanism
        # — without this, retries would try the same (failing) endpoint
        # again because call_with_fallback builds a fresh chain each time.
        _reason = getattr(e, 'detection_reason', '')
        if isinstance(e, (MaxTokenExceeded, ContextWindowExceeded)) or _reason.startswith('character run'):
            _agent_type = getattr(instance, 'agent_class', '') or 'generalist'
            _router = self.pool.api_router
            _from_ep = _inner_loop_endpoint_head(_router, _agent_type, inst_name)  # BEFORE rotation
            new_pos = _router.advance_instance_endpoint(inst_name)
            logger.warning(f"[INNER_LOOP] Endpoint cursor advanced for '{inst_name}' "
                           f"to position {new_pos} (detection: {_reason}). "
                           f"Next retry will use a different endpoint.")
            _to_ep = _inner_loop_endpoint_head(_router, _agent_type, inst_name)  # AFTER rotation
            # Surface the switch to the agent (never raises; no router lock held here). Reuses
            # the telemetry reason (detection_reason or str(e)) so the notice is meaningful even
            # when e carries no detection_reason (e.g. a bare MaxTokenExceeded).
            _notify_inner_loop_endpoint_switch(self.pool, instance, _from_ep, _to_ep, _det_reason)
        else:
            logger.info(f"[INNER_LOOP] Detection triggered for '{inst_name}' "
                        f"(reason: {_reason}), but not strong enough to advance cursor. "
                        f"Retrying same endpoint.")

    def _record_telemetry_event(self, inst_name: str, event_type: str, **kwargs) -> None:
        """Record telemetry event for LLM call lifecycle.

        Lightweight wrapper to reduce inline noise in retry logic.
        Failures are silently swallowed — telemetry must never break LLM calls.

        Also stamps the instance's LLM-activity fields ('start'/'end') that the
        FIFO head-stall alarm reads (plan §3.2 write site A). The per-chunk stamp
        (write site B) lives in the streaming watchdog block, where the timestamp
        is already being taken.

        Args:
            inst_name: Agent instance name
            event_type: One of 'start', 'end', 'first_token'
            **kwargs: Event-specific data (input_tokens_est, output_tokens_est, model)
        """
        try:
            if tel := self._telemetry():
                if event_type == 'start':
                    tel.record_llm_call_start(inst_name, **kwargs)
                elif event_type == 'end':
                    last_output = kwargs.pop('last_output', None)
                    tel.record_llm_call_end(inst_name,
                                            output_tokens_est=kwargs.get('output_tokens_est', 0),
                                            last_output=last_output)
                elif event_type == 'first_token':
                    tel.record_llm_first_token(inst_name, **kwargs)
        except Exception:
            pass
        # LLM-activity stamp (plan §3.2): covers prefill (start) and completion
        # (end) for every retry attempt — the same boundaries telemetry uses.
        # Best-effort: test doubles may use a pool stub without get_instance, so
        # guard it exactly like the telemetry block above (must never break the call).
        if event_type in ('start', 'end'):
            try:
                inst = self.pool.get_instance(inst_name)
            except Exception:
                # Diagnostic path — must never break LLM calls (same principle as the
                # telemetry block above); test doubles may stub the pool without it.
                inst = None
            if inst is not None:
                self._stamp_llm_activity(inst, event_type)

    def _update_progress_signal(self, instance: AgentInstance, response: List[Message]) -> None:
        """BUG_0510 Phase 0: consecutive low-novelty (stuck-proxy) turn counter.

        Pure read-only aggregation of data the loop already produces — no LLM
        call, no control-flow change. A turn is *low-novelty* when it repeats
        the previous tool turn's fingerprint verbatim, or (no tool call) is
        reasoning-only (thinking, no real content). The streak resets on any
        high-novelty turn; one telemetry event is emitted per increment.

        Gated entirely by ``PROGRESS_SIGNAL_ENABLED`` (default 0 = OFF): when
        off this returns before touching any state — zero hot-path cost.
        """
        if not getattr(_ac_settings, 'PROGRESS_SIGNAL_ENABLED', 0):
            return  # OFF: zero overhead on the global run() hot path

        # Fingerprint this turn's tool calls, reusing tool_loop_detect._fc_info
        # (the same extractor the fuzzy loop matcher fingerprints with).
        fps = []
        for m in response:
            info = _tool_call_info(m)
            if info is not None:
                name, args = info
                fps.append((str(name).strip().lower(), str(args).strip()))
        tool_fp = tuple(sorted(fps)) if fps else None

        if tool_fp is not None:
            low = tool_fp == getattr(instance, '_progress_last_tool_fp', None)
        else:
            # No tool call: low only when reasoning-only (no substantive content).
            # extract_text_from_message folds reasoning in as "[THOUGHT: …]", so
            # substantive output must be read from the raw content field.
            last_msgs = [m for m in response[-3:] if msg_field(m, 'role', '') != FUNCTION]
            has_real_content = any(
                str(msg_field(m, 'content', '') or '').strip()
                for m in last_msgs if msg_field(m, 'role', '') == ASSISTANT)
            has_thinking = any(msg_field(m, 'thought') or msg_field(m, 'reasoning_content')
                               for m in response[-3:])
            low = (not has_real_content) and has_thinking

        if low:
            streak = getattr(instance, '_low_novelty_streak', 0) + 1
            instance._low_novelty_streak = streak
            if (tel := self._telemetry()) is not None:
                try:
                    tel.record_progress_signal(
                        instance.instance_name, streak, getattr(instance, '_current_turn', 0))
                except Exception:
                    pass
        else:
            instance._low_novelty_streak = 0

        if tool_fp is not None:
            instance._progress_last_tool_fp = tool_fp

    def _post_turn_checks(self, instance: AgentInstance, messages: List[Message], llm_messages: List[Message],
                          response: List[Message]) -> bool:
        """Phase 5: Check for final answer, wait for parallel agents, drain post-generation queue.

        Returns False when agent has truly completed (break from loop).
        Handles: final answer detection, thinking-only detection, parallel agent wait,
        and post-generation message drain.

        Args:
            instance: The agent being executed.
            messages: Full working set of messages.
            llm_messages: Messages formatted for LLM API.
            response: Response list to yield back to caller.

        Returns:
            True to continue the turn loop, False to break (agent complete).
        """
        inst_name = instance.instance_name

        # Check stop immediately after LLM response — prevents unnecessary
        # post-turn processing
        if self._is_terminal_stop(inst_name):
            return False  # Terminal stop — break from main loop
        elif self._is_suspended_by_compression(inst_name):
            # Compression-halt is a suspension, not termination — wait, then re-process.
            logger.debug('post-turn processing suspended by compression - %s', inst_name)
            if not self._wait_for_compression_to_clear(inst_name):
                return False  # Terminal stop during wait
            # Resumed — fall through to process the response normally

        # 0. Progress proxy (BUG_0510 Phase 0): gated, read-only, no control-flow
        #    change. Skipped entirely when PROGRESS_SIGNAL_ENABLED == 0.
        self._update_progress_signal(instance, response)

        # 1. Check for unexecuted tool calls
        if self._check_for_tool_calls_in_output(instance, response):
            return True  # Tool was called — continue the loop (tool result will be in next turn)

        # 2. Transition to SLEEPING if async tools pending
        #    A pending background tool is real outstanding work and must take priority
        #    over the stall detector below — otherwise a parent that dispatched an async
        #    child then emitted a reasoning-only post-turn would wrongly break to IDLE
        #    before it could sleep, losing the child's later result.
        if self._transition_to_sleeping_if_pending(instance, inst_name):
            return True  # Continue loop → hits SLEEPING guard at top

        # 3. Detect pure thinking turn (stalled agent)
        #    Only reached when there is NO pending async work, so a genuinely stuck
        #    agent (no outstanding tools) still breaks out of the loop here.
        if self._detect_pure_thinking_turn(instance, response):
            return False  # Pure reasoning detected — break out of loop (agent stalled)

        # 4. Drain post-generation messages (safety drain)
        if self._drain_post_generation_messages(instance, inst_name, messages, llm_messages, response):
            return True  # Messages drained — continue looping

        return False  # Agent has truly completed
