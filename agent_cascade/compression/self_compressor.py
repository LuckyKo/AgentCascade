"""BUG_0631 / BUG_0641 — same-agent L1 self-compression (prefix-cache hit).

When the pool toggle ``self_compression_enabled`` is ON and compression is reached from an
engine-driven *in-loop* path (so the caller provably holds its live slot + KV/prefix cache),
summarize the L1 window on the **same agent instance** instead of spawning a separate Compressor.
The mechanism is deliberately thin (BUG_0641 simplification): append the single
``SELF_COMPRESS_PROMPT`` (or ``SELF_COMPRESS_UPDATE_PROMPT`` when a prior summary exists)
instruction to the live working view the engine already prefilled for this instance and drive a
non-logged ephemeral turn (plus at most one template-nudge turn when the reply skips the
structured headings). The leading prompt tokens are byte-identical to that prefilled view, so
only the appended instruction is a cache MISS (see [[kv-cache-two-layers-prefix-vs-blob]] Layer B:
the prefix cache is token-position keyed; AC keeps the prompt identical rather than computing a
hash). No cut/head slicing, no re-embedded history — the model summarizes what is already in
context and is told to focus on the oldest ``compress_pct``% because the most recent messages are
kept verbatim by the caller's downstream marker push.

Log integrity holds **by construction**: the ephemeral turn is built as
``cached_view + [summarize_instruction]`` and fed to ``engine._call_llm_with_injection`` (which
never touches ``instance.conversation`` nor the JSONL logger). Nothing is appended to the
conversation, so the count-based delta in ``response_pipeline._log_messages_to_jsonl`` is a no-op
for this turn — the only logged turn is the normal compacted-history feedback, identical to the
toggle-OFF path. The marker build + pool push (compression/core.py step 9/10) then rebuilds
``[summary] + [tail]`` exactly as it does for the unchanged Compressor path.

The primitive is *not* inert: it overwrites token-cache fields
(``_last_actual_token_count`` / ``_allocated_max_input_tokens``), may resolve and record a
different endpoint (``_last_endpoint_config``), may sticky-escalate routing (``routed_tier``),
ephemeral mode (``ephemeral=True``), which suppresses the pool-mutating fallback/loop-recovery
compression machinery, prevents re-embedding history, and re-raises
``FallbackCompressionRequired``. Streaming-UI writes are normally suppressed by ephemeral mode,
but are re-enabled for this module's summary sub-turn via the scoped ``_summary_sub_turn`` flag
(BUG_0666) so the live bubble advances instead of freezing. The helper also snapshots and
restores all of those instance fields in a finally, so the fallback path starts from exactly
the state a toggle-OFF run would see.

On any failure the helper raises :class:`SelfCompressionFailed` so ``compression/core.py`` falls
through to the **unchanged** ``invoke_compression_agent`` path (byte-for-byte fallback). Failure
causes: cold context (nothing prefilled → a HIT is impossible), no usable assistant summary within
the N-turn budget, or a ``FallbackCompressionRequired`` escaping the primitive (which would
otherwise trigger real compression of the pool being summarized).
"""
import copy
import time
from contextlib import nullcontext
from typing import Any, List, Tuple

# BUG_0666: shared stream-broadcast helper — same module-top import style as
# agent_invoker.py:17 (safe here because this module is only ever imported lazily
# from compression/core.py, by which time engine.core is fully loaded).
from agent_cascade.api_integration import broadcast_stream_update
from agent_cascade.compression.agent_invoker import (_SUMMARY_PREFIXES, _parse_compression_output,
                                                      _summary_has_template_heading)
from agent_cascade.compression.helpers import get_message_role
from agent_cascade.exceptions import AgentTerminatedError, FallbackCompressionRequired
from agent_cascade.llm.schema import ASSISTANT, USER, Message
from agent_cascade.log import _AppLoggerProxy
from agent_cascade.prompts.dna import (CAPTION_INSTRUCTION, COMPRESSION_TEMPLATE_NUDGE,
                                       END_MARKER_INSTRUCTION, SELF_COMPRESS_PROMPT,
                                       SELF_COMPRESS_UPDATE_PROMPT)
from agent_cascade.utils.thinking_block import strip_thinking_blocks
from agent_cascade.utils.utils import extract_text_from_message

logger = _AppLoggerProxy()


