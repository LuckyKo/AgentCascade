"""BUG_0631 — same-agent L1 self-compression (prefix-cache hit).

When the pool toggle ``self_compression_enabled`` is ON and compression is reached from an
engine-driven *in-loop* path (so the caller provably holds its live slot + KV/prefix cache),
summarize the L1 window on the **same agent instance** instead of spawning a separate Compressor.
The leading prompt tokens of the ephemeral request are byte-identical to the working view the
engine last prefilled for this instance, so only the appended instruction is a cache MISS (see
[[kv-cache-two-layers-prefix-vs-blob]] Layer B: the prefix cache is token-position keyed; AC keeps
the prompt identical rather than computing a hash).

Log integrity holds **by construction**: the ephemeral turn is built as
``retained_view + [summarize_instruction]`` and fed to
``engine._call_llm_with_injection`` (which never touches ``instance.conversation`` nor the JSONL
logger). Nothing is appended to the conversation, so the count-based delta in
``response_pipeline._log_messages_to_jsonl`` is a no-op for this turn — the only logged turn is
the normal compacted-history feedback, identical to the toggle-OFF path.

On any failure the helper raises :class:`SelfCompressionFailed` so ``compression/core.py`` falls
through to the **unchanged** ``invoke_compression_agent`` path (byte-for-byte fallback). Failure
causes: cold context (nothing prefilled → a HIT is impossible), a dangling tool-call boundary at
the retained cut, an invalid summary within the N-turn budget, or a ``FallbackCompressionRequired``
escaping the primitive (which would otherwise trigger real compression of the pool being summarized).

The primitive is *not* inert — ``_call_llm_with_injection`` overwrites
``instance._last_actual_token_count`` / ``_allocated_max_input_tokens`` from the ephemeral prompt
(``engine/helpers.py`` ``_on_token_count``/``_on_usage``), which the *next* real compression check
reads. The helper snapshots those caches and restores them in a finally, so the fallback path starts
from exactly the state a toggle-OFF run would see.

UI visibility during the ephemeral turn uses an ephemeral ``instance._ui_projection`` (rolled
history + appended prompt) plus the engine's normal ``_streaming_responses``. Neither touches
persisted conversation/JSONL state; both are cleared in the finally below.
"""
import time
from typing import Any, List, Tuple

from agent_cascade.compression.agent_invoker import _SUMMARY_PREFIXES, _parse_compression_output
from agent_cascade.compression.helpers import _has_pending_tool_calls, get_message_role
from agent_cascade.exceptions import FallbackCompressionRequired
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message
from agent_cascade.log import _AppLoggerProxy
from agent_cascade.pool.conversation import SPINE_TOC_HEADER
from agent_cascade.prompts.dna import (CAPTION_INSTRUCTION, COMPRESSION_MARKER,
                                       END_MARKER_INSTRUCTION, SELF_COMPRESS_PROMPT)
from agent_cascade.settings import STREAM_UPDATE_MIN_INTERVAL_SEC
from agent_cascade.state_ops import restore_precompression_checkpoint
from agent_cascade.utils.thinking_block import strip_thinking_blocks
from agent_cascade.utils.utils import extract_text_from_message

logger = _AppLoggerProxy()

# The self-compression prompt (SELF_COMPRESS_PROMPT, defined in prompts/dna.py) is a single USER
# instruction appended to the retained working view, which is already in the caller's KV/prefix
# cache. It is a distinct prompt from COMPRESSION_PROMPT (which re-embeds the history via
# {history_text}), so it points at the conversation already in context and carries no history block.


class SelfCompressionFailed(Exception):
    """Raised when the same-agent path cannot produce a valid summary.

    The caller (compression/core.py) catches this and falls through to the unchanged
    ``invoke_compression_agent`` path. Never propagated past ``compress_context``.
    """


def _msg_content(msg) -> Any:
    return msg.get('content') if isinstance(msg, dict) else getattr(msg, 'content', None)


def _is_spine_toc(msg) -> bool:
    """True if ``msg`` is the transient spine-ToC user message inserted by slice_history_for_llm.

    Detected STRUCTURALLY by the renderer's header prefix (``SPINE_TOC_HEADER``), not by position:
    the ToC is only present when the instance has an archived spine, so a positional skip would
    mis-slice the (common) ToC-free view. See pool/conversation.py ``_render_spine_toc``.
    """
    content = _msg_content(msg)
    return isinstance(content, str) and content.startswith(SPINE_TOC_HEADER)


