"""Unified compress_context() function — the single entry point for all compression."""
import copy
import json
import re
from agent_cascade import settings
from agent_cascade.log import _AppLoggerProxy
import os
import threading
import time

from agent_cascade.compression.agent_invoker import invoke_compression_agent
from agent_cascade.compression.forensics import compress_phase
from agent_cascade.compression.helpers import (_effective_review_retries,
                                               _is_transient_compression_miss,
                                               _refine_tool_call_boundary,
                                               build_consolidation_marker_message, build_marker_message,
                                               compute_discard_count, extract_l2_caption_from_marker,
                                               extract_last_supervisor_task,
                                               extract_summary_from_marker,
                                               get_marker_time_range,
                                               get_message_role, select_markers_for_consolidation)
from agent_cascade.compression.result import CompressResult
from agent_cascade.engine.helpers import _get_active_functions_from_template
from agent_cascade.llm.schema import FUNCTION, USER, Message
from agent_cascade.prompts.dna import (COMPRESSION_MARKER, COMPRESSION_PROMPT)
from agent_cascade.runtime_state import state as _runtime_state
from agent_cascade.settings import (CHARS_PER_TOKEN_ESTIMATE,
                                    COMPRESSION_MARKER_PILE_MIN_TOKENS,
                                    COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT,
                                    COMPRESSION_MIN_USAGE_PCT,
                                    COMPRESSION_REVIEWER_ENABLED,
                                    CONSOLIDATION_MAX_RETRIES,
                                    DEFAULT_MAX_INPUT_TOKENS)
from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count
from agent_cascade.utils.utils import (estimate_functions_tokens, extract_text_from_message, get_message_stats,
                                       msg_field, strip_base64_from_images)

logger = _AppLoggerProxy()

# Module-level recursion guard for hierarchical consolidation
_consolidating_agents: set[str] = set()
_consolidation_lock = threading.Lock()


def _compression_failure(error: str, mode: str) -> CompressResult:
    return CompressResult(
        success=False,
        summary_text=None,
        marker_message=None,
        messages_discarded=0,
        tail_count=0,
        error=error,
        mode=mode,
    )


def _count_message_tokens(messages, *, add_upload_info: bool = True) -> int:
    """Sum Qwen tokens over a list of messages (dicts or Message objects).

    Wraps raw dicts into Message, extracts text, and counts — the single body shared by
    the three token-counting loops in ``compress_context`` (the optimality guard, the
    overfeeding check, and the post-compression telemetry). Pure and advisory: no pool
    access and no try/except here, so each caller keeps its own fail-open wrapper.
    """
    total = 0
    for msg in messages:
        wrapped = Message(**msg) if isinstance(msg, dict) else msg
        total += qwen_count(extract_text_from_message(wrapped, add_upload_info=add_upload_info))
    return total


def truncate_context_for_fallback(
    agent_pool,
    target_agent_name: str,
    fraction: float | None = None,
) -> CompressResult:
    """BUG_0203 (F3): deterministic truncation fallback for fallback-compression round
    exhaustion.

    When the iterative fallback compression rounds all fail (e.g. the Compressor LLM
    itself is down), this drops the oldest active messages to fit the target fraction
    WITHOUT an LLM call, so the caller's context stays bounded and the turn can continue
    with a safe (if lossy) payload. The caller rebuilds its working set from the
    mutated pool state. Returns a CompressResult (success=True on a real truncation).
    """
    if fraction is None:
        fraction = _runtime_state.compression_fraction

    history = agent_pool.get_conversation(target_agent_name)
    if not history:
        return _compression_failure('No conversation to truncate', mode='auto')

    active_start_idx, active_set, _ = (
        agent_pool.get_compression_target_set_from_conversation(target_agent_name, history))
    if not active_set:
        return _compression_failure('No active messages to truncate', mode='auto')

    discard_count = compute_discard_count(active_set, fraction, force=True)
    if discard_count <= 0:
        return _compression_failure('No messages to discard (truncation floor reached)', mode='auto')

    # Mechanical marker: states that N messages were dropped with no LLM summary.
    marker_message = Message(
        role=USER,
        content=(f"{COMPRESSION_MARKER} (truncated — no summary available) ---\n"
                 f"{discard_count} messages dropped to fit the available endpoint; "
                 f"context trimmed deterministically without an LLM summary."),
    )
    if marker_message.ts is None:
        marker_message.ts = time.time()

    insert_pos = active_start_idx + discard_count
    new_history = history[:active_start_idx] + [marker_message] + history[insert_pos:]
    try:
        agent_pool.instance_conversations[target_agent_name] = new_history
    except Exception as e:
        return _compression_failure(f"Pool mutation during truncation failed: {e}", mode='auto')

    logger.warning(
        f"[COMPRESSION_TRUNCATION_FALLBACK] {target_agent_name}: dropped {discard_count} "
        f"messages (fraction={fraction:.2f}) to fit the endpoint without an LLM summary.")

    return CompressResult(
        success=True,
        summary_text=None,
        marker_message=marker_message,
        messages_discarded=discard_count,
        tail_count=len(active_set) - discard_count,
        error=None,
        mode='auto',
    )


def _estimate_usage_pct(agent_pool, target_agent_name: str, history) -> float | None:
    """Estimate context usage percentage for the min-usage guard.

    Delegates to :func:`measure_context_usage` (same math as the engine's forced-path
    ``_count_history_tokens`` / ``_get_effective_limit`` pair) so the guard and the
    post-compression feedback readouts cannot drift apart.

    Returns:
        Usage as a percentage (0-100+), or None on any failure (fail-open).
    """
    pair = measure_context_usage(agent_pool, target_agent_name, history)
    if pair is None:
        return None
    current_tokens, effective_limit = pair
    if effective_limit <= 0:
        return None
    return current_tokens / effective_limit * 100


def _resolve_effective_limit(agent_pool, target_agent_name: str) -> int:
    """Resolve the reserve-reduced effective input token limit for ``target_agent_name``."""
    instance = agent_pool.instances.get(target_agent_name) if hasattr(agent_pool, 'instances') else None
    max_tokens = None
    if instance is not None:
        from agent_cascade.api_integration_pkg.tokens import _resolve_max_tokens
        max_tokens = _resolve_max_tokens(agent_pool, instance)
    if not max_tokens:
        max_tokens = DEFAULT_MAX_INPUT_TOKENS

    reserve = getattr(getattr(agent_pool, 'settings', None), 'compression_context_reserve_tokens', 0) or 0
    effective_limit = max_tokens - reserve
    return effective_limit if effective_limit > 0 else max_tokens


def _should_consolidate(
    agent_pool,
    target_agent_name: str,
    history,
    marker_indices: list[int],
    effective_limit: int | None = None,
) -> tuple[bool, str]:
    """Return ``(True, reason)`` when L2 consolidation should run (count OR size budget).

    Consolidation collapses ``N -> 2`` markers (subsuming ``N - 1`` oldest into 1 L2 and
    keeping the newest), so at least 3 markers are required for the size trigger to shrink
    the pile. The count threshold and both enable toggles are live-read from
    ``pool.settings`` (UI-editable); each falls back to its production default when the pool
    carries no PoolSettings — the ``isinstance`` guards keep mock/bare pools on those
    defaults. The count branch is ON by default (``compression_count_trigger_enabled``);
    the size branch is opt-in (``compression_size_trigger_enabled``, default OFF) — when ON
    it additionally fires when the pile tokens exceed the budget, and
    ``COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT <= 0`` disables it too.
    """
    from agent_cascade.settings import COMPRESSION_CONSOLIDATION_THRESHOLD

    pool_settings = getattr(agent_pool, 'settings', None)
    # Live-read N so UI edits apply without a restart. The isinstance guard keeps
    # mock/hand-built pools on the module constant (a MagicMock auto-attribute would
    # otherwise win the ``>=`` comparison with a truthy mock).
    threshold = getattr(pool_settings, 'compression_consolidation_threshold', None)
    if not isinstance(threshold, int):
        threshold = COMPRESSION_CONSOLIDATION_THRESHOLD

    # Live-read the count-branch toggle so UI edits apply without a restart. The isinstance
    # guard keeps mock/bare pools on the production default (True = ON): a MagicMock
    # auto-attribute would otherwise be truthy but not a real bool, and must not flip the
    # gate off when a test pool never sets it.
    count_enabled = getattr(pool_settings, 'compression_count_trigger_enabled', True)
    if not isinstance(count_enabled, bool):
        count_enabled = True

    marker_count = len(marker_indices)
    if count_enabled and marker_count >= threshold:
        return True, f"count {marker_count} >= {threshold}"

    # Size trigger is opt-in (default OFF): with the toggle off only the count branch applies.
    if (marker_count < 3
            or not getattr(pool_settings, 'compression_size_trigger_enabled', False)
            or COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT <= 0):
        return False, ''
    try:
        pile_tokens = _count_message_tokens([history[i] for i in marker_indices])
    except Exception as e:
        logger.debug(f"Marker pile token count failed for '{target_agent_name}' (skipping size trigger): {e}")
        return False, ''
    if effective_limit is None:
        try:
            effective_limit = _resolve_effective_limit(agent_pool, target_agent_name)
        except Exception:
            effective_limit = DEFAULT_MAX_INPUT_TOKENS
    # Live-read the marker-pile token-budget floor so UI edits apply without a restart. The
    # isinstance guard keeps mock/hand-built pools on the module constant (a MagicMock
    # auto-attribute would otherwise win the max() comparison with a truthy mock).
    pile_min_tokens = getattr(pool_settings, 'compression_marker_pile_min_tokens', None)
    if not isinstance(pile_min_tokens, int):
        pile_min_tokens = COMPRESSION_MARKER_PILE_MIN_TOKENS
    pile_budget = max(
        pile_min_tokens,
        int(effective_limit * COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT / 100),
    )
    if pile_tokens > pile_budget:
        return True, f"pile {pile_tokens} tokens > {pile_budget} budget ({marker_count} markers)"
    return False, ''


def measure_context_usage(agent_pool, target_agent_name: str, history) -> tuple[int, int] | None:
    """Authoritative (numerator, denominator) for a post-compression usage readout.

    Same math as ``_estimate_usage_pct``, but returns the raw pair instead of a ratio so
    the feedback formatter can render "X/Y tokens (Z% used)" with X and Y agreeing:

      * Numerator: message tokens (``get_message_stats``) PLUS tool-schema tokens
        (``estimate_functions_tokens`` over the instance's active functions), exactly
        as ``engine/token_budget.py::_count_history_tokens(..., functions=...)`` counts them.
      * Denominator: effective limit = max input tokens minus the compression reserve,
        floored to max if that would go <= 0 — mirroring
        ``engine/token_budget.py::_get_effective_limit`` so the displayed percentage agrees with
        the trigger that actually fires.

    Pure computation (no LLM call, no pool mutation). Tool-schema counting is fail-soft:
    if resolving active functions or estimating their tokens fails for any reason, we fall
    back to the message-only count rather than aborting — a schema-counting bug must never
    block compression.

    Returns:
        ``(current_tokens, effective_limit)`` or None on any failure (fail-soft: a readout
        must never break the compression path it is reporting on).
    """
    try:
        instance = agent_pool.instances.get(target_agent_name)
        if instance is None:
            return None

        # Message tokens over the already-fetched full conversation.
        current_tokens = sum(get_message_stats(m)['tokens'] for m in history)

        # Add tool-schema tokens to match the engine's forced-path numerator
        # (engine/core.py::_count_history_tokens counts functions when provided).
        # Fail-soft: on ANY error, keep the message-only count and continue.
        try:
            template = agent_pool.get_template(instance.agent_class)
            if template is not None:
                active_functions = _get_active_functions_from_template(template, instance, pool=agent_pool)
                current_tokens += estimate_functions_tokens(active_functions)
        except Exception as e:
            logger.debug(f"post-compression usage: tool-schema token count skipped for '{target_agent_name}': {e}")

        # Effective limit = max minus reserve, floored to max if that goes <= 0.
        # Mirrors engine/token_budget.py::_get_effective_limit (max minus reserve math).
        effective_limit = _resolve_effective_limit(agent_pool, target_agent_name)

        return current_tokens, effective_limit
    except Exception as e:
        logger.warning(f"post-compression usage: failed to measure context usage for '{target_agent_name}': {e}")
        return None


