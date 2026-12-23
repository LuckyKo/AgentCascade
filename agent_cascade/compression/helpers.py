"""Helper functions for the compression system."""
import copy
from agent_cascade.log import _AppLoggerProxy
import re
from datetime import datetime
from typing import Any, List, Tuple

from agent_cascade.llm.schema import ASSISTANT, FUNCTION, USER, Message
from agent_cascade.prompts.dna import COMPRESSION_BASELINE_TEMPLATE
from agent_cascade.settings import COMPRESSION_MAX_LAST_TASK_CHARS, COMPRESSION_REVIEW_MAX_RETRIES
from agent_cascade.utils.utils import extract_text_from_message, get_message_stats

logger = _AppLoggerProxy()

# Matches the timestamp interval embedded in compression marker headers, e.g.
# "2026-09-06 10:14 → 2026-09-07 08:30, 22h 16m" (L1: prefixed "L1, ") or "L2, <same>, <caption>".
# Anchored on the arrow pattern only — no surrounding parens and no level prefix required — so it
# matches both L1 and L2 formats regardless of their leading "L1, "/"L2, " token. Groups: (1) start
# datetime, (2) end datetime.
_MARKER_TS_RE = re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) → (\d{4}-\d{2}-\d{2} \d{2}:\d{2})')

# BUG_0709: a stray HTML <template> tag in a compression summary makes every byte AFTER it
# invisible in the UI — marked.parse → DOMPurify → innerHTML treats <template> content as inert.
# The DNA prompts (dna.py) forbid the tags, but the compressor LLM leaks a lone opener anyway, so
# both marker builders strip any <template>/</template> occurrence (case-insensitive, tolerant of
# whitespace and attributes) from the summary before it enters the <context_summary> body.
_STRAY_TEMPLATE_TAG_RE = re.compile(r'<\s*/?\s*template\b[^>]*>', re.IGNORECASE)

# Trailing block appended to a compression marker carrying the verbatim text of the last
# genuine supervisor task found in the discarded window (todo.md:143). Rendered AFTER
# </context_summary> — never inside it — because every summary consumer
# (extract_summary_from_marker, the existing_summary reference-context path, the _CONTEXT_SUMMARY_RE
# UI cache) takes the first <context_summary>..</context_summary> pair and would otherwise
# ingest the raw task as summary text. Raw only: no framing sentence, per the supervisor's
# decision to keep system-flavoured prose out of the supervisor's own message.
LAST_TASK_SECTION = '\n\n<last_supervisor_task>\n{task}\n</last_supervisor_task>'

# BUG_0439: trailing block appended to an L2 consolidation marker carrying the LLM-generated
# caption for THIS consolidated segment (its topic). Rendered AFTER </context_summary> — never
# inside it — for the same reason as LAST_TASK_SECTION: every summary consumer takes the first
# <context_summary>..</context_summary> pair. Unlike the L1 last-task block, this one is read back
# by the _consolidate_markers archive hook to seed the session-spine ToC (one stable line, round-
# trips through JSONL). Skipped when the caption is empty, so a legacy L2 carries no such tag and
# the archive hook falls back to the summary's first line.
L2_CAPTION_SECTION = '\n\n<l2_caption>{caption}</l2_caption>'

# Max characters of the L2 marker's header caption label. The header sits on the single
# "... ---" opening line inside the marker's parentheses, so the caption is collapsed to one
# line and capped here (total length INCLUDING the trailing ellipsis is <= this value) to keep
# that line from wrapping. The full caption text is still stored verbatim in the <l2_caption>
# body block (and re-read by the spine-archiving hook); this cap only governs the terse label.
L2_HEADER_CAPTION_MAX_CHARS = 80


def _one_line_header_field(text: str, max_chars: int) -> str:
    """Collapse *text* into a single-line, length-capped header field.

    Compression marker headers live on one line inside the ``({header}) ---`` opening, so any
    embedded newline would break the single-line layout every summary consumer assumes. All
    runs of whitespace (newlines included) are collapsed to single spaces; a long field is
    truncated so the result (ellipsis included) never exceeds ``max_chars`` chars. Returns ''.
    """
    collapsed = ' '.join(str(text).split())
    if len(collapsed) > max_chars:
        # Reserve one char for the ellipsis so the total field stays within max_chars.
        collapsed = collapsed[:max_chars - 1].rstrip() + '…'
    return collapsed


def _effective_review_retries(agent_pool) -> int:
    """Live-source retry count for the compaction-review gate.

    Reads pool.settings.compression_review_max_retries at call time (the live truth updated by the UI save
    handler and loaded from pool_settings.json at boot), re-applies the 0..5 clamp (PoolSettings.from_dict
    does NOT clamp, and a stale/partial persisted value must not escape the bound), and falls back to the
    import-time settings default only when the pool genuinely lacks .settings. 0 == gate fully off.

    NOTE for tests: a bare MagicMock pool auto-creates settings.compression_review_max_retries as a child
    mock, whose int() == 1 — it never reaches the fallback default here. Any test must set
    pool.settings.compression_review_max_retries explicitly. See .agent_lessons/magicmock-pool-setting-truthy-default.md
    """
    try:
        settings = getattr(agent_pool, 'settings', None)
        raw = getattr(settings, 'compression_review_max_retries', COMPRESSION_REVIEW_MAX_RETRIES)
        return max(0, min(5, int(raw)))
    except (TypeError, ValueError):
        return max(0, min(5, int(COMPRESSION_REVIEW_MAX_RETRIES)))


