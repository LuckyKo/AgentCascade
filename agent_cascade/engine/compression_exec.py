"""Engine-side compression triggering / slicing / rollback (Phase 1 module-split).

``CompressionExecMixin`` holds the fallback-compression methods of the execution
engine. Method bodies are moved VERBATIM from ``agent_cascade/execution_engine.py``;
only the class wrapper, the fallback-compression constants, and the imports needed
by these methods were added. The mixin is composed into ``ExecutionEngine`` in
:mod:`agent_cascade.engine.core`.

The bare-global call to ``compute_discard_count`` inside ``_find_compression_slice``
is preserved as-is (v3 decision: patch targets point at this true home module).
"""

from __future__ import annotations

import random
from types import SimpleNamespace
from typing import List, Optional, Tuple

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.compression.helpers import compute_discard_count, rebuild_working_set
from agent_cascade.compression.forensics import compress_phase
from agent_cascade.engine.helpers import _invalidate_token_cache
from agent_cascade.exceptions import ContextWindowExceeded
from agent_cascade.llm.schema import USER, Message
from agent_cascade.log import logger
from agent_cascade.prompts.dna import (COMPRESSION_PROMPT,
                                       LOOP_FEEDBACK_MESSAGES)
from agent_cascade.settings import CHARS_PER_TOKEN_ESTIMATE, COMPRESSION_KV_PRECHECKPOINT, COMPRESSION_KV_PRECHECKPOINT_THRESHOLD, COMPRESSION_RECOUNT_THRESHOLD, DEFAULT_MAX_INPUT_TOKENS
from agent_cascade.state_ops import save_precompression_checkpoint
from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count
from agent_cascade.utils.utils import extract_text_from_message

# ── Fallback Compression Constants ───────────────────────────────────────────
# These control the iterative "smart slice-first" compression used when an agent
# hits context window limits even on fallback endpoints. The algorithm tests
# whether a slice of history fits the compressor's window before attempting
# compression, halving the fraction until it does.

FALLBACK_COMPRESSION_MAX_ROUNDS = 5       # Maximum outer loop iterations before giving up
FALLBACK_COMPRESSION_INITIAL_FRACTION = 0.70  # Start by discarding 70% of active history
FALLBACK_COMPRESSION_MIN_SLICE_FRACTION = 0.05  # Minimum slice: prevents degenerate case where a single massive message cannot be compressed

# Exact prefix of the queued context-limit banner. Owned here (the emitter) and reused by
# _purge_stale_compression_warnings so identification and emission cannot drift apart.
CONTEXT_WINDOW_WARNING_PREFIX = '[SYSTEM WARNING: Context window at'