def _validate_and_reconsolidate(
    agent_pool,
    target_agent_name: str,
    summaries_to_consolidate: list,
    summary_spans: list,
    initial_summary: str,
    initial_caption: str = '',
    warm_session=None,
) -> tuple[str, str]:
    """Post-consolidation data-integrity gate. ADVISORY-ON-FAILURE.

    Reviews the Phase-2 consolidated summary with a separate, tool-less Compressor reviewer
    instance. On a LOSS verdict it re-runs consolidation up to the live
    pool.settings.compression_review_max_retries (clamped 0..5) times, pinning the flagged items
    verbatim, and keeps the best-so-far (fewest flagged items;
    ties resolve to the latest attempt). Returns ``(summary, caption)`` to splice into the marker.

    The caption is tracked alongside every summary (parallel ``best_caption``) so the caption
    co-stored with the ACCEPTED summary is the one that produced it — never the rejected first
    attempt's caption (BUG_0439 §1b.2 retry-drift fix). The gate never invents a caption: it only
    returns the one carried by whichever summary wins.

    SAFETY (non-negotiable): this function NEVER raises into _consolidate_markers and NEVER blocks
    compaction. A first-review reviewer error returns (initial_summary, initial_caption); a
    re-consolidation failure skips that attempt and proceeds to the next retry; a reviewer error
    while auditing a retry candidate returns the current best-so-far. On exhaustion with loss still
    flagged, it splices the best-so-far anyway and emits a loud logger.error + a telemetry event so
    the loss is observable — not silent.

    Runs OUTSIDE the target's _compression_lock (same as the Phase-2 LLM call). Honors
    agent_pool.stopped per attempt. Returns (initial_summary, initial_caption) unchanged when the
    gate is disabled, making the no-gate path byte-identical.
    """
    # Disabled -> reviewer is never invoked; behavior identical to the pre-gate path.
    # Decision 1 (BUG_0419): 0 review rounds == gate fully off — return early so the
    # initial review, re-consolidations, ERROR log and LOSS telemetry all stay off.
    if not COMPRESSION_REVIEWER_ENABLED:
        return initial_summary, initial_caption
    effective_retries = _effective_review_retries(agent_pool)
    if effective_retries == 0:
        return initial_summary, initial_caption

    try:
        # Imported inside the body so tests can patch agent_invoker's module symbols.
        from agent_cascade.compression.agent_invoker import (invoke_compaction_reviewer,
                                                             invoke_consolidation_agent)

        incoming_text = '\n\n'.join(f'--- Incoming summary {i} ---\n{s}'
                                    for i, s in enumerate(summaries_to_consolidate, 1))

        def _review(candidate: str):
            """Return (is_pass, missing_items) or raise; callers handle fail-open."""
            return invoke_compaction_reviewer(
                agent_pool=agent_pool,
                incoming_summaries=incoming_text,
                outgoing_summary=candidate,
                caller_name=target_agent_name,
            )

        # Attempt 1 is the summary already produced in Phase 2.
        try:
            is_pass, missing = _review(initial_summary)
        except Exception as e:
            logger.error(f"Compaction reviewer unavailable for '{target_agent_name}' — "
                         f"skipping validation (fail-open): {e}")
            return initial_summary, initial_caption

        if is_pass:
            return initial_summary, initial_caption

        # Best-so-far: fewest flagged items; equal counts resolve toward the latest attempt.
        # BUG_0439: best_caption rides alongside best_summary so the accepted retry's caption is
        # never co-stored with the first attempt's caption (retry-drift fix).
        best_summary, best_caption, best_missing = initial_summary, initial_caption, len(missing)
        attempts = 1
        stopped_break = False

        # BUG_0487: the UI setting is "nr of L2 compression review ROUNDS" (a total), and the
        # initial review above already counts as round 1. Run N-1 retries so the TOTAL equals
        # the configured N (N=1 -> exactly 1 round; N=0 -> off via the early return above).
        for retry in range(effective_retries - 1):
            if getattr(agent_pool, 'stopped', False):
                stopped_break = True
                break
            attempts += 1
            # BUG_0330 §3f: with a warm session, re-interrogate the SAME instance (append-only)
            # so the correction carries the carried context and cannot silently re-drop items.
            # Session degrades to None on the first unusable refine → every remaining retry takes
            # the byte-identical fresh-respawn path below.
            _res = warm_session.refine(missing) if warm_session is not None else None
            if warm_session is not None and _res is None:
                warm_session = None
            if warm_session is not None:
                new_summary, new_caption = _res[0], _res[1]
            else:
                try:
                    new_summary, new_caption = invoke_consolidation_agent(
                        agent_pool=agent_pool,
                        marker_summaries=summaries_to_consolidate,
                        marker_time_ranges=summary_spans,
                        caller_name=target_agent_name,
                        preserve_items=missing,
                    )
                except Exception as e:
                    logger.error(f"Re-consolidation attempt failed for '{target_agent_name}' "
                                 f"(retry {retry + 1}): {e}")
                    continue

            if not new_summary or not new_summary.strip():
                continue

            try:
                is_pass, missing = _review(new_summary)
            except Exception as e:
                logger.error(f"Compaction reviewer unavailable mid-retry for '{target_agent_name}' "
                             f"— accepting current best (fail-open): {e}")
                return best_summary, best_caption

            if is_pass:
                return new_summary, new_caption

            if len(missing) <= best_missing:  # ties -> latest wins
                best_summary, best_caption, best_missing = new_summary, new_caption, len(missing)

        # Pool stopped mid-review: keep the best-so-far quietly — a shutdown is not a data-loss event
        # and must not be counted/reported as one.
        if stopped_break:
            logger.info(f"Agent pool stopped during compaction review for '{target_agent_name}' — "
                        f"keeping best summary (best_missing={best_missing}) without exhausting retries.")
            return best_summary, best_caption

        # Retries exhausted with loss still flagged: splice the best-so-far anyway, but shout.
        logger.error(f"Compaction review exhausted {attempts} attempt(s) for '{target_agent_name}': "
                     f"accepting best summary with {best_missing} potentially-dropped item(s). "
                     f"Validation is advisory — compaction succeeded with the best available summary.")
        try:
            from agent_cascade.execution_engine import ExecutionEngine
            engine = ExecutionEngine(agent_pool)
            if (tel := engine._telemetry()) is not None:
                tel.record_compaction_validation_loss(target_agent_name, attempts, best_missing)
        except Exception as e:
            logger.debug(f"Compaction validation-loss telemetry failed (non-fatal): {e}")
        return best_summary, best_caption

    except Exception as e:
        # Absolute safety net: the gate must never escalate into _consolidate_markers.
        logger.error(f"Compaction validation gate failed for '{target_agent_name}' — "
                     f"accepting initial summary (fail-open): {e}")
        return initial_summary, initial_caption


# Max chars of an L2 summary's first non-heading line used as a fallback spine caption (single
# source of truth for the chaptered ``_rotate_chaptered_log`` path).
_L2_CAPTION_FALLBACK_CHARS = 60

# Markdown ATX heading line (e.g. ``## Segment Overview``); structured L2 summaries open with
# section headings, which make poor spine captions (BUG_0707).
_MD_HEADING_LINE_RE = re.compile(r'^\s{0,3}#{1,6}(?:\s|$)')


def _l2_caption_fallback(summary: str, seq: int) -> str:
    """Derive a short L2 spine caption from a summary's first non-heading line, else a label.

    Used by the chaptered ``_rotate_chaptered_log`` path. Structured L2 summaries begin with
    Markdown section headings (e.g. ``## Segment Overview``), so heading-only/blank lines are
    skipped before selecting the caption line. ``summary`` may be empty (a marker with no
    extractable summary).
    """
    for line in (summary or '').splitlines():
        stripped = line.strip()
        if not stripped or _MD_HEADING_LINE_RE.match(stripped):
            continue
        return stripped[:_L2_CAPTION_FALLBACK_CHARS]
    return f'L2 segment {seq}'


def _refresh_rotated_sys_log_path(agent_pool, target_inst, log_inst, working_set) -> bool:
    """Rewrite the SYS SYSTEM message to the canonical single-builder output (BUG_0568).

    Only non-stable classes carry the per-run log-path line (stable classes never run L2
    consolidation). conv[0] is rebuilt from the live pool via
    :func:`agent_cascade.engine.system_prompt.build_instance_system_prompt` — by the time
    this runs ``log_inst.log_path`` already points at the new head, so the rebuilt Session
    Metadata carries the rotated path. Splicing the whole prompt (not just the metadata
    section) is what makes the rotated conv[0] byte-identical to the prompt the single
    builder produces on the next turn. Returns True when the head's SYS content changed.
    Best-effort: the caller wraps this; a failure leaves the old path in SYS (cosmetic) and
    never aborts the rotation.
    """
    from agent_cascade.engine.system_prompt import build_instance_system_prompt
    from agent_cascade.llm.schema import SYSTEM
    from agent_cascade.shared_init import STABLE_SYSTEM_PROMPT_CLASSES

    if (getattr(target_inst, 'agent_class', '') or '').lower() in STABLE_SYSTEM_PROMPT_CLASSES:
        return False

    sys_msg = next(
        (m for m in working_set
         if (m.get('role') if isinstance(m, dict) else getattr(m, 'role', None)) == SYSTEM),
        None)
    if sys_msg is None:
        return False
    content = sys_msg.get('content') if isinstance(sys_msg, dict) else getattr(sys_msg, 'content', None)
    if not isinstance(content, str):
        return False

    # Runs under the caller's target_inst._compression_lock (rotation path): bounded
    # _compression_lock -> skill _write_lock nesting; no reverse-order holder exists, so no deadlock.
    new_content = build_instance_system_prompt(agent_pool, target_inst)
    if not new_content or new_content == content:
        return False

    if isinstance(sys_msg, dict):
        sys_msg['content'] = new_content
    else:
        sys_msg.content = new_content
    # The fresh head holds only the working set, so this rewrite is small. It keeps the
    # on-disk SYS line byte-identical to the live prompt the next turn will send.
    log_inst.rewrite_log_with_history(working_set, allow_shrink=True,
                                      caller='chapter_rotate_sys_refresh')
    # The transient spine ToC may be cached on the logger; force a re-slice next turn.
    target_inst._last_config_version = -1
    return True