class SelfCompressionFailed(Exception):
    """Raised when the same-agent path cannot produce a valid summary.

    The caller (compression/core.py) catches this and falls through to the unchanged
    ``invoke_compression_agent`` path. Never propagated past ``compress_context``.
    """


# Instance fields mutated by the ephemeral LLM call that must be restored afterwards so the
# caller/fallback observes exactly the state a toggle-OFF run would see.
_EPHEMERAL_STATE_ATTRS = (
    '_last_actual_token_count',
    '_allocated_max_input_tokens',
    '_last_endpoint_config',
    'routed_tier',
    '_streaming_responses',
)
_MISSING = object()


def _msg_content(msg) -> Any:
    return msg.get('content') if isinstance(msg, dict) else getattr(msg, 'content', None)


def build_self_summarize_instruction(want_caption: bool, compress_pct: int = 70,
                                     is_update: bool = False) -> Message:
    """Build the single USER instruction message appended to the warm working view.

    Uses SELF_COMPRESS_PROMPT (or SELF_COMPRESS_UPDATE_PROMPT when updating an existing summary)
    from prompts/dna.py — a distinct prompt from COMPRESSION_PROMPT that points at the
    conversation already in the caller's KV/prefix cache, carrying NO re-embedded history.
    ``compress_pct`` tells the model to focus on summarizing the oldest ~that fraction, since the
    most recent messages are kept verbatim by the caller's push. Mirrors the Compressor's
    end-instruction construction (agent_invoker.py) verbatim so output validation is identical.
    """
    end_instruction = ' ' + END_MARKER_INSTRUCTION + (CAPTION_INSTRUCTION if want_caption else '')
    prompt_template = SELF_COMPRESS_UPDATE_PROMPT if is_update else SELF_COMPRESS_PROMPT
    content = prompt_template.format(end_instruction=end_instruction, compress_pct=compress_pct)
    return Message(role=USER, content=content)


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
        if content.startswith(('[SYSTEM ERROR', '[RETRYING]')):
            continue
        # Strip conversational filler prefixes, same rules as the Compressor extractor.
        lower = content.lower()
        for prefix in _SUMMARY_PREFIXES:
            if lower.startswith(prefix):
                content = content[len(prefix):].strip().lstrip(':\n \t')
                lower = content.lower()
        return content
    return ''