class CompressionExecMixin:
    """Mixin providing engine-side fallback-compression methods."""

    def _measure_usage(self, instance, llm_messages, max_tokens):
        """Measure token usage against the effective limit. Returns (current_tokens, effective_limit, usage_pct)."""
        reserve_tokens = self.pool.settings.compression_context_reserve_tokens
        effective_limit = max_tokens - reserve_tokens
        if effective_limit <= 0:
            effective_limit = max_tokens
        active_functions = self._get_active_functions_for_counting(instance)
        with instance._compression_lock:
            current_tokens = self._count_history_tokens(llm_messages, instance, functions=active_functions)
        usage_pct = (current_tokens / effective_limit * 100) if effective_limit > 0 else 0
        return current_tokens, effective_limit, usage_pct

    def _check_and_trigger_compression(
        self,
        instance: AgentInstance,
        messages: List[Message],
        llm_messages: List[Message],
        response: Optional[List[Message]] = None,
        assigned_max_tokens: Optional[int] = None
    ) -> bool:
        """Calculate usage percentage and trigger force compression if needed.

        Extracted from _pre_llm_checks() - Phase 3.8

        Uses cached ground-truth token count from last LLM call as baseline,
        then estimates delta tokens for messages added since then (tool results,
        user messages, async injections). Falls back to full recount on first
        turn. Injects warning at lower thresholds.

        Hardening behavior:
        - Always uses fresh max_tokens for threshold comparison (not stale cache)
        - Forces full recount when delta unavailable AND near threshold
        - Overrides cooldown at force threshold to prevent silent truncation
        - Raises ContextWindowExceeded on max-attempts exceeded at force threshold
        - Acquires _compression_lock around token count to prevent race with async drains

        Args:
            instance: Current agent instance
            messages: Raw conversation (passed through to _force_compression for the
                raw-log rebuild).
            llm_messages: The LLM working set — measured against the window to decide
                whether compression is needed.
            response: Optional list to append notifications for yielding (fixes compress feedback bug)
            assigned_max_tokens: Optional — the TRUE max_input_tokens of the endpoint this
                call is about to hit (post-cursor-rotation chain head). When provided and > 0,
                it takes precedence over the first-priority resolution (see reports/
                fallback-compression-misclass-investigation.md).

        Returns:
            True if compression was triggered (skip LLM call), False otherwise.

        Raises:
            ContextWindowExceeded: When max-attempts exceeded at force-threshold usage (overflow is loud, not silent)
        """
        force_threshold = self.pool.settings.compression_force_threshold
        reserve_tokens = self.pool.settings.compression_context_reserve_tokens

        # Always use fresh max_tokens — do not trust stale cache near/at threshold.
        # If resolution fails, fall back to instance cache, then the configured default.
        try:
            max_tokens_fresh = self._get_max_tokens(instance)
        except Exception:
            max_tokens_fresh = instance._allocated_max_input_tokens or DEFAULT_MAX_INPUT_TOKENS

        # Endpoint-truthful sizing (Part 2): trust the caller-supplied limit of the endpoint
        # actually about to be called over the first-priority resolution — see reports/
        # fallback-compression-misclass-investigation.md.
        if isinstance(assigned_max_tokens, int) and assigned_max_tokens > 0:
            max_tokens_fresh = assigned_max_tokens

        actual_tokens = instance._last_actual_token_count
        allocated_max = instance._allocated_max_input_tokens

        # Tool schemas are sent on every LLM call but live outside the message list;
        # include them in the full-history count so compression fires on time in
        # tool-heavy sessions. (Not added to the delta — that only covers new messages.)
        active_functions = self._get_active_functions_for_counting(instance)

        if actual_tokens > 0 and allocated_max > 0:
            # Calculate delta: messages added since last token count
            delta_start = instance._last_token_count_conversation_length
            delta_tokens = 0

            # Measure the LLM working set (llm_messages), not the raw conversation log
            # (messages): the in-memory conversation keeps the full persisted structure
            # (every compression marker at its original position) while the LLM only sees
            # the culled/sliced working set. Counting the raw log against the window would
            # wildly overcount on long sessions and force a compression on every turn.
            # instance._last_actual_token_count is already the LLM ground-truth prompt
            # count over that same working set, so the base stays aligned with the slice.
            if delta_start >= 0 and len(llm_messages) > delta_start:
                # Use a fresh dummy object to avoid corrupting the instance's
                # token count cache (_count_history_tokens updates
                # _last_token_count_conversation_length to len(llm_messages))
                dummy = SimpleNamespace(
                    _last_token_count_conversation_length=-1,
                    _cached_token_count=0
                )
                with instance._compression_lock:
                    delta_tokens = self._count_history_tokens(llm_messages[delta_start:], dummy)
            elif delta_start < 0 and actual_tokens > allocated_max * COMPRESSION_RECOUNT_THRESHOLD:
                # Cache was invalidated by appends (compression, rollback), so delta is
                # unavailable. If already near threshold, force a full recount instead
                # of trusting potentially stale estimates.
                logger.debug(
                    f"[{instance.instance_name}] Token cache invalidated near threshold "
                    f"(delta_start={delta_start}, actual={actual_tokens}/{allocated_max}), forcing recount"
                )
                with instance._compression_lock:
                    actual_tokens = self._count_history_tokens(llm_messages, instance, functions=active_functions)
                delta_tokens = 0

            current_tokens = actual_tokens + delta_tokens
            # Compute effective_limit + usage_pct for the delta path
            effective_limit = max_tokens_fresh - reserve_tokens
            if effective_limit <= 0:
                effective_limit = max_tokens_fresh
            usage_pct = (current_tokens / effective_limit * 100) if effective_limit > 0 else 0
        else:
            # Fallback: first turn or no cached data yet — count the LLM working set.
            current_tokens, effective_limit, usage_pct = self._measure_usage(
                instance, llm_messages, max_tokens_fresh)

        # COMPRESSION_KV_PRECHECKPOINT (OFF by default): once per entry into the configurable save
        # band (usage_pct > compression_kv_precheckpoint_threshold, default 90%), save a dedicated
        # L1ckp_<name> checkpoint so the later self-compression turn can restore it and hit NInfer's
        # warm prefix cache. Keyed to its OWN threshold — independent of the warning/force thresholds
        # checked below. Placed ABOVE the force branch on purpose: a single tool result can jump the
        # context past BOTH thresholds at once, and the force path returns early — so a checkpoint
        # written only after it would never fire for exactly the climb that needs it most. Once-gated
        # (not every pass through the band) and best-effort (a save failure logs and compression still
        # proceeds). Re-armed when usage drops back below the save band. No-op when the toggle is OFF.
        _preckpt_on = self._get_pool_setting(
            'compression_kv_precheckpoint', COMPRESSION_KV_PRECHECKPOINT)
        if _preckpt_on:
            _preckpt_threshold = self._get_pool_setting(
                'compression_kv_precheckpoint_threshold', COMPRESSION_KV_PRECHECKPOINT_THRESHOLD)
            if usage_pct > _preckpt_threshold:
                if not getattr(instance, '_preckpt_saved_this_window', False):
                    if save_precompression_checkpoint(instance):
                        instance._preckpt_saved_this_window = True
            elif getattr(instance, '_preckpt_saved_this_window', False):
                # Left the save band: re-arm the once-gate so the next climb re-saves a fresh warm
                # prefix. Harmless when the feature never ran (flag absent → condition False → no write).
                instance._preckpt_saved_this_window = False

        if usage_pct > force_threshold:
            inst_name = instance.instance_name
            max_attempts = self.pool.settings.compression_max_attempts

            # At >95%, if max-attempts exceeded, raise instead of silent truncation
            if instance._force_compress_count >= max_attempts:
                raise ContextWindowExceeded(
                    f"Max compression attempts ({max_attempts}) exceeded at {usage_pct:.1f}% usage "
                    f"({current_tokens}/{effective_limit} tokens). Context keeps filling faster than "
                    f"compression can reduce it."
                )

            # Ensure the warning banner is present even when force fires in the same pass
            # (a single tool result can jump context past both thresholds at once).
            if usage_pct > self.pool.settings.compression_warning_threshold:
                self._inject_compression_warning(instance, usage_pct, current_tokens, effective_limit)

            # Call _force_compression with the critical-override flag so the
            # cooldown gate in check_cooldown is bypassed (truncation risk > cost).
            return self._force_compression(instance, messages, llm_messages, usage_pct, response,
                                           force_bypass_cooldown=True)

        # Warning injection at >90% (configurable via compression_warning_threshold)
        if usage_pct > self.pool.settings.compression_warning_threshold:
            # Pass effective_limit (not the raw window) so the printed "A/B" ratio matches
            # usage_pct, which is computed against the reserve-reduced effective limit.
            self._inject_compression_warning(instance, usage_pct, current_tokens, effective_limit)

        return False


    def _force_compression(
        self, instance: AgentInstance, messages: List[Message],
        llm_messages: List[Message], usage_pct: float,
        response: Optional[List[Message]] = None,
        force_bypass_cooldown: bool = False,
        fraction: Optional[float] = None
    ) -> bool:
        """Force compress when token usage exceeds critical threshold.

        Returns True (continue loop) — note this also covers guard short-circuits
        (cooldown/overfeeding); callers needing "did it actually run" must check
        the forced-compression counter, not just the return value. ``fraction``
        optionally overrides the compression fraction for this call only.
        """

        # Phase 4.2: Delegate to compression_handler (pass response for
        # notification feedback)
        if self.compression_handler.check_cooldown(instance, llm_messages, usage_pct,
                                                   force_bypass_cooldown=force_bypass_cooldown):
            return True

        if self.compression_handler.check_overfeeding(instance, llm_messages, response):
            return True

        return self.compression_handler.execute_force_compression(instance, messages, llm_messages, usage_pct, response, fraction=fraction)


    def _proactive_compression_check(
        self,
        instance: AgentInstance,
        messages: List[Message],
        llm_messages: List[Message],
        response: Optional[List[Message]] = None,
        check_label: str = 'proactive'
    ) -> bool:
        """Check context usage after post-tool / async-drain appends and trigger compression if needed.

        Best-effort check — all exceptions are caught internally and never escape
        to callers. If compression is skipped due to cooldown/max-attempts, logs a
        warning; the pre-LLM hard guard (_check_and_trigger_compression) catches
        overflow as final backstop.

        Args:
            instance: Agent instance to check
            messages: Raw conversation list (passed through to _force_compression).
            llm_messages: LLM working set — measured for token usage and passed through
                to _force_compression for warning injection and working-set rebuild.
            response: Optional response list for streaming notifications
            check_label: Label for log messages ("post-tool", "async-drain", etc.)

        Returns:
            True iff _force_compression actually rebuilt the working set this turn.
            A threshold prediction alone (usage_pct > proactive_threshold)
            is NOT sufficient — _force_compression returns True also on cooldown /
            overfeeding guard short-circuits, and False on a fast-fail attempt, so
            the return value is confirmed via the forced-compression counter the
            cooldown gate advances (precedent: _fire_loop_recovery_compression in
            llm_call.py). A signalled-but-not-rebuilt compression leaves the
            deferred KV restore valid, so the caller must still reload it before
            the next LLM call. False when usage_pct is at/below the threshold, on
            any guard short-circuit / failure, or on any exception (fail-safe:
            the caller then still reloads).
        """
        try:
            inst_name = instance.instance_name
            proactive_threshold = self.pool.settings.compression_proactive_threshold

            max_tokens = self._get_max_tokens(instance)
            current_tokens, effective_limit, usage_pct = self._measure_usage(
                instance, llm_messages, max_tokens)

            # Inject the 90% warning banner early (after tool-result append), not just at the
            # next pre-LLM check — so a large result that pushes past 90% gets a warning before
            # the agent continues.
            if usage_pct > self.pool.settings.compression_warning_threshold:
                self._inject_compression_warning(instance, usage_pct, current_tokens, effective_limit)

            if usage_pct > proactive_threshold:
                logger.info(
                    f"[{inst_name}] {check_label} proactive check: context at {usage_pct:.1f}% "
                    f"(threshold {proactive_threshold}%), triggering compression"
                )
                count_before = getattr(instance, '_force_compress_count', 0)
                result = self._force_compression(instance, messages, llm_messages, usage_pct, response)
                count_after = getattr(instance, '_force_compress_count', 0)
                cap = getattr(self.pool.settings, 'compression_max_attempts', 100)
                if not isinstance(cap, int):
                    cap = 100
                rebuilt = bool(result) and count_after > count_before and count_after < cap
                if not rebuilt:
                    logger.warning(
                        f"[{inst_name}] {check_label} compression signalled but did not rebuild "
                        f"the working set (guard-skip/failure) at {usage_pct:.1f}% — "
                        f"deferred KV restore still valid; pre-LLM guard will catch overflow"
                    )
                return rebuilt
            return False
        except Exception as e:
            # Never let this fail the caller's path (tool execution or async drain)
            logger.debug(f"[{instance.instance_name}] {check_label} proactive compression check failed (non-fatal): {e}")
            return False


    def _inject_compression_warning(
        self, instance: AgentInstance, usage_pct: float,
        current_tokens: int, max_tokens: int
    ):
        """Queue a context-limit warning on the shared system-notification channel.

        Rides the canonical ``_tool_warnings`` queue (``_queue_tool_warning``), drained
        into the next tool result as a trailing fenced ``<system-notification>`` block — the same
        path as truncation, path-safety, safe-mode, MCP-unload, and memory-hint notices.
        The warning is therefore delivered to the model AND persisted with the tool result
        (so it survives a JSONL reload) instead of mutating the last LLM message in place,
        which was invisible to the conversation log/UI and could be lost on a rebuild.

        Injected at most once per turn: the proactive post-tool/async check and the pre-LLM
        guard (``_check_and_trigger_compression``) can each cross the warning threshold within
        one turn, each measuring a slightly different token count (e.g. 95.0% vs 95.1%), so the
        exact-string dedup in ``_queue_tool_warning`` does not collapse them. The turn counter
        (``_current_turn``, set once per run-loop iteration) is the cycle marker — if a warning
        was already injected this turn, skip.

        Cross-cycle dedup (BUG_0605), gated by ``compression_warning_band_dedup``: when ON, the
        banner also fires at most once per escalation band (``usage_pct`` floored to the
        ``compression_warning_band_size`` step, tracked in ``_last_compression_warning_bucket``)
        across turns, so a long stretch pinned above the threshold does not re-fire the banner
        every turn; it re-fires when the band changes (e.g. crossing to a higher band), preserving
        escalation urgency. When OFF (the default) the limiter is skipped and the banner re-fires
        every turn the context stays over the threshold.
        The first banner shown to an instance uses the full advisory text (``Consider saving…``);
        every later banner uses the terse form. Both forms begin with
        ``CONTEXT_WINDOW_WARNING_PREFIX`` so the stale-banner purge/replace filters keep matching.
        """
        turn = getattr(instance, '_current_turn', 0)
        band_dedup = self._get_pool_setting('compression_warning_band_dedup', False)
        # Escalation-band width (pct points) for the dedup limiter; min 1 guards a zero-modulo
        # band. Only gates when band_dedup is ON, but always read so the bucket stays well-defined.
        band_size = max(1, int(self._get_pool_setting('compression_warning_band_size', 10)))
        # Escalation band: usage percentage floored to the band step (step 10 -> 90, 100, ...).
        # When band-dedup is ON the banner fires once per band across cycles and re-fires when the
        # band changes (BUG_0605); when OFF (the default) the bucket is computed but unused, so the
        # banner re-fires every turn (per-turn gate only).
        bucket = int(usage_pct // band_size) * band_size
        first = False
        with instance._compression_lock:
            if getattr(instance, '_last_compression_warning_turn', -1) == turn:
                return
            if band_dedup and getattr(instance, '_last_compression_warning_bucket', None) == bucket:
                return
            instance._last_compression_warning_bucket = bucket
            instance._last_compression_warning_turn = turn
            first = not getattr(instance, '_context_warning_full_shown', False)
            instance._context_warning_full_shown = True
            # Replace any prior compression warning so they don't pile up across turns:
            # each turn's warning has a different percentage (91.0%, 92.0%, …) so the
            # exact-string dedup in _queue_tool_warning does not collapse them.
            instance._tool_warnings = [
                w for w in instance._tool_warnings if not w.startswith(CONTEXT_WINDOW_WARNING_PREFIX)
            ]

        if first:
            warning = (
                f"[SYSTEM WARNING: Context window at {usage_pct:.1f}% "
                f"({current_tokens}/{max_tokens} tok). "
                f"Consider saving progress notes before forced compression.]"
            )
        else:
            warning = (
                f"[SYSTEM WARNING: Context window at {usage_pct:.1f}% "
                f"({current_tokens}/{max_tokens} tok)]"
            )
        from agent_cascade.operation_manager.path_security import _queue_tool_warning
        _queue_tool_warning(self.pool, instance.instance_name, warning)


    def _purge_stale_compression_warnings(
        self, instance: AgentInstance, post_compression_usage_pct: Optional[float] = None
    ) -> None:
        """Drop a queued context-limit banner that the compression just run made stale.

        A warning queued in an earlier turn cites the pre-compression token count. Once a
        compression succeeds that figure is stale: leaving it queued decorates the next inbound
        message with a percentage that contradicts the post-compression readout (e.g. a 94.1%
        banner right after compression reported 48.7%).

        A banner queued in the SAME turn is the pre-compression notice required by BUG_0498 and
        is normally kept. It is only meaningful while the context is still genuinely above the
        warning threshold, though: if the compression dropped usage below that threshold, the
        banner is delivered after the compression citing a figure that is already moot
        (BUG_0549 — e.g. a 96.1% banner surfacing on a 52.7% context). ``post_compression_usage_pct``
        is the post-compression readout (same basis as the feedback the user sees); when it is
        known and at/below the warning threshold the same-turn banner is dropped too. When it is
        unknown the banner is kept (fail-safe: never lose the legitimate BUG_0498 notice).
        """
        current_turn = getattr(instance, '_current_turn', 0)
        with instance._compression_lock:
            warned_turn = getattr(instance, '_last_compression_warning_turn', -1)
            if warned_turn >= current_turn:
                # Same-turn banner — keep the BUG_0498 pre-compression notice unless the
                # compression has already brought usage below the warning threshold.
                if post_compression_usage_pct is None:
                    return
                settings = getattr(self.pool, 'settings', None)
                threshold = getattr(settings, 'compression_warning_threshold', None)
                if not isinstance(threshold, (int, float)):
                    return
                if post_compression_usage_pct > float(threshold):
                    return
            before = len(instance._tool_warnings)
            instance._tool_warnings = [
                w for w in instance._tool_warnings if not w.startswith(CONTEXT_WINDOW_WARNING_PREFIX)
            ]
            if len(instance._tool_warnings) < before:
                # A banner was actually dropped (stale or same-turn-now-moot). Clear the
                # escalation band so a later same-band reading is not swallowed by the
                # once-per-band gate even though this warning never reached the model (BUG_0605).
                instance._last_compression_warning_bucket = None


    def _inline_rollback_and_hint(
        self, instance: AgentInstance, inst_name: str,
        pop_count: int, reason: str,
        messages: List[Message], llm_messages: List[Message],
        response: List[Message],
    ) -> None:
        """Rollback conversation and inject a hint message inline (no exception).

        Steps:
          1. Pop N messages from instance.conversation via pool._rollback_instance
             (this also clears working set caches and syncs the logger).
          2. Append ONE USER hint message to guide the agent toward a new approach.
          3. Rebuild local working sets (messages, llm_messages) so the next turn
             uses the rolled-back state instead of stale copies.

        Args:
            instance: The AgentInstance being executed.
            inst_name: Instance name string.
            pop_count: Number of messages to remove from end.
            reason: Human-readable loop detection reason.
            messages, llm_messages, response: Working lists mutated in-place.
        """
        # Step 1: Rollback — pops N msgs, clears caches, syncs logger
        self.pool._rollback_instance(inst_name, pop_count=pop_count)

        # Step 2: Append hint message (goes to conversation + logger
        # atomically). Randomly selected from LOOP_FEEDBACK_MESSAGES.
        hint_msg = Message(
            role=USER,
            content=random.choice(LOOP_FEEDBACK_MESSAGES),
        )
        self._append_and_log(instance, hint_msg)

        # Step 3: Rebuild local working sets so the next turn sees fresh state.
        # The response list is also cleared since we're starting a new turn.
        self._rebuild_working_set(messages, llm_messages, inst_name)
        response.clear()


    # BUG_0353 capture-only phase marker. CAVEAT for forensic triage: this method is
    # the shared rebuild primitive, so ``compress=rebuild_enter`` and the
    # COMPRESS_REBUILD_ENTER bracket also fire on NON-compression rebuilds (truncation
    # auto-continue rollback, loop-detection rollback, pool recovery). A real /compress
    # rebuild runs sequentially AFTER compress_context returns (not nested under
    # compress_enter), so this site is the only capture point for the rebuild phase —
    # removing it would lose §6.2's REBUILD_ENTER bracket. Treat a lone rebuild_enter
    # bracket as "a working-set rebuild happened," corroborate against compress_enter /
    # the LLM-call bracket before attributing it to /compress.
    @compress_phase('rebuild_enter')
    def _rebuild_working_set(
        self, messages: List[Message], llm_messages: List[Message], inst_name: str
    ):
        """Rebuild both working sets from pool state after compression.

        Optimized rebuild with proper cache invalidation.

        With clean-trim model, the pool is already compact —
        we just replace our references with deepcopies of the current pool content.

        Cache Invalidation Strategy:
        - Clears token count cache in AgentInstance
        - Signals LLM to clear preprocessing cache if available

        Args:
            messages: Full conversation working set (mutated in-place)
            llm_messages: Sliced working set for LLM (mutated in-place)
            inst_name: Agent instance name to rebuild for
        """
        # Get instance for cache invalidation
        inst = self.pool.get_instance(inst_name)

        # Rebuild messages (full conversation) using shared helper
        rebuild_working_set(messages, self.pool, inst_name)

        # Rebuild llm_messages (sliced working set) — apply
        # slice_history_for_llm
        conv = self.pool.get_conversation(inst_name)
        if not conv:
            return

        # BUG_0439: carry the session-spine ToC through this post-compression re-slice too. This
        # site writes its own slice (and the surrounding logic re-stamps the instance's config
        # version), so the ToC must be applied here as well — otherwise the next turn sees a
        # length-parity break with no ToC, and the ToC must be in the single slice chokepoint.
        _render = getattr(self.pool, '_render_spine_toc', None)
        spine_toc = _render(inst_name, inst.agent_class) if (_render and inst) else ''
        sliced = self.pool.slice_history_for_llm(conv, spine_toc) if spine_toc else self.pool.slice_history_for_llm(conv)
        llm_messages.clear()
        llm_messages.extend(list(sliced))  # Already a new list from slice_history_for_llm

        # ── Cache Invalidation (after rebuild)
        # ────────────────────────────────────
        # Invalidate token count cache, LLM preprocessing cache, and sync instance
        # references so next turn sees the rebuilt working sets.
        if inst:
            inst._cached_token_count = 0
            _invalidate_token_cache(inst)  # Critical: invalidates ALL cache fields including _last_actual_token_count
            self._clear_llm_preprocess_cache(inst, inst_name)
            inst._cached_messages = messages
            inst._cached_llm_messages = llm_messages
            inst._last_config_version = self.pool._config_version

        logger.debug(
            f"Rebuilt working sets for {inst_name}: "
            f"messages={len(messages)}, llm_messages={len(llm_messages)}"
        )


    def _find_compression_slice(
        self,
        active_set: List[Message],
        history: List[Message],
        active_start_idx: int,
        latest_summary_idx: int,
        compressor_window: Optional[int],
        min_fraction: float,
    ) -> Optional[Tuple[float, int, List[Message]]]:
        """Find a slice of active history that fits within the compressor's context window.

        Iteratively halves the discard fraction starting from INITIAL_FRACTION until
        either (a) the estimated token count fits the compressor window, or
        (b) the fraction drops below min_fraction.

        Uses pre-computed cumulative token counts for O(1) slice estimation.

        Args:
            active_set: Messages eligible for compression (from get_compression_target_set_from_conversation).
            history: Full conversation history (needed when latest_summary_idx == -1 to include u0).
            active_start_idx: Index in history where active_set begins.
            latest_summary_idx: Index of last summary marker (-1 if none).
            compressor_window: Available tokens for messages in the compressor, or None to skip window check.
            min_fraction: Minimum allowed fraction (stops halving below this).

        Returns:
            Tuple of (fraction_used, discard_count, target_messages) if a valid slice is found,
            or None if no slice fits within constraints.
        """
        # Pre-compute cumulative token counts for active_set — each slice test becomes O(1).
        cum_tokens = [0] * len(active_set)
        running = 0
        for i, msg in enumerate(active_set):
            content = extract_text_from_message(msg, add_upload_info=False)
            running += qwen_count(content)
            cum_tokens[i] = running

        # Estimate prompt overhead (system prompt + compression template).
        comp_agent = self.pool.get_agent('Compressor')
        sys_prompt_tokens = 50  # reasonable default
        if comp_agent and hasattr(comp_agent, 'system_message'):
            sys_prompt_tokens = len(str(comp_agent.system_message)) // CHARS_PER_TOKEN_ESTIMATE

        prompt_template_chars = len(
            COMPRESSION_PROMPT.format(history_text='', end_instruction=''),
        )
        prompt_overhead_tokens = sys_prompt_tokens + (prompt_template_chars // CHARS_PER_TOKEN_ESTIMATE)

        # Halve fraction iteratively until slice fits or we hit the minimum.
        target_fraction = FALLBACK_COMPRESSION_INITIAL_FRACTION
        for _ in range(10):  # 10 halvings: 0.7 → ~0.0007 is more than enough headroom
            if target_fraction < min_fraction:
                logger.warning(
                    f"[FALLBACK_COMPRESSION] Fraction {target_fraction:.4f} below minimum "
                    f"{min_fraction}. Cannot find slice that fits compressor window."
                )
                return None

            discard_count = compute_discard_count(
                active_set, target_fraction, force=True, cumulative_tokens=cum_tokens)
            if discard_count <= 0:
                logger.debug(
                    f"[FALLBACK_COMPRESSION] discard_count=0 at fraction={target_fraction:.4f}, halving..."
                )
                target_fraction *= 0.5
                continue

            # Build target_messages for this fraction.
            if latest_summary_idx != -1:
                target_messages = active_set[:discard_count]
            else:
                u0_index = active_start_idx - 1
                target_messages = [history[u0_index]] + list(active_set[:discard_count])

            # Estimate tokens using cumulative array for the active_set portion.
            target_token_count = cum_tokens[discard_count - 1] if discard_count > 0 else 0
            # If u0 was prepended, count its tokens separately.
            if latest_summary_idx == -1 and len(target_messages) > discard_count:
                u0_content = extract_text_from_message(target_messages[0], add_upload_info=False)
                target_token_count += qwen_count(u0_content)

            total_estimated = target_token_count + prompt_overhead_tokens

            # Test against compressor window (if known).
            if compressor_window is not None and total_estimated > compressor_window:
                logger.debug(
                    f"[FALLBACK_COMPRESSION] Slice test FAILED at fraction={target_fraction:.4f}: "
                    f"~{total_estimated} tokens vs ~{compressor_window} available. Halving..."
                )
                target_fraction *= 0.5
                continue

            # Test passed — this slice fits the compressor's window.
            logger.debug(
                f"[FALLBACK_COMPRESSION] Slice test PASSED at fraction={target_fraction:.4f}: "
                f"~{total_estimated} tokens (discard {discard_count} messages). Proceeding."
            )
            return (target_fraction, discard_count, target_messages)

        # Should not reach here under normal conditions.
        logger.warning('[FALLBACK_COMPRESSION] Exhausted slice attempts without finding a fit.')
        return None