def _update_session_manifest_after_rotation(
        old_log_path, new_log_path, session_id, new_metadata, is_subagent=False) -> None:
    """Repoint the session-file manifest to the rotated head and record the sealed chapter.

    BUG_0472 P5 + BUG_0473: the manifest is the single source of truth for a session's log
    pointers, so ``active_log_path`` moves to the new head and ``chapter_log_paths`` gains
    the sealed prior log (the lineage the FTS indexer enumerates). Mints a manifest when the
    log had none (a logger constructed with an explicit path, or a legacy log); subagent
    sessions (``is_subagent``) stay manifest-free (BUG_0478 root-only). Best-effort:
    a manifest write failure is logged and never aborts the rotation (line-1 still carries
    the spine pointers).
    """
    from pathlib import Path

    from agent_cascade.session_file import (SessionFile, locked_session_rmw,
                                            resolve_session_file,
                                            session_files_dir_for_log_dir, write_session_file)

    try:
        sessions_dir = session_files_dir_for_log_dir(Path(new_log_path).parent)

        # BUG_0483 A7 (§9.5): resolve -> mutate -> write is ONE locked RMW on the
        # sessions dir, so a concurrent manifest writer cannot drop the rotation's
        # repoint (lost update). The lock is a leaf (plain file I/O only) and is
        # taken here — AFTER the rotation's conversation step — never before.
        def _rmw():
            sf = resolve_session_file(old_log_path)
            if sf is None:
                if is_subagent:
                    return            # subagent log → no manifest (BUG_0478 root-only)
                sf = SessionFile.from_metadata(
                    session_id=session_id, metadata=new_metadata, active_log_path=old_log_path)
            sf.active_log_path = new_log_path
            if old_log_path not in sf.chapter_log_paths:
                sf.chapter_log_paths.append(old_log_path)
            if new_metadata.get('l2_spine'):
                sf.l2_spine = list(new_metadata['l2_spine'])
            if new_metadata.get('caption'):
                sf.caption = new_metadata['caption']
            if new_metadata.get('display_name'):
                sf.display_name = new_metadata['display_name']
            write_session_file(sf, sessions_dir)

        locked_session_rmw(sessions_dir, _rmw)
    except Exception as e:
        logger.warning(f"Session-manifest update after chapter rotation failed for "
                       f"'{session_id}' (non-fatal): {e}")


def _unseal_after_failed_rotation(log_inst) -> None:
    """Undo the in-memory + on-disk seal when ``rotate_to_new_log`` fails (BUG_0472).

    ``seal_current_as_chapter`` persisted ``sealed: true`` to line-1 before the rotation was
    attempted; if the re-point then fails, the logger stays on that file. Leaving it flagged as
    a sealed chapter would make the fallback in-place sync write a "live" log that any lineage
    scan mistakes for an immutable chapter. This rewrites line-1 without the seal markers,
    preserving the full append-only body. Best-effort: the caller never lets recovery abort the
    consolidation (which has already committed to the pool).
    """
    md = log_inst.data.get('metadata', {})
    if 'sealed' not in md and 'chapter_of' not in md:
        return
    md.pop('sealed', None)
    md.pop('chapter_of', None)
    try:
        log_inst.rewrite_log_with_history(log_inst.get_full_history(),
                                          allow_shrink=True,
                                          caller='chapter_rotate_unseal_recovery')
    except Exception as e:
        logger.warning(f"Failed to unseal log after a failed chapter rotation "
                       f"({log_inst.log_path}); the in-place sync will still reconcile it: {e}")


def _rotate_chaptered_log(agent_pool, target_agent_name, target_inst, log_inst,
                          old_log_path, working_set, new_marker,
                          consolidated_summary, consolidated_caption,
                          l2_first_ts, l2_last_ts) -> bool:
    """Seal the current log as an immutable chapter and rotate to a fresh working-set head.

    BUG_0472 P2–P6, called only when ``settings.LOG_CHAPTERS_ENABLED`` is ON. The chapter
    path replaces the legacy in-place ``_consolidate_markers_in_jsonl`` rewrite:

    1. append the new L2 roll-up marker to the current log (append-only — the raw tail is
       never rewritten), then seal it in place (line-1 ``sealed: true`` + ``chapter_of``);
    2. build the fresh head's metadata from the sealed logger's, adding one ``l2_spine``
       entry whose ``file`` IS the sealed chapter (no ``spine/*.jsonl`` artifact);
    3. atomically re-point the logger to a new top-level ``<class>_<instance>_<stamp>.jsonl``
       containing exactly ``working_set`` (bookkeeping reset by
       :meth:`AgentInstanceLogger.rotate_to_new_log`);
    4. refresh the SYS ``- Your log Path:`` bullet to the new head;
    5. repoint the session-file manifest (``active_log_path`` + ``chapter_log_paths``).

    Snapshot note: sealing rewrites line-1, which sits inside any pinned prefix, so states
    captured against the old log are retired (they would fail validation; the agent falls
    open to the JSONL loader). The next capture pins the new head automatically.

    Returns True on a successful rotation; False when the seal/re-point failed (the caller
    then leaves the log to the handler's post-compression sync, so state is never lost).
    """
    from pathlib import Path

    from agent_cascade.logger.agent_instance_logger import _next_unique_filename_stamp
    from agent_cascade.session_file import resolve_session_file

    # Resolve the immutable session identity BEFORE rotating (the manifest still points here).
    sf = resolve_session_file(old_log_path)
    session_id = sf.session_id if sf is not None else Path(old_log_path).stem

    # P2: append the chapter-end L2 roll-up, then seal the chapter in place. Append-only
    # keeps every raw message on disk (the chapter is the recoverable full history).
    try:
        log_inst.log_message(new_marker)
    except Exception as e:
        logger.warning(f"Chapter-end L2 append failed for '{target_agent_name}' "
                       f"(non-fatal; the head still carries the roll-up): {e}")
    try:
        log_inst.seal_current_as_chapter(chapter_of=session_id)
    except Exception as e:
        logger.error(f"Chapter seal failed for '{target_agent_name}' "
                     f"(falling back to the in-place log sync): {e}")
        return False

    # P5: build the fresh head's metadata. Carry everything (caption, folders, priorities)
    # but drop the seal markers (a live head is never sealed) and append the chapter pointer.
    new_metadata = copy.deepcopy(log_inst.data['metadata'])
    new_metadata.pop('sealed', None)
    new_metadata.pop('chapter_of', None)
    if not new_metadata.get('original_log_path'):
        new_metadata['original_log_path'] = old_log_path
    spine = list(new_metadata.get('l2_spine') or [])
    seq = max((int(e.get('seq', 0)) for e in spine), default=0) + 1
    caption = consolidated_caption or _l2_caption_fallback(consolidated_summary, seq)
    spine.append({'seq': seq, 'caption': caption,
                  'time_range': [l2_first_ts, l2_last_ts],
                  'file': old_log_path})
    new_metadata['l2_spine'] = spine

    # P3: fresh top-level head in the same instance-scoped log dir.
    new_log_path = os.path.join(
        os.path.dirname(os.path.abspath(old_log_path)),
        f'{log_inst.agent_class}_{log_inst.instance_name}_{_next_unique_filename_stamp()}.jsonl')
    if not log_inst.rotate_to_new_log(new_log_path, new_metadata, working_set):
        logger.error(f"Chapter rotation re-point failed for '{target_agent_name}' "
                     f"(logger stays on the sealed log; the in-place sync will reconcile it)")
        _unseal_after_failed_rotation(log_inst)
        return False

    # P4: refresh the SYS log-path bullet (non-stable classes only), persisting the new head.
    try:
        _refresh_rotated_sys_log_path(agent_pool, target_inst, log_inst, working_set)
    except Exception as e:
        logger.warning(f"SYS log-path refresh after chapter rotation failed for "
                       f"'{target_agent_name}' (non-fatal): {e}")

    # Retire the sealed chapter's stale snapshot pins BEFORE repointing the manifest: the
    # retire resolves the session_id via the manifest's active_log_path (snapshot.
    # retire_snapshots_for_log → _session_id_for_log_path), so it must run while that pointer
    # still names the sealed log — after the repoint it degrades to a weaker basename join.
    # The next capture pins the new head; never let the boot scan false-quarantine.
    try:
        from agent_cascade.snapshot import retire_snapshots_for_log
        retire_snapshots_for_log(agent_pool, old_log_path)
    except Exception as e:
        logger.warning(f"Snapshot retire after chapter seal failed for "
                       f"'{target_agent_name}' (stale pins may linger until next capture): {e}")

    # P5: move the session checkpoint/pointers to the new head + record the sealed chapter.
    _update_session_manifest_after_rotation(
        old_log_path, new_log_path, session_id, new_metadata,
        is_subagent=bool(getattr(target_inst, 'parent_instance', None)))

    # In-place object identity is preserved across rotation; drop the memoized ToC so the
    # grown manifest renders next turn.
    log_inst.__dict__.pop('_spine_toc_cache', None)
    return True