def build_self_summarize_instruction(want_caption: bool) -> Message:
    """Build the single USER instruction message appended to the retained working view.

    Uses SELF_COMPRESS_PROMPT (prompts/dna.py) — a distinct prompt from COMPRESSION_PROMPT that
    points at the conversation already in the caller's KV/prefix cache, carrying NO re-embedded
    history. Mirrors the Compressor's end-instruction construction (agent_invoker.py:706-707)
    verbatim so output validation is identical.
    """
    end_instruction = ' ' + END_MARKER_INSTRUCTION + (CAPTION_INSTRUCTION if want_caption else '')
    content = SELF_COMPRESS_PROMPT.format(end_instruction=end_instruction)
    return Message(role=USER, content=content)


def _set_ephemeral_ui_projection(instance: Any, projected_messages: List[Any]) -> None:
    """Install the UI-only projected history for a self-compression turn.

    Clears any stale prior partial so the first frame is a clean non-partial full
    replacement (rolled history + prompt, empty assistant side). The persisted
    conversation is never touched.
    """
    projection = {
        'messages': list(projected_messages),
        'kind': 'self_compression',
    }
    lock = getattr(instance, '_compression_lock', None)
    if lock is not None:
        with lock:
            instance._streaming_responses = []
            instance._ui_projection = projection
    else:
        instance._streaming_responses = []
        instance._ui_projection = projection


def _clear_ephemeral_ui_projection(instance: Any) -> None:
    """Remove the UI projection and ephemeral turn's partial (under lock when present)."""
    lock = getattr(instance, '_compression_lock', None)
    if lock is not None:
        with lock:
            instance._streaming_responses = []
            instance._ui_projection = None
    else:
        instance._streaming_responses = []
        instance._ui_projection = None


def _push_ui_update(engine: Any, instance: Any) -> None:
    """Best-effort UI stream publish for the projected self-compression view."""
    try:
        publisher = getattr(engine, 'stream_publisher', None)
        if publisher is None:
            return
        push = getattr(publisher, 'push_periodic_update', None)
        if not callable(push):
            return
        caller = getattr(instance, 'parent_instance', None) or getattr(instance, 'instance_name', '')
        push(caller)
    except Exception:
        # UI streaming is best-effort; never fail the compression turn because of a push.
        pass


def _head_boundary_in_view(view: List[Message]) -> int:
    """Index in the sliced working view where the compressible (active) region starts.

    The slice is ``[SYS][U0][markers…][tail]``. L1's active region begins immediately after the
    last compression marker; with no markers it begins after ``[SYS][U0]``. This mirrors
    ``get_compression_target_set_from_conversation`` mapped into the sliced view's index space
    (the only new mapping — the discard *count* itself is unchanged L1 logic).
    """
    last_marker = -1
    for i, msg in enumerate(view):
        content = _msg_content(msg)
        if isinstance(content, str) and content.startswith(COMPRESSION_MARKER):
            last_marker = i
    if last_marker >= 0:
        return last_marker + 1
    # No markers: active region starts after [SYS][U0][optional spine-ToC].
    idx = 1 if view and get_message_role(view[0]) == SYSTEM else 0
    if idx < len(view) and get_message_role(view[idx]) == USER:
        idx += 1  # skip past U0
    # The slice chokepoint inserts a transient spine-ToC USER message right after [SYS][U0]
    # (pool/conversation.py _maybe_insert_spine_toc). It is structural, NOT part of the active
    # region, so the cut must skip it too — detected by its rendered header, never positionally,
    # or ToC-free views would be mis-sliced. Without this skip the cut lands one short and the
    # last discarded message is neither summarized nor retained.
    if idx < len(view) and _is_spine_toc(view[idx]):
        idx += 1
    return idx


def _last_assistant_summary(msgs: List[Any]) -> str:
    """Extract the usable summary text from the ephemeral turn's messages.

    Mirrors the reverse-assistant-scan in agent_invoker (skip empty assistant messages, skip the
    ``[SYSTEM ERROR …]`` string the engine commits for a failed turn so it is never laundered into
    a summary). Returns '' if no usable assistant text exists.
    """
    for msg_obj in reversed(msgs or []):
        if get_message_role(msg_obj) != ASSISTANT:
            continue
        content = strip_thinking_blocks(
            extract_text_from_message(msg_obj, add_upload_info=False)).strip()
        if not content:
            continue
        if content.startswith('[SYSTEM ERROR'):
            continue
        # Strip conversational filler prefixes, same rules as the Compressor extractor.
        lower = content.lower()
        for prefix in _SUMMARY_PREFIXES:
            if lower.startswith(prefix):
                content = content[len(prefix):].strip().lstrip(':\n \t')
                lower = content.lower()
        return content
    return ''