def _is_transient_compression_miss(e: Exception) -> bool:
    """Single source for the L1/L2 retryable-vocabulary contract: a compression or
    consolidation RuntimeError is retryable ONLY when it is a transient missing-end-marker
    or empty-summary miss. Any other RuntimeError (timeout, network, infra) is hard —
    do not burn extra Compressor calls on it. Shared by invoke_compression_agent (L1)
    and _consolidate_markers (L2)."""
    m = str(e).lower()
    return 'missing end marker' in m or 'empty summary' in m


def is_compression_marker(msg: Any) -> bool:
    """Check if a message is a valid compression marker.

    A message is a compression marker if it has role=USER, content starts with
    COMPRESSION_MARKER prefix, and contains <context_summary> tags (the latter
    prevents false positives from arbitrary user messages that might coincidentally
    start with the marker prefix).

    Args:
        msg: A Message object or dict.

    Returns:
        True if the message is a valid compression marker.
    """
    from agent_cascade.prompts.dna import COMPRESSION_MARKER
    role = get_message_role(msg)
    content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
    return (role == USER and isinstance(content, str) and content.startswith(COMPRESSION_MARKER) and
            '<context_summary>' in content)


# Prefix identifying agent-to-agent task messages (lifecycle_manager.py:329,335).
# Format: "Context: This is a message from {caller}.\n{context}\n\nTask: {task}\n\nPlease help with this task."
# Supervisors can use the same prefix on their own tasks if they want them preserved in compression markers.
_TASK_PREFIX = 'Context: This is a message from'


def is_supervisor_task_message(msg: Any) -> bool:
    """True if msg is a USER-role task message carrying the agent-to-agent task prefix.

    Matches messages starting with ``Context: This is a message from`` — the prefix added by
    ``lifecycle_manager._build_task_message()`` for call_agent tasks (lifecycle_manager.py:329).
    Supervisors may use the same prefix on their own tasks to opt in to compression-marker
    preservation. All other USER messages (system notifications, loop warnings, async tool
    results, plain supervisor chatter) are excluded by default.

    Args:
        msg: A Message object or dict.

    Returns:
        True if the message is a tagged task; False otherwise.
    """
    if get_message_role(msg) != USER:
        return False
    if is_compression_marker(msg):
        return False
    content = extract_text_from_message(msg, add_upload_info=False)
    if not isinstance(content, str) or not content.strip():
        return False
    return content.lstrip().startswith(_TASK_PREFIX)


def extract_last_supervisor_task(messages: Any) -> str | None:
    """Return the verbatim text of the last genuine supervisor task in ``messages``.

    Scans from the end (most recent first) and returns the first message that passes
    ``is_supervisor_task_message``. Returns None if there is no qualifying message — e.g. when
    the discarded window holds only system-injected USER messages, or on a first compression
    where U0 (the only task) sits outside the active set.

    Args:
        messages: Iterable of Message objects or dicts to scan (typically the discarded window).

    Returns:
        The stripped text of the last genuine supervisor task, or None if there is none.
    """
    for msg in reversed(list(messages)):
        if is_supervisor_task_message(msg):
            return extract_text_from_message(msg, add_upload_info=False).strip() or None
    return None


def select_markers_for_consolidation(marker_indices: List[int]) -> Tuple[List[int], int]:
    """Select which markers to consolidate vs keep.

    Consolidation strategy: merge all markers except the newest (last one).
    The newest marker is preserved because it represents the most recent summary
    boundary and may reference context that hasn't been superseded by older markers.

    Args:
        marker_indices: Sorted list of marker indices in chronological order.

    Returns:
        Tuple of (indices_to_consolidate, index_to_keep).
        indices_to_consolidate contains all but the last marker.
        index_to_keep is the newest (last) marker index.

    Raises:
        ValueError: If marker_indices is empty.
    """
    if not marker_indices:
        raise ValueError('Cannot select markers from empty list')
    if len(marker_indices) < 2:
        # Not enough markers to consolidate — return all as "keep", none to consolidate
        return [], marker_indices[-1]

    return marker_indices[:-1], marker_indices[-1]


def filter_jsonl_for_consolidation(
    existing_msgs: List[dict],
    new_marker_msg: dict,
    last_marker_idx: int,
) -> Tuple[List[dict], int]:
    """Filter JSONL messages for hierarchical consolidation.

    Strategy (aligns with pool consolidation): keep the marker in JSONL that matches
    the newest marker in pool state (M7 equivalent), replace the first marker before it
    with the new L2 consolidated marker, and remove all intermediate redundant markers.
    All raw (non-marker) messages are preserved.

    When ``last_marker_idx`` is -1, the newest L1 marker has not yet been written to the
    JSONL file (it will be appended later by ``reset_history``). In that case ALL markers
    currently in the file are consolidation candidates: the first is replaced with the new
    L2 marker and all others are skipped — no file marker is kept as-is.

    Args:
        existing_msgs: Current messages in JSONL (as dicts).
        new_marker_msg: The new L2 consolidated marker message dict to insert.
        last_marker_idx: Index of the marker in existing_msgs that matches the newest
            marker in pool state (always kept), or -1 if that marker is not yet in the file
            (all file markers are then consolidation candidates).

    Returns:
        Tuple of (filtered_messages, markers_removed_count).
    """
    from agent_cascade.prompts.dna import COMPRESSION_MARKER

    result_msgs = []
    new_marker_inserted = False
    markers_skipped = 0

    for i, msg in enumerate(existing_msgs):
        content = msg.get('content', '')

        if isinstance(content, str) and content.startswith(COMPRESSION_MARKER):
            # This is the marker in JSONL matching pool's newest — always keep it.
            # When last_marker_idx == -1 (newest L1 not yet written to file), no marker
            # matches this branch, so all markers flow through the replace/skip path below.
            if last_marker_idx >= 0 and i == last_marker_idx:
                result_msgs.append(msg)
            elif not new_marker_inserted:
                # First marker before last — replace with new L2 marker
                result_msgs.append(new_marker_msg)
                new_marker_inserted = True
            else:
                # Intermediate redundant marker (M1..M6) — skip it
                markers_skipped += 1
        else:
            # Not a marker — always keep raw messages
            result_msgs.append(msg)

    # If no old markers were found in JSONL, insert L2 at beginning of message area
    if not new_marker_inserted and new_marker_msg:
        result_msgs.insert(0, new_marker_msg)

    return result_msgs, markers_skipped


