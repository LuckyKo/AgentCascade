"""LLM-call cluster for the execution engine (Phase 1 module-split).

``LLMCallMixin`` holds the LLM invocation / retry / error-classification methods.
Method bodies are moved VERBATIM from ``agent_cascade/execution_engine.py``; only
the class wrapper and the imports needed by these methods were added. The mixin is
composed into ``ExecutionEngine`` in :mod:`agent_cascade.engine.core`.

Loop detection in ``_pre_llm_checks`` is two-tier (2026-08 redesign): Tier 1
exact matcher (``detect_exact_loop``, rollback) then Tier 2 fuzzy tool-call
matcher (``detect_tool_loop``, warning-first with optional escalation).
Bare-global calls are preserved as-is so test patch targets point at this true
home module.
"""

from __future__ import annotations

import random
import sys
import time
import traceback
from dataclasses import dataclass
from typing import Iterator, List, Optional

from agent_cascade import settings
from agent_cascade.agent_instance import AgentInstance, PoolSettings
from agent_cascade.error_reporting import (TB_DEDUP, build_terminal_message, is_rate_limited,
                                           summarize_exhaustion)
from agent_cascade.exact_loop_detect import detect_exact_loop as _detect_exact_loop
from agent_cascade.exceptions import (AgentTerminatedError, CharacterRunDetected, ContextWindowExceeded,
                                      FallbackCompressionRequired, MaxTokenExceeded, ServerBusyError)
from agent_cascade.inner_loop_detect import InnerLoopDetector, save_loop_sample
from agent_cascade.llm.schema import ASSISTANT, USER, Message
from agent_cascade.log import logger
from agent_cascade.prompts.dna import FUZZY_LOOP_FEEDBACK_MESSAGES
from agent_cascade.retry_policy import RetryPolicy, calculate_backoff, classify_error
from agent_cascade.settings import (FUZZY_ESCALATION_TURNS, FUZZY_WARNING_COOLDOWN_TURNS,
                                    LLM_CALL_DEADLINE_SECONDS, STREAM_MAX_SILENCE_SECONDS,
                                    STREAM_MAX_TOTAL_SECONDS, STREAM_UPDATE_MIN_INTERVAL_SEC,
                                    TOKEN_ESTIMATE_CHAR_DIVISOR, TOOL_LOOP_SIM_THRESHOLD)
from agent_cascade.settings import InnerLoopSettings as _InnerLoopSettings
from agent_cascade.telemetry import compute_prefix_hashes
from agent_cascade.tool_loop_detect import detect_tool_loop as _detect_tool_loop
from agent_cascade.utils.utils import get_message_stats, msg_field

# ── Two-tier loop detection tunables (plan §1) ───────────────────────────────
# FUZZY_WARNING_COOLDOWN_TURNS / FUZZY_ESCALATION_TURNS are defined in settings.py
# (single source of truth; imported above). Tier 2 throttles one advisory warning
# per detected run and optionally escalates after the countdown.

# ── Streaming UI update throttle (burst-aware) ───────────────────────────────
# STREAM_UPDATE_MIN_INTERVAL_SEC is defined in settings.py (single source of truth; imported
# above). Time alone fails during GPU bursts after prefill, so it is OR-ed with the
# chunk/char volume thresholds below.
#: Refresh when this many provider chunks have accumulated since the last update.
STREAM_UPDATE_MAX_CHUNKS = 25
#: Refresh when this many characters of new text have accumulated since the last update.
STREAM_UPDATE_MAX_CHARS = 150

from agent_cascade.engine.compression_exec import (FALLBACK_COMPRESSION_MAX_ROUNDS,
                                                   FALLBACK_COMPRESSION_MIN_SLICE_FRACTION)
from agent_cascade.engine.helpers import (_get_active_functions_from_template,
                                          _inner_loop_endpoint_head,
                                          _make_token_count_callback, _make_usage_callback,
                                          _preferred_endpoint_id_for)

# ── Loop-recovery fallback compression ───────────────────────────────────────
#: Max compression fraction for the last-resort forced compression fired when the
#: inner-loop retry budget is exhausted. Intentionally above COMPRESSION_MAX_FRACTION
#: (0.9): compress_context bounds explicit fractions to [0, 1] and does not apply the
#: [0.1, 0.9] runtime clamp, which only governs set_compression_fraction writers.
_LOOP_RECOVERY_COMPRESSION_FRACTION = 0.99
#: Times per LLM call the loop-recovery compression may reset the retry budget and
#: resume, so the model gets a fresh attempt on the compressed context. Bounds the
#: continue path against a livelock: a genuinely looping model gets one compressed
#: retry, after which exhaustion terminates as normal. 1 = a single recovery attempt.
_LOOP_RECOVERY_MAX_RESUMES = 1
#: Note appended to the loop message when the recovery compression actually ran.
#: On a successful recovery it rides the in-turn [RETRYING] message (no terminal
#: error is emitted); it is not appended to a terminal message because a fired
#: recovery resumes rather than terminates.
_LOOP_RECOVERY_FALLBACK_NOTE = ' — max compression fired as loop-recovery fallback'


def _build_loop_termination_reason(rollbacks: int, max_rb: int, reason: str) -> str:
    """Machine-readable reason written to ``inst._terminated_reason`` on loop exhaustion.

    Shared by the Tier-1 (exact) and Tier-2 (fuzzy) exhaustion sites so the format
    stays in one place. The 60-char pattern cap keeps the actionable head
    ("exhausted loop-recovery budget (N, max_auto_rollbacks=M)") within
    format_crash's 160-char budget; the pattern tail may be truncated.
    """
    return (
        f"exhausted loop-recovery budget ({rollbacks} rollbacks, "
        f"max_auto_rollbacks={max_rb}); pattern: {str(reason)[:60]}"
    )

# Sampling & limit parameters to strip when custom sampling is disabled for an
# endpoint. This constant lived at module scope in the original
# execution_engine.py; it is used by _build_merged_cfg (moved here), so its true
# home is this sub-module. core.py re-imports it from here (core already imports
# LLMCallMixin from llm_call, so no circular import is introduced).
SAMPLING_AND_LIMIT_KEYS = frozenset({
    'temperature',
    'top_p',
    'top_k',
    'min_p',
    'repeat_penalty',
    'repetition_penalty',
    'repeatPenalty',
    'presence_penalty',
    'frequency_penalty',
    'max_tokens',
})


@dataclass
class _LLMCallState:
    """Mutable per-call state shared across the extracted retry/stream
    helpers. Holds the retry counters and the last accumulated output so
    those helpers can share them without changing increment timing
    (see the _abort_llm_stream 'mutate-before-yield' contract). Purely mechanical.
    """
    retry_count: int = 0
    loop_retry_count: int = 0
    # Times the last-resort loop-recovery compression ran this call and resumed the
    # retry loop (bounded by _LOOP_RECOVERY_MAX_RESUMES).
    loop_recovery_count: int = 0
    last_output: Optional[List[Message]] = None
    # Set when the finalization message has already been handled — yielded by an error branch, or intentionally suppressed by a clean-termination/terminal-stop branch.
    error_already_yielded: bool = False
    midstream_error: bool = False   # set when a generator error escaped AFTER >=1 chunk was pulled (BUG_0741)