def summarize_via_same_agent(
    engine: Any,
    instance: Any,
    target_discard_count: int,
    want_caption: bool,
    max_turns: int,
    preckpt_enabled: bool = False,
) -> Tuple[str, str]:
    """Produce an L1 summary on the same agent instance (prefix-cache reuse).

    Args:
        engine: The ExecutionEngine driving the live turn (provides ``_call_llm_with_injection``).
        instance: The live AgentInstance whose KV prefix is reused.
        target_discard_count: L1's computed discard count (single source of truth for the cut).
        want_caption: Whether a caption was requested (first-compression only).
        max_turns: N-turn budget before giving up and falling back.

    Returns:
        ``(summary_body, caption)`` with the end marker stripped and the caption parsed out.

    Raises:
        SelfCompressionFailed: cold context, dangling boundary, invalid summary within N turns,
            or a primitive failure (incl. FallbackCompressionRequired). The caller falls through to
            the unchanged Compressor path.
    """
    if engine is None or instance is None:
        raise SelfCompressionFailed('engine/instance unavailable')

    # Warm gate (decision #3): a HIT requires the engine to have already prefilled this instance's
    # working view. A cold first turn has no ``_cached_llm_messages`` yet, so the same-agent path
    # would only add a full prefill cost — skip it and let the Compressor run.
    cached_view = getattr(instance, '_cached_llm_messages', None)
    if not cached_view:
        raise SelfCompressionFailed('cold context: no warm working view prefilled (HIT impossible)')

    # Drive the ephemeral turn off the exact working view the engine last saw (best prefix
    # identity); fall back to a fresh slice only if the cached view was cleared.
    view = list(cached_view)

    # Snapshot the token ground-truth caches the primitive overwrites and restore them in finally,
    # so the next real compression check (and the byte-for-byte fallback) see pre-call state.
    #
    # ACCEPTED LEAKS (plan Risk #2, cheaper option — NOT restored, on purpose):
    #   (UI-only _streaming_responses and _ui_projection are scratch state cleared in finally below.)
    #   * routed_tier: stays sticky STRONG after a failed attempt (the sticky-routing design). A
    #       same-agent retry that escalates the tier is desirable, not a regression to undo.
    #   * endpoint-cursor: the ephemeral call may advance the rotation cursor, but rotation is
    #       stateless w.r.t. correctness — the next real turn picks whatever endpoint is current.
    # Restoring these would require the helper to know the engine's internal cache layout (a fragile
    # coupling) for zero correctness gain, so the plan deliberately leaves them.
    _tok = getattr(instance, '_last_actual_token_count', 0)
    _alloc = getattr(instance, '_allocated_max_input_tokens', None)
    projection_installed = False
    summary_succeeded = False

    try:
        head = _head_boundary_in_view(view)
        cut = head + int(target_discard_count)
        if cut <= 0 or cut >= len(view):
            raise SelfCompressionFailed(
                f'invalid cut {cut} for view len {len(view)} (head {head})')

        retained_view = view[:cut]

        # Dangling-boundary guard (decision #2): if the last retained message still has pending tool
        # calls, its results are NOT in the retained prefix — an odd placement the model can loop on.
        # Refuse and fall back rather than risk the loop. (compute_discard_count's
        # _refine_tool_call_boundary already avoids most splits; this is the residual safety net.)
        if retained_view and _has_pending_tool_calls(retained_view[-1]):
            raise SelfCompressionFailed('retained view ends at a dangling tool-call boundary')

        instruction = build_self_summarize_instruction(want_caption)

        # UI-only projection: show the post-cut history (head + kept tail) plus the
        # compression prompt while the summary streams. instance.conversation/JSONL stay
        # untouched (the ephemeral turn is not persisted).
        projected_messages = list(view[:head]) + list(view[cut:]) + [instruction]
        _set_ephemeral_ui_projection(instance, projected_messages)
        projection_installed = True
        _push_ui_update(engine, instance)  # non-partial roll + prompt frame
        last_push_time = time.monotonic()

        _comp_inst = getattr(instance, 'instance_name', '?')

        last_error = ''

        # COMPRESSION_KV_PRECHECKPOINT (off by default): restore the warm pre-compression
        # checkpoint L1ckp_<name> right before the ephemeral turn so NInfer's prefix cache hits
        # the warm prefix instead of re-prefilling. Gated on _preckpt_saved_this_window (NOT the
        # toggle alone): we only restore when THIS entry into the save band actually wrote the
        # checkpoint, so a stale L1ckp_<name> left by an earlier conversation state is never loaded
        # (and load_state's side effect — registering _last_manual_restore, which suppresses the
        # .auto.bin auto-restore for 300 s keyed by model — is only incurred when we truly want the
        # warm hit). Placed AFTER the cut / dangling-boundary validation above, so a path that bails
        # BEFORE the attempt never touches the autoloader. The fallback to the Compressor can still
        # be reached later: SelfCompressionFailed is also raised by the retry loop below, which
        # compression/core.py catches to fall through to invoke_compression_agent (which never
        # touches the autoloader). Best-effort: a failed restore logs and the turn proceeds cold.
        if preckpt_enabled and getattr(instance, '_preckpt_saved_this_window', False):
            restore_precompression_checkpoint(instance)

        for attempt in range(1, max(1, int(max_turns)) + 1):
            ephemeral = retained_view + [instruction]
            turn_assistant: List[Any] = []
            try:
                for msg in engine._call_llm_with_injection(instance, ephemeral):
                    if msg is None:
                        # Ephemeral UI tick: forward the growing summary partial (throttled),
                        # mirroring the engine's normal None-tick consumer.
                        now = time.monotonic()
                        if now - last_push_time >= STREAM_UPDATE_MIN_INTERVAL_SEC:
                            _push_ui_update(engine, instance)
                            last_push_time = now
                        continue
                    if get_message_role(msg) == ASSISTANT:
                        turn_assistant.append(msg)
            except FallbackCompressionRequired as fcr:
                # Context-window pressure on the ephemeral prompt: re-compressing the pool we are
                # building the summary from would be self-referential. Convert to our fallback signal.
                raise SelfCompressionFailed(
                    f'FallbackCompressionRequired escaped the ephemeral turn: {fcr}') from fcr
            except SelfCompressionFailed:
                raise
            except Exception as e:  # primitive transport/parse failure → clean fallback
                # NON-retryable: an engine/transport error on the byte-identical ephemeral prompt is
                # the BUG_0203 failure class — re-sending the same oversized/failed payload every
                # round is wasteful and (for a hard transport error) futile. Fail fast to the
                # unchanged Compressor path rather than burning the N-turn budget (sibling logic:
                # agent_invoker.py [COMPRESSION_LLM_FAILURE] non-retryable classification).
                err = f'ephemeral turn {attempt} raised {type(e).__name__}: {e}'
                logger.info(f'[SELF-COMP] {_comp_inst}: {err} (non-retryable)')
                raise SelfCompressionFailed(err) from e

            raw = _last_assistant_summary(turn_assistant)
            if not raw:
                # NON-retryable for the same reason: an empty / [SYSTEM ERROR]-surfaced completion
                # means the engine produced nothing usable — the payload is unchanged, so a retry
                # returns the same result. Fail fast (BUG_0203 class).
                err = f'ephemeral turn {attempt} produced no usable assistant summary'
                logger.info(f'[SELF-COMP] {_comp_inst}: {err} (non-retryable)')
                raise SelfCompressionFailed(err)
            try:
                # Reuse the exact Compressor parse unchanged (marker strip, body-empty / missing-
                # marker raise, caption tail parse). Raises RuntimeError on an invalid summary.
                parsed = _parse_compression_output(raw)
            except RuntimeError as e:
                # Retryable format failure: the model DID produce content but it was malformed;
                # non-deterministic regeneration can fix this, so keep the N-turn retry.
                last_error = f'ephemeral turn {attempt} invalid summary: {e}'
                logger.info(f'[SELF-COMP] {_comp_inst}: {last_error}')
                continue
            summary_succeeded = True
            return parsed

        raise SelfCompressionFailed(
            f'no valid same-agent summary in {max(1, int(max_turns))} turns (last: {last_error})')
    finally:
        if projection_installed:
            _clear_ephemeral_ui_projection(instance)
            if not summary_succeeded:
                # Failure/fallback path: restore the persisted-history view immediately so the
                # legacy Compressor run does not leave the projected view on screen.
                _push_ui_update(engine, instance)
        # Restore the token ground-truth caches overwritten by the ephemeral prompt so the next
        # real turn / the byte-for-byte fallback start from pre-call state.
        instance._last_actual_token_count = _tok
        if _alloc is not None:
            instance._allocated_max_input_tokens = _alloc