def extract_summary_from_marker(msg: Any) -> str | None:
    """Extract the summary text from a compression marker message.

    Parses content between <context_summary>...</context_summary> tags.

    Args:
        msg: A Message object or dict that is a compression marker.

    Returns:
        The extracted summary text, or None if parsing fails or summary is empty.
    """
    try:
        content = extract_text_from_message(msg, add_upload_info=False)
        if not isinstance(content, str):
            return None
        if '<context_summary>' in content and '</context_summary>' in content:
            summary_text = content.split('<context_summary>', 1)[1].split('</context_summary>', 1)[0].strip()
            return summary_text if summary_text else None
    except Exception:
        pass
    return None


_L2_CAPTION_RE = re.compile(r'<l2_caption>(.*?)</l2_caption>', re.DOTALL)


def extract_l2_caption_from_marker(msg: Any) -> str | None:
    """Extract the LLM-generated L2 caption from a consolidation marker (BUG_0439 §1b.3).

    Returns the text inside the first ``<l2_caption>...</l2_caption>`` block, stripped, or None
    when the marker carries no such block (a legacy L2 created before the feature, or a non-
    compliant LLM run). The archive hook falls back to the summary's first line in that case, so
    an absent caption is expected, not an error.
    """
    try:
        content = extract_text_from_message(msg, add_upload_info=False)
        if not isinstance(content, str):
            return None
        match = _L2_CAPTION_RE.search(content)
        if not match:
            return None
        caption = match.group(1).strip()
        return caption if caption else None
    except Exception:
        return None


def get_message_role(msg) -> str:
    """Extract role from a message (handles both dict and object formats)."""
    return msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '')


def _has_pending_tool_calls(msg) -> bool:
    """
    Check if an assistant message has pending tool/function calls.

    Handles three detection modes:
    1. Legacy mode: function_call attribute on the message
    2. Native OpenAI streaming: tool_index in extra dict (set by oai.py)
    3. Standard OpenAI format: tool_calls array (direct attribute or dict key)

    Works with Message objects, dicts, and any object with role attributes.

    Args:
        msg: A Message object, dict, or any object with role attributes.

    Returns:
        True if the message has tool calls that expect FUNCTION responses.
    """
    if msg is None:
        return False

    # Support both dict-style and attribute-style access
    is_dict = isinstance(msg, dict)

    # Legacy mode: check function_call attribute / key
    fc = msg.get('function_call') if is_dict else getattr(msg, 'function_call', None)
    if fc is not None:
        return True

    # Standard OpenAI format: check tool_calls array (direct attribute or dict key)
    tc = msg.get('tool_calls') if is_dict else getattr(msg, 'tool_calls', None)
    if isinstance(tc, list) and len(tc) > 0:
        return True

    # Native OpenAI streaming mode: check for tool_index in extra dict
    # (set by oai.py when parsing streaming responses)
    extra = msg.get('extra') if is_dict else getattr(msg, 'extra', None)
    if isinstance(extra, dict):
        if 'tool_index' in extra:
            return True

    return False


def _get_function_call_ids(msg):
    """
    Extract function_id(s) from an ASSISTANT message's tool call.

    Returns a list of function IDs (strings). Empty list if no tool calls found.
    Supports legacy mode (function_call + extra.function_id), native streaming
    (extra.tool_index with extra.function_id), and standard OpenAI tool_calls array.
    """
    if msg is None:
        return []

    is_dict = isinstance(msg, dict)
    ids = []

    # Standard OpenAI format: check tool_calls array
    tc = msg.get('tool_calls') if is_dict else getattr(msg, 'tool_calls', None)
    if isinstance(tc, list):
        for call in tc:
            cid = call.get('id') if isinstance(call, dict) else getattr(call, 'id', None)
            if cid:
                ids.append(cid)
        return ids

    # Legacy/streaming mode: check extra.function_id or construct from tool_index
    fc = msg.get('function_call') if is_dict else getattr(msg, 'function_call', None)
    if fc is not None:
        extra = msg.get('extra') if is_dict else getattr(msg, 'extra', None)
        if isinstance(extra, dict):
            fid = extra.get('function_id')
            if fid:
                return [fid]
            # Fallback: use tool_index as ID if function_id missing
            tidx = extra.get('tool_index')
            if tidx is not None:
                return [str(tidx)]
        # Synthetic fallback: no extra dict — use function_call name as ID
        fc_name = fc.get('name', 'unknown') if isinstance(fc, dict) else getattr(fc, 'name', 'unknown')
        return [fc_name]

    return []