class LLMCallMixin:
    """Mixin providing the LLM-call / retry / error-classification methods."""

    def _pre_llm_checks(
            self,
            instance: AgentInstance,
            messages: List[Message],
            llm_messages: List[Message],
            response: List[Message],
            turns_wrapper: List[int],  # mutable wrapper around turns_available
    ) -> bool:
        """Phase 2: Stop/halt checks, async injection, compression check, loop detection.

        Returns True if processing should continue to next iteration (yield + continue).
        Handles: stop/halt guard, async message drain, forced compression with rebuild,
        and loop detection (inline rollback + hint if found).
        When a "real cycle" occurs (rollback, compression, async message injection),
        decrements turns_wrapper[0] so max_turns acts as a backstop.
        """
        inst_name = instance.instance_name

        if self._check_stop_conditions(instance):
            logger.debug(f"[PRE_LLM] Stop/halt condition met for {inst_name}")
            return True  # Skip LLM call, yield and continue loop

        if self._inject_async_messages(instance, messages, llm_messages, response):
            turns_wrapper[0] = self._consume_turn(instance, turns_wrapper[0])  # R2: async injection is a real cycle
            return True  # Yield and continue loop to process new messages

        # Pass `response` so notification messages get yielded (fixes compress feedback bug).
        if self.compression_handler.handle_rollback_command(instance, messages, llm_messages, response):
            logger.debug(f"[PRE_LLM] Rollback command handled for {inst_name}")
            turns_wrapper[0] = self._consume_turn(instance,
                                                  turns_wrapper[0])  # R3: user rollback command is a real cycle
            return True  # Command handled — yield and continue

        if self.compression_handler.handle_compress_command(instance, messages, llm_messages, response):
            logger.debug(f"[PRE_LLM] Compress command handled for {inst_name}")
            turns_wrapper[0] = self._consume_turn(instance,
                                                  turns_wrapper[0])  # R4: user compress command is a real cycle
            return True  # Command handled — yield and continue

        # Size the compression guard against the endpoint actually about to be called
        # (post-cursor-rotation chain head), not just the first-priority limit — so
        # failover onto a smaller assigned endpoint still compresses pre-send.
        # Best-effort: any failure leaves it None and the guard falls back to its prior behavior.
        _assigned_max_tokens = None
        try:
            if self.pool.api_router and hasattr(self.pool.api_router, 'get_assigned_max_tokens'):
                _agent_type = instance.agent_class.lower() if hasattr(instance, 'agent_class') else 'agent'
                _assigned_max_tokens = self.pool.api_router.get_assigned_max_tokens(
                    _agent_type,
                    instance_name=instance.instance_name,
                )
        except Exception as _e:
            logger.debug(f"[PRE_LLM] Failed to resolve assigned endpoint limit for {inst_name}: {_e}")

        if self._check_and_trigger_compression(instance,
                                               messages,
                                               llm_messages,
                                               response,
                                               assigned_max_tokens=_assigned_max_tokens):
            logger.debug(f"[PRE_LLM] Compression triggered for {inst_name}")
            turns_wrapper[0] = self._consume_turn(instance, turns_wrapper[0])  # R5: forced compression is a real cycle
            return True  # Compression triggered — yield and continue

        # Loop detection — two tiers (2026-08 redesign; flag semantics: plan §5.3).
        # Tier 1 (exact): loop_exact_rollback_enabled → detect_exact_loop → rollback;
        #   an exact hit returns before Tier 2, so it has priority.
        # Tier 2 (fuzzy): loop_fuzzy_warning_enabled AND tool_loop_detection_enabled
        #   (legacy kill switch) → detect_tool_loop → warning-first; full rollback only
        #   via the escalation branch behind tool_loop_fuzzy_rollback_enabled AND
        #   auto_rollback_on_loop (a disabled rollback toggle means warning-only).
        # Both tiers are skipped on the turn after compression: compressed state has
        # concentrated patterns that false-positive easily (_suppress_loop_detection_next_turn).
        if not getattr(instance, '_suppress_loop_detection_next_turn', False):
            # Tier 1 — exact matcher (rollback)
            if getattr(self.pool.settings, 'loop_exact_rollback_enabled', True):
                loop_info = _detect_exact_loop(messages)
                if loop_info:
                    reason, pop_count = loop_info
                    logger.debug(f"[LOOP_DETECTED] {inst_name}: pattern={reason}, "
                                 f"pop_count={pop_count}, messages={len(messages)}, loop_type=exact")

                    if not self.pool.settings.auto_rollback_on_loop:
                        logger.info(f"[LOOP_DETECTED_NO_ROLLBACK] {inst_name}: exact loop detected "
                                    f"(pattern={reason}) but auto-rollback is disabled. Continuing to LLM call.")
                        # Telemetry for observability
                        if (tel := self._telemetry()) is not None:
                            try:
                                tel.record_loop_detected(
                                    inst_name,
                                    reason=reason,
                                    auto_rolled_back=False,
                                    pop_count=pop_count,
                                    loop_type='exact',
                                )
                            except Exception:
                                pass
                        # Return False → proceed to LLM call with current context.
                        # No turn consumed here; normal turn decrement applies.
                        return False

                    # Inline rollback + hint (only when the toggle is True)
                    rollbacks = getattr(instance, '_loop_rollback_count', 0) + 1
                    instance._loop_rollback_count = rollbacks

                    self._inline_rollback_and_hint(
                        instance,
                        inst_name,
                        pop_count,
                        reason,
                        messages,
                        llm_messages,
                        response,
                    )

                    # Enforce configured max_auto_rollbacks limit
                    max_rb = self.pool.settings.max_auto_rollbacks
                    if max_rb == -1:
                        effective_limit = sys.maxsize  # unlimited; max_turns still backstops
                    else:
                        effective_limit = max_rb

                    if rollbacks > effective_limit:
                        logger.warning(f"Loop recovery for {inst_name}: exceeded configured limit "
                                       f"(rolled back {rollbacks} times, max={max_rb}). Terminating.")
                        # Append clear failure message for caller visibility
                        fail_msg = Message(
                            role=USER,
                            content=(f"[SYSTEM]: Loop recovery failed — the agent exceeded the maximum "
                                     f"allowed loop recoveries ({max_rb if max_rb != -1 else 'unlimited'}). "
                                     f"The detected pattern was: {reason}. Please adjust your prompt or task."),
                        )
                        self._append_and_log(instance, fail_msg)
                        # BUG_0205: record a machine-readable reason the parent can read
                        # (child_runner._termination_reason) and the re-arm helper can key on
                        # (utils/termination_recovery).
                        instance._terminated_reason = _build_loop_termination_reason(rollbacks, max_rb, reason)
                        # Terminate this instance (and its children). Use set_global_stopped=False
                        # so other agents are unaffected.
                        self.pool.terminate_instance(inst_name, set_global_stopped=False)
                        # Turn consumed for this rollback cycle
                        turns_wrapper[0] = self._consume_turn(instance, turns_wrapper[0])
                        return True  # Caller will break on _check_stop_conditions next iteration
                    elif rollbacks >= 3 and rollbacks < effective_limit:
                        # Warn at ≥3rd rollback only if we still have headroom before limit
                        logger.warning(f"Loop recovery for {inst_name}: rolled back "
                                       f"{rollbacks} times without success. Continuing.")

                    # Telemetry: record loop detection (non-blocking)
                    if (tel := self._telemetry()) is not None:
                        try:
                            tel.record_loop_detected(
                                inst_name,
                                reason=reason,
                                auto_rolled_back=True,
                                pop_count=pop_count,
                                loop_type='exact',
                            )
                        except Exception:
                            pass

                    # Turn consumed for this rollback cycle (Change 2 integration)
                    turns_wrapper[0] = self._consume_turn(instance,
                                                          turns_wrapper[0])  # R6: loop rollback is a real cycle
                    return True  # Continue loop with fresh state

            # Tier 2 — fuzzy tool-call matcher (warning-first + optional escalation).
            # Plain `if` (NOT elif on the exact flag!) so a disabled exact tier
            # still lets the fuzzy tier run. Enablement = new flag AND legacy
            # kill switch (plan §5.3).
            if (getattr(self.pool.settings, 'loop_fuzzy_warning_enabled', True) and
                    getattr(self.pool.settings, 'tool_loop_detection_enabled', True)):
                info = _detect_tool_loop(
                    messages,
                    sim_threshold=getattr(self.pool.settings, 'tool_loop_sim_threshold',
                                          TOOL_LOOP_SIM_THRESHOLD),
                )
                if info is None:
                    # Pattern not matching → run broken / no loop: re-arm the
                    # warning, cancel any pending escalation countdown, and
                    # reset the last-warning timestamp. The run genuinely ended,
                    # so a later (re)appearance of the pattern is a NEW run with
                    # its own warning opportunity — keeping the stale timestamp
                    # would let the throttle silently suppress the resumed loop
                    # within the cooldown window (pre-commit review T2-1).
                    instance._fuzzy_warn_armed = True
                    instance._fuzzy_escalation_armed = False
                    instance._fuzzy_warn_last_turn = -10**9
                else:
                    reason, pop_count = info
                    current_turn = getattr(instance, '_current_turn', 0)
                    if (getattr(self.pool.settings, 'tool_loop_fuzzy_rollback_enabled', False) and
                            getattr(self.pool.settings, 'auto_rollback_on_loop', True) and
                            getattr(instance, '_fuzzy_escalation_armed', False) and
                        (current_turn - getattr(instance, '_fuzzy_warn_last_turn', -10**9)) >= FUZZY_ESCALATION_TURNS):
                        # Escalation: the nudge demonstrably failed → FULL ROLLBACK
                        logger.info(f"[LOOP_ESCALATION] {inst_name}: fuzzy loop persisted "
                                    f"{current_turn - instance._fuzzy_warn_last_turn} turns after warning — "
                                    f"rolling back {pop_count}")
                        rollbacks = getattr(instance, '_loop_rollback_count', 0) + 1
                        instance._loop_rollback_count = rollbacks

                        self._inline_rollback_and_hint(
                            instance,
                            inst_name,
                            pop_count,
                            reason,
                            messages,
                            llm_messages,
                            response,
                        )

                        # Post-escalation: the conversation changed → fully reset
                        # (re-arm) the fuzzy state machine.
                        instance._fuzzy_warn_armed = True
                        instance._fuzzy_escalation_armed = False
                        instance._fuzzy_warn_last_turn = -10**9

                        # Enforce configured max_auto_rollbacks limit
                        max_rb = self.pool.settings.max_auto_rollbacks
                        if max_rb == -1:
                            effective_limit = sys.maxsize  # unlimited; max_turns still backstops
                        else:
                            effective_limit = max_rb

                        if rollbacks > effective_limit:
                            logger.warning(f"Loop recovery for {inst_name}: exceeded configured limit "
                                           f"(rolled back {rollbacks} times, max={max_rb}). Terminating.")
                            fail_msg = Message(
                                role=USER,
                                content=(f"[SYSTEM]: Loop recovery failed — the agent exceeded the maximum "
                                         f"allowed loop recoveries ({max_rb if max_rb != -1 else 'unlimited'}). "
                                         f"The detected pattern was: {reason}. Please adjust your prompt or task."),
                            )
                            self._append_and_log(instance, fail_msg)
                            # BUG_0205: same machine-readable reason as the Tier-1 path
                            # (see tests/test_tool_loop_detect.py for the shared format).
                            instance._terminated_reason = _build_loop_termination_reason(rollbacks, max_rb, reason)
                            self.pool.terminate_instance(inst_name, set_global_stopped=False)
                            turns_wrapper[0] = self._consume_turn(instance, turns_wrapper[0])
                            return True  # Caller will break on _check_stop_conditions next iteration

                        # Telemetry (non-blocking)
                        if (tel := self._telemetry()) is not None:
                            try:
                                tel.record_loop_detected(
                                    inst_name,
                                    reason=reason,
                                    auto_rolled_back=True,
                                    pop_count=pop_count,
                                    loop_type='fuzzy_rollback',
                                )
                            except Exception:
                                pass

                        # Turn consumed for this rollback cycle (exactly like a Tier-1 rollback)
                        turns_wrapper[0] = self._consume_turn(instance, turns_wrapper[0])
                        return True  # Continue loop with fresh state

                    if (not getattr(instance, '_fuzzy_warn_armed', True) and
                        (current_turn - getattr(instance, '_fuzzy_warn_last_turn', -10**9)) <
                            FUZZY_WARNING_COOLDOWN_TURNS):
                        # Throttled: one warning per run; suppress this trigger
                        logger.debug(f"[LOOP_WARNING_SUPPRESSED] {inst_name}: fuzzy loop still matching "
                                     f"(pattern={reason}, pop_hint={pop_count}) but a warning was issued "
                                     f"{current_turn - instance._fuzzy_warn_last_turn} turn(s) ago — suppressing")
                        # Telemetry for observability (warned=False: no message injected)
                        if (tel := self._telemetry()) is not None:
                            try:
                                tel.record_loop_detected(
                                    inst_name,
                                    reason=reason,
                                    auto_rolled_back=False,
                                    pop_count=pop_count,
                                    loop_type='fuzzy_warning',
                                    warned=False,
                                )
                            except Exception:
                                pass
                        # Escalation state unchanged; return False → proceed to LLM call.
                        return False

                    # Inject the advisory USER message (warning-first). The wording is drawn
                    # randomly from FUZZY_LOOP_FEEDBACK_MESSAGES so repeated nudges vary.
                    # Same pattern as the turn-limit warnings in engine/core.py:
                    # _append_and_log_to_llm appends to conversation + JSONL log and
                    # mirrors into llm_messages exactly once (identity-checked against
                    # _cached_llm_messages). NOT appended to the local `messages` list —
                    # the loop-detection view may omit it, which keeps our own warning
                    # outside Tier-1's window on the next check.
                    warn_msg = Message(role=USER, content=random.choice(FUZZY_LOOP_FEEDBACK_MESSAGES))
                    self._append_and_log_to_llm(instance, warn_msg, llm_messages)

                    instance._fuzzy_warn_armed = False
                    instance._fuzzy_warn_last_turn = current_turn
                    # Escalation countdown is only active when both toggles allow it:
                    # tool_loop_fuzzy_rollback_enabled opts into fuzzy rollback, and
                    # auto_rollback_on_loop is the global rollback off-switch.
                    instance._fuzzy_escalation_armed = bool(
                        getattr(self.pool.settings, 'tool_loop_fuzzy_rollback_enabled', False)
                        and getattr(self.pool.settings, 'auto_rollback_on_loop', True))

                    logger.warning(f"[LOOP_WARNING] {inst_name}: {reason} (pop_hint={pop_count}) — "
                                   f"injected advisory, no rollback")
                    # Telemetry for observability
                    if (tel := self._telemetry()) is not None:
                        try:
                            tel.record_loop_detected(
                                inst_name,
                                reason=reason,
                                auto_rolled_back=False,
                                pop_count=pop_count,
                                loop_type='fuzzy_warning',
                                warned=True,
                            )
                        except Exception:
                            pass
                    # Return False → proceed to LLM call with the advisory in context.
                    # No turn consumed here; normal turn decrement applies.
                    return False
        else:
            # Clear the cooldown flag now that we've skipped loop detection
            # this turn. Next turn will run normal loop detection (no more suppression).
            instance._suppress_loop_detection_next_turn = False

            # Also reset rollback counter after compression (conversation state
            # changed)
            if hasattr(instance, '_loop_rollback_count'):
                instance._loop_rollback_count = 0

            # Reset ALL fuzzy state fields: compression changes the conversation
            # state, so stale arming/countdown would suppress a fresh legitimate
            # warning or escalate on a stale turn delta.
            instance._fuzzy_warn_armed = True
            instance._fuzzy_escalation_armed = False
            instance._fuzzy_warn_last_turn = -10**9

        return False  # Continue to LLM call normally

    def _execute_llm_call_with_retry(self, instance: AgentInstance, llm_messages: List[Message], template,
                                     active_functions, *, ephemeral: bool = False) -> Iterator[Message]:
        """Execute LLM call with retry logic and streaming injection.

        Extracted from _call_llm_with_injection() - Phase 3.6

        Orchestrates the retry loop, delegating streaming to
        _stream_llm_attempt, error/retry handling to
        _handle_llm_retry_failure, fallback compression to
        _handle_fallback_compression_rounds, and finalization to
        _finalize_llm_result. The retry loop uses exponential backoff and
        injects [RETRYING] messages for the UI.

        Args:
            instance: Agent instance making the call
            llm_messages: Messages to send to LLM
            template: Template with LLM configuration
            active_functions: Active tool schemas
            ephemeral: True for a non-logged helper call (self-compression): suppress
                streaming-UI writes and pool-mutating recovery paths, and let
                FallbackCompressionRequired propagate to the caller.

        Yields:
            Message objects or None for progress updates
        """
        inst_name = instance.instance_name
        state = _LLMCallState()
        _max_attempts = self.pool.settings.retry_max_attempts  # At least 1 retry to avoid instant failure

        # Phase 1: Fix A2 — absolute wall-clock deadline for this entire call (all
        # retries included). Captured once at entry; checked at the top of each retry
        # iteration and used to cap the backoff sleep. 0 disables (infinite).
        _deadline = (time.monotonic() + LLM_CALL_DEADLINE_SECONDS) if LLM_CALL_DEADLINE_SECONDS > 0 else float('inf')

        # Build centralized retry policy from pool settings (Phase 4a)
        _retry_policy = RetryPolicy(
            retry_max_attempts=getattr(self.pool.settings, 'retry_max_attempts', 3),
            base_delay=getattr(self.pool.settings, 'retry_base_delay', 1.0),
            max_delay=getattr(self.pool.settings, 'retry_max_delay', 8.0),
        )

        # Estimate input tokens for telemetry (rough char-based estimate)
        _input_tokens_est = sum(len(m.content or '') for m in llm_messages) // TOKEN_ESTIMATE_CHAR_DIVISOR

        # Ensure images have captions before any LLM call — this enables
        # graceful fallback
        # to text-only endpoints by replacing image data with text
        # descriptions.
        # Captions are generated ONCE and cached on ContentItem objects, so
        # subsequent retries reuse them.
        if self._has_media(llm_messages):
            agent_type = instance.agent_class.lower() if hasattr(instance, 'agent_class') else 'generalist'
            # Sticky slot plan change #12d: thread the owning instance so captioning
            # participates in the shared sequential slot (acquire-or-keep, never drop).
            llm_messages = self._ensure_media_captions(
                llm_messages,
                agent_type=agent_type,
                instance_name=getattr(instance, 'instance_name', None),
            )

        try:
            while state.retry_count < _max_attempts:
                # BUG_0503: an in-turn retry (retry_count >= 1) signals a weak endpoint
                # problem — escalate sticky so the NEXT turn runs strong. Set before
                # dispatch so it is sticky even if this retry itself also fails. Gated on
                # the feature flag so instance state is untouched when routing is off.
                if state.retry_count >= 1 and getattr(self.pool.settings, 'tiered_routing_enabled', False):
                    from agent_cascade import llm_router  # late import: keeps patch targets live
                    instance.routed_tier = llm_router.STRONG
                # Phase 1: Fix A2 — wall-clock deadline check. Placed at the TOP of the
                # loop, OUTSIDE the inner try/except, so the yield+break below is NOT
                # caught by the per-attempt `except Exception` (which would swallow it).
                # On expiry we abort the retry loop; the outer finally still runs (cursor reset).
                if time.monotonic() >= _deadline:
                    logger.error(f"LLM call deadline exceeded for {inst_name} "
                                 f"(>{LLM_CALL_DEADLINE_SECONDS}s wall-clock). Aborting retry loop.")
                    yield Message(
                        role=ASSISTANT,
                        content=(f"[SYSTEM ERROR: LLM call exceeded {LLM_CALL_DEADLINE_SECONDS}s wall-clock deadline]"))
                    state.error_already_yielded = True
                    break

                try:
                    _retry_before_attempt = state.retry_count
                    _got_output = yield from self._stream_llm_attempt(
                        instance, inst_name, template, llm_messages, active_functions, _input_tokens_est, state,
                        _max_attempts, ephemeral=ephemeral)
                    if _got_output:
                        break
                    if state.retry_count > _retry_before_attempt:
                        # Attempt self-aborted (stream watchdog / inner-loop guard) and
                        # already consumed its retry budget — keep the existing silent retry.
                        continue
                    # BUG_0157: a clean-but-empty response must consume the retry budget.
                    # Previously this path neither incremented retry_count nor backed off, so
                    # an endpoint that answered with an empty stream (e.g. a mid-stream error
                    # payload the backend dropped) was re-hit back-to-back until the 2400 s
                    # wall-clock deadline — the 265-requests-in-15 s storm.
                    try:
                        _terminal = self._is_terminal_stop(inst_name)
                    except AttributeError:
                        _terminal = False
                    if _terminal:
                        state.error_already_yielded = True
                        break

                    state.retry_count += 1
                    if state.retry_count >= _max_attempts:
                        logger.error(f"[ENDPOINT_RETRY] LLM returned an empty response for {inst_name} "
                                     f"after {state.retry_count} attempt(s); giving up.")
                        yield Message(
                            role=ASSISTANT,
                            content=f"[SYSTEM ERROR: Empty LLM response after {state.retry_count} attempt(s)]")
                        state.error_already_yielded = True
                        break

                    _empty_backoff = calculate_backoff(state.retry_count, _retry_policy)
                    _remaining = _deadline - time.monotonic()
                    if _remaining <= 0:
                        yield Message(
                            role=ASSISTANT,
                            content=(f"[SYSTEM ERROR: LLM call exceeded {LLM_CALL_DEADLINE_SECONDS}s "
                                     f"wall-clock deadline]"))
                        state.error_already_yielded = True
                        break
                    _empty_sleep = min(_empty_backoff, _remaining)
                    logger.warning(f"[ENDPOINT_RETRY] LLM returned an empty response for {inst_name}, "
                                   f"retry {state.retry_count}/{_max_attempts}. "
                                   f"Retrying in {_empty_sleep:.1f}s...")
                    yield Message(role=ASSISTANT,
                                  content=('[RETRYING] Empty response from model, retrying '
                                           f"({state.retry_count}/{_max_attempts}) in {_empty_sleep:.1f}s..."))
                    time.sleep(_empty_sleep)
                except FallbackCompressionRequired as fcr:
                    # Context window exceeded during fallback to smaller endpoint.
                    # Use SMART SLICE-FIRST iterative compression: before each compression,
                    # test whether the slice fits the compressor's window. If not, halve
                    # the fraction and retest. Only compress when we know it will succeed.
                    # Ephemeral helper calls (self-compression) must NOT run this
                    # pool-mutating machinery; propagate so the helper converts it into a
                    # clean SelfCompressionFailed fallback.
                    if ephemeral:
                        raise

                    inst_name = fcr.instance_name

                    # Get instance from pool
                    instance = self.pool.get_instance(inst_name)
                    if not instance:
                        logger.error(f"[FALLBACK_COMPRESSION] Instance {inst_name} not found in pool. "
                                     f"Cannot compress after context-exceeded on '{fcr.failed_endpoint}'.")
                        state.retry_count += 1
                        continue

                    self._handle_fallback_compression_rounds(instance, inst_name, llm_messages, fcr)
                    continue

                except Exception as e:
                    _break = yield from self._handle_llm_retry_failure(
                        instance, inst_name, e, state, _max_attempts, _retry_policy, _deadline,
                        llm_messages, ephemeral=ephemeral)
                    if _break:
                        break

            yield from self._finalize_llm_result(instance, state, ephemeral=ephemeral)
        finally:
            # Turn-boundary cursor reset: the endpoint cursor is a transient
            # per-turn failover mechanism. Clear it unconditionally so the next
            # turn starts from position 0, regardless of how this turn ended.
            if hasattr(self.pool.api_router, 'reset_instance_endpoint'):
                self.pool.api_router.reset_instance_endpoint(inst_name)

    def _finalize_llm_result(self, instance, state, ephemeral: bool = False) -> Iterator[Message]:
        """Commit and yield the final turn output after the retry loop exits.

        Extracted from _execute_llm_call_with_retry (Phase 7 A5). Syncs any
        remaining streaming responses (unless ``ephemeral``), then yields either
        the empty-response system error (unless an error was already surfaced)
        or the accumulated messages. The owner's outer try/finally (cursor reset)
        is unchanged.
        """
        if state.last_output is not None and (not ephemeral or getattr(instance, '_summary_sub_turn', False)):
            with instance._compression_lock:
                self._update_streaming_responses(instance, state.last_output)

        if not state.last_output or (isinstance(state.last_output, list) and len(state.last_output) == 0):
            if not state.error_already_yielded:
                yield Message(role=ASSISTANT, content='[SYSTEM ERROR: Empty LLM response]')
        else:
            for msg in state.last_output:
                yield msg

    def _stream_llm_attempt(
        self,
        instance: AgentInstance,
        inst_name: str,
        template,
        llm_messages: List[Message],
        active_functions,
        input_tokens_est: int,
        state: _LLMCallState,
        max_attempts: int,
        ephemeral: bool = False,
    ) -> Iterator[Optional[Message]]:
        """Run one streaming LLM attempt: telemetry start, inner-loop/max-token
        guards, engine watchdog, mid-stream stop handling and UI throttling.

        Extracted from _execute_llm_call_with_retry (Phase 7 A4). Returns True when
        an attempt produced state.last_output (caller breaks the retry loop), False
        for empty/aborted attempts (caller retries). Does NOT catch FallbackCompression
        Required and does NOT own the outer while-break; the guard exceptions propagate
        to the caller. ``ephemeral`` suppresses writes to ``instance._streaming_responses``.
        """
        state.midstream_error = False  # BUG_0741: reset per attempt (state persists across retries)
        # Telemetry: record LLM call start (non-blocking). Resolve the chain-head
        # endpoint's per-1M-token pricing and pass it through so telemetry can
        # snapshot it per-call (the model-only fingerprint can't look it up
        # later). None when unpriced/unresolvable → cost accounting stays off.
        _ep_pricing = None
        _router = getattr(self.pool, 'api_router', None)
        if _router is not None and hasattr(_router, 'get_endpoint_pricing'):
            _agent_type = instance.agent_class.lower() if hasattr(instance, 'agent_class') else 'agent'
            _ep_pricing = _router.get_endpoint_pricing(_agent_type, instance_name=inst_name)
        # Cache attribution (BUG_0273 Option A): cache hits/misses are attributed
        # to the RESOLVED endpoint, not the configured template model. The real
        # endpoint is only resolved later inside _do_call, so this start-site value
        # read from _last_endpoint_config is BEST-EFFORT: exact for a sticky
        # use_last_endpoint instance (previous call == current endpoint), but for
        # cursor-rotation / router-fallback it may be the PREVIOUS call's endpoint.
        # The authoritative key is re-bound to the in-flight call by
        # record_llm_call_endpoint immediately after _do_call writes
        # _last_endpoint_config, so classification always uses the endpoint that
        # actually served this call. Empty (first call) → model-fp fallback.
        _cache_key = ''
        _tel = self._telemetry()
        if _tel is not None:
            _last_ep = getattr(instance, '_last_endpoint_config', None) or {}
            _cache_key = _tel.cache_attribution_key(
                _last_ep.get('api_base', ''), _last_ep.get('model', ''))
        # BUG_0694: hash the two prefix parts that should be byte-stable across turns —
        # conversation[0] and the tool-schema block — so a later cache miss can be
        # sub-attributed (conv0_drift / tool_schema_drift / history_growth). Best-effort:
        # hashing must never break an LLM call, so any failure degrades to '' and the
        # detector falls back to the legacy 'other' root cause.
        _conv0_hash = ''
        _tool_schema_hash = ''
        try:
            _c0h, _tsh = compute_prefix_hashes(
                llm_messages[0] if llm_messages else None, active_functions)
            _conv0_hash = _c0h or ''
            _tool_schema_hash = _tsh or ''
        except Exception:
            pass
        self._record_telemetry_event(
            inst_name,
            'start',
            input_tokens_est=input_tokens_est,
            model=getattr(template.llm, 'model', '') or '',
            pricing=_ep_pricing,
            cache_key=_cache_key,
            conv0_hash=_conv0_hash,
            tool_schema_hash=_tool_schema_hash,
        )

        # Streaming UI Content Update: Track partial LLM content
        # for UI updates every ~100ms or on fast bursts
        last_streaming_update_time = time.monotonic()
        _chunks_since_last_update = 0
        _chars_since_last_update = 0

        # Inner-loop detector: fresh instance per retry attempt to
        # catch generation loops mid-stream. Uses char_run + max_chars
        # (last line of defense) and optional two-phase semantic detection.
        _ps = self.pool.settings
        _inner_settings = _InnerLoopSettings(
            default_min_chars=getattr(_ps, 'loop_min_chars', PoolSettings.loop_min_chars),
            default_max_chars=getattr(_ps, 'loop_max_chars', PoolSettings.loop_max_chars),
            char_run_enabled=getattr(_ps, 'loop_char_run_enabled', PoolSettings.loop_char_run_enabled),
            char_run_limit=getattr(_ps, 'loop_char_run_limit', PoolSettings.loop_char_run_limit),
            loop_max_chars_enabled=getattr(_ps, 'loop_max_chars_enabled', PoolSettings.loop_max_chars_enabled),
            loop_two_phase_enabled=getattr(_ps, 'loop_two_phase_enabled', PoolSettings.loop_two_phase_enabled),
            loop_suspicion_threshold=getattr(_ps, 'loop_suspicion_threshold', PoolSettings.loop_suspicion_threshold),
            loop_confirm_required=getattr(_ps, 'loop_confirm_required', PoolSettings.loop_confirm_required),
            loop_cooldown_feeds=getattr(_ps, 'loop_cooldown_feeds', PoolSettings.loop_cooldown_feeds),
        )
        _inner_detector = InnerLoopDetector(settings=_inner_settings)
        _prev_text_len = 0  # Tracks accumulated text length for delta extraction (delta_stream=False)

        # Max-output-token guard: safety net against LLMs exceeding
        # their token budget
        # Resolve the output token limit from generate_cfg override,
        # template config, or default
        _max_output_tokens = 8192  # Default cap per single response
        _gen_override = getattr(instance, '_generate_cfg_override', None)
        if _gen_override and isinstance(_gen_override, dict):
            _mt = _gen_override.get('max_tokens') or _gen_override.get(
                'max_output_tokens') or _gen_override.get('max_input_tokens')
            if isinstance(_mt, int) and _mt > 0:
                _max_output_tokens = _mt
        # Also check template LLM generate_cfg as fallback
        if _max_output_tokens == 8192:
            _llm_cfg = getattr(getattr(template, 'llm', None), 'generate_cfg', None) or {}
            _mt = _llm_cfg.get('max_tokens') or _llm_cfg.get('max_output_tokens') or _llm_cfg.get(
                'max_input_tokens')
            if isinstance(_mt, int) and _mt > 0:
                _max_output_tokens = _mt

        _token_guard_triggered = False  # Prevent double-trigger within same iteration

        gen = self._execute_llm_call(instance, template, llm_messages, active_functions)
        _first_token_received = False  # Flag to ensure TTFT is recorded only once per call

        # Engine-level streaming watchdog: detect mid-stream stalls at the
        # execution engine layer (last defense if backend didn't raise).
        # Read configured values from pool settings, falling back to module defaults.
        _engine_max_silence = getattr(self.pool.settings, 'stream_max_silence_seconds',
                                      STREAM_MAX_SILENCE_SECONDS)
        _engine_max_total = getattr(self.pool.settings, 'stream_max_total_seconds',
                                    STREAM_MAX_TOTAL_SECONDS)
        _engine_stream_start = time.monotonic()
        _engine_first_output = True
        _engine_last_output_time = None

        _saw_chunk = False  # BUG_0741: True once >=1 chunk pulled from gen
        try:
            for output in gen:
                _saw_chunk = True
                # Watchdog check on each consumed output
                _now = time.monotonic()
                # FIFO head-stall alarm (plan §3.2 write site B): stamp the
                # holder's last-LLM-activity timestamp. Zero added cost — the
                # watchdog already takes this timestamp every iteration.
                self._stamp_llm_activity(instance, 'chunk')
                # Silence check only after first output; slow reasoning models may take >120s to produce first token
                if not _engine_first_output and _engine_last_output_time is not None:
                    if (_now - _engine_last_output_time) > _engine_max_silence:
                        logger.info(
                            f"[STREAM_WATCHDOG] {inst_name}: silence exceeded "
                            f"{_engine_max_silence:.0f}s (actual={_now - _engine_last_output_time:.1f}s)")
                        # yield from: _abort_llm_stream is a GENERATOR — a bare call is
                        # discarded and never runs, so the stream is never closed, no 'end'
                        # recorded, and the partial is wrongly committed as a success.
                        yield from self._abort_llm_stream(instance, inst_name, gen, 'Engine watchdog: stream_stalled', state, ephemeral=ephemeral)
                        break  # Exit loop after aborting; will retry in outer while
                # Total timeout applies from stream start regardless of first output timing
                if (_now - _engine_stream_start) > _engine_max_total:
                    logger.info(f"[STREAM_WATCHDOG] {inst_name}: total duration exceeded "
                                f"{_engine_max_total:.0f}s (actual={_now - _engine_stream_start:.1f}s)")
                    yield from self._abort_llm_stream(instance, inst_name, gen, 'Engine watchdog: stream_stalled', state, ephemeral=ephemeral)
                    break  # Exit loop after aborting; will retry in outer while
                if _engine_first_output:
                    _engine_first_output = False
                _engine_last_output_time = _now

                state.last_output = output

                # Feed delta text to inner-loop detector (extracts new
                # content from accumulated response)
                try:
                    _last_msg = output[-1] if output else None
                    if _last_msg is not None:
                        _content = msg_field(_last_msg, 'content', '') or ''
                        _reasoning = msg_field(_last_msg, 'reasoning_content') or ''
                        # Handle multimodal content (list of items) for
                        # both fields
                        if isinstance(_content, list):
                            _content = ' '.join(str(c) for c in _content if isinstance(c, str))
                        else:
                            _content = str(_content)
                        if isinstance(_reasoning, list):
                            _reasoning = ' '.join(str(c) for c in _reasoning if isinstance(c, str))
                        else:
                            _reasoning = str(_reasoning)
                        _total_text = _reasoning + _content

                        # Also feed function_call data so tool-call streaming
                        # (where content is empty but payload is in name+arguments)
                        # is detected by the inner-loop detector.
                        _fc = msg_field(_last_msg, 'function_call')
                        if _fc:
                            if isinstance(_fc, dict):
                                _fc_name = _fc.get('name', '') or ''
                                _fc_args = _fc.get('arguments', '') or ''
                            else:
                                _fc_name = getattr(_fc, 'name', '') or ''
                                _fc_args = getattr(_fc, 'arguments', '') or ''
                            if _fc_name or _fc_args:
                                _total_text += f"\n{_fc_name}: {_fc_args}"

                        # Generator is append-only (delta_stream=False), so
                        # slicing by previous length gives the new delta
                        _delta_text = _total_text[_prev_text_len:]
                        _prev_text_len = len(_total_text)

                        if _delta_text:
                            _chars_since_last_update += len(_delta_text)
                            # Inner-loop detection (gated by pool settings
                            # toggle)
                            if getattr(self.pool.settings, 'inner_loop_detect_enabled', False):
                                _ev = _inner_detector.feed(_delta_text)
                                if _ev:  # Loop detected mid-stream
                                    _sample_path = save_loop_sample(
                                        text=_total_text[:4000],
                                        reason=f"inner_loop ({_ev['reason']}, score={_ev['score']})",
                                        instance_name=inst_name,
                                    )
                                    yield from self._abort_llm_stream(
                                        instance, inst_name, gen,
                                        f"Detected generation loop: {_ev['reason']} (score={_ev['score']})",
                                        state, ephemeral=ephemeral)
                                    if _sample_path:
                                        logger.debug(f"  [LOOP_SAMPLE] Saved to {_sample_path}")
                                    # Check dedicated loop retry budget
                                    # (gated by max_attempts from pool.settings.retry_max_attempts)
                                    if state.loop_retry_count >= max_attempts:
                                        raise CharacterRunDetected(
                                            f"inner_loop_exhausted: retried {max_attempts} times, "
                                            f"giving up — last reason: {_ev['reason']}",
                                            detection_reason=_ev['reason'],
                                        )
                                    raise CharacterRunDetected(
                                        f"inner_loop: {_ev['reason']}",
                                        detection_reason=_ev['reason'],
                                    )

                        # Max-output-token guard: safety net — if LLM
                        # exceeds token budget it's likely looping
                        if not _token_guard_triggered:
                            _est_tokens = len(_total_text) // TOKEN_ESTIMATE_CHAR_DIVISOR
                            if _est_tokens > _max_output_tokens:
                                _sample_path = save_loop_sample(
                                    text=_total_text[:4000],
                                    reason=
                                    f"max_output_exceeded ({_est_tokens}/{_max_output_tokens} est. tokens)",
                                    instance_name=inst_name,
                                )
                                yield from self._abort_llm_stream(
                                    instance, inst_name, gen,
                                    f"Output token budget exceeded: ~{_est_tokens} tokens (limit {_max_output_tokens})",
                                    state, ephemeral=ephemeral)
                                if _sample_path:
                                    logger.debug(f"  [LOOP_SAMPLE] Saved to {_sample_path}")
                                _token_guard_triggered = True
                                raise MaxTokenExceeded(f"max_tokens: ~{_est_tokens} tokens")
                except Exception as e:
                    logger.warning(f"[INNER_LOOP] Detection error for {inst_name}: {e}")
                    # Re-raise if this is an explicit inner-loop or
                    # max-tokens detection exception
                    if isinstance(e, (CharacterRunDetected, MaxTokenExceeded, ContextWindowExceeded)):
                        raise

                # Telemetry: record Time To First Token (TTFT) on the first streaming chunk
                if not _first_token_received:
                    self._record_telemetry_event(inst_name, 'first_token')
                    _first_token_received = True

                # Check stop/halt mid-stream FIRST (before any work) —
                # ensures fastest response to stop.
                # Also checks generation change (old run superseded by
                # newer one on resume).
                # This is defense-in-depth: _check_stop_conditions() runs
                # before the LLM call, but stop
                # can also be triggered DURING the streaming call itself
                # (while chunks are arriving).
                if self._is_terminal_stop(inst_name):
                    self._stop_mid_stream(instance, inst_name, gen, ephemeral=ephemeral)
                    yield None  # Signal UI that stop was detected mid-stream
                    break
                # Compression-halt during streaming: let the stream complete, handle at Site 3

                _chunks_since_last_update += 1

                # Update _streaming_responses on a time floor OR on rapid bursts
                # (chunk/char volume thresholds), whichever comes first.
                current_time = time.monotonic()
                should_update = ((current_time - last_streaming_update_time >= STREAM_UPDATE_MIN_INTERVAL_SEC)
                                 or (_chunks_since_last_update >= STREAM_UPDATE_MAX_CHUNKS) or
                                 (_chars_since_last_update >= STREAM_UPDATE_MAX_CHARS))
                if should_update:
                    if not ephemeral or getattr(instance, '_summary_sub_turn', False):
                        with instance._compression_lock:
                            self._update_streaming_responses(instance, state.last_output)
                    last_streaming_update_time = current_time
                    _chunks_since_last_update = 0
                    _chars_since_last_update = 0

                # Re-check stop/halt after UI update (defense in depth —
                # catches stop during slow streaming)
                if self._is_terminal_stop(inst_name):
                    self._stop_mid_stream(instance, inst_name, gen, ephemeral=ephemeral)
                    yield None  # Signal UI that stop was detected mid-stream
                    break

                # Yield partial content for UI update only when responses were updated
                if should_update:
                    yield None

        except Exception:
            state.midstream_error = _saw_chunk
            raise
        if state.last_output is not None:
            # Ensure any remaining in-flight tokens from the final burst are synced
            if _chunks_since_last_update > 0 and (not ephemeral or getattr(instance, '_summary_sub_turn', False)):
                with instance._compression_lock:
                    self._update_streaming_responses(instance, state.last_output)
            # Token counts captured at streaming layer via _on_usage callback.
            # record_llm_call_end uses ground-truth values if available, falls back to char-count estimate of last_output.
            self._record_telemetry_event(inst_name, 'end', output_tokens_est=0, last_output=state.last_output)
            return True

        # Telemetry: record LLM call end for empty response before retrying (non-blocking)
        self._record_telemetry_event(inst_name, 'end', output_tokens_est=0)
        return False

    def _abort_llm_stream(self, instance, inst_name, gen, reason_msg, state,
                          ephemeral: bool = False) -> Iterator[None]:
        """Abort an in-flight stream from a stream guard (inner-loop, max-token, engine watchdog).

        Generator: must be consumed (`yield from`) — a bare call never runs.

        Replaces the nested _abort_stream closure (Phase 7 A4). Mutates state (clears
        last_output, bumps retry/loop counters) BEFORE yielding None so the counters
        update even if the consumer drops the iterator mid-yield. ``ephemeral`` skips
        clearing the instance's streaming-UI state.
        """
        if not ephemeral:
            with instance._compression_lock:
                instance._streaming_responses = []
        # Clean up async tasks (same as stop condition handler)
        if hasattr(self.pool, '_async_registry'):
            try:
                self.pool._async_registry.clear_pending(inst_name)
            except Exception:
                pass
        # Record telemetry end for aborted call
        self._record_telemetry_event(inst_name, 'end', output_tokens_est=0)
        try:
            gen.close()
        except RuntimeError:
            pass  # Already closed/exhausted
        logger.info(f"[STREAM_GUARD] {reason_msg} for {inst_name}. Retrying…")
        # Increment counters BEFORE yield — ensures update even if
        # consumer drops iterator mid-yield
        state.last_output = None
        state.retry_count += 1
        state.loop_retry_count += 1
        yield None  # Signal UI

    def _stop_mid_stream(self, instance, inst_name, gen, ephemeral: bool = False) -> None:
        """Mid-stream stop cleanup: close the in-flight stream and clear pending state.

        Extracted from _execute_llm_call_with_retry (Phase 7 A4). Does NOT touch retry
        counters or state.last_output - the caller still breaks the loop itself.
        ``ephemeral`` skips clearing the instance's streaming-UI state.
        """
        # Telemetry: record LLM call end for mid-stream stop (non-blocking)
        self._record_telemetry_event(inst_name, 'end', output_tokens_est=0)
        if not ephemeral:
            with instance._compression_lock:
                instance._streaming_responses = []
        # Clear pending async tool registrations so the stop is clean
        if hasattr(self.pool, '_async_registry'):
            try:
                self.pool._async_registry.clear_pending(inst_name)
            except Exception:
                pass  # Non-critical cleanup
        try:
            gen.close(
            )  # Explicitly close generator → triggers finally blocks → releases HTTP connection immediately
        except RuntimeError:
            pass  # Already closed/exhausted

    def _fire_loop_recovery_compression(self, instance: AgentInstance, inst_name: str) -> bool:
        """Best-effort max-fraction forced compression as a last-resort loop recovery.

        Never raises into the terminal path. Returns True only when a compression
        actually ran: ``_force_compression`` also returns True when the
        cooldown/overfeeding guards short-circuit, so a real run is confirmed via
        the forced-compression counter the cooldown gate advances, and the
        overfeeding cap a suppressed run cannot stay below.
        """
        try:
            if self._is_terminal_stop(inst_name):   # don't spawn a compressor after a Stop
                return False
            messages: List[Message] = []
            llm_messages: List[Message] = []
            self._rebuild_working_set(messages, llm_messages, inst_name)
            count_before = getattr(instance, '_force_compress_count', 0)
            fired = self._force_compression(instance, messages, llm_messages, 100.0,
                                            fraction=_LOOP_RECOVERY_COMPRESSION_FRACTION)
            count_after = getattr(instance, '_force_compress_count', 0)
            cap = getattr(self.pool.settings, 'compression_max_attempts', 100)
            ran = bool(fired) and count_after > count_before and count_after < cap
            if ran:
                logger.info(f"[LOOP-RECOVERY] Fired max forced compression for {inst_name} "
                            f"(fraction={_LOOP_RECOVERY_COMPRESSION_FRACTION})")
            else:
                logger.debug(f"[LOOP-RECOVERY] Compression not fired for {inst_name} "
                             f"(guard-suppressed or failed)")
            return ran
        except Exception as e:
            logger.warning(f"[LOOP-RECOVERY] Best-effort compression failed for {inst_name}: {e}")
            return False

    def _handle_llm_retry_failure(
        self,
        instance: AgentInstance,
        inst_name: str,
        e: Exception,
        state: _LLMCallState,
        max_attempts: int,
        retry_policy: RetryPolicy,
        deadline: float,
        llm_messages: List[Message],
        *,
        ephemeral: bool = False,
    ) -> Iterator[Optional[Message]]:
        """Handle a failed LLM attempt: termination clean-exits, retry-budget
        exhaustion, error classification, backoff and the [RETRYING] UI signal.

        Extracted from _execute_llm_call_with_retry (Phase 7 A3). Returns True
        when the caller should break out of the retry loop, False to continue.
        On a successful last-resort loop-recovery compression the compressed
        context is written back into ``llm_messages`` (in place) so the caller's
        next attempt runs against the shortened working set. ``ephemeral`` skips
        the streaming-UI clears and the loop-recovery compression (pool mutation).
        """
        if not ephemeral:
            with instance._compression_lock:
                instance._streaming_responses = []

        # Handle AgentTerminatedError — clean abort signal from stop-checks during blocking ops.
        # This is NOT an error; exit cleanly without retry or error message.
        if isinstance(e, AgentTerminatedError):
            logger.debug(f"[DISMISSAL] Aborting LLM call for {inst_name}: instance terminated")
            # Close the in-flight telemetry call so its latency is counted
            # (BUG_0128) — every other abort path in this loop records 'end'.
            self._record_telemetry_event(inst_name, 'end', output_tokens_est=0)
            if not ephemeral:
                with instance._compression_lock:
                    instance._streaming_responses = []
            # A clean termination is not an error: mark it handled so _finalize_llm_result
            # does not emit the generic "[SYSTEM ERROR: Empty LLM response]" when last_output
            # is None (P8-3). The keep-partial re-yield still runs when a partial exists.
            state.error_already_yielded = True
            return True

        # Check if this is a termination-abort error from api_router — exit cleanly without retrying.
        _is_termination_abort = (isinstance(e, RuntimeError) and len(e.args) >= 1 and e.args[0] and
                                 'has been terminated' in str(e.args[0]))

        if _is_termination_abort:
            # Instance was terminated — abort LLM call cleanly without retry or error message.
            logger.debug(f"[TERMINATION] Aborting LLM call for {inst_name} due to instance termination")
            # Close the in-flight telemetry call (BUG_0128).
            self._record_telemetry_event(inst_name, 'end', output_tokens_est=0)
            if not ephemeral:
                with instance._compression_lock:
                    instance._streaming_responses = []
            # Same as the AgentTerminatedError path: a clean termination is not an error, so
            # suppress the generic empty-response message (P8-3).
            state.error_already_yielded = True
            return True

        # BUG_0099: a mid-stream error (e.g. connection drop after some chunks) leaves last_output
        # holding the truncated accumulation. Reset it here — AFTER the termination/dismissal breaks
        # above (which must keep their existing behavior) and BEFORE the retry/exhaustion paths below —
        # so a failed attempt's partial is never committed: on exhaustion the final block sees last_output
        # is None and emits only the [SYSTEM ERROR], and a successful retry repopulates it normally.
        # Mirrors the `nonlocal last_output … = None` reset in _abort_llm_stream. Plain assignment: last_output
        # is a local of this method, not a closure variable here.
        state.last_output = None

        # 429 / ServerBusy overload guard (additive — does NOT touch other error types).
        # A 429 (backend rate limit) or ServerBusyError (every endpoint on a
        # breaker-open physical server; the router already burned its bounded fail-fast wait)
        # is transient-but-pointless to hammer: re-queueing just burns the retry budget and,
        # without this guard, the loop exits via the while-guard and _finalize_llm_result
        # emits a useless "[SYSTEM ERROR: Empty LLM response]". classify_error keeps these
        # retryable (correct for the transient case), so we cap them HERE instead: when THIS
        # attempt is the last one the budget allows, stop and surface an informative overload
        # message. Fires one attempt before the terminal branch below
        # (retry_count+1 >= max_attempts), so it always wins for 429/ServerBusy and never for
        # other classes. N = this attempt's ordinal (retry_count is pre-increment here).
        # The surfaced text is derived from the actual error: "HTTP 429" is only claimed
        # for a genuine rate limit, never for a busy server (BUG_0298).
        _is_server_busy = isinstance(e, ServerBusyError)
        _is_overload = _is_server_busy or is_rate_limited(e)
        if _is_overload and state.retry_count + 1 >= max_attempts:
            _attempts = state.retry_count + 1
            logger.error(f"[ENDPOINT_RETRY] LLM endpoint overloaded for {inst_name} after {_attempts} "
                         f"attempts ({'ServerBusy' if _is_server_busy else 'rate limit'}): "
                         f"{summarize_exhaustion(e)}")
            if _is_server_busy:
                _msg = (f"[SYSTEM ERROR: LLM server busy after {_attempts} attempt(s) — no "
                        f"endpoint was reachable (every base is breaker-open; the router "
                        f"sent no requests)]")
            else:
                _msg = (f"[SYSTEM ERROR: LLM endpoint rate-limited (HTTP 429) after "
                        f"{_attempts} attempt(s) — the provider is throttling requests]")
            yield Message(role=ASSISTANT, content=_msg)
            state.error_already_yielded = True
            return True

        # _abort_llm_stream already increments retry_count before raising.
        # For regular exceptions, increment if we haven't yet
        # (retry_count==0).
        _is_first_attempt = state.retry_count == 0
        if _is_first_attempt:
            state.retry_count += 1
        else:
            # Already incremented by _abort_llm_stream OR previous round —
            # check if we need another increment (only if _abort_llm_stream
            # didn't do it).
            # We know _abort_llm_stream incremented if the error message
            # contains our markers.
            if not isinstance(e, (CharacterRunDetected, MaxTokenExceeded, ContextWindowExceeded)):
                state.retry_count += 1

        # BUG_0203 (F5): exhaustion/terminal check — runs AFTER the per-attempt increment,
        # BEFORE the inner-loop side effects (_handle_inner_loop_detection). Plain connection/API
        # errors now reach this informative terminal branch on the last attempt (retry_count
        # reaches max_attempts after the increment) instead of falling through to the generic
        # "[SYSTEM ERROR: Empty LLM response]". The 429 overload guard above still fires one
        # attempt earlier for 429/ServerBusy. The stream-guard (inner-loop) path pre-increments
        # via _abort_llm_stream and is NOT re-incremented here, so it still reaches this branch
        # exactly once (BUG_0196 preserved). Placing this check BEFORE
        # _handle_inner_loop_detection is critical: that helper can RAISE
        # (inner_loop_exhausted) when the loop budget is hit, which would otherwise escape
        # this handler and suppress the terminal branch.
        if state.retry_count >= max_attempts:
            # B-fix-1 (plan §3 B): was `>`. The per-attempt increment bumps
            # retry_count for EVERY non-loop exception, so after max_attempts
            # failures retry_count == max_attempts and the `while
            # retry_count < max_attempts` loop guard exits the loop — `>` was
            # therefore UNREACHABLE, and control fell through to the
            # `[SYSTEM ERROR: Empty LLM response]` branch with last_output=None.
            # Any plain-raising exception that exhausted the retry budget
            # (slot timeouts included) produced a useless message. `>=` makes
            # this informative terminal branch actually reachable.
            error_msg = str(e).split('\n')[0] if e else 'Unknown error'
            # Last-resort loop recovery: when the inner-loop budget is spent, a
            # max-fraction forced compression shortens the context — exactly what
            # breaks a character-run loop — so when it actually runs, refresh the LLM
            # working set, reset the retry budget, and return False so the caller
            # re-enters with the shorter context instead of ending the turn (bounded by
            # _LOOP_RECOVERY_MAX_RESUMES). The aborted attempt's telemetry 'end' already
            # fired in _abort_llm_stream and the next attempt records a fresh 'start', so
            # no 'end' is recorded on this resumed path.
            # BUG_0666: the sub-turn's flag term sits adjacent to `not ephemeral` so it
            # short-circuits BEFORE the side-effecting `_fire_loop_recovery_compression`
            # term (that call would itself run forced compression on the summarized
            # instance — exactly the pool mutation we must never reach).
            if (not ephemeral and not getattr(instance, '_summary_sub_turn', False)
                    and isinstance(e, CharacterRunDetected)
                    and 'inner_loop_exhausted' in error_msg
                    and state.loop_recovery_count < _LOOP_RECOVERY_MAX_RESUMES
                    and self._fire_loop_recovery_compression(instance, inst_name)):
                state.loop_recovery_count += 1
                state.retry_count = 0
                state.loop_retry_count = 0
                _rc_messages: List[Message] = []
                # Preserve object identity with caller's list
                llm_messages.clear()
                self._rebuild_working_set(_rc_messages, llm_messages, inst_name)
                logger.info(f"[LOOP-RECOVERY] Resuming {inst_name} with the compressed context "
                            f"(recovery {state.loop_recovery_count}/{_LOOP_RECOVERY_MAX_RESUMES})")
                yield Message(
                    role=ASSISTANT,
                    content=(f"[RETRYING] LLM generation loop detected (exceeded {max_attempts} "
                             f"max attempts){_LOOP_RECOVERY_FALLBACK_NOTE}; retrying with the "
                             f"compressed context."))
                return False

            # Telemetry: record LLM call end for exhausted retries (non-blocking).
            # Deferred past the recovery branch above so a resumed attempt does not
            # prematurely close the in-flight call.
            self._record_telemetry_event(inst_name, 'end', output_tokens_est=0)
            # Give clearer message for loop detection failures.
            if isinstance(e, CharacterRunDetected) and 'inner_loop_exhausted' in error_msg:
                display_msg = f"LLM generation loop detected (exceeded {max_attempts} max attempts)"
            elif isinstance(e, CharacterRunDetected):
                display_msg = f"LLM generation loop detected (tried {max_attempts} times)"
            elif isinstance(e, MaxTokenExceeded):
                display_msg = f"LLM exceeded token limit (tried {max_attempts} times)"
            elif isinstance(e, ContextWindowExceeded):
                display_msg = f"LLM context window exceeded (tried {max_attempts} times)"
            else:
                # Terminal LLM failure — build a human-readable, multi-line message from
                # the router's structured .endpoint_failures (plan §3.4). The log line uses
                # a compact digest so the full concatenated stack dumps are never re-printed.
                display_msg = build_terminal_message(e, max_attempts)
            logger.error(f"[ENDPOINT_RETRY] [LLM_TERMINAL_EXHAUSTED] LLM call failed for {inst_name} "
                         f"after {max_attempts} retry attempts: {summarize_exhaustion(e)}")
            # Deduped full traceback at DEBUG — this is the user-visible failure point.
            if TB_DEDUP.should_log_full_tb(TB_DEDUP.get_tb_key(e)):
                logger.debug(f"[ENDPOINT_RETRY] Full traceback for terminal LLM failure "
                             f"({inst_name}):\n{traceback.format_exc()}")
            yield Message(role=ASSISTANT, content=f"[SYSTEM ERROR: {display_msg}]")
            state.error_already_yielded = True
            return True

        # Handle inner-loop detection: budget check and endpoint advancement.
        # Placed AFTER the terminal check above so that an inner_loop_exhausted raise
        # from _handle_inner_loop_detection cannot suppress the terminal branch (BUG_0203 F5).
        # Only reached for non-exhausted loop exceptions on non-first attempts.
        if not _is_first_attempt and isinstance(e, (CharacterRunDetected, MaxTokenExceeded, ContextWindowExceeded)):
            self._handle_inner_loop_detection(instance, e, state.retry_count, state.loop_retry_count, max_attempts)

        # Classify error type using centralized policy (Phase 4a)
        error_type = classify_error(e)

        # Telemetry: record LLM call end for failed retry attempt before continuing (non-blocking)
        # Skip for fatal errors — they have their own end call below
        if error_type != 'fatal':
            self._record_telemetry_event(inst_name, 'end', output_tokens_est=0)

        if error_type == 'fatal':
            # Telemetry: record LLM call end for fatal error (non-blocking)
            self._record_telemetry_event(inst_name, 'end', output_tokens_est=0)
            # D-7 wording guard: a terminal stop (SlotCancelled /
            # AgentTerminatedError) is not an LLM failure — break
            # silently without yielding a SYSTEM ERROR line.
            try:
                _is_stop = self._is_terminal_stop(inst_name)
            except AttributeError:
                _is_stop = False
            if _is_stop:
                logger.info(f"[ENDPOINT_RETRY] Fatal classification for {inst_name} "
                            f"is a terminal stop — no SYSTEM ERROR emitted")
                state.error_already_yielded = True
                return True
            error_msg = str(e).split('\n')[0] if e else 'Unknown error'
            logger.warning(f"[ENDPOINT_RETRY] LLM call failed for {inst_name} with non-retryable "
                           f"error: {summarize_exhaustion(e)}")
            yield Message(role=ASSISTANT, content=f"[SYSTEM ERROR: LLM call failed — {error_msg}]")
            state.error_already_yielded = True
            return True

        # BUG_0741: an error raised out of the already-started stream does NOT advance
        # the cursor today, so the engine-level retry re-enters call_with_fallback at
        # cursor 0 -> same head endpoint -> same deterministic failure. Advance so the
        # next attempt lands on a DIFFERENT endpoint.
        # The midstream_error flag (set in _stream_llm_attempt) means "any error after
        # >=1 chunk was pulled" — not only provider/connection errors: it is False when
        # no chunk was pulled (sticky-sync re-raise / get_endpoint_chain ValueError /
        # router-aggregated exhaustion / ServerBusyError, none of which iterate the
        # generator). Skip the inner-loop types conservatively to avoid double-advancing
        # when _handle_inner_loop_detection already did: that handler advances only for
        # MaxTokenExceeded / ContextWindowExceeded / CharacterRunDetected with
        # detection_reason starting 'character run', and only on non-first attempts.
        _midstream_advanced = False
        if state.midstream_error and not isinstance(e, (CharacterRunDetected, MaxTokenExceeded, ContextWindowExceeded)):
            _router = getattr(self.pool, 'api_router', None)
            if _router is not None:  # router-less llm.chat path (test-only): no chain to fail over
                _agent_type = getattr(instance, 'agent_class', '') or 'generalist'
                _preferred_ep_id = _preferred_endpoint_id_for(instance)
                _from_ep = _inner_loop_endpoint_head(_router, _agent_type, inst_name, _preferred_ep_id)  # BEFORE rotation
                try:
                    new_pos = _router.advance_instance_endpoint(inst_name)
                    _midstream_advanced = True
                    _to_ep = _inner_loop_endpoint_head(_router, _agent_type, inst_name, _preferred_ep_id)  # AFTER rotation
                    logger.warning(f"[MIDSTREAM_FAILOVER] {inst_name}: mid-stream error advanced endpoint cursor "
                                   f"to position {new_pos} ({_from_ep or 'unknown'} -> {_to_ep or 'unknown'}); "
                                   f"next attempt uses a different endpoint")
                except Exception as exc:  # advance must never break the retry path
                    logger.debug(f"[BUG0741] cursor advance failed for '{inst_name}': {exc}")

        # Calculate exponential backoff delay with jitter using centralized policy (Phase 4a)
        backoff = calculate_backoff(state.retry_count, retry_policy)

        # Only claim "new endpoint" when cursor was actually advanced.
        # Matches _handle_inner_loop_detection logic: character-run and max-token
        # advance the cursor; other detections (sentence, ngram, block, entropy)
        # retry the same endpoint. Non-inner-loop errors also retry same endpoint.
        _det_reason = getattr(e, 'detection_reason', '')
        advancing_endpoint = _midstream_advanced or isinstance(
            e, (MaxTokenExceeded, ContextWindowExceeded)) or (isinstance(e, CharacterRunDetected) and
                                                              _det_reason.startswith('character run'))
        endpoint_str = ' with new endpoint' if advancing_endpoint else ''

        logger.warning(
            f"[ENDPOINT_RETRY] LLM call failed for {inst_name}, retry {state.retry_count}/{max_attempts}. "
            f"Retrying in {backoff:.1f}s{endpoint_str}... {summarize_exhaustion(e)}")

        # Signal retry to UI before blocking on sleep (pass the error so the message
        # names the actual cause — e.g. "server error (HTTP 502)" instead of a generic
        # "Connection lost"; plan §3.5).
        yield self._make_retrying_message(instance, state.retry_count, max_attempts, backoff, error=e)

        # Phase 1: Fix A2 — don't sleep past the wall-clock deadline. If there's
        # no time left, abort now; otherwise cap the backoff to what remains so
        # the next iteration's top-of-loop check fires promptly.
        _remaining = deadline - time.monotonic()
        if _remaining <= 0:
            yield Message(
                role=ASSISTANT,
                content=(
                    f"[SYSTEM ERROR: LLM call exceeded {LLM_CALL_DEADLINE_SECONDS}s wall-clock deadline]"))
            state.error_already_yielded = True
            return True
        # D-7: re-check stop before sleeping — a stop that did not
        # close the generator would otherwise sleep and retry.
        try:
            _terminal = self._is_terminal_stop(inst_name)
        except AttributeError:
            _terminal = False   # test doubles may lack pool
        if _terminal:
            logger.info(f"[ENDPOINT_RETRY] Aborting retry for {inst_name} — terminal stop "
                        f"(error was: {summarize_exhaustion(e)})")
            state.error_already_yielded = True
            return True
        time.sleep(min(backoff, _remaining))
        yield None
        return False

    # ═══════════════════════════════════════════════════════════════════════

    def _handle_fallback_compression_rounds(
        self,
        instance: AgentInstance,
        inst_name: str,
        llm_messages: List[Message],
        fcr: FallbackCompressionRequired,
    ) -> None:
        """Run smart slice-first fallback compression rounds after context overflow.

        Extracted verbatim from _execute_llm_call_with_retry. Returns when the caller
        should continue the outer retry loop; raises the same terminal exceptions as
        before. The caller handles the missing-instance retry increment.
        """
        # Clear streaming responses under lock (matching existing pattern)
        with instance._compression_lock:
            instance._streaming_responses = []

        logger.info(f"[FALLBACK_COMPRESSION] Starting smart slice-first iterative compression "
                    f"for {inst_name} after context-exceeded on '{fcr.failed_endpoint}'.")

        agent_type = fcr.agent_type

        # BUG_0203 (F3): track the resolved endpoint limit across rounds so the
        # round-exhaustion else-branch can decide between a safe truncation
        # fallback (limit known) and the documented ContextWindowExceeded raise
        # (no limit anywhere — the infinite-loop escape hatch).
        next_limit = 0

        for round_num in range(1, FALLBACK_COMPRESSION_MAX_ROUNDS + 1):
            logger.debug(f"[FALLBACK_COMPRESSION] === Round {round_num}/{FALLBACK_COMPRESSION_MAX_ROUNDS} "
                         f"for {inst_name} ===")

            # Stop-check at the TOP of each round: after a user Stop
            # (or generation supersede), do NOT spawn another compressor.
            # Raise AgentTerminatedError — the outer retry loop treats it
            # as a clean abort signal (no retry, no error message), so the
            # turn ends normally instead of exhausting rounds into a
            # spurious ContextWindowExceeded.
            if self._is_terminal_stop(inst_name):
                logger.info(f"[FALLBACK_COMPRESSION] Fallback compression aborted by stop "
                            f"before round {round_num} for {inst_name}.")
                raise AgentTerminatedError(inst_name)

            # Check overfeeding before each round
            conv = self.pool.get_conversation(inst_name)
            if not conv:
                logger.error(f"[FALLBACK_COMPRESSION] No conversation found for {inst_name}")
                break

            messages = []
            llm_messages.clear()  # Preserve object identity with caller's list
            self._rebuild_working_set(messages, llm_messages, inst_name)

            if not llm_messages:
                logger.error(f"[FALLBACK_COMPRESSION] Empty working set for {inst_name}")
                break

            # BUG_0203 (F3): resolve the endpoint limit at the top of each round
            # so the round-exhaustion else-branch can decide between a safe
            # truncation fallback (limit known) and the ContextWindowExceeded
            # raise (no limit anywhere — the infinite-loop escape hatch).
            try:
                _chain = self.pool.api_router.get_endpoint_chain(agent_type, instance_name=inst_name)
                if _chain:
                    next_limit = _chain[0].get('max_input_tokens') or 0
            except Exception:
                pass

            if self.compression_handler.check_overfeeding(instance, llm_messages):
                logger.warning(f"[FALLBACK_COMPRESSION] Overfeeding detected for {inst_name} "
                               f"at round {round_num}. Raising ContextWindowExceeded.")
                raise ContextWindowExceeded(
                    f"Overfeeding detected during fallback compression for {inst_name} "
                    f"(context exceeded on '{fcr.failed_endpoint}')") from fcr

            # Get compressor's available window (same logic as core.py lines 131-163)
            available_for_messages = None
            try:
                comp_chain = self.pool.api_router.get_endpoint_chain('Compressor')
                max_compressor_tokens = 0
                for cfg in comp_chain:
                    ep_limit = cfg.get('max_input_tokens', 0)
                    if ep_limit and ep_limit > max_compressor_tokens:
                        max_compressor_tokens = ep_limit

                # Fallback: check compressor agent config directly if endpoint chain lookup fails
                if not max_compressor_tokens:
                    comp_agent = self.pool.get_agent('Compressor')
                    if comp_agent:
                        max_tokens = None
                        if hasattr(comp_agent, 'llm') and hasattr(comp_agent.llm, 'generate_cfg'):
                            max_tokens = comp_agent.llm.generate_cfg.get('max_input_tokens')
                        elif hasattr(comp_agent, 'llm') and hasattr(comp_agent.llm, 'cfg'):
                            max_tokens = comp_agent.llm.cfg.get('max_input_tokens')
                        if max_tokens:
                            max_compressor_tokens = max_tokens

                if max_compressor_tokens:
                    # Reserve the compressor's output budget (default_llm_cfg.max_output_tokens,
                    # ~4k, UI-tunable) so the compressed chunk + its output fits in the
                    # compressor window. Replaces the old 0.85 safety factor (BUG_0492).
                    _router_cfg = getattr(getattr(self.pool, 'api_router', None), 'default_llm_cfg', None)
                    _reserve = 0
                    if isinstance(_router_cfg, dict):
                        _reserve = _router_cfg.get('max_output_tokens') or _router_cfg.get('max_tokens') or 0
                    available_for_messages = int(max_compressor_tokens - _reserve)
            except Exception as e:
                logger.debug(f"[FALLBACK_COMPRESSION] Could not determine compressor window: {e}")

            # Get active set for slicing
            history = self.pool.get_conversation(inst_name)
            active_start_idx, active_set, latest_summary_idx = (
                self.pool.get_compression_target_set_from_conversation(inst_name, history))

            if not active_set or len(active_set) < 3:
                logger.warning(
                    f"[FALLBACK_COMPRESSION] Active set too small ({len(active_set) if active_set else 0}) "
                    f"for safe compression at round {round_num}.")
                break

            # Use helper to find a slice that fits the compressor window.
            slice_result = self._find_compression_slice(
                active_set=active_set,
                history=history,
                active_start_idx=active_start_idx,
                latest_summary_idx=latest_summary_idx,
                compressor_window=available_for_messages,
                min_fraction=FALLBACK_COMPRESSION_MIN_SLICE_FRACTION,
            )

            if slice_result is None:
                logger.error(f"[FALLBACK_COMPRESSION] Could not find a slice that fits compressor window "
                             f"for {inst_name} at round {round_num}. Giving up.")
                raise ContextWindowExceeded(
                    f"Smart slicing failed for {inst_name}: no slice of active history "
                    f"fits the compressor's context window. Cannot compress further.") from fcr

            final_fraction, discard_count, _target_messages = slice_result

            # Invoke compression with the validated fraction.
            # Lazy import to avoid circular dependency (see module-level comment).
            try:
                from agent_cascade.compression.core import compress_context as _compress_local

                result = _compress_local(
                    agent_pool=self.pool,
                    target_agent_name=inst_name,
                    fraction=final_fraction,
                    mode='auto',
                    force=True,
                    engine=self,  # BUG_0631: in-loop fallback caller holds the live KV prefix
                )

                if not result.success:
                    logger.warning(f"[FALLBACK_COMPRESSION] Round {round_num} compression failed for "
                                   f"{inst_name}: {result.error}. Trying next round.")
                    continue

                # Compression succeeded — rebuild working set from compressed pool state
                self._rebuild_working_set(messages, llm_messages, inst_name)

                # Update instance metadata (matching execute_force_compression pattern)
                instance.compression_summary = result.summary_text
                conv = self.pool.get_conversation(inst_name)
                if conv:
                    for idx, msg in enumerate(conv):
                        c = msg_field(msg, 'content', '')
                        if isinstance(c, str) and '<context_summary>' in c:
                            instance.latest_marker_index = idx

                logger.debug(
                    f"[FALLBACK_COMPRESSION] Round {round_num} succeeded for {inst_name}: "
                    f"fraction={final_fraction:.4f}, discarded {result.messages_discarded} messages, "
                    f"tokens {result.tokens_before} → {result.tokens_after}")

                # ── Sync JSONL logger to match the compressed pool (root-cause fix) ──
                # compress_context() rewrote instance.conversation (the pool) but does NOT
                # touch the JSONL logger — that is the caller's responsibility. The forced
                # path calls _sync_logger_after_compression(); the fallback path previously
                # did not, so after a successful round the pool was compressed while the
                # log still held the OLD large history. Any path reading back from the log
                # (recovery at handler.py:140-149, session reload) then re-inflated the pool
                # → context-exceeded re-fired next turn → infinite loop.
                #
                # Order matters (see handler._sync_logger_after_compression docstring): sync
                # BEFORE appending the notification below — reset_history(rewrite=True) would
                # otherwise double-log it. A sync failure must NOT abort the retry loop.
                try:
                    # Unconditional call: self.compression_handler is always set on the engine
                    # (core.py constructor) and a None handler would be caught by this try/except.
                    self.compression_handler._sync_logger_after_compression(
                        inst_name,
                        instance.agent_class,
                        'fallback compression',
                        instance,
                    )
                except Exception as sync_err:
                    # Best-effort: reset_history(rewrite=True) is a single non-atomic write, so on
                    # failure the JSONL may be left half-written / out of sync with the pool. We do
                    # not make it atomic (larger, higher-risk change); log loudly instead so operators
                    # know recovery/reload could re-inflate. The retry loop continues regardless.
                    logger.warning(
                        f"[FALLBACK_COMPRESSION] Logger sync after compression FAILED for "
                        f"{inst_name}: {sync_err}. The JSONL log may now be out of sync with the "
                        f"compressed pool (possibly half-written) — recovery/reload could "
                        f"re-inflate it. Continuing retry.")

                # Push a UI stream update so the trimmed (compressed) working set paints in the
                # browser. Mirrors the manual/forced/tool paths (compression/handler.py:1241),
                # which already call push_periodic_update; the automatic in-loop fallback path
                # previously pushed nothing, so the UI stayed frozen on the pre-compression
                # history until the turn committed. Best-effort: a push failure must not abort
                # the retry loop.
                try:
                    self.stream_publisher.push_periodic_update(
                        instance.parent_instance or inst_name)
                except Exception:
                    pass

                # Post-compression check: does compressed payload fit next endpoint?
                try:
                    chain = self.pool.api_router.get_endpoint_chain(agent_type, instance_name=inst_name)
                    if chain:
                        # `or 0` tolerates a literal None (e.g. "max_input_tokens": null in config).
                        next_limit = chain[0].get('max_input_tokens') or 0

                        # FIX (trigger b): when the router chain reports no limit
                        # (max_input_tokens == 0, e.g. no endpoint assigned / default cfg),
                        # fall back to the context size dynamically detected on the agent's
                        # LLM instance (llm/oai.py sets generate_cfg['max_input_tokens']).
                        # This mirrors the compressor-window lookup above and avoids the old
                        # "no limit → assume it fits" path that never verified against the
                        # real server limit. Only when BOTH are unavailable do we assume fit.
                        if next_limit <= 0:
                            detected_limit = None
                            try:
                                _llm = getattr(instance, 'llm', None)
                                if _llm is not None and hasattr(_llm, 'generate_cfg'):
                                    detected_limit = _llm.generate_cfg.get('max_input_tokens')
                                elif _llm is not None and hasattr(_llm, 'cfg'):
                                    detected_limit = _llm.cfg.get('max_input_tokens')
                            except Exception:
                                detected_limit = None
                            if detected_limit and detected_limit > 0:
                                next_limit = int(detected_limit)
                                logger.debug(
                                    f"[FALLBACK_COMPRESSION] Next endpoint has no max_input_tokens; "
                                    f"using LLM-instance detected limit {next_limit} for {inst_name}.")

                        if next_limit > 0:
                            # Full message stats (reasoning, tool_calls, template overhead) —
                            # prevents the undercount that caused "chain of compressions".
                            estimated = sum(get_message_stats(msg)['tokens'] for msg in llm_messages)

                            logger.debug(
                                f"[FALLBACK_COMPRESSION] Post-compression check for {inst_name}: "
                                f"estimated ~{estimated} tokens vs next endpoint limit {next_limit}")

                            if estimated <= next_limit * 0.95:  # 5% safety margin
                                # Payload fits — inject notification and resume agent
                                from agent_cascade.compression.handler import CompressionHandler
                                # Denominator priority: next_limit (the endpoint we are about to
                                # resume against, and the same number the 95% gate above used) must
                                # win over instance._allocated_max_input_tokens — that attribute is a
                                # per-call cache of the PREVIOUS request's budget, possibly a different
                                # endpoint's entirely. Deliberately NOT routed through
                                # measure_context_usage: its denominator is endpoint-relative by
                                # construction, and _get_effective_limit would report the CURRENT
                                # endpoint's limit, contradicting the 95% gate printed above.
                                max_tokens = next_limit or instance._allocated_max_input_tokens or 0
                                notif_msg = Message(role=USER,
                                                    content=CompressionHandler._format_compression_feedback(
                                                        'fallback', 0, estimated, max_tokens))
                                self._append_and_log(instance, notif_msg)

                                # Resume all instances (compression may have halted them)
                                try:
                                    self.pool.resume_all_instances()
                                except Exception:
                                    pass

                                logger.info(f"[FALLBACK_COMPRESSION] Payload fits next endpoint after "
                                            f"{round_num} compression round(s). Resuming {inst_name}.")

                                # Continue outer retry loop with compressed messages
                                break
                            else:
                                logger.warning(
                                    f"[FALLBACK_COMPRESSION] Compressed payload (~{estimated} tokens) "
                                    f"still exceeds next endpoint limit ({next_limit}). "
                                    f"Continuing to round {round_num + 1}...")
                        else:
                            # No limit from the router chain AND no detected limit on the LLM
                            # instance — we cannot verify the payload against any real server
                            # limit. Do NOT silently "assume it fits" here: that was exactly the
                            # escape hatch that caused the original infinite loop (the payload
                            # was accepted without ever being checked, then re-fired context-
                            # exceeded on the next turn). Instead log a WARNING and do NOT break —
                            # fall through to the outer retry loop's `continue` so the LLM call is
                            # retried with the now-compressed payload. If it still exceeds the real
                            # (unknown) limit, FallbackCompressionRequired re-fires and the existing
                            # context-exceeded guard drives another compression round. This path is
                            # therefore bounded by FALLBACK_COMPRESSION_MAX_ROUNDS — no infinite loop.
                            logger.warning(
                                f"[FALLBACK_COMPRESSION] Next endpoint has no max_input_tokens configured "
                                f"and no detected limit on the LLM instance for {inst_name}. Cannot verify "
                                f"compressed payload size; NOT assuming it fits. Retrying so the "
                                f"context-exceeded guard re-checks against the real limit.")
                except Exception as chain_err:
                    # Non-fatal — continue retry anyway
                    logger.debug(
                        f"[FALLBACK_COMPRESSION] Could not verify next endpoint limit for {inst_name}: "
                        f"{chain_err}. Continuing retry.")
                    break

            except ContextWindowExceeded:
                raise
            except AgentTerminatedError:
                # Stop landed DURING the compression call (e.g. the
                # compressor invoker aborts on pool.stopped). Propagate
                # immediately — do not log as a compression failure or
                # burn another round after the user pressed Stop.
                raise
            except Exception as comp_err:
                logger.error(
                    f"[FALLBACK_COMPRESSION] Round {round_num} raised exception for {inst_name}: "
                    f"{comp_err}",
                    exc_info=True)
                # Continue to next round

            # After each round, check if we should trigger automatic forced compression
            # via the normal pre-LLM checks (usage_pct > 95%). The retry loop will
            # naturally hit _pre_llm_checks on the next iteration if needed.

        else:
            # BUG_0203 (F3): Exhausted all compression rounds without success.
            if next_limit > 0:
                # A target limit exists — do a safe deterministic TRUNCATION fallback
                # (drop the oldest active messages to fit the target fraction, no LLM call)
                # so the caller's context stays bounded and the turn can continue.
                # Note: next_limit is used only as a boolean gate (limit exists vs. not);
                # the truncation itself is fraction-based, NOT guaranteed to fit the
                # resolved endpoint limit exactly.
                logger.warning(
                    f"[FALLBACK_COMPRESSION] [COMPRESSION_TRUNCATION_FALLBACK] Exhausted "
                    f"{FALLBACK_COMPRESSION_MAX_ROUNDS} compression rounds for {inst_name} "
                    f"(limit={next_limit}); applying deterministic truncation fallback.")
                from agent_cascade.compression.core import truncate_context_for_fallback as _truncate_local
                trunc_result = _truncate_local(agent_pool=self.pool, target_agent_name=inst_name)
                if trunc_result.success:
                    self._rebuild_working_set(messages, llm_messages, inst_name)
                    logger.info(
                        f"[FALLBACK_COMPRESSION] [COMPRESSION_TRUNCATION_FALLBACK] Truncated "
                        f"{trunc_result.messages_discarded} messages for {inst_name}; "
                        f"context is now bounded. Continuing with the existing payload.")
                else:
                    logger.warning(
                        f"[FALLBACK_COMPRESSION] [COMPRESSION_TRUNCATION_FALLBACK] Truncation "
                        f"fallback failed for {inst_name}: {trunc_result.error}. Continuing "
                        f"with the current payload.")
                return
            else:
                # No limit configured anywhere — the truncation target is undefined.
                # Preserve the documented ContextWindowExceeded raise (the infinite-loop
                # escape hatch). Without a target to truncate to, the safe bounded outcome
                # is to raise, NOT to silently succeed with an unbounded payload.
                logger.warning(
                    f"[FALLBACK_COMPRESSION] Exhausted {FALLBACK_COMPRESSION_MAX_ROUNDS} "
                    f"compression rounds for {inst_name} with no endpoint limit configured; "
                    f"raising ContextWindowExceeded (no-limit escape hatch).")
                raise ContextWindowExceeded(
                    f"Iterative compression exhausted ({FALLBACK_COMPRESSION_MAX_ROUNDS} rounds) "
                    f"for {inst_name} and no endpoint limit is configured to truncate to.")

        # If we got here, compression succeeded and payload fits — continue retry loop
        # llm_messages has been updated in-place by _rebuild_working_set

        # Guard: ensure llm_messages identity matches _cached_llm_messages to prevent stale payload.
        if instance._cached_llm_messages is not llm_messages:
            logger.warning(
                f"[FALLBACK_COMPRESSION] llm_messages identity diverged from "
                f"_cached_llm_messages for {inst_name} "
                f"(id={id(llm_messages)} vs id={id(instance._cached_llm_messages)}). "
                f"Next turn may send stale payload.")
        return

    def _call_llm_with_injection(self, instance: AgentInstance, llm_messages: List[Message],
                                 *, ephemeral: bool = False) -> Iterator[Message]:
        """Delegate to retry logic — now ~15 lines.

        Extracted core logic to _execute_llm_call_with_retry() - Phase 3.6

        Args:
            instance: Agent instance making the call
            llm_messages: Messages to send to LLM
            ephemeral: True for a non-logged helper call (self-compression); see
                ``_execute_llm_call_with_retry`` for the isolation contract.

        Yields:
            Message objects from LLM response
        """
        inst_name = instance.instance_name
        template = self.pool.get_template(instance.agent_class)
        if not template:
            yield Message(role=ASSISTANT, content=f"[SYSTEM ERROR: No template for {instance.agent_class}]")
            return

        # Get active functions (tool schemas) from template
        active_functions = _get_active_functions_from_template(template, instance, pool=self.pool)

        # Delegate to extracted method - Phase 3.6
        yield from self._execute_llm_call_with_retry(
            instance, llm_messages, template, active_functions, ephemeral=ephemeral)

    @staticmethod
    def _build_merged_cfg(llm, instance, endpoint_cfg: dict = None) -> dict:
        """Merge config layers: template defaults → user override → endpoint sampler override.

        When an endpoint has custom sampling enabled (use_custom_sampling=True), its
        sampler parameters take final precedence over the global UI settings so that
        per-endpoint sampling values are not silently overwritten.

        When custom sampling is DISABLED for the used endpoint, stale sampling params
        from lower layers (template defaults / UI overrides) are stripped out to prevent
        them from leaking into the LLM call.
        """
        merged = {}
        if getattr(llm, 'generate_cfg', None):
            merged.update(llm.generate_cfg)  # Layer 1: template defaults
        override = getattr(instance, '_generate_cfg_override', None)
        if override is not None:
            merged.update(override)  # Layer 2: user override

        # Inject pool-level settings that are read by LLM preprocessing but not sent to API.
        # These live in pool.llm_cfg (set via config handlers) and must be available in
        # generate_cfg for _preprocess_messages to consume them.
        # AgentInstance carries the back-reference as `_pool_ref` (set by
        # pool/lifecycle.py, lifecycle_manager.py and session restore). `_pool`/`pool`
        # are kept as legacy fallbacks; neither is set on modern instances.
        pool = (getattr(instance, '_pool_ref', None) or getattr(instance, '_pool', None)
                or getattr(instance, 'pool', None))
        live_llm_cfgs = []
        if pool:
            # Persisted General Settings LLM config (api_endpoints.json::default_llm_cfg).
            router_cfg = getattr(getattr(pool, 'api_router', None), 'default_llm_cfg', None)
            if isinstance(router_cfg, dict):
                live_llm_cfgs.append(router_cfg)
            pool_cfg = getattr(pool, 'llm_cfg', None)
            if isinstance(pool_cfg, dict):
                live_llm_cfgs.append(pool_cfg)
                for key in ('max_images_for_llm',):
                    if key in pool_cfg:
                        merged[key] = pool_cfg[key]

        if endpoint_cfg:
            # Strip stale params when custom sampling disabled
            use_custom = endpoint_cfg.get('_use_custom_sampling', True)
            if not use_custom:
                merged = {k: v for k, v in merged.items() if k not in SAMPLING_AND_LIMIT_KEYS}
            merged.update(endpoint_cfg)  # Layer 3: endpoint config (sampler params win)

        # Debug raw-POST capture (`log_api_post`) is a top-level General Settings LLM key
        # persisted to api_router.default_llm_cfg — it is NOT copied into pool.llm_cfg, so
        # the max_images_for_llm loop above never sees it. Lift the live value here so
        # llm/oai.py can pop it (never sent to the model) and dump the request body.
        # Only backends implementing the capture receive it: SDK-based backends pass
        # **generate_cfg verbatim and would reject the unknown kwarg.
        if getattr(llm, 'support_log_api_post', False):
            for source in live_llm_cfgs:
                if 'log_api_post' in source:
                    merged['log_api_post'] = bool(source['log_api_post'])
                    break
        else:
            merged.pop('log_api_post', None)

        # Per-instance prompt-cache routing key (BUG_0788): inject the instance's stable
        # key for OAI-compatible backends only (local backends forward **generate_cfg into
        # their own generate API and would reject it). Explicit non-empty values from the
        # template / instance override / endpoint layers win; an explicit key nested in
        # endpoint extra_body also suppresses the top-level injection.
        if getattr(llm, 'support_prompt_cache_key', False):
            explicit = merged.get('prompt_cache_key')
            has_explicit = isinstance(explicit, str) and bool(explicit.strip())
            extra_body = merged.get('extra_body')
            if isinstance(extra_body, dict):
                nested = extra_body.get('prompt_cache_key')
                if isinstance(nested, str) and nested.strip():
                    has_explicit = True
            if not has_explicit:
                key = getattr(instance, 'prompt_cache_key', '')
                if isinstance(key, str) and key.strip():
                    merged['prompt_cache_key'] = key

        return merged

    @staticmethod
    def _store_allocated_max_input_tokens(instance, cfg: dict) -> None:
        """Store validated max_input_tokens in instance for compression tracking."""
        val = cfg.get('max_input_tokens')
        if isinstance(val, int) and val > 0:
            instance._allocated_max_input_tokens = val

    def _execute_llm_call(self, instance: AgentInstance, template, messages: List[Message],
                          active_functions) -> Iterator[List[Message]]:
        """Execute the actual LLM API call via api_router with failover.

        Returns an iterator of List[Message] (each item is the accumulated response).
        """
        # Defensive: template.llm may be None for templates without LLM config
        llm = getattr(template, 'llm', None)
        if llm is None:

            def _empty_iter():
                yield [
                    Message(
                        role=ASSISTANT,
                        content=
                        f"[SYSTEM ERROR: Template '{getattr(template, 'name', instance.agent_class)}' has no LLM configured]"
                    )
                ]

            return _empty_iter()

        if self.pool.api_router and hasattr(self.pool.api_router, 'call_with_fallback'):
            # Route through API router for multi-endpoint failover

            # Derive agent type once for the entire method (used by token
            # resolution + router call)
            agent_type = instance.agent_class.lower() if hasattr(instance, 'agent_class') else 'agent'

            # Tiered model routing (BUG_0503): one routing decision per turn. Feature
            # defaults OFF → decide() returns 'strong' with model_override/endpoint_id
            # unset, so every downstream line below is byte-identical. The sticky flag
            # (instance.routed_tier) is written by llm_router / escalation sites.
            from agent_cascade import llm_router
            tier = llm_router.decide(instance, messages, self.pool)
            # BUG_0743 residual: memoize the actual decision for label-only
            # _inner_loop_endpoint_head reads; never re-derive / re-run decide.
            instance._preferred_endpoint_id = tier.endpoint_id

            # Dynamic endpoint selection based on agent's actual token
            # requirements
            allocated_tokens = None
            override = getattr(instance, '_generate_cfg_override', None)
            if override is not None and 'max_input_tokens' in override:
                val = override['max_input_tokens']
                if isinstance(val, int) and val > 0:
                    allocated_tokens = val

            # Prefer live API router data over stale template config (fixes
            # max_tokens not updating on live config changes)
            if allocated_tokens is None:
                try:
                    _tok_kwargs = {}
                    _inst_name = getattr(instance, 'instance_name', None)
                    if _inst_name:
                        _tok_kwargs['instance_name'] = _inst_name
                    _pref_id = getattr(instance, '_preferred_endpoint_id', None)
                    if _pref_id:
                        _tok_kwargs['preferred_endpoint_id'] = _pref_id
                    try:
                        val = self.pool.api_router.get_effective_max_tokens(agent_type, **_tok_kwargs)
                    except TypeError:
                        if not _tok_kwargs:
                            raise
                        val = self.pool.api_router.get_effective_max_tokens(agent_type)
                    if isinstance(val, int) and val > 0:
                        allocated_tokens = val

                        # Log endpoint allocation with stats for observability
                        prev_tokens = getattr(instance, '_allocated_max_input_tokens', 0)

                        # Try to get the active endpoint details from priority
                        # list
                        priority_ids = self.pool.api_router.get_agent_priorities(agent_type)
                        if priority_ids:
                            first_ep_id = priority_ids[0]
                            ep = self.pool.api_router.get_endpoint(first_ep_id)
                            if ep:
                                endpoint_info = {
                                    'endpoint': ep.name or first_ep_id,
                                    'api_base': ep.api_base,
                                    'model': ep.model,
                                    'max_input_tokens': val,
                                    'rate_limit_rpm': getattr(ep, 'rate_limit_rpm', 0),
                                    'rate_limit_tpm': getattr(ep, 'rate_limit_tpm', 0),
                                    'concurrency_limit': getattr(ep, 'concurrency_limit', 0),
                                }
                                if prev_tokens != val:
                                    endpoint_info['prev_max_input_tokens'] = prev_tokens
                                    logger.info(f"Endpoint allocation updated for {agent_type}: "
                                                f"{endpoint_info}")
                                else:
                                    pass  # Normal path — no need to log every successful resolution
                            else:
                                logger.debug(f"No endpoint found by ID '{first_ep_id}' for {agent_type}, "
                                             f"max_input_tokens={val}")
                        else:
                            logger.debug(f"No priorities configured for {agent_type}, "
                                         f"max_input_tokens={val}")
                except (KeyError, AttributeError, ValueError):
                    pass  # Fall through to template fallback below
                except Exception:
                    logger.warning(f"Failed to resolve max_tokens for {agent_type}, falling back to template",
                                   exc_info=True)

            # Template config as last resort (only used if no override and
            # router unavailable/empty)
            if allocated_tokens is None and getattr(llm, 'generate_cfg',
                                                    None) and 'max_input_tokens' in llm.generate_cfg:
                val = llm.generate_cfg['max_input_tokens']
                if isinstance(val, int) and val > 0:
                    allocated_tokens = val
                    logger.debug(f"Template fallback for {agent_type}: "
                                 f"max_input_tokens={val}")

            def _do_call(llm_cfg: dict) -> Iterator[List[Message]]:
                # Config merge priority (lowest → highest):
                #   1. Template LLM generate_cfg     – base defaults
                # 2. Per-instance override – user-specified values via UI
                # 3. Endpoint config from fallback chain – sampler params (when
                # use_custom_sampling=True) win
                merged_cfg = self._build_merged_cfg(llm, instance, endpoint_cfg=llm_cfg)
                merged_cfg['agent_name'] = template.name
                # BUG_0503: same-endpoint model swap (wins after layer-3 merge; consumed at
                # oai.py:620). api_base stays from llm_cfg (same-endpoint only). None at
                # default → merged_cfg byte-identical.
                if tier.model_override:
                    merged_cfg['model'] = tier.model_override
                _tel = self._telemetry()
                # Record only when the router actually ran: a 'disabled' decision keeps
                # routing_decision None so the llm_call telemetry event stays byte-identical
                # to the non-routed path when the feature is off.
                if _tel is not None and tier.reason != 'disabled':
                    _tel.record_routing_decision(instance.instance_name, tier.tier, tier.reason)
                # Cache endpoint config for state save/restore decisions.
                # This is the actual endpoint being used (may differ from template
                # due to fallbacks/load balancing), so state_ops uses this instead
                # of doing a fresh router lookup by agent_class.
                api_base = llm_cfg.get('api_base', '') or ''
                model = llm_cfg.get('model', '') or ''
                with instance._state_lock:
                    instance._last_endpoint_config = {
                        'api_base': api_base,
                        'model': model,
                        'state_save_enabled': llm_cfg.get('state_save_enabled', False)
                    }
                # Re-bind the authoritative endpoint identity now that the resolved
                # endpoint is known (BUG_0273). Supersedes the best-effort start
                # snapshot so cursor-rotation / router-fallback calls classify AND
                # display against the endpoint that actually served THIS call.
                _tel = self._telemetry()
                if _tel is not None:
                    _tel.record_llm_call_endpoint(
                        instance.instance_name,
                        _tel.cache_attribution_key(api_base, model),
                        model,
                    )
                # Store allocated max_input_tokens in instance for compression
                # check (ground-truth tracking)
                self._store_allocated_max_input_tokens(instance, merged_cfg)

                # Register token count callback to capture actual token usage
                # from LLM (ground-truth tracking)
                merged_cfg['_on_token_count'] = _make_token_count_callback(instance)

                # Register usage callback to capture response tokens at streaming layer (ground-truth tracking)
                _telemetry_collector = getattr(self.pool, 'telemetry', None)  # Same pattern as self._telemetry() helper
                _base_usage_cb = _make_usage_callback(instance, _telemetry_collector) if _telemetry_collector is not None else None
                _fleet_limiter = getattr(self.pool.api_router, '_fleet_limiter', None)
                if _fleet_limiter is not None and settings.FLEET_RATE_LIMIT_ENABLED:
                    def _usage_with_fleet(pt: int, ct: int, details=None, _base_cb=_base_usage_cb, _fl=_fleet_limiter, _ab=api_base):
                        if _base_cb is not None:
                            _base_cb(pt, ct, details)
                        try:
                            _fl.reconcile_thread_usage(_ab, int(pt or 0) + int(ct or 0))
                        except Exception:
                            pass
                    merged_cfg['_on_usage'] = _usage_with_fleet
                elif _base_usage_cb is not None:
                    merged_cfg['_on_usage'] = _base_usage_cb

                return llm.chat(
                    messages=messages,
                    functions=active_functions,
                    stream=True,
                    delta_stream=False,
                    extra_generate_cfg=merged_cfg,
                )

            # Pass _do_call directly — call_with_fallback handles generator
            # lifecycle via finally blocks. Also pass instance_name so the router
            # can apply per-instance cursor rotation (kick to next endpoint).
            return self.pool.api_router.call_with_fallback(
                agent_type,
                _do_call,
                allocated_tokens=allocated_tokens,
                agent_instance_name=instance.instance_name,
                messages=messages,
                functions=active_functions,
                # BUG_0503: advisory preferred endpoint (None at default → omitted below).
                **({'preferred_endpoint_id': tier.endpoint_id} if tier.endpoint_id is not None else {}),
            )
        else:
            # Direct call without router — same merge priority as fallback
            # path:
            merged_cfg = self._build_merged_cfg(llm, instance)  # no endpoint config layer in direct call
            merged_cfg['agent_name'] = template.name

            # Cache endpoint config from template LLM for state save/restore decisions.
            # In direct call mode there's no router to select endpoints dynamically,
            # so we use the template's configured api_base/model. State save only works
            # if this happens to be an autoloader endpoint with state_save_enabled=True.
            api_base = getattr(llm, 'api_base', '') or ''
            model = getattr(llm, 'model', '') or ''
            with instance._state_lock:
                instance._last_endpoint_config = {
                    'api_base': api_base,
                    'model': model,
                    'state_save_enabled': False  # Direct call mode doesn't support state save config from router
                }
            # Re-bind the authoritative endpoint identity now that the resolved
            # endpoint is known (BUG_0273); direct call uses the template's
            # api_base/model, still the endpoint that actually serves the call.
            _tel = self._telemetry()
            if _tel is not None:
                _tel.record_llm_call_endpoint(
                    instance.instance_name,
                    _tel.cache_attribution_key(api_base, model),
                    model,
                )

            # Store allocated max_input_tokens in instance for compression
            # check (ground-truth tracking)
            self._store_allocated_max_input_tokens(instance, merged_cfg)

            # Register token count callback to capture actual token usage from
            # LLM (ground-truth tracking)
            merged_cfg['_on_token_count'] = _make_token_count_callback(instance)

            # Register usage callback to capture response tokens at streaming layer (ground-truth tracking)
            _telemetry_collector = getattr(self.pool, 'telemetry', None)  # Same pattern as self._telemetry() helper
            if _telemetry_collector is not None:
                merged_cfg['_on_usage'] = _make_usage_callback(instance, _telemetry_collector)

            return llm.chat(
                messages=messages,
                functions=active_functions,
                stream=True,
                delta_stream=False,
                extra_generate_cfg=merged_cfg,
            )