def _consolidate_markers(
    agent_pool,
    target_agent_name: str,
    l1_session=None,
    effective_limit: int | None = None,
) -> bool:
    """Post-compression hierarchical consolidation.

    Called after successful compress_context when marker count >= threshold.
    Takes oldest N-1 markers (all except newest), consolidates them into one,
    replaces marker-0 position with the new L2 marker, removes intermediate markers.
    Preserves all raw message segments between markers.

    Thread-safety:
        - Uses _consolidation_lock for cross-agent recursion guard.
        - Acquires target instance's _compression_lock during pool read+validation and again
          during pool write to prevent races with concurrent compression/rollback operations.
        - The LLM call runs outside the lock (long-running).

    Non-fatal: If anything fails, normal compression still succeeded.

    Returns:
        True when the L2 roll-up was committed to the pool (the unload seam gates on this);
        False when it aborted before mutating the pool (recursion guard / not enough markers /
        no valid summaries / token limit / LLM failure / empty result / pool-mutation error).
    """
    from agent_cascade.agent_pool import AgentPool
    from agent_cascade.settings import COMPRESSION_CONSOLIDATION_THRESHOLD

    # Recursion guard: prevent re-entry for this agent
    with _consolidation_lock:
        if target_agent_name in _consolidating_agents:
            logger.debug(f"Consolidation already in progress for '{target_agent_name}' — skipping (recursion guard)")
            return False
        _consolidating_agents.add(target_agent_name)

    # Get the target instance to access its compression lock
    target_inst = agent_pool.get_instance(target_agent_name)
    if target_inst is None:
        logger.warning(f"Instance '{target_agent_name}' not found — skipping consolidation")
        with _consolidation_lock:
            _consolidating_agents.discard(target_agent_name)
        return False

    try:
        # ── Phase 1: Read + validate under lock, extract summaries for LLM call ──
        history = None
        marker_indices = []
        summaries_to_consolidate = []
        summary_spans = []
        consolidate_indices = []

        with target_inst._compression_lock:
            history = list(target_inst.conversation)
            marker_indices = AgentPool.find_all_marker_indices(history)

            # Guard: need count threshold OR marker-pile token budget exceeded (with >= 3 markers)
            should_run, _ = _should_consolidate(
                agent_pool, target_agent_name, history, marker_indices, effective_limit=effective_limit)
            if not should_run:
                logger.debug(f"Consolidation skipped for '{target_agent_name}': "
                             f"only {len(marker_indices)} markers (< {COMPRESSION_CONSOLIDATION_THRESHOLD}) "
                             f"and pile within token budget")
                return False

            # Use shared marker selection strategy
            consolidate_indices, keep_index = select_markers_for_consolidation(marker_indices)

            num_to_consolidate = len(consolidate_indices)
            logger.info(f"Consolidating {num_to_consolidate} markers for '{target_agent_name}' "
                        f"(indices {consolidate_indices}, keeping newest at index {keep_index})")

            # Extract summary texts from markers being consolidated using shared helper
            for idx in consolidate_indices:
                summary_text = extract_summary_from_marker(history[idx])
                if summary_text:
                    summaries_to_consolidate.append(summary_text)
                    # Carry each summary's covered window into the consolidation dataset so
                    # the Compressor can anchor events to real dates (sessions span days).
                    summary_spans.append(get_marker_time_range(history[idx]))
                else:
                    logger.warning(f"Could not extract valid summary from marker at index {idx} — skipping")

            if not summaries_to_consolidate:
                logger.error(
                    f"No valid summaries extracted from {num_to_consolidate} markers for '{target_agent_name}' — "
                    f"aborting consolidation to avoid data loss")
                return False

            # BUG_0640: the old token/char "input too large" guards VETOED oversized piles
            # (return False), so a stuck L1 marker pile could never roll up and grew unbounded.
            # Those vetoes are gone: consolidation always proceeds here and Phase 2 receives
            # the whole pile. (The char size-trigger that briefly followed was removed in
            # v0.68.3; only the opt-in token-budget trigger in _should_consolidate remains.)


        # ── Phase 2: LLM call OUTSIDE lock (long-running) ──
        from agent_cascade.compression.agent_invoker import (
            invoke_consolidation_agent, _build_consolidation_prompt)
        from agent_cascade import compressor_reuse
        # When L1's compression reused the warm fixed-name instance, its session is
        # threaded straight through and re-primed with the consolidation prompt (append-only, no
        # re-claim — this process already holds the claim) so the warm KV prefix is reused instead
        # of spawning a fresh Compressor. Priming reuses the shared prompt builder so the task is
        # byte-identical to the fresh path. If priming fails (claim lost / instance not IDLE), the
        # inherited session is released (so the non-reentrant claim frees) and we fall through to the
        # normal bounded-wait warm acquire below.
        warm_session = None
        if l1_session is not None:
            consolidation_prompt = _build_consolidation_prompt(
                summaries_to_consolidate, summary_spans)
            if l1_session.begin_task(consolidation_prompt, target_agent_name):
                warm_session = l1_session
            else:
                l1_session.release()  # release before any re-acquire of the non-reentrant claim
        if warm_session is None:
            # Warm consolidation session (BUG_0330 §3f): holds the Compressor claim across Phase 2
            # and the Phase-2.5 review retries so corrections carry the full context (no-drop).
            # None (flag OFF / window-expiry / free-claim ineligible / any error) = byte-identical
            # fresh-spawn path. A HELD claim is bounded-waited (COMPRESSOR_REUSE_CLAIM_WAIT_SECONDS).
            warm_session = compressor_reuse.acquire_warm_consolidation(
                agent_pool, summaries_to_consolidate, target_agent_name,
                marker_time_ranges=summary_spans)
        try:
            # BUG_0633: bounded retry. A missing/invalid end marker or an empty/whitespace
            # summary is a transient Compressor failure (often triggered by an oversized input,
            # see the char guard above). Retry up to CONSOLIDATION_MAX_RETRIES extra times.
            # Attempt 0 is byte-identical to the pre-fix single-shot path (no preserve_items,
            # reuses any acquired warm session). A retry passes a tightened preserve_items
            # reminder (the end marker) with warm_session=None: the warm session was primed with
            # the base prompt, so a fresh spawn is required for the tightened prompt. The outer
            # `warm_session` variable is left untouched so the finally releases the acquired claim
            # exactly once; each fresh-spawn attempt self-manages its own claim inside
            # invoke_consolidation_agent. Non-fatal on exhaustion: markers stay, re-attempted next
            # trigger.
            consolidated_summary = None
            _consolidation_caption = ''
            last_err = None
            consolidation_from_warm = False  # True only when attempt 0 (the warm session) won
            total_attempts = CONSOLIDATION_MAX_RETRIES + 1
            for attempt in range(total_attempts):
                attempt_warm = warm_session if attempt == 0 else None
                # JSON-only (BUG_0739): retries get no marker preserve item —
                # the consolidation contract already demands one JSON block.
                attempt_preserve = None
                try:
                    summary, caption = invoke_consolidation_agent(
                        agent_pool=agent_pool,
                        marker_summaries=summaries_to_consolidate,
                        marker_time_ranges=summary_spans,
                        caller_name=target_agent_name,
                        warm_session=attempt_warm,
                        preserve_items=attempt_preserve,
                    )
                    if summary and summary.strip():
                        consolidated_summary, _consolidation_caption = summary, caption
                        consolidation_from_warm = (attempt == 0)
                        last_err = None
                        break  # usable summary — proceed to Phase 2.5
                    last_err = 'empty/whitespace consolidation result'
                except RuntimeError as e:
                    if not _is_transient_compression_miss(e):
                        # Hard failure (timeout, network, infra) — not a transient marker/empty
                        # miss, so do not burn extra Compressor calls on it (mirrors the L1
                        # compression retry predicate). Non-fatal: markers stay, re-attempt next
                        # trigger; the outer finally releases the warm claim exactly once.
                        logger.error(f"Consolidation agent failed for '{target_agent_name}': {e}")
                        return False
                    last_err = e
                # This attempt produced no usable summary.
                if attempt < CONSOLIDATION_MAX_RETRIES:
                    logger.warning(
                        f"Consolidation attempt {attempt + 1}/{total_attempts} failed for "
                        f"'{target_agent_name}': {last_err} — retrying with tightened prompt "
                        f"(fresh spawn), {CONSOLIDATION_MAX_RETRIES - attempt} attempt(s) left")
                    continue
                logger.error(
                    f"Consolidation agent failed for '{target_agent_name}' after {total_attempts} "
                    f"attempts (last error: {last_err}) — non-fatal, markers re-attempted next trigger")
                return False  # Non-fatal; normal compression succeeded

            logger.info(f"Consolidation summary generated for '{target_agent_name}': "
                        f"{len(consolidated_summary)} chars from {len(summaries_to_consolidate)} summaries")

            # ── Phase 2.5: Post-consolidation data-integrity validation gate ──
            # Advisory-on-failure. Runs OUTSIDE target_inst._compression_lock, like the Phase-2 LLM
            # call. Must never raise or block; the accepted (summary, caption) below is what gets
            # spliced into the marker — the caption that produced the accepted summary, not the
            # discarded first attempt's (BUG_0439).
            # Hand the warm session to the refine path ONLY when attempt 0 (the warm session)
            # produced the accepted summary. If a later retry won, it used a fresh spawn
            # (warm_session=None), so the outer warm session's last generation is a rejected
            # attempt-0 context — refining it would corrupt the LOSS correction. Pass None so the
            # gate self-acquires / falls back to a fresh correction against the real summary.
            consolidated_summary, consolidated_caption = _validate_and_reconsolidate(
                agent_pool=agent_pool,
                target_agent_name=target_agent_name,
                summaries_to_consolidate=summaries_to_consolidate,
                summary_spans=summary_spans,
                initial_summary=consolidated_summary,
                initial_caption=_consolidation_caption,
                warm_session=warm_session if consolidation_from_warm else None,
            )
        finally:
            # Release the warm claim exactly once on the self-acquired path. A THREADED L1 session
            # (warm_session is l1_session) is owned by compress_context's finally and must NOT be
            # released here — that would drop the claim mid-consolidation / double-release it.
            # (release() is idempotent and rid-guarded, but skipping keeps single-ownership explicit.)
            if warm_session is not None and warm_session is not l1_session:
                warm_session.release()

        # ── Phase 3: Re-read + rebuild under lock (defensive against concurrent changes) ──
        chapter_rotated = False
        with target_inst._compression_lock:
            current_history = list(target_inst.conversation)
            current_markers = AgentPool.find_all_marker_indices(current_history)

            # Defensive re-check: markers may have changed since Phase 1
            should_run_p3, _ = _should_consolidate(
                agent_pool, target_agent_name, current_history, current_markers, effective_limit=effective_limit)
            if not should_run_p3:
                logger.warning(f"Consolidation aborted for '{target_agent_name}': trigger condition no longer met "
                               f"during LLM call ({len(current_markers)} markers)")
                return False

            # Re-select markers to consolidate based on current state
            current_consolidate_indices = current_markers[:-1]
            current_first_idx = current_consolidate_indices[0]
            # BUG_0472 design §2: the fresh head must be the trimmed working set
            # [SYS][U0][L2][M7][tail], NOT the full history. The L2 roll-up therefore
            # REPLACES the whole consolidated window — M0..M6 plus every raw message
            # between them — not just the redundant marker lines. The prior
            # `set(current_consolidate_indices[1:])` dropped only the markers and
            # re-copied the raw tail into each new head, so the history inflated on
            # every rotation (the "duplicate-on-rotation" growth this chapter system
            # exists to stop).
            current_remove_indices = set(range(current_first_idx, current_markers[-1]))

            # Build the L2 marker here so its timestamp span reflects exactly the markers
            # being consolidated in this (re-read) snapshot. The span is POSITIONAL, not a
            # min/max over all markers: first_ts comes from the FIRST marker's covered-window
            # START and last_ts from the LAST marker's covered-window END — that's the time
            # sequence actually covered by this consolidation.
            # get_marker_time_range() reads the marker's explicit summary_start_ts/end_ts first,
            # then the header interval (JSONL reload), and only falls back to .ts as a point for
            # legacy markers. .ts is the marker's creation time (the window END), so using it as
            # the start — as the previous .ts-first logic did — collapsed multi-day spans on
            # every consolidation hop. Non-fatal: missing ranges simply yield a marker with no
            # (or a partial) time header.
            l2_first_ts, _ = get_marker_time_range(current_history[current_first_idx])
            l2_last_ts = None
            for idx in reversed(current_consolidate_indices):
                _s, e = get_marker_time_range(current_history[idx])
                if e is not None:
                    l2_last_ts = e
                    break

            # Do NOT fold in the kept (newest, unconsolidated) marker's timestamps: its
            # window lies INSIDE the span of the markers being consolidated (it was stacked
            # immediately after them and its content is already covered by one of those
            # ranges). Folding it in here would pin l2_first_ts to the newest compression's
            # start time — i.e. every consolidation marker would report the same "first
            # timestamp" as the latest L1, breaking the intended span. L1 markers use
            # positional timestamps (first/last message of their compressed chunk), so each
            # L1 header reflects its own chunk's time range independently.
            #
            # No <last_supervisor_task> carry-forward: L2 is a historical roll-up, so any task
            # preserved in the consolidated markers belongs to an already-superseded
            # instruction. Only L1 markers keep the discarded window's last task; the current
            # task lives in the live conversation, never in the L2 roll-up.
            new_marker = build_consolidation_marker_message(
                consolidated_summary,
                first_ts=l2_first_ts,
                last_ts=l2_last_ts,
                caption=consolidated_caption,
            )

            # Stamp the L2 marker's completion ts at creation time. Like L1 markers it is
            # inserted via direct pool mutation (rebuild_conversation), bypassing
            # append_message — the only place normal messages get their Message.ts float.
            # Without this, a later consolidation would fall back to re-parsing its
            # minute-granularity header. Idempotent: mirrors append_message's guard.
            if new_marker.ts is None:
                new_marker.ts = time.time()

            # Pool mutation: replace M0 position with new marker, remove M1..M6 only.
            # CRITICAL: Preserve all raw message segments between markers.
            new_history = []
            for i, msg in enumerate(current_history):
                if i == current_first_idx:
                    new_history.append(new_marker)
                elif i not in current_remove_indices:
                    new_history.append(msg)

            logger.info(f"Consolidation pool mutation for '{target_agent_name}': "
                        f"{len(current_history)} → {len(new_history)} messages, "
                        f"removed {len(current_remove_indices)} markers (indices {sorted(current_remove_indices)}), "
                        f"replaced marker at index {current_first_idx}")

            # Atomic pool update via rebuild_conversation which holds _compression_lock (already held here)
            try:
                target_inst.rebuild_conversation(new_history)
            except Exception as e:
                logger.error(f"Pool mutation during consolidation failed for '{target_agent_name}': {e}")
                return False

            # BUG_0409: L2 roll-up discards the working set that produced the per-skill hint
            # counts, so _skill_hint_counts ("skill X hinted N times") is now stale and would
            # over-suppress re-hints for skills whose earlier hints were just rolled into this
            # marker. Reset it at the L2 boundary — under the same _compression_lock guarding
            # the pool mutation — so the counter reflects in-context hints only. L1 clean-trim
            # keeps a tail and deliberately does NOT reset it (see
            # AgentInstance._reset_memory_hint_state).
            target_inst._skill_hint_counts = {}
            # BUG_0503: compression clears the tiered-routing sticky flag — a consolidated
            # context is a fresh start, the session may return to the weak tier.
            target_inst.routed_tier = None
            target_inst._preferred_endpoint_id = None  # BUG_0743 residual memo, with sticky

            if settings.LOG_CHAPTERS_ENABLED:
                # BUG_0472 P2–P6: turn this consolidation into a chapter boundary — seal the
                # current log (append-only raw history + chapter-end L2 roll-up), rotate to a
                # fresh working-set head, refresh SYS, repoint the session manifest.
                # Runs AFTER rebuild_conversation and under the same _compression_lock so the
                # seal/rotate is ordered with the pool mutation it mirrors. Best-effort: the
                # consolidation has already committed; on failure the handler's post-
                # compression in-place sync reconciles the log (no state loss).
                try:
                    log_inst = agent_pool.get_logger(target_agent_name, target_inst.agent_class)
                    chapter_rotated = _rotate_chaptered_log(
                        agent_pool, target_agent_name, target_inst, log_inst,
                        log_inst.log_path, new_history, new_marker,
                        consolidated_summary, consolidated_caption,
                        l2_first_ts, l2_last_ts)
                except Exception as e:
                    logger.warning(f"Chapter rotation failed for '{target_agent_name}' "
                                   f"(non-fatal; falling back to the in-place log sync): {e}")
        # ── Phase 4: Sync logger (outside lock, non-fatal) ──
        # The chaptered path already persisted the fresh head in Phase 3 (append+seal+rotate);
        # re-running the in-place consolidation rewrite would defeat the rotation, so skip it
        # (the handler's post-compression sync still reconciles the new head harmlessly).
        if chapter_rotated:
            return True
        try:
            log_inst = agent_pool.get_logger(target_agent_name, target_inst.agent_class)
            success = log_inst._consolidate_markers_in_jsonl(new_pool_state=new_history,)
            if not success:
                logger.warning(f"JSONL consolidation sync failed for '{target_agent_name}' — "
                               f"pool is authoritative; JSONL will be corrected on next compression.")
            else:
                # The consolidation rewrite shrinks/reorders the log's prefix, so every
                # pinned prefix_sha256 for this log goes stale — the in-flight snapshots are
                # invalidated, not corrupt. Retire them now (own guard) so the next boot scan
                # never false-quarantines them; the agent still falls open to the JSONL loader.
                try:
                    from agent_cascade.snapshot import retire_snapshots_for_log
                    retire_snapshots_for_log(agent_pool, log_inst.log_path)
                except Exception as e:
                    logger.debug(f"Snapshot retire after consolidation failed for "
                                 f"'{target_agent_name}': {e}")
        except Exception as e:
            logger.error(f"Logger sync during consolidation failed for '{target_agent_name}': {e}")
            # Non-fatal: pool is correct

        # Phase 3's rebuild_conversation committed the L2 roll-up to the pool; the logger/JSONL
        # sync above is best-effort (pool is authoritative). Consolidation SUCCEEDED.
        return True

    finally:
        # Always clear recursion guard
        with _consolidation_lock:
            _consolidating_agents.discard(target_agent_name)