def _get_function_result_id(msg):
    """
    Extract the function_id from a FUNCTION result message.

    Returns the function ID string, or None if not found.
    The function_id is stored in extra['function_id'] per OpenAI spec.
    """
    if msg is None:
        return None

    is_dict = isinstance(msg, dict)
    extra = msg.get('extra') if is_dict else getattr(msg, 'extra', None)
    if isinstance(extra, dict):
        fid = extra.get('function_id')
        if fid:
            return str(fid)

    # Fallback: check name attribute (some messages use name as ID)
    name = msg.get('name') if is_dict else getattr(msg, 'name', None)
    return name


def _count_tool_responses(msg) -> int:
    """Count how many FUNCTION response messages follow an ASSISTANT's tool calls."""
    if msg is None:
        return 0

    is_dict = isinstance(msg, dict)
    tc = msg.get('tool_calls') if is_dict else getattr(msg, 'tool_calls', None)
    if isinstance(tc, list) and len(tc) > 0:
        return len(tc)
    fc = msg.get('function_call') if is_dict else getattr(msg, 'function_call', None)
    if fc is not None:
        return 1
    extra = msg.get('extra') if is_dict else getattr(msg, 'extra', None)
    if isinstance(extra, dict) and 'tool_index' in extra:
        return 1
    return 0


def _refine_tool_call_boundary(active_set, discard, max_discard):
    """
    Advance the discard boundary past any split ASSISTANT→FUNCTION tool-call pairs.

    Key insight: the split happens BEFORE msg[discard]. So msg[discard] is the first
    message in the keep zone. The first A of any pair/chain is always safe (its Fs
    follow it in the keep zone). Only intermediate As in a batched chain and orphaned
    Fs are unsafe.

    Rules (no ID matching needed):
      1) Landed on FUNCTION — skip past consecutive FUNCTIONs (their matching A is
         already discarded, so these Fs would be orphans if we kept them split).
      2) Landed on ASSISTANT with tool calls AND the previous message is also an
         ASSISTANT with tool calls — this is an intermediate A in a batched chain
         [A(tc), A(tc), F, F], unsafe. Skip past the remaining As then their Fs.
      3) Everything else (first A of a pair/chain, plain messages) — safe split point.

    Args:
        active_set: List of messages being compressed.
        discard: Current discard count (cut point).
        max_discard: Maximum allowed discard count.

    Returns:
        Refined discard count that doesn't split tool-call chains.
    """
    # Use <= so we also check the position at exactly max_discard — if it's an unsafe
    # boundary (FUNCTION or intermediate A), we advance past it even though that will
    # exceed max_discard. The caller's post-validation will then detect the keep zone breach.
    while discard <= max_discard:
        msg = active_set[discard]

        if get_message_role(msg) == FUNCTION:
            # Rule 1: landed on FUNCTION — skip past consecutive Fs
            while discard < len(active_set) and get_message_role(active_set[discard]) == FUNCTION:
                discard += 1

        elif _has_pending_tool_calls(msg) and discard > 0 and _has_pending_tool_calls(active_set[discard - 1]):
            # Rule 2: landed on intermediate A in a batched chain — skip past remaining As then their Fs
            while discard < len(active_set) and _has_pending_tool_calls(active_set[discard]):
                discard += 1
            while discard < len(active_set) and get_message_role(active_set[discard]) == FUNCTION:
                discard += 1

        else:
            # Rule 3: safe split point (first A of pair/chain, or plain message)
            break

    # Return the unclamped value — the caller will clamp and check if refinement
    # pushed past max_discard (which triggers post-validation).
    return discard


def _token_initial_discard_count(active_set, fraction, cumulative_tokens=None):
    """Initial discard count covering ``fraction`` of the active token context.

    Uses cumulative per-message token counts (the same ``get_message_stats`` basis
    as context-usage accounting) instead of equal-weight message count. Returns
    None when token stats are unavailable or all zero so the caller can fall back
    to the legacy message-count formula (fail-open).
    """
    if not active_set:
        return 0
    if fraction <= 0:
        return 0

    if cumulative_tokens is None:
        try:
            cumulative_tokens = []
            running = 0
            for msg in active_set:
                running += int(get_message_stats(msg).get('tokens', 0) or 0)
                cumulative_tokens.append(running)
        except Exception:
            return None

    if len(cumulative_tokens) != len(active_set):
        return None
    try:
        total = cumulative_tokens[-1]
    except Exception:
        return None
    if total <= 0:
        return None

    target = total * fraction
    for discard, seen in enumerate(cumulative_tokens, start=1):
        if seen >= target:
            return discard
    return len(active_set)