def summarize_self_compression(
    engine, instance, want_caption: bool, max_turns: int, compress_pct: int = 70,
    existing_summary: str | None = None,
) -> Tuple[str, str]:
    """Produce an L1 summary on the same warm instance. The prompt is appended to the live working
    view already in context; the turn is not logged (uses _call_llm_with_injection). When an
    existing summary is present, uses the update prompt variant (still no re-embedded history).
    Raises SelfCompressionFailed on any failure so core.py falls back to the Compressor."""
    if engine is None or instance is None:
        raise SelfCompressionFailed('engine/instance unavailable')
    cached_view = getattr(instance, '_cached_llm_messages', None)
    if not cached_view:
        raise SelfCompressionFailed('cold context: no warm working view prefilled (HIT impossible)')

    _snapshot = {}
    for _name in _EPHEMERAL_STATE_ATTRS:
        _value = getattr(instance, _name, _MISSING)
        if _value is not _MISSING and _name in ('_last_endpoint_config', '_streaming_responses'):
            _value = copy.deepcopy(_value)
        _snapshot[_name] = _value
    try:
        instruction = build_self_summarize_instruction(
            want_caption, compress_pct, is_update=bool(existing_summary))
        ephemeral = list(cached_view) + [instruction]
        nudge_message = Message(role=USER, content=COMPRESSION_TEMPLATE_NUDGE)
        last_error = ''
        # BUG_0666: enable streaming for the summary sub-turn. llm_call reads this flag at four
        # sites: :652/:930/:950 relax the three streaming-WRITE gates; :1201 suppresses the
        # pool-mutating loop-recovery compression. The pool-mutating FCR raise (:612) stays
        # keyed on bare ephemeral. Cleared in the finally so it can never leak into the next
        # real turn.
        instance._summary_sub_turn = True
        # Fresh per-call throttle state + tick counter. No persistent per-instance throttle
        # exists, and none is needed: while this runs the parent consumer is same-thread and
        # blocked in next(), so exactly one broadcaster runs per instance.
        last_send = 0.0
        last_len = 0
        tick_num = 0
        max_attempts = max(1, int(max_turns))

        def _drive_turn(request, label):
            nonlocal last_send, last_len, tick_num
            turn_assistant = []
            try:
                for msg in engine._call_llm_with_injection(
                        instance, request, ephemeral=True):
                    if msg is None:
                        # Engine yielded a UI-update tick — the relaxed streaming-write gate has
                        # already written the partial under _compression_lock. Mirror the
                        # run_agent_unified consumer pattern: snapshot the engine's own partial
                        # UNDER the lock, broadcast OUTSIDE the lock, threading the yield
                        # timestamp through so the L6 no-lag probe measures compression frames.
                        now = time.monotonic()
                        with instance._compression_lock:
                            partial = list(instance._streaming_responses)
                        last_send, last_len = broadcast_stream_update(
                            pool=engine.pool,
                            instance_name=instance.instance_name,
                            turn_output=partial,
                            is_streaming_tick=True,
                            tick_num=tick_num,
                            now_sec=now,
                            last_send=last_send,
                            last_resp_len=last_len,
                            yield_time=now,
                        )
                        tick_num += 1
                    elif get_message_role(msg) == ASSISTANT:
                        turn_assistant.append(msg)
            except FallbackCompressionRequired as fcr:
                raise SelfCompressionFailed(f'FallbackCompressionRequired escaped: {fcr}') from fcr
            except Exception as e:  # non-retryable (BUG_0203 class): payload unchanged → fail fast
                raise SelfCompressionFailed(
                    f'{label} raised {type(e).__name__}: {e}') from e
            raw = _last_assistant_summary(turn_assistant)
            if not raw:
                raise SelfCompressionFailed(f'{label} produced no usable assistant summary')
            return raw

        for attempt in range(1, max_attempts + 1):
            raw = _drive_turn(ephemeral, f'ephemeral turn {attempt}')
            try:
                parsed = _parse_compression_output(raw)
            except RuntimeError as e:  # retryable format failure (missing marker) → keep N-turn budget
                last_error = f'ephemeral turn {attempt} invalid summary: {e}'
                continue
            if _summary_has_template_heading(parsed[0]):
                return parsed
            # One-shot template nudge (BUG_0706): append the prior freeform reply + nudge to the
            # same warm prefix so the model sees what it is being corrected on. This is a single
            # advisory retry outside the max_turns format-retry budget; any failure fails open to
            # the valid freeform summary rather than breaking compression.
            nudge_request = ephemeral + [Message(role=ASSISTANT, content=raw), nudge_message]
            try:
                nudged_raw = _drive_turn(nudge_request, 'template nudge turn')
            except SelfCompressionFailed as e:
                if isinstance(e.__cause__, AgentTerminatedError):
                    raise e.__cause__
                logger.warning(
                    f"[SELF-COMP] template nudge retry failed ({e}) — keeping freeform summary")
                return parsed
            try:
                nudged_parsed = _parse_compression_output(nudged_raw)
            except RuntimeError as e:
                logger.warning(
                    f"[SELF-COMP] template nudge retry invalid summary ({e}) — "
                    f"keeping freeform summary")
                return parsed
            return nudged_parsed
        raise SelfCompressionFailed(f'no valid same-agent summary in {max_attempts} turns (last: {last_error})')
    finally:
        # BUG_0666 (R4): always clear the sub-turn flag, and do it BEFORE the state restore,
        # so it can never leak into the next real turn even if the restore below raises.
        instance._summary_sub_turn = False
        _lock = getattr(instance, '_compression_lock', None)
        with (_lock if _lock is not None else nullcontext()):
            for _name, _value in _snapshot.items():
                if _value is _MISSING:
                    if hasattr(instance, _name):
                        try:
                            delattr(instance, _name)
                        except (AttributeError, TypeError):
                            pass
                else:
                    setattr(instance, _name, _value)
            # BUG_0666 (M2): prefix hygiene. History just shrank (the caller pushes the
            # compacted [summary]+[tail]); clear any sub-turn partial — including the restored
            # snapshot value — so the parent's UI bubble rebuilds clean. The restore alone
            # already discards fresh sub-turn partials; this additionally clears a non-empty
            # entry snapshot left by an earlier commit/abort.
            instance._streaming_responses = []