def _unload_unused_mcp_tools(instance, target_agent_name: str, summary_text) -> None:
    """Drop discovered MCP (deferred) tools unused across the current and previous L1 windows.

    Fires on EVERY successful L1 summarize. Anchoring the unload to the ordinary L1
    cadence gives an LRU window of invocations since the last unload, retained for one
    extra compression via ``_mcp_tools_used_prev``. Keep-set = MCP tool names the
    instance INVOKED in the current window (``instance._mcp_tools_used``, written by
    engine/tool_execution.py on each MCP call that returns a result) ∪ names invoked
    in the previous window (``instance._mcp_tools_used_prev``) ∪ every discovered MCP
    tool named in the post-compression ``summary_text``. Everything else currently
    discovered but not already unloaded is appended to ``instance._unloaded_mcp_tools``
    (a separate axis — the discovery list is never mutated) and announced via ONE
    marker notification queued onto the next tool result.

    The L1 summarize is the window boundary: on every call the current window rotates
    into the previous window (the previous window ages out exactly once) and the
    current window starts fresh — including on the no-discovered-tools early return.
    After a session reload both sets are empty by construction — correct, since
    "nothing has been invoked since the last L1 unload/reload" (aggressive, but any
    dropped tool is recoverable by re-running ``tool_search``). If the queued
    notification never drains (no tool call follows), those names simply re-offer on
    reload — the safe direction. Caller already gated on the live
    ``pool.settings.unload_unused_tools_post_compression`` (env-constant fallback).
    """
    # Lazy import: handler owns the marker constant and imports core at module load; importing it
    # here (and MCPManager) keeps the handler<->core import graph cycle-free.
    from agent_cascade.compression.handler import MCP_TOOLS_UNLOADED_MARKER
    from agent_cascade.tools.mcp_manager import MCPManager

    if instance is None:
        return

    # Window boundary is the L1 summarize itself: keep the union of the current and
    # previous windows, then rotate unconditionally (even on the no-discovered early
    # return below) so the previous window ages out exactly once and never freezes.
    current = set(instance._mcp_tools_used)
    used = current | set(instance._mcp_tools_used_prev)
    instance._mcp_tools_used_prev = current
    instance._mcp_tools_used.clear()

    discovered = list(getattr(instance, '_discovered_mcp_tools', None) or [])
    mcp_discovered = [n for n in discovered if MCPManager.is_mcp_tool(n)]
    if not mcp_discovered:
        return
    already_unloaded = set(getattr(instance, '_unloaded_mcp_tools', None) or [])

    summary = summary_text or ''
    # Summary keep-signal uses a word boundary, not raw substring: a short/common MCP name
    # (e.g. "log") must not be kept merely because the summary mentions "catalog". Names carry
    # '-' (a non-word char), so \b at each end correctly delimits the whole name from a longer
    # adjacent identifier run.
    def _in_summary(n):
        return re.search(rf'\b{re.escape(n)}\b', summary) is not None
    keep = {n for n in mcp_discovered if n in used or _in_summary(n)}
    # Only fresh names: already-unloaded stay unloaded; never re-announce them.
    unloaded = [n for n in mcp_discovered if n not in keep and n not in already_unloaded]
    if not unloaded:
        return

    instance._unloaded_mcp_tools.extend(unloaded)
    # Suppression is a SEPARATE axis: _discovered_mcp_tools is never mutated (see
    # agent_instance.py:365 and engine/helpers.py:144), so re-unlock is just popping a
    # name out of _unloaded_mcp_tools. tool_search re-offers via that pop, not a re-search.
    # ONE marker line queued onto the next tool result (zero new conversation messages,
    # KV-stable, no prompt-template adjacency hazard). session_io re-derives the unloaded
    # set from this marker when the log is replayed on session reload. MARKER + name list
    # must match the exact-prefix contract in pool/session_io._rederive_discovered_mcp_tools.
    # The #<seq> discriminator makes every marker line unique, so re-unloading an identical
    # set (after a re-unlock popped it in memory) is NOT deduped away by the exact-text guard
    # (which would silently lose the announcement and over-offer the names on reload).
    instance._mcp_unload_seq += 1
    notification_text = (
        f'{MCP_TOOLS_UNLOADED_MARKER} #{instance._mcp_unload_seq}: {', '.join(unloaded)}')
    # Mirrors handler._inject_compression_notification: append to the pending queue under the
    # per-instance lock with a dedup guard (exact line over the conversation, plus the undelivered
    # pending queue, to avoid a double-queue on rapid back-to-back L1 summarizations).
    with instance._compression_lock:
        notification_exists = any(
            notification_text in str(msg_field(m, 'content', '')).split('\n')
            for m in instance.conversation)
        if notification_text in instance._pending_notifications:
            notification_exists = True
        if not notification_exists:
            instance._pending_notifications.append(notification_text)
    logger.debug(f"[UNLOAD] '{target_agent_name}': unloaded {len(unloaded)} unused MCP "
                 f"tool(s) post-compression: {', '.join(unloaded)}")


def _self_compression_enabled(agent_pool) -> bool:
    """Pool-safe live read of the BUG_0631 same-agent self-compression toggle.

    Double-getattr so a pool-less caller (or one whose settings lacks the field) falls back to the
    env-seeded module constant instead of raising a bare AttributeError. Mirrors the
    :func:`_maybe_unload_unused_mcp_tools` live-read shape. NOTE: the fallback default only helps
    REAL objects that are genuinely missing the field — it does NOT defeat a ``MagicMock`` pool,
    whose auto-created ``.settings`` / ``.self_compression_enabled`` children are truthy and would
    flip a default-OFF feature ON (see [[magicmock-pool-setting-truthy-default]]). Live callers pass
    real pool objects, and the self-compression gate additionally requires ``engine is not None``,
    so a Mock-pool flip is not reachable in production — but tests must use ``type()`` namespaces
    (not MagicMock) if they want a meaningful OFF.
    """
    _pool_settings = getattr(agent_pool, 'settings', None)
    return bool(getattr(_pool_settings, 'self_compression_enabled',
                        settings.SELF_COMPRESSION_ENABLED))