def compute_discard_count(active_set, fraction, force, *, cumulative_tokens=None):
    """
    Calculate how many messages to discard from the active set.

    Algorithm:
    1. Start from the oldest-message prefix covering ``fraction`` of the active
       set's actual token context (token basis). Falls back to
       ``int(len(active_set) * fraction)`` when token stats are unavailable.
    2. If not force: keep at least 2 tail messages (clamp discard to len-2)
    3. If force: ensure at least 1 message is discarded AND keep at least 2 tail messages
    4. Refine: scan forward from cut point to avoid splitting ASSISTANT→FUNCTION pairs

    Args:
        active_set: List of active (uncompressed) messages eligible for compression.
        fraction: Fraction of the active set's token context to discard (0.0 to 1.0).
        force: If True, bypass the "keep 2 tail" guard and compress at least 1 message.
        cumulative_tokens: Optional precomputed cumulative token counts for
            ``active_set`` (same length). When omitted, computed via
            ``get_message_stats``.

    Returns:
        Number of messages to discard from the active set, or -1 if compression
        is not valid at this ratio (tool chains extend past the keep zone with no clean split).
    """
    if not active_set:
        return 0

    token_count = _token_initial_discard_count(active_set, fraction, cumulative_tokens)
    if token_count is None:
        discard = int(len(active_set) * fraction)
    else:
        discard = token_count

    if not force:
        # Keep at least 2 tail messages for agent continuity
        discard = max(0, min(discard, len(active_set) - 2))
    else:
        # Force mode: compress at least 1 but keep at least 2 tail messages to prevent over-compression
        discard = max(1, min(discard, len(active_set) - 2))

    # ── Refine: avoid splitting ASSISTANT(tool_call) → FUNCTION(result) pairs ──
    # Always keep at least 2 tail messages regardless of mode. In force mode the
    # difference is only that we guarantee at least 1 discard (above), not that
    # we squeeze more out of the tail.
    tail_keep = 2
    max_discard = len(active_set) - tail_keep

    # Refinement advances discard forward when it encounters unsafe boundaries.
    # If final discard exceeds max_discard, compression is invalid at this ratio.
    discard = _refine_tool_call_boundary(active_set, discard, max_discard)

    # If discard went past the keep zone boundary (len - 2), no clean split exists
    if discard > len(active_set) - tail_keep:
        return -1  # Signal: tool chains extend past the keep zone with no clean split

    # Post-refinement guard: verify the first kept message is not a FUNCTION response.
    # This catches edge cases where refinement landed on an ASSISTANT but its matching
    # FUNCTION was skipped (e.g., multi-call A with interleaved responses).
    if discard < len(active_set):
        msg = active_set[discard]
        role = get_message_role(msg)
        if role == FUNCTION:
            return -1  # Signal: boundary landed on a FUNCTION response

    return discard


def _format_timestamp_interval(start_ts, end_ts, n_messages=0):
    """Build the compression marker header from a timestamp interval + duration.

    Renders as ``"{start} → {end}, {duration}"`` using full local date+time
    (e.g. ``"2026-09-06 10:14 → 2026-09-07 08:30, 22h 16m"``). The duration is
    formatted adaptively so it stays short and easy to parse:
      - < 60s        -> ``"45s"``
      - < 3600s      -> ``"48m"`` (whole minutes; falls back to seconds if 0)
      - < 86400s     -> ``"1h 12m"``
      - >= 86400s    -> ``"2d 3h 16m"`` (days included when present)

    If either timestamp is missing/None, falls back to a neutral
    ``"{n_messages} messages summarized"`` header so the marker still renders.

    Args:
        start_ts: Start of the covered window (unix seconds).
        end_ts: End of the covered window (unix seconds).
        n_messages: Number of compressed messages (used only for the fallback).

    Returns:
        The header string to embed in the marker template's ``{header}`` slot.
    """
    if start_ts is None or end_ts is None:
        return f"{n_messages} messages summarized"

    start_str = format_marker_timestamp(start_ts)
    end_str = format_marker_timestamp(end_ts)
    if start_str is None or end_str is None:
        return f"{n_messages} messages summarized"

    duration = int(round(max(0.0, float(end_ts) - float(start_ts))))
    if duration < 60:
        dur_str = f"{duration}s"
    elif duration < 3600:
        minutes = duration // 60
        dur_str = f"{minutes}m" if minutes > 0 else f"{duration}s"
    elif duration < 86400:
        hours, seconds = divmod(duration, 3600)
        minutes = seconds // 60
        dur_str = f"{hours}h {minutes}m"
    else:
        days, rem = divmod(duration, 86400)
        hours, seconds = divmod(rem, 3600)
        minutes = seconds // 60
        dur_str = f"{days}d {hours}h {minutes}m"

    return f"{start_str} → {end_str}, {dur_str}"


def format_marker_timestamp(ts) -> str | None:
    """Render a unix timestamp as the local ``YYYY-MM-DD HH:MM`` used in marker headers.

    Shared by the header formatter and the consolidation input ("SUMMARY i (starts …)").
    The naive string is rendered in LOCAL time, matching ``_parse_marker_timestamps``'s
    ``strptime(...).timestamp()`` round-trip.

    Args:
        ts: Unix seconds, or None.

    Returns:
        The formatted local datetime, or None when *ts* is missing/unrepresentable.
    """
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M')
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def _stamp_summary_span(msg: Message, first_ts, last_ts) -> Message:
    """Record a marker's covered window in its ``summary_start_ts``/``summary_end_ts``.

    These fields are the authoritative span for later L1/L2 compaction: the marker's
    ``.ts`` is its CREATION time (the END of the window), so using it as a start — or
    re-parsing the minute-granularity header — drifts or collapses multi-day spans.
    Rendered header text remains the JSONL-reload fallback.

    Args:
        msg: The marker message to annotate (mutated in place).
        first_ts: First covered timestamp (unix seconds), or None.
        last_ts: Last covered timestamp (unix seconds), or None.

    Returns:
        The same message, for call-site convenience.
    """
    if first_ts is not None:
        try:
            msg.summary_start_ts = float(first_ts)
        except (TypeError, ValueError):
            pass
    if last_ts is not None:
        try:
            msg.summary_end_ts = float(last_ts)
        except (TypeError, ValueError):
            pass
    return msg