def _maybe_unload_unused_mcp_tools(agent_pool, target_agent_name: str, summary_text) -> None:
    """Gate + best-effort wrapper around :func:`_unload_unused_mcp_tools` (L1 cadence).

    Called from compress_context step 13b on every successful non-dry-run L1 summarize, so every
    entry point (forced / tool / /compress) shares one uniform gate and a two-window LRU
    retention (current + previous L1 windows). The keep-set comes from
    ``instance._mcp_tools_used`` / ``_mcp_tools_used_prev`` (explicit usage tracking), NOT a scan of the dropped messages —
    so no pre-compression snapshot is taken and there is zero overhead when the knob is off
    (early return). An unload failure must never turn a successful compression into a failure,
    so all exceptions are swallowed to a debug log.
    """
    # UI toggle "Unload Unused MCP After Compression"
    # (PoolSettings.unload_unused_tools_post_compression). Read pool.settings LIVE so the UI
    # toggle applies without restart. The double getattr is pool-safe: a pool-less caller (or one
    # whose settings lacks the field) falls back to the module constant, which keeps env-only
    # contexts and monkeypatched tests meaningful.
    _pool_settings = getattr(agent_pool, 'settings', None)
    if not getattr(_pool_settings, 'unload_unused_tools_post_compression',
                   settings.UNLOAD_UNUSED_TOOLS_POST_COMPRESSION):
        return
    instance = agent_pool.get_instance(target_agent_name) if agent_pool is not None else None
    if instance is None:
        return
    try:
        _unload_unused_mcp_tools(instance, target_agent_name, summary_text)
    except Exception as e:
        logger.debug(f"[UNLOAD] post-compression unload failed for '{target_agent_name}': {e}")


def _thaw_system_prompt_after_compression(agent_pool, target_agent_name: str) -> None:
    """Thaw a frozen conv[0] so the next turn re-derives it from live sources.

    L1 already discards history and busts the KV prefix, so rebuilding the
    system prompt on the next turn costs no extra prefix loss — and live-resolved
    content (e.g. the orchestrator workflow variant selected from the pool's
    effort dial) would otherwise stay frozen until an unrelated rebuild. This
    only thaws: ``request_system_prompt_rebuild`` clears the freeze barrier and
    forces one working-set rebuild, then the normal NOT-frozen branch of
    ``_refresh_system_prompt`` rebuilds conv[0] and ``_sync_turn_cache``
    re-freezes it. Stable classes are skipped, mirroring the L2 chapter-rotation
    refresh: their prompts must stay byte-identical across reuse. Unfrozen
    instances are left alone (their next working-set miss already rebuilds).
    Best-effort: failures never affect the compression result.
    """
    try:
        from agent_cascade.shared_init import STABLE_SYSTEM_PROMPT_CLASSES

        get_instance = getattr(agent_pool, 'get_instance', None)
        instance = get_instance(target_agent_name) if callable(get_instance) else None
        if instance is None:
            return
        if (getattr(instance, 'agent_class', '') or '').lower() in STABLE_SYSTEM_PROMPT_CLASSES:
            return
        lock = getattr(instance, '_compression_lock', None)
        if lock is None:
            return
        # RLock: request_system_prompt_rebuild re-acquires it on this thread.
        # Holding it across the frozen check + thaw keeps the pair atomic
        # against a concurrent freeze on another thread.
        with lock:
            if not getattr(instance, '_system_prompt_frozen', False):
                return
            instance.request_system_prompt_rebuild()
    except Exception as e:  # noqa: BLE001 — best-effort, never affect compression result
        logger.debug(f"[SYSTEM_PROMPT] post-compression thaw failed for '{target_agent_name}': {e}")