def _append_last_task_section(content: str, last_task: str | None) -> str:
    """Append the ``<last_supervisor_task>`` block to a marker body (todo.md:143).

    Used by :func:`build_marker_message` (L1 only). Truncates before appending so the
    closing tag always survives. Returns *content* unchanged when *last_task* is falsy.
    """
    if not last_task:
        return content
    task = last_task.strip()
    if len(task) > COMPRESSION_MAX_LAST_TASK_CHARS:
        task = task[:COMPRESSION_MAX_LAST_TASK_CHARS] + '\n…[truncated]'
    return content + LAST_TASK_SECTION.format(task=task)


def _strip_stray_template_tags(summary_text):
    """Strip stray HTML <template>/</template> tags from a raw compression summary (BUG_0709).

    A lone <template> opener in the <context_summary> body makes the entire summary after it
    invisible in the UI (HTML <template> content is inert through the marked.parse → DOMPurify →
    innerHTML render path), even though the raw marker text is intact. Matching is case-insensitive
    and tolerant of whitespace/attributes; a word merely STARTING with "template" (e.g.
    <templating>) is preserved. Non-string input passes through unchanged so a caller that does
    not yet have a str summary cannot crash the builder.

    Used by both :func:`build_marker_message` (L1) and
    :func:`build_consolidation_marker_message` (L2) — the only two places compressor output
    enters the <context_summary> body.
    """
    if not isinstance(summary_text, str):
        return summary_text
    return _STRAY_TEMPLATE_TAG_RE.sub('', summary_text)


def build_marker_message(summary_text, first_ts=None, last_ts=None, n_messages=0,
                         last_task: str | None = None):
    """
    Wrap a raw summary in the COMPRESSION_BASELINE_TEMPLATE to create a marker message.

    The header carries the ``L1,`` level prefix (mirroring the L2 roll-up) plus the
    timestamp interval (first → last message compressed) and an adaptive duration,
    e.g. ``"L1, 2026-09-06 10:14 → 2026-09-07 08:30, 22h 16m"``. When no timestamps are
    available it falls back to a neutral ``"L1, {n_messages} messages summarized"`` header.

    Args:
        summary_text: The raw summary text (before template wrapping).
        first_ts: Start timestamp (unix seconds) of the COVERED window's first message.
        last_ts: End timestamp (unix seconds) of the COVERED window's last message.
        n_messages: Number of messages compressed (used for the no-timestamp fallback).
        last_task: Verbatim text of the last genuine supervisor task found in the DISCARDED
            window (todo.md:143), or None. When truthy, a <last_supervisor_task> block is
            appended AFTER </context_summary> — never inside it, because every summary consumer
            (extract_summary_from_marker, the existing_summary reference-context path, the
            _CONTEXT_SUMMARY_RE UI cache) takes the first <context_summary>..</context_summary>
            pair and would otherwise ingest the raw task as summary text. Text over
            COMPRESSION_MAX_LAST_TASK_CHARS is truncated with a "[truncated]" suffix so the
            closing tag always stays intact for parsers. NOTE: editing a marker via the UI
            (ws_handlers) replaces the whole message, which destroys this block — accepted
            degradation; the block is best-effort, not load-bearing.

    Returns:
        A Message object (USER role) with the formatted compression marker.
    """
    header = f"L1, {_format_timestamp_interval(first_ts, last_ts, n_messages)}"

    content = COMPRESSION_BASELINE_TEMPLATE.format(
        header=header,
        summary=_strip_stray_template_tags(summary_text),
    )
    content = _append_last_task_section(content, last_task)
    return _stamp_summary_span(Message(role=USER, content=str(content)), first_ts, last_ts)


def build_consolidation_marker_message(
    summary_text: str,
    first_ts: float | None = None,
    last_ts: float | None = None,
    caption: str | None = None,
) -> Message:
    """Build a L2 consolidation marker message.

    Wraps the consolidated summary in COMPRESSION_BASELINE_TEMPLATE with an L2 header. The
    header carries the segment caption (the LLM-generated topic label) and, when both
    timestamps are available, the combined time span of all consolidated markers
    (e.g. ``"L2, 2026-09-06 10:14 → 2026-09-07 08:30, 22h 16m, Fix the compression headers"``).
    With no caption the caption field is simply omitted, leaving at least the ``"L2, "``
    level token that the spine-archiving hook greps for (``startswith('--- CONTEXT COMPRESSED (L2,')``).

    The L2 marker deliberately carries **no** ``<last_supervisor_task>`` block: consolidation
    is a historical roll-up, so any task found in the consolidated markers is already
    superseded by the live conversation. Only L1 markers preserve a task (see
    :func:`build_marker_message`).

    Args:
        summary_text: The raw consolidated summary text (before template wrapping).
        first_ts: Start timestamp (unix seconds) of the first consolidated marker's window.
        last_ts: End timestamp (unix seconds) of the last consolidated marker's window.
        caption: Optional LLM-generated caption describing this segment's topic (BUG_0439). Rendered
            twice: collapsed to one line and length-capped (L2_HEADER_CAPTION_MAX_CHARS) in the header,
            and stored verbatim in a single <l2_caption>{caption}</l2_caption> line appended AFTER
            </context_summary>, which the archive hook reads to seed the session-spine ToC. Empty/None
            → neither the header field nor the body line (a legacy or non-compliant L2).
    """
    fields = []
    if first_ts is not None and last_ts is not None:
        fields.append(_format_timestamp_interval(first_ts, last_ts, 0))
    if caption and caption.strip():
        fields.append(_one_line_header_field(caption, L2_HEADER_CAPTION_MAX_CHARS))
    # 'L2, ' is always the leading token so the marker stays detectable as an L2 roll-up
    # even when both the interval and the caption are absent.
    header = 'L2, ' + ', '.join(fields)

    content = COMPRESSION_BASELINE_TEMPLATE.format(
        header=header,
        summary=_strip_stray_template_tags(summary_text),
    )
    if caption and caption.strip():
        content += L2_CAPTION_SECTION.format(caption=caption.strip())
    return _stamp_summary_span(Message(role=USER, content=str(content)), first_ts, last_ts)