@compress_phase('compress_enter')
def compress_context(
        agent_pool,
        target_agent_name: str,  # Which agent's context to compress
        fraction: float | None = None,  # Fraction of active history to discard (None → live state value)
        mode: str = 'auto',  # "auto" (LLM generates) or "manual" (summary provided)
        summary_text: str | None = None,  # Required when mode == "manual"
        force: bool = False,  # Bypass validation guards (forced compression at >95%)
        dry_run: bool = False,  # If True, generate summary but don't mutate pool
        precomputed_summary: str | None = None,  # Pre-generated summary to skip LLM call in auto mode
        trigger: str = 'agent',  # "agent" (guard applies) / "user" (/compress, bypass) / "forced" (>95%, bypass)
        *,
        engine=None,  # BUG_0631: ExecutionEngine driving the live turn (keyword-only, default None
                      # so every existing caller is byte-identical). When present AND enabled, L1 may
                      # summarize on the same instance (prefix-cache hit); when None, self-compression
                      # is inert and the Compressor path runs.
) -> CompressResult:
    """
    Unified compression function. Handles ALL compression triggers:

    - Forced (>95% context usage): orchestrator calls with force=True
    - Agent-triggered (agent calls compress_context tool): normal mode
    - Manual (user provides summary text): mode="manual" with summary_text

    Synchronous — uses engine.run() to invoke the Compression Agent.

    Fail-safe: if compression fails at any point, pool is untouched.

    Args:
        agent_pool: The AgentPool instance (single source of truth).
        target_agent_name: The agent instance name whose context to compress.
        fraction: Fraction of active history to discard (0.3 to 1.0).
        mode: "auto" for LLM-generated summary, "manual" for provided summary.
        summary_text: Required when mode == "manual". Raw summary text.
        force: If True, bypass the "not enough messages" guard.
        dry_run: If True, generate summary but don't mutate pool (for /compress command).
        precomputed_summary: Pre-generated summary to skip LLM call in auto mode.
        trigger: Who initiated compression. "agent" (default) applies the min-context-usage
            guard; "user" (/compress command) and "forced" (>95% auto) bypass it.

    Returns:
        CompressResult with success status, summary text, and metadata.
    """
    # ── 0a. Resolve live default (D-2d) ──
    if fraction is None:
        fraction = _runtime_state.compression_fraction

    # ── 0. Validate fraction range ──
    if not 0.0 <= fraction <= 1.0:
        return CompressResult(
            success=False,
            summary_text=None,
            marker_message=None,
            messages_discarded=0,
            tail_count=0,
            error='fraction must be between 0.0 and 1.0',
            mode=mode,
        )

    # ── 0. Validate manual mode has summary_text or precomputed_summary (before any other checks) ──
    if mode == 'manual' and not summary_text and not precomputed_summary:
        return CompressResult(
            success=False,
            summary_text=None,
            marker_message=None,
            messages_discarded=0,
            tail_count=0,
            error='Manual mode requires summary_text or precomputed_summary',
            mode=mode,
        )

    # ── 1. Snapshot pool state (single source of truth for entire compression) ──
    # Fetch history once here and reuse throughout. The compressor agent
    # adds messages to the pool during preview/apply, so fetching fresh history
    # at step 10 would cause insert_pos to point to wrong messages (desync bug).
    history = agent_pool.get_conversation(target_agent_name)
    active_start_idx, active_set, latest_summary_idx = (agent_pool.get_compression_target_set_from_conversation(
        target_agent_name, history))

    if not active_set:
        return CompressResult(
            success=False,
            summary_text=None,
            marker_message=None,
            messages_discarded=0,
            tail_count=0,
            error='No active messages to compress',
            mode=mode,
        )

    # ── 2. Guard: Already optimally compressed (<3 messages AND <200 tokens) ──
    try:
        total_tokens = _count_message_tokens(active_set)
    except Exception:
        # Token counting is advisory — if it fails, skip the token guard
        total_tokens = 0

    # ── 2b. Guard: agent-triggered min context usage (refuse if below threshold) ──
    # Applies ONLY to genuine agent-initiated calls. Bypassed when:
    #   * trigger != 'agent'  → /compress passes trigger='user' (explicit user action).
    #   * force               → the >95% forced path (execute_force_compression) sets force=True.
    #   * dry_run             → the /compress preview/approval path generates a summary for
    #                           user review without mutating the pool; that must never be
    #                           blocked by the usage guard, so dry-run is always allowed.
    if trigger == 'agent' and not force and not dry_run:
        _min_pct = getattr(agent_pool.settings, 'compression_min_usage_pct', COMPRESSION_MIN_USAGE_PCT)
        # Measure the LLM working set (what the LLM actually sees) — the same basis as the
        # compression trigger and the post-compression readout — NOT the raw persisted
        # superset `history`, which retains pre-marker history that never reaches the LLM and
        # would inflate the ratio, letting this guard under-refuse wasteful agent-triggered
        # compressions on long sessions.
        _usage_pct = _estimate_usage_pct(agent_pool, target_agent_name, agent_pool.slice_history_for_llm(history))
        if _usage_pct is None:
            logger.warning('min-usage guard: context usage could not be computed — failing open')
        elif _usage_pct < _min_pct:
            return CompressResult(
                success=False,
                summary_text=None,
                marker_message=None,
                messages_discarded=0,
                tail_count=len(active_set),
                error=f"Refused by min-usage guard: context {_usage_pct:.1f}% is below the "
                f"{_min_pct:.0f}% minimum for agent-triggered compression. "
                f"Context will fill naturally; use /compress to force it.",
                mode=mode,
            )

    # ── 3. Calculate discard count ──
    target_discard_count = compute_discard_count(active_set, fraction, force)

    # Check for error signal: -1 means tool chains extend past max_discard with no clean split
    if target_discard_count == -1:
        return CompressResult(
            success=False,
            summary_text=None,
            marker_message=None,
            messages_discarded=0,
            tail_count=len(active_set),
            error='Compression not possible at this ratio — tool-call chains extend past the keep zone',
            mode=mode,
        )

    # ── 3b. Determine compressor context window limit (for overfeeding check later) ──
    available_for_messages = None
    max_compressor_tokens = None
    try:
        # Find the largest context window among all compressor endpoints in the fallback chain
        if agent_pool.api_router:
            comp_chain = agent_pool.api_router.get_endpoint_chain('Compressor')
            for cfg in comp_chain:
                ep_limit = cfg.get('max_input_tokens', 0)
                if ep_limit and (max_compressor_tokens is None or ep_limit > max_compressor_tokens):
                    max_compressor_tokens = ep_limit

        # Use the largest available endpoint's context window
        if max_compressor_tokens:
            available_for_messages = int(max_compressor_tokens * 0.85)  # Reserve ~85% for input messages
        else:
            # Fallback: check compressor agent config directly (old behavior)
            comp_agent = agent_pool.get_agent('Compressor')
            if comp_agent:
                max_tokens = None
                if hasattr(comp_agent, 'llm') and hasattr(comp_agent.llm, 'generate_cfg'):
                    max_tokens = comp_agent.llm.generate_cfg.get('max_input_tokens')
                elif hasattr(comp_agent, 'llm') and hasattr(comp_agent.llm, 'cfg'):
                    max_tokens = comp_agent.llm.cfg.get('max_input_tokens')
                if max_tokens:
                    available_for_messages = int(max_tokens * 0.85)

        # Cap discard count so compressor can handle the messages (~500 tokens/msg estimate)
        if available_for_messages is not None:
            max_discardable = available_for_messages // 500
            target_discard_count = min(target_discard_count, max_discardable)
    except Exception:
        pass  # If we can't determine the limit, proceed with original count

    # Re-check boundary after capping (the cap can push us back to a dirty position)
    if target_discard_count < len(active_set):
        tail_keep = 2
        max_discard = len(active_set) - tail_keep
        refined = _refine_tool_call_boundary(active_set, target_discard_count, max_discard)
        if refined > max_discard:
            return CompressResult(
                success=False,
                summary_text=None,
                marker_message=None,
                messages_discarded=0,
                tail_count=len(active_set),
                error='Compression not possible at this ratio — tool-call chains extend past the keep zone',
                mode=mode,
            )
        target_discard_count = refined

    # ── 4a. Guard: Active set too small for safe compression (any mode) ──
    # Always keep at least 3 messages in active set so compression leaves ≥2 tail messages.
    if len(active_set) < 3:
        return CompressResult(
            success=False,
            summary_text=None,
            marker_message=None,
            messages_discarded=0,
            tail_count=len(active_set),
            error=f"Active set too small ({len(active_set)} messages) for safe compression. "
            f"Need at least 3 to preserve ≥2 tail messages.",
            mode=mode,
        )

    # ── 4b. Guard: Not enough to compress (unless force=True) ──
    # Combines the "already optimally compressed" check with the "not enough to discard" check.
    # If fewer than 3 messages AND under 200 tokens, OR if nothing to discard — defer.
    if not force:
        if (len(active_set) < 3 and total_tokens < 200) or target_discard_count <= 0:
            return CompressResult(
                success=False,
                summary_text=None,
                marker_message=None,
                messages_discarded=0,
                tail_count=len(active_set),
                error='Not enough messages to compress; deferring until more accumulate',
                mode=mode,
            )

    # ── 5. Force mode guard: if discard count is 0 in force mode, fail gracefully ──
    if force and target_discard_count < 1:
        return CompressResult(
            success=False,
            summary_text=None,
            marker_message=None,
            messages_discarded=0,
            tail_count=len(active_set),
            error='Force mode but compute_discard_count returned 0 — unexpected pool state',
            mode=mode,
        )

    # ── 6. Determine messages to send to the Compression Agent ──
    # Reuse `history` snapshot from step 1 (single source of truth).

    if latest_summary_idx != -1:
        # Include the new active messages being discarded (NOT the marker — its summary
        # is already extracted separately below and passed as existing_summary).
        # Including both would duplicate the last marker's content in what the compressor sees.
        target_messages = active_set[:target_discard_count]
    else:
        # First compression: include U0 (first user message) so the summary captures
        # the initial prompt/context, not just the messages being discarded.
        # U0 is at index 1 if SYS exists (active_start_idx=2), or index 0 otherwise (active_start_idx=1).
        u0_index = active_start_idx - 1
        target_messages = [history[u0_index]] + list(active_set[:target_discard_count])

    # ── Strip all base64 image data before compression ────────────────────────
    # The compressor only needs text content. _format_messages_for_summary() already
    # converts image items to text placeholders, but this ensures no base64 leaks
    # through string content or edge cases. Use max_images=0 to strip all base64.
    target_messages = strip_base64_from_images(target_messages, max_images=0)

    # ── 6b. ACTUAL token count check: verify target messages fit in compressor's context window ──
    # This is the TRUE overfeeding detection — counts real tokens instead of using rough estimates.
    if available_for_messages is not None:
        try:
            target_token_count = _count_message_tokens(target_messages, add_upload_info=False)

            # Estimate system message overhead from compressor agent config using CHARS_PER_TOKEN_ESTIMATE.
            comp_agent = agent_pool.get_agent('Compressor')
            if comp_agent and hasattr(comp_agent, 'system_message'):
                sys_prompt_tokens = len(str(comp_agent.system_message)) // CHARS_PER_TOKEN_ESTIMATE
            else:
                sys_prompt_tokens = 50  # fallback estimate

            # Actual compression prompt template size (with {history_text} replaced by empty
            # string) since the history_text portion maps to target_messages which we already
            # counted. A single incremental COMPRESSION_PROMPT serves both fresh and
            # re-compression (BUG_0713).
            prompt_template_chars = len(
                COMPRESSION_PROMPT.format(history_text='', end_instruction=''))
            prompt_template_tokens = prompt_template_chars // CHARS_PER_TOKEN_ESTIMATE

            prompt_overhead_tokens = sys_prompt_tokens + prompt_template_tokens

            # Note: for first compression U0 is included; for subsequent compressions the
            # existing summary text (extracted at step 7) is prepended by agent_invoker.py.
            total_estimated = target_token_count + prompt_overhead_tokens
            if total_estimated > available_for_messages:
                return CompressResult(
                    success=False,
                    summary_text=None,
                    marker_message=None,
                    messages_discarded=0,
                    tail_count=len(active_set),
                    error=
                    (f"Compression payload ({target_token_count} tokens + ~{prompt_overhead_tokens} overhead = "
                     f"~{total_estimated} total) exceeds compressor context window (~{available_for_messages} tokens). "
                     f"Try compressing with a lower ratio or use a larger-context endpoint."),
                    mode=mode,
                )
        except Exception as e:
            logger.debug(f"Token counting for overfeeding check failed (non-fatal): {e}")

    # ── 7. Get existing summary text from pool (reference-only context) ──
    # Reuse the history reference from step 6 instead of refetching it.
    existing_summary = None
    if latest_summary_idx != -1:
        summary_msg = history[latest_summary_idx]

        # Use extract_text_from_message to handle both string and multi-modal list content
        if isinstance(summary_msg, dict):
            wrapped_msg = Message(**summary_msg)
        else:
            wrapped_msg = summary_msg

        raw_content = extract_text_from_message(wrapped_msg, add_upload_info=True)

        # Extract the summary text between <context_summary> tags
        if '<context_summary>' in raw_content:
            try:
                existing_summary = raw_content.split('<context_summary>')[1].split('</context_summary>')[0].strip()
            except (IndexError, AttributeError):
                pass

    # ── 8. Generate or obtain summary (+ optional session caption) ──
    # The caption is parsed out of the compressor output (never placed in the marker
    # body) and stored in log metadata for UI display. Manual/precomputed paths have
    # no caption — they produce a plain summary with an empty caption.
    generated_caption = ''
    # Threaded warm-session from L1 (step 8) → L2 (step 14). Captured only when the warm fixed-name
    # instance actually served the L1 compression; released exactly once in the finally covering
    # step 14. Stays None for precomputed/manual/dry-run/flag-off/fresh-spawn paths (those return a
    # plain 2-tuple), so those paths stay byte-identical.
    l1_session = None
    if precomputed_summary:
        # Use a pre-generated summary (e.g., from /compress command after user approval)
        generated_summary = precomputed_summary.strip()
    elif mode == 'manual':
        generated_summary = summary_text.strip()
    else:
        try:
            # Only request a caption if one doesn't already exist (first-wins).
            _want_caption = False
            if not dry_run:
                try:
                    _cap_inst = agent_pool.get_instance(target_agent_name)
                    _cap_class = getattr(_cap_inst, 'agent_class', None) or target_agent_name
                    _cap_logger = agent_pool.get_logger(target_agent_name, _cap_class)
                    _want_caption = not _cap_logger.data['metadata'].get('caption')
                except Exception:
                    pass  # Non-fatal: default to no caption if logger unavailable

            # BUG_0631: same-agent self-compression (prefix-cache hit). When enabled AND an engine
            # is available AND not a dry run, summarize the L1 window on the SAME instance whose KV
            # prefix is already live — see compression/self_compressor.py. On ANY failure (cold
            # context, dangling boundary, invalid summary, FallbackCompressionRequired) this raises
            # SelfCompressionFailed and we fall through to the UNCHANGED invoke_compression_agent
            # path below (byte-for-byte fallback: the ephemeral turn never touched the conversation).
            generated_summary = None
            if engine is not None and not dry_run and _self_compression_enabled(agent_pool):
                from agent_cascade.compression.self_compressor import (
                    SelfCompressionFailed, summarize_self_compression)
                _live_inst = agent_pool.get_instance(target_agent_name)
                if _live_inst is not None:
                    try:
                        generated_summary, generated_caption = summarize_self_compression(
                            engine=engine,
                            instance=_live_inst,
                            want_caption=_want_caption,
                            max_turns=settings.SELF_COMPRESSION_MAX_TURNS,
                            compress_pct=int(round(fraction * 100)),
                        )
                    except SelfCompressionFailed as _sce:
                        logger.info(f"[SELF-COMP] '{target_agent_name}' falling back to Compressor: {_sce}")
                        generated_summary = None

            if generated_summary is None:
                # invoke_compression_agent() handles retries internally (reuses the same
                # compressor instance and resends the prompt on retryable validation failures).
                # With keep_warm_session, the warm-served path returns a 3-tuple whose last element is
                # the still-held WarmCompressorSession, so step 14 can thread L2 consolidation onto this
                # instance's warm KV prefix. A flag-off / fresh-spawn path returns a plain 2-tuple even
                # when keep_warm_session was requested, so unpack by length to stay byte-identical.
                _comp_result = invoke_compression_agent(
                    agent_pool=agent_pool,
                    target_messages=target_messages,
                    existing_summary=existing_summary,
                    caller_name=target_agent_name,  # Pass actual instance name for slot management
                    want_caption=_want_caption,
                    keep_warm_session=(not dry_run),
                )
                if (not dry_run) and len(_comp_result) == 3:
                    generated_summary, generated_caption, l1_session = _comp_result
                else:
                    generated_summary, generated_caption = _comp_result
        except RuntimeError as e:
            logger.error(f"Compression Agent failed: {e}")
            return _compression_failure(f"Compression Agent failed: {e}", mode=mode)
    try:
        # Validate we have a usable summary
        if not generated_summary:
            return CompressResult(
                success=False,
                summary_text=None,
                marker_message=None,
                messages_discarded=0,
                tail_count=0,
                error='Failed to obtain a valid summary',
                mode=mode,
            )

        # ── 9. Build the marker message ──
        # NOTE: the marker body contains ONLY the clean summary — the caption is parsed out
        # of the compressor output above and must NEVER leak into this <context_summary>
        # body (it would otherwise re-enter model context on future turns).
        # Extract the timestamp interval from the compressed window for the header.
        # Positional: start = ts of the first message in target_messages, end = ts of the
        # last message. This reflects the actual chunk being summarized (no inheritance from
        # a previous marker's creation time, which could cause inverted spans). Non-fatal: any
        # failure falls back to a neutral "N messages summarized" header.
        def _msg_ts(_msg):
            ts = _msg.get('ts') if isinstance(_msg, dict) else getattr(_msg, 'ts', None)
            return float(ts) if ts is not None else None

        def _is_marker(_msg):
            role = get_message_role(_msg)
            content = _msg.get('content', '') if isinstance(_msg, dict) else getattr(_msg, 'content', '')
            return (role == USER and isinstance(content, str) and content.startswith(COMPRESSION_MARKER))

        try:
            # Start: first message's ts. If it happens to be a marker (whose creation-time ts
            # is out of order with the chunk), fall back to the next non-marker message.
            first_ts = _msg_ts(target_messages[0])
            if first_ts is None or _is_marker(target_messages[0]):
                for _m in target_messages:
                    if not _is_marker(_m):
                        _t = _msg_ts(_m)
                        if _t is not None:
                            first_ts = _t
                            break

            # End: last message's ts. If it happens to be a marker, walk backwards.
            last_ts = _msg_ts(target_messages[-1])
            if last_ts is None or _is_marker(target_messages[-1]):
                for _m in reversed(target_messages):
                    if not _is_marker(_m):
                        _t = _msg_ts(_m)
                        if _t is not None:
                            last_ts = _t
                            break
        except Exception as e:
            logger.debug(f"Timestamp extraction for marker header failed (non-fatal): {e}")
            first_ts, last_ts = None, None

        # ── 8b. Extract the last supervisor task from the DISCARDED window (todo.md:143) ──
        # NOTE: scans active_set[:target_discard_count], NOT target_messages. On a first
        # compression target_messages prepends U0 (the original first user message, core.py step 6)
        # purely so the Compressor can see the initial prompt — but U0 is permanently excluded from
        # active_set and is NOT being discarded (it survives the trim untouched at index 1). Scanning
        # target_messages here would both be wrong (U0 stays in the pool verbatim) and duplicate the
        # first message inside the marker — exactly what todo.md:143 warns against. When U0 is the
        # only task, this yields None and no section is emitted, which is correct.
        last_task = extract_last_supervisor_task(active_set[:target_discard_count])

        marker_message = build_marker_message(
            generated_summary,
            first_ts=first_ts,
            last_ts=last_ts,
            n_messages=len(target_messages),
            last_task=last_task,
        )

        # Stamp the marker's completion ts at creation time. The marker is inserted via direct
        # pool mutation (step 10 below), bypassing append_message — the only place normal
        # messages get their Message.ts float. Without this, a repeat compression would read
        # getattr(marker, 'ts', None) → None and fall back to re-parsing the marker's
        # minute-granularity header text, losing precision on every hop. Idempotent: mirrors
        # append_message's guard (a pre-stamped ts, e.g. from JSONL reload, is never reset).
        if marker_message.ts is None:
            marker_message.ts = time.time()

        # ── 9b. Persist the session caption to log metadata (first meaningful one wins) ──
        # In-memory only: set_caption() updates data["metadata"]["caption"] and the existing
        # compression rewrite path (reset_history(rewrite=True) → _sync_marker_single_write,
        # triggered by handler._sync_logger_after_compression) re-emits line 1 with it. No new
        # full-file rewrite is added here. Skipped for dry-run (no pool/logger mutation).
        if generated_caption and not dry_run:
            try:
                _cap_inst = agent_pool.get_instance(target_agent_name)
                _agent_class = getattr(_cap_inst, 'agent_class', None) or target_agent_name
                _log_inst = agent_pool.get_logger(target_agent_name, _agent_class)
                _log_inst.set_caption(generated_caption)
            except Exception as e:
                logger.debug(f"Failed to set session caption in metadata (non-fatal): {e}")

        # ── Dry run: return early with summary but don't mutate pool ──
        if dry_run:
            logger.info(f"Dry-run compression for agent '{target_agent_name}': "
                        f"would discard {target_discard_count} messages.")
            return CompressResult(
                success=True,
                summary_text=generated_summary,
                marker_message=marker_message,
                messages_discarded=target_discard_count,
                tail_count=len(active_set) - target_discard_count,
                error=None,
                mode=mode,
                tokens_before=total_tokens,
                tokens_after=0,  # dry_run: no actual mutation happened
            )

        # ── 10. Apply to pool: trim → insert marker (atomic mutation via copy-and-replace) ──
        # NOTE: This is single-threaded by design — forced compression halts all other agents
        # before running, so no concurrent pool mutations can occur during this block.

        # Reuse `history` snapshot from step 1 (single source of truth).
        insert_pos = active_start_idx + target_discard_count

        # Safety check: insert position must be after the SYSTEM message
        if insert_pos < 1:
            raise RuntimeError(f"Insert position {insert_pos} would overwrite or precede SYSTEM message — "
                               f"pool state corrupted for agent '{target_agent_name}'")

        # Safety check: verify first kept message is not a FUNCTION response (orphaned from its A).
        # This catches desync between pool and active_set snapshot taken at step 1.
        if insert_pos < len(history):
            first_kept = history[insert_pos]
            role = get_message_role(first_kept)
            if role == FUNCTION:
                return CompressResult(
                    success=False,
                    summary_text=None,
                    marker_message=None,
                    messages_discarded=0,
                    tail_count=len(active_set),
                    error=f"Compression marker would be inserted before a FUNCTION response at position "
                    f"{insert_pos} — pool/active-set desync detected. "
                    f"Discard count={target_discard_count}, active_start_idx={active_start_idx}, "
                    f"history_len={len(history)}",
                    mode=mode,
                )

        # Atomic mutation via copy-and-replace: build new list and assign.
        try:
            new_history = history[:active_start_idx] + [marker_message] + history[insert_pos:]
            agent_pool.instance_conversations[target_agent_name] = new_history
        except Exception as e:
            # Fail-safe: pool mutation failed — this shouldn't happen but protect against it
            logger.error(f"Pool mutation during compression failed: {e}")
            return CompressResult(
                success=False,
                summary_text=generated_summary,
                marker_message=None,
                messages_discarded=0,
                tail_count=0,
                error=f"Pool mutation failed: {e}",
                mode=mode,
            )

        # Fix #5: Re-validate conversation length after mutation to detect concurrent modification
        post_mutation_conv = agent_pool.get_conversation(target_agent_name)
        if len(post_mutation_conv) != len(new_history):
            logger.warning(f"Compression aborted for '{target_agent_name}': "
                           f"conversation was modified during compression (race condition detected). "
                           f"Expected length {len(new_history)}, got {len(post_mutation_conv)}.")
            return CompressResult(
                success=False,
                summary_text=generated_summary,
                marker_message=None,
                messages_discarded=0,
                tail_count=0,
                error='Concurrent modification detected',
                mode=mode,
            )

        # ── 11. Calculate tail count and notify logger ──
        tail_count = len(active_set) - target_discard_count
        # NOTE: Logger sync is now handled by handler.py's _sync_logger_after_compression()
        # which calls reset_history(conv, rewrite=True) for all compression paths.
        # The insert_compression_marker() method in agent_instance_logger.py is deprecated.

        # ── 12. Calculate post-compression token count for telemetry (BUG 6 fix) ──
        # Estimate tokens_after by counting tokens of the summary marker message
        # plus the remaining tail messages (total_tokens - discarded_tokens + summary_tokens)
        try:
            # Count tokens in discarded messages
            discarded_tokens = _count_message_tokens(active_set[:target_discard_count])
            # Count tokens in the marker/summary message that replaces them
            summary_content = extract_text_from_message(marker_message, add_upload_info=True) if marker_message else ''
            summary_tokens = qwen_count(summary_content) if summary_content else 0
            tokens_after = max(total_tokens - discarded_tokens + summary_tokens, 0)
        except Exception:
            # Token counting is advisory — fall back to total_tokens estimate
            tokens_after = total_tokens

        # ── 13. Log the successful compression event ──
        logger.info(f"Clean-trim compression: Discarded {target_discard_count} messages "
                    f"for agent '{target_agent_name}'. Tail count: {tail_count}. "
                    f"Tokens: {total_tokens} -> {tokens_after}.")

        # ── 13b. Post-compression unload of unused deferred (MCP) tools ──
        # The unload fires on EVERY successful L1 summarize, not only when L2 consolidates.
        # The keep-set spans the current and previous L1 windows (``instance._mcp_tools_used``
        # and ``_mcp_tools_used_prev``), so deferred tools the agent stopped using are dropped
        # at L1 cadence instead of lingering until the next consolidation (which needs >=3
        # markers / the size budget). This is the SOLE call site of
        # ``_maybe_unload_unused_mcp_tools``; the consolidation branch below deliberately
        # runs none, so a compress_context that also consolidates never double-rotates the
        # window or double-announces. Keep-set = current ∪ previous window ∪ names in the
        # L1 summary_text; the current window rotates into the previous one here.
        # Knob-gated + best-effort inside the wrapper (off-path zero work, failures swallowed). Skipped
        # on dry_run — nothing is committed and no announcement should be queued.
        if not dry_run:
            _maybe_unload_unused_mcp_tools(agent_pool, target_agent_name, generated_summary)

        # ── 14. Post-compression hierarchical consolidation check ──
        if not dry_run:
            try:
                from agent_cascade.agent_pool import AgentPool

                post_history = agent_pool.get_conversation(target_agent_name)
                post_markers = AgentPool.find_all_marker_indices(post_history)
                marker_count = len(post_markers)
                should_run, reason = _should_consolidate(
                    agent_pool, target_agent_name, post_history, post_markers, effective_limit=None)

                if should_run:
                    logger.info(f"Triggering hierarchical consolidation for '{target_agent_name}' "
                                f"({reason}): will consolidate oldest {marker_count - 1}")
                    consolidated = _consolidate_markers(agent_pool, target_agent_name, l1_session=l1_session,
                                                        effective_limit=None)
                    # BUG_0704: the unused-deferred-tool unload no longer rides the roll-up here. It
                    # fires on the L1 cadence in step 13b above, so consolidation must NOT run a second
                    # one — that would double-clear a window the L1 pass already closed and could
                    # double-announce. ``consolidated`` is retained only to log the roll-up outcome.
                    logger.info(f"Hierarchical consolidation "
                                f"{'committed' if consolidated else 'aborted'} for '{target_agent_name}'.")
            except Exception as e:
                logger.error(f"Hierarchical consolidation failed for '{target_agent_name}' (non-fatal): {e}. "
                             f"Normal compression succeeded; markers will be consolidated on next cycle.")
    finally:
        # Threaded L1 warm-session: release exactly once on every path from capture (step 8)
        # to consolidation (step 14) — including the summary-validation / pool-mutation /
        # concurrent-modification early returns, the step-14 skip (marker_count < threshold),
        # and any exception. _consolidate_markers does NOT release a threaded session, so this
        # is the single owner of its release. No-op when l1_session is None (dry-run / manual /
        # precomputed / flag-off / fresh-spawn paths).
        if l1_session is not None:
            l1_session.release()

    # ── 15. Memory-hint state reset (feature: memory_hint, plan §5.2) ────────
    # On a real (non-dry-run) success, clear the target instance's read-set + cooldown
    # so memories are re-hintable after context loss. Covers both L1 chunk replacement
    # and L2 marker consolidation (consolidation runs earlier in this same path).
    if not dry_run:
        try:
            _mh_inst = agent_pool.get_instance(target_agent_name)
            if _mh_inst is not None:
                _mh_inst._reset_memory_hint_state()
        except Exception as e:  # noqa: BLE001 — best-effort, never affect compression result
            logger.debug(f"[MEMORY_HINT] post-compression reset failed for '{target_agent_name}': {e}")

    # ── 15b. Thaw the system prompt so the next turn re-derives conv[0] ─────
    # Only reachable on a real (non-dry-run) success: every failure path returns
    # earlier, and the dry-run return above skips this. Placed after step 14 so
    # an L2 consolidation that already rebuilt conv[0] directly does not leave
    # the freeze set behind it; the next turn's rebuild is then a no-op write
    # when the builder output is unchanged.
    if not dry_run:
        _thaw_system_prompt_after_compression(agent_pool, target_agent_name)

    return CompressResult(
        success=True,
        summary_text=generated_summary,
        marker_message=marker_message,
        messages_discarded=target_discard_count,
        tail_count=tail_count,
        error=None,
        mode=mode,
        tokens_before=total_tokens,
        tokens_after=tokens_after,
    )