def _parse_marker_timestamps(msg: Any) -> Tuple[float | None, float | None]:
    """Extract the (start_ts, end_ts) unix timestamps from a compression marker's header.

    Marker headers embed a timestamp interval rendered by ``_format_timestamp_interval``
    as ``"{start} → {end}, {duration}"`` (e.g. ``"2026-09-06 10:14 → 2026-09-07 08:30, 22h 16m"``).
    Both L1 markers and L2 consolidation markers carry this range (each prefixes it with
    a level token — ``"L1, "`` or ``"L2, "``), so a single arrow-based pattern matches both
    without requiring surrounding parens or the level token.

    Args:
        msg: A Message object or dict that is a compression marker.

    Returns:
        (start_ts, end_ts) as unix seconds, or (None, None) if the range can't be parsed.
    """
    try:
        content = extract_text_from_message(msg, add_upload_info=False)
        if not isinstance(content, str):
            return (None, None)
        match = _MARKER_TS_RE.search(content)
        if not match:
            return (None, None)
        # NOTE: strptime().timestamp() interprets the naive string as LOCAL time. This is
        # intentional and consistent with _format_timestamp_interval(), which renders via
        # datetime.fromtimestamp().strftime(...) (also local), so the round-trip is correct.
        start_ts = datetime.strptime(match.group(1), '%Y-%m-%d %H:%M').timestamp()
        end_ts = datetime.strptime(match.group(2), '%Y-%m-%d %H:%M').timestamp()
        return (float(start_ts), float(end_ts))
    except Exception as e:
        logger.debug(f"Marker timestamp parse failed (non-fatal): {e}")
        return (None, None)


def get_marker_time_range(msg: Any) -> Tuple[float | None, float | None]:
    """Return the wall-clock window a compression marker's summary COVERS.

    Precedence (per end, so a half-known marker still yields what it has):
      1. ``summary_start_ts`` / ``summary_end_ts`` — explicit fields stamped by
         ``build_marker_message`` / ``build_consolidation_marker_message`` (full precision,
         authoritative across L1→L2 hops).
      2. The arrow interval in the marker header (minute precision). This is what survives
         a JSONL reload, because the explicit fields are excluded from dumps.
      3. ``msg.ts`` as a degenerate point — LAST RESORT for legacy markers with no range.
         ``.ts`` is the marker's CREATION/completion time (the window's END), so it must
         never be treated as the start: doing so collapses a multi-day span to its final
         instant on every consolidation hop.

    Args:
        msg: A Message object or dict that is a compression marker.

    Returns:
        (start_ts, end_ts) in unix seconds; either may be None when unknown. Both are None
        only when the marker carries no timestamp information at all.
    """
    def _field_float(name):
        val = msg.get(name) if isinstance(msg, dict) else getattr(msg, name, None)
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    start = _field_float('summary_start_ts')
    end = _field_float('summary_end_ts')
    if start is None or end is None:
        h_start, h_end = _parse_marker_timestamps(msg)
        if start is None:
            start = h_start
        if end is None:
            end = h_end
    if start is None and end is None:
        ts = _field_float('ts')
        if ts is not None:
            return (ts, ts)
    return (start, end)


def rebuild_working_set(
    messages_list: list[Any],
    agent_pool: Any,
    agent_name: str,
) -> None:
    """
    Rebuild a caller's working set from pool state after compression.

    Optimized rebuild with cache invalidation support.

    With clean trim, the pool is already compact — we just replace the
    caller's list with a deepcopy of the current pool content.

    Cache Invalidation:
    - Clears token count cache in AgentInstance if accessible
    - Ensures fresh preprocessing on next LLM call

    Mutates messages_list in-place (caller passes their own list reference).

    Args:
        messages_list: The caller's mutable message list (will be cleared and re-populated).
        agent_pool: The AgentPool instance (single source of truth).
        agent_name: The agent instance name whose conversation to rebuild.
    """
    compressed = agent_pool.get_conversation(agent_name)
    if not compressed:
        return

    # With clean trim, the pool is already sliced — no need for slice_history_for_llm
    messages_list.clear()
    messages_list.extend(copy.deepcopy(compressed))
    # deepcopy ensures callers don't accidentally mutate pool state through their references

    # Invalidate token count cache in AgentInstance (cache invalidation)
    try:
        inst = agent_pool.get_instance(agent_name)
        if inst and hasattr(inst, '_cached_token_count'):
            inst._cached_token_count = 0
            inst._last_token_count_conversation_length = -1
    except Exception:
        # Defensive: cache invalidation is optimization, not critical path
        pass


def _has_prose_text(msg) -> bool:
    """True when ``msg`` is an ASSISTANT message carrying non-empty prose text.

    Single source of truth for "does this message contain final assistant prose",
    shared by ``extract_instance_output`` (to pick the result message) and
    ``child_runner`` (BUG_0471 swap-interrupt guard, to decide whether a truncated
    child run already produced its final answer). Handles dict and object messages,
    and str vs list-of-parts content."""
    if isinstance(msg, dict):
        role = msg.get('role', '')
        content = msg.get('content', '')
    else:
        role = getattr(msg, 'role', '')
        content = getattr(msg, 'content', '')

    if role != ASSISTANT:
        return False

    if isinstance(content, list):
        for item in content:
            txt = item.get('text', '') if isinstance(item, dict) else getattr(item, 'text', '')
            if isinstance(txt, str) and txt.strip():
                return True
        return False
    elif isinstance(content, str):
        return bool(content.strip())
    return False


def extract_instance_output(
        messages: list[Any],
        instance_name: str,
        was_terminated: bool = False,
        pool=None,  # Optional: AgentPool to resolve actual log path
        instance=None,  # Optional: AgentInstance (auto-skill snapshot support)
) -> str:
    """
    Extract text output from a sub-agent's conversation messages.

    Returns the content of the last message in the conversation, which represents
    the agent's final output for the current invocation.

    Args:
        messages: List of Message objects or dicts (mixed types).
        instance_name: The agent instance name (used in fallback warnings).
        was_terminated: If True, the agent was terminated by user — return a termination message instead of generic warning.
        pool: Optional AgentPool for resolving actual log file paths.
        instance: Optional live AgentInstance. When provided and it carries an
            ``_auto_skill_task_output`` snapshot (set by the in-loop auto-skill
            trigger), that pre-reflection task output is returned instead of
            ``messages[-1]`` — the conversation tail at that point is reflection
            history, not the task result. Non-auto-skill instances never have the
            attribute set, so passing them changes nothing.

    Returns:
        The extracted text, or a warning message if no output was found.
    """

    # Auto-skill in-loop trigger: if this instance extended into reflection turns,
    # the conversation tail is now reflection history. Return the pre-reflection
    # task output snapshot captured at trigger time instead of messages[-1].
    if instance is not None:
        snap = getattr(instance, '_auto_skill_task_output', None)
        # Change 3 (dirty stop, todo149): when the trigger fired via the last-turn-tool-call path the
        # run did NOT end on a clean no-tool answer, so there is no meaningful pre-reflection "task
        # output" to return. Fall through to messages[-1] — the LAST REFLECTION message. By the
        # reflection's own final turn the one-shot _auto_skill_proposed flag is set, so
        # _auto_skill_gates_met returns False, tools are disabled (core.py:909), and the tail ends on a
        # clean text answer (NOT another tool call). Natural-completion runs leave _auto_skill_dirty_stop
        # False → return the snapshot exactly as before.
        dirty = getattr(instance, '_auto_skill_dirty_stop', False)
        if isinstance(snap, str) and not dirty:
            return snap

    # Helper to get the best available log path hint
    def _get_log_path_hint():
        if pool is not None:
            try:
                logger_obj = pool.get_logger(instance_name)
                if hasattr(logger_obj, 'log_path') and logger_obj.log_path:
                    return str(logger_obj.log_path)
            except Exception:
                pass
        # Fallback: give a useful hint about where to look
        return f"logs/ (search for '{instance_name}' in AgentWorkspace/logs/)"

    if not messages:
        if was_terminated:
            log_hint = _get_log_path_hint()
            return f"Sub-agent {instance_name} was terminated by user. Check log for details: {log_hint}"
        return f"Sub-agent {instance_name} finished but provided no text output."

    # First check if the very last message has prose text
    last_msg = messages[-1]
    if _has_prose_text(last_msg):
        result_str = extract_text_from_message(last_msg, add_upload_info=False).strip()
        if result_str:
            return result_str

    # Fallback: search backwards for the latest assistant message with prose text
    for msg in reversed(messages[:-1]):
        if _has_prose_text(msg):
            result_str = extract_text_from_message(msg, add_upload_info=False).strip()
            if result_str:
                return result_str

    # If no assistant prose text found across conversation:
    if isinstance(last_msg, dict):
        msg_role = last_msg.get('role', '')
    else:
        msg_role = getattr(last_msg, 'role', '')

    if msg_role == FUNCTION:
        # BUG_0483 (§10): a child truncated at the barrier is NOT "terminated with a tool
        # result" — its run was cut short and its parent's call_agent is being continued on
        # restore. Suppress the WARNING so any caller that still reaches here under the
        # barrier stamp gets a neutral empty result. The stamp is ENABLE_STACK_SWAP-gated
        # (snapshot._stamp_pre_park_state / the run-loop swap gate), so inert when swap is off.
        # isinstance-checked so a MagicMock double (whose getattr auto-creates a truthy
        # mock) cannot read as stamped.
        from agent_cascade.agent_instance import AgentState
        if isinstance(getattr(instance, '_park_state_before', None), AgentState):
            return ''
        log_hint = _get_log_path_hint()
        return (f"WARNING: Sub-agent {instance_name} terminated with a tool result "
                f"(no final text output). Check log for details: {log_hint}")

    result_str = extract_text_from_message(last_msg, add_upload_info=False).strip()

    if not result_str:
        if was_terminated:
            log_hint = _get_log_path_hint()
            return (f"Sub-agent {instance_name} was terminated by user. "
                    f"Check log for details: {log_hint}")
        return f"WARNING: Sub-agent {instance_name} produced no text output in its final message (role={msg_role})."

    return result_str


# ── Message Pool Validation (Phase 2 Task M3) ────────────────────────────────────
# Note: validate_message_pool has been moved to utils/pool_validation.py to avoid circular imports.
# This import provides backward compatibility for any code still importing from here.
from agent_cascade.utils.pool_validation import validate_message_pool  # noqa: F401
