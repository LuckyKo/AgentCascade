"""
CompressionHandler — Phase 4.2 of ExecutionEngine Refactor.

Extracts all compression-related logic from ExecutionEngine into a focused class.
This includes forced compression checks, /compress command handling, and compress_context tool handling.

Design Pattern: Lazy Initialization (same as AgentLifecycleManager)
- __init__ receives pool only
- set_engine() called after ExecutionEngine construction completes
- self.engine property raises RuntimeError if accessed before initialization
"""

import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional, Union

if TYPE_CHECKING:
    from agent_cascade.execution_engine import ExecutionEngine

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.llm.schema import SYSTEM, USER, ContentItem, Message
from agent_cascade.log import logger
from agent_cascade.runtime_state import state as _runtime_state
from agent_cascade import settings
from agent_cascade.settings import (COMPRESSION_MAX_FRACTION, COMPRESSION_MIN_FRACTION,
                                    TOKEN_ESTIMATE_CHAR_DIVISOR)
from agent_cascade.tool_utils import (clear_truncation_state, format_truncation_notice, get_and_clear_truncation_hints,
                                      truncate_with_spillover, was_tool_call_truncated)
from agent_cascade.utils.pool_validation import validate_message_pool
from agent_cascade.utils.utils import VISION_MODEL_TYPES, is_multimodal_content, msg_field

# Marker prefix for the post-compression MCP-tool unload notification (see
# _unload_unused_mcp_tools): queued onto the next tool result so the agent sees which
# deferred tools were suppressed, with zero new conversation messages. session_io
# re-derives the unloaded set by scanning FUNCTION content lines for this exact prefix
# when a session log is replayed on reload. The emitter (handler) owns the constant.
MCP_TOOLS_UNLOADED_MARKER = '[SYSTEM] MCP_TOOLS_UNLOADED'

# Tools whose full output remains accessible on disk via their own pagination
# (start_line/limit). For these, the outer safety net:
#   - skips writing a redundant spillover copy (the file IS the spillover)
#   - fixups the line-range header so it doesn't overstate visible lines
_SKIP_SPILLOVER_TOOLS = frozenset({'read_file', 'read_logs'})

# ── Token Cache Helper (local copy to avoid circular import with execution_engine) ──


def _invalidate_token_cache(instance):
    """Invalidate all token count caches after conversation mutation."""
    instance._last_actual_token_count = 0
    instance._last_token_count_conversation_length = -1


def _authoritative_usage(pool, instance, conv, fallback_tokens, fallback_max) -> tuple[int, int]:
    """(numerator, denominator) for a post-compression readout, fail-soft.

    Numerator and denominator must share ONE basis. measure_context_usage divides its
    message-token sum by the working-set window (max input minus the compression
    reserve), so the message sum must be taken over the culled LLM working set
    (slice_history_for_llm), not the raw persisted superset instance.conversation. The
    superset retains pre-marker history that never reaches the LLM; counting it against
    the working-set window lets the readout exceed 100%. The trigger and the real prompt
    are both measured on that same working set, so this is the basis the displayed
    percentage must agree with.

    Never raises: on failure returns the caller's pre-compression estimate so the
    feedback still renders.
    """
    from agent_cascade.compression.core import measure_context_usage
    try:
        working_set = pool.slice_history_for_llm(conv)
        pair = measure_context_usage(pool, instance.instance_name, working_set)
    except Exception as e:
        logger.debug(f"authoritative post-compression usage unavailable for "
                     f"'{instance.instance_name}': {e}")
        pair = None
    if pair is None or pair[0] <= 0:
        return fallback_tokens, fallback_max
    return pair


# ── CompressionHandler Class ─────────────────────────────────────────────────


class CompressionHandler:
    """Handles all compression-related logic for agent context management.

    Extracted from ExecutionEngine (Phase 4.2) to reduce God Object complexity.
    Manages forced compression, cooldown checks, overfeeding detection, and
    manual /compress command handling.

    Usage:
        handler = CompressionHandler(pool)
        engine.compression_handler.set_engine(engine)  # Set engine reference after construction
        should_skip = handler.check_cooldown(instance, llm_messages, usage_pct)
        if not should_skip:
            success = handler.execute_force_compression(instance, messages, llm_messages, usage_pct)
    """

    def __init__(self, pool):
        """Initialize with pool reference only.

        Args:
            pool: AgentPool for state management
        """
        self.pool = pool
        self._engine = None  # Lazy initialization (see REVIEWER FINDING #1)

    @property
    def engine(self) -> 'ExecutionEngine':
        """Get engine reference (raises if not set)."""
        if self._engine is None:
            raise RuntimeError('CompressionHandler._engine not set. Call ExecutionEngine.initialize().')
        return self._engine

    def set_engine(self, engine: 'ExecutionEngine') -> None:
        """Set engine reference after ExecutionEngine construction completes."""
        self._engine = engine

    # ── Image Captioning Helper (for tool results with uncaptioned images) ──

    def _caption_tool_result_images(self, items: List[ContentItem], instance_name: Optional[str] = None) -> None:
        """Generate captions for uncaptioned image/audio/video ContentItems in-place.

        Called from _assemble_tool_result before stringifying a ContentItem list
        (e.g., view_image output). Wraps items temporarily in a Message so we can
        reuse the existing api_router.caption_media() infrastructure.

        Errors are swallowed — captioning is best-effort and must never break tool execution.
        Uncaptioned media will fall back to plain markdown links without captions.

        Args:
            items: List of ContentItem objects (modified in-place).
            instance_name: Optional compression target's instance name — threads the
                owning instance into caption_media() for sticky-slot participation
                (acquire-or-keep, never drop; plan change #12d).
        """
        try:
            api_router = getattr(self.pool, 'api_router', None)
            if not api_router or not callable(getattr(api_router, 'caption_media', None)):
                return  # captioning infrastructure unavailable

            # Determine agent type for endpoint resolution; fall back to orchestrator's default
            agent_type = 'generalist'
            try:
                engine = self.engine  # may raise if not yet set
                agent_type = getattr(engine, '_default_agent_class', 'generalist')
            except (RuntimeError, AttributeError):
                pass

            # Wrap items in a temporary Message so caption_media can process them
            temp_msg = Message(role=USER, content=list(items))
            api_router.caption_media([temp_msg],
                                     modalities=('image', 'audio', 'video'),
                                     agent_type=agent_type,
                                     instance_name=instance_name)
            # caption_media modifies in-place; items are now captioned if possible
        except Exception as e:
            logger.debug(f"[CompressionHandler] Image captioning failed (non-fatal): {e}")

    # ── Validation → Recovery Helper (Fix 5: deduplicated pattern) ────────────

    def _recover_or_halt(
        self,
        instance: 'AgentInstance',
        conv: List[Message],
        context_label: str,
        messages: List[Message],
        llm_messages: List[Message],
    ) -> bool:
        """Validate message pool, recover from log if invalid, halt on failure.

        Shared pattern used after forced compression, compress tool, /compress, and /rollback.

        Args:
            instance: AgentInstance to update (inst_name/agent_class derived from it).
            conv: Conversation list to validate.
            context_label: Human-readable label for error messages (e.g. "forced compression").
            messages: Working message list for rebuild_working_set.
            llm_messages: LLM-formatted message list for rebuild_working_set.

        Returns:
            True if working set was rebuilt during recovery (caller should skip normal rebuild).
        """
        inst_name = instance.instance_name
        agent_class = instance.agent_class
        if not validate_message_pool(conv, inst_name):
            logger.error(
                f"[MSG POOL VALIDATION] Pool invalid after {context_label} for '{inst_name}'. Attempting recovery from log..."
            )
            try:
                log_inst = self.pool.get_logger(inst_name, agent_class)
                log_inst.load_history_from_file()
                recov = log_inst.data.get('history', [])
                if recov and validate_message_pool(recov, inst_name):
                    instance.rebuild_conversation(list(recov))
                    self.engine._rebuild_working_set(messages, llm_messages, inst_name)
                    logger.info(f"Recovered message pool from log for '{inst_name}' ({len(recov)} messages)")
                    self._sync_logger_after_compression(inst_name, agent_class, 'recovery', instance)
                    return True
                else:
                    logger.error('Recovery from log also failed — message pool may be corrupted')
                    notification_text = f"[SYSTEM] Compression corrupted pool: {context_label} and recovery both failed for {inst_name}. Agent halted to prevent corruption."
                    self._inject_compression_notification(instance, notification_text, inst_name)
                    self.pool.halt_instance(inst_name)
                    return True
            except Exception as e:
                logger.error(f"Recovery attempt failed for '{inst_name}': {e}")
        return False

    # ── Feedback Message Builders ─────────────────────────────────────────────

    @staticmethod
    def _format_compression_feedback(
        comp_type: str,
        messages_discarded: int,
        tokens_after: int,
        max_tokens: int,
    ) -> str:
        """Build unified post-compression feedback message.

        Args:
            comp_type: Trigger type — "forced", "auto", "manual", or "fallback".
            messages_discarded: Number of messages summarized (omitted when 0).
            tokens_after: Token count after compression (utilization omitted when 0).
            max_tokens: Context window size; enables used/total display (0 = unknown).
        """
        if max_tokens > 0 and tokens_after > 0:
            pct = round(tokens_after / max_tokens * 100, 1)
            util = f"Context: {tokens_after}/{max_tokens} tokens ({pct}% used)."
        elif tokens_after > 0:
            util = f"Context: ~{tokens_after} tokens."
        else:
            util = ''

        msg_parts = [f"[COMPRESSION] {comp_type} compression complete."]
        if messages_discarded > 0:
            msg_parts.append(f"{messages_discarded} messages summarized.")
        if util:
            msg_parts.append(util)
        msg_parts.append('Continue your work.')
        return ' '.join(msg_parts)

    @staticmethod
    def _format_compression_failure(
        comp_type: str,
        error: str,
        usage_pct: float | None = None,
    ) -> str:
        """Build unified compression failure message."""
        pct_str = f" Context still at ~{usage_pct:.1f}% usage." if usage_pct else ''
        return f"[COMPRESSION] {comp_type} compression failed: {error}.{pct_str}"

    # ── Notification Helper with Pending Queue ────────────────────────────────

    def _inject_compression_notification(
        self,
        instance: 'AgentInstance',
        notification_text: str,
        inst_name: str,
    ) -> None:
        """Push a compression notification into the pending queue for in-tool-response injection.

        After forced compression the pool has [SYS][U0][MARKER=USER][tail...].
        A separate USER notification would create consecutive USER messages (API violation).
        The notification is queued and drained into the next tool response's FUNCTION content,
        or into the next _drain_and_inject USER message. If no such messages fire,
        the notification is simply not delivered — that's acceptable.

        Dedup guard: checks if the exact notification text already exists in the conversation.

        Args:
            instance: Agent instance with conversation pool access
            notification_text: The [SYSTEM] notification string to inject
            inst_name: Instance name for logging
        """
        with instance._compression_lock:
            # Dedup guard — check if notification appears as a complete line (avoids substring false positives)
            notification_exists = any(
                notification_text in str(msg_field(m, 'content', '')).split('\n') for m in instance.conversation)

            # Also check pending queue for undelivered duplicates (prevents double-queue on rapid compression)
            if notification_text in instance._pending_notifications:
                notification_exists = True

            if not notification_exists:
                instance._pending_notifications.append(notification_text)
                logger.info(f"Compression notification queued for injection into '{inst_name}'")
            else:
                logger.debug(f"Compression notification already exists in conversation for '{inst_name}' — skipping")

    def _drain_pending_into_tool_result(
        self,
        instance: 'AgentInstance',
        tool_result: str,
    ) -> str:
        """Drain pending notifications into a tool result string.

        Called from execution_engine before constructing the FUNCTION message.
        If there are pending notifications, they are appended to tool_result and queue cleared.

        Args:
            instance: Agent instance with _pending_notifications attribute
            tool_result: The tool's raw output string (or any object convertible to str)
        Returns:
            tool_result with notifications appended (or unchanged if no pending)
        """
        # Bug 2 fix: hold lock while reading/writing shared _pending_notifications
        # Bug 6 fix: convert non-string tool results to string before draining
        with instance._compression_lock:
            pending = instance._pending_notifications
            if pending:
                if not isinstance(tool_result, str):
                    tool_result = str(tool_result)
                notif_block = '\n\n'.join(n for n in pending)
                tool_result = f"{tool_result}\n\n{notif_block}"
                instance._pending_notifications = []
        return tool_result

    def _drain_pending_into_user_message(
        self,
        instance: 'AgentInstance',
        text: str,
    ) -> str:
        """Drain pending notifications into a USER message's content string.

        Called from execution_engine before constructing the first USER message in _drain_and_inject.
        If there are pending notifications, they are prepended to text and queue cleared.

        Args:
            instance: Agent instance with _pending_notifications attribute
            text: The user message's raw content string
        Returns:
            text with notifications prepended (or unchanged if no pending)
        """
        # Bug 2 fix: hold lock while reading/writing shared _pending_notifications
        with instance._compression_lock:
            pending = instance._pending_notifications
            if pending:
                if isinstance(text, str):
                    notif_block = '\n\n'.join(n for n in pending)
                    text = f"{notif_block}\n{text}"
                # Always clear the queue — notification was "attempted" even if text is non-string
                instance._pending_notifications = []
        return text

    def _count_hint_drain(self, items) -> None:
        """BUG_0416 telemetry: count a drain window that surfaced at least one memory hint.

        Purely observational — never changes what is drained. Reaches the manager via
        ``pool.memory_hint_manager`` and only increments a REAL ``int`` counter, so a
        MagicMock pool or stub manager can never break a drain nor spuriously bump it.
        The only counter that proves a hint actually reached model context.
        """
        if not items or not any('[MEMORY HINT]' in str(i) for i in items):
            return
        mgr = getattr(getattr(self, 'pool', None), 'memory_hint_manager', None)
        if mgr is None or not isinstance(getattr(mgr, '_hint_drained_into_result', None), int):
            return
        try:
            mgr._hint_drained_into_result += 1
        except Exception:  # noqa: BLE001 — telemetry never breaks a drain
            pass

    def _drain_tool_warnings(
        self,
        instance: 'AgentInstance',
        text: str,
        prepend: bool = False,
    ) -> str:
        """Drain generic tool warnings into a text string."""
        with instance._compression_lock:
            queue = instance._tool_warnings
            items = list(queue)
            instance._tool_warnings = []

        if items:
            self._count_hint_drain(items)
            if not isinstance(text, str):
                text = str(text)
            block = '\n\n'.join(str(i) for i in items)
            if prepend:
                text = f"[SYSTEM NOTIFICATIONS]\n{block}\n\n{text}"
            else:
                text = f"{text}\n\n[SYSTEM NOTIFICATIONS]\n{block}"
        return text

    @staticmethod
    def _fixup_truncated_header(text: str) -> str:
        """Fix read_file's header line range after safety-net truncation.

        Changes 'lines X-Y/Z' to 'lines X+/Z' so the header doesn't claim
        more lines are visible than actually survived the cut.
        Preserves trailing content (file size, format info, etc.).
        Only applies to the first line if it matches the read_file header pattern.
        """
        first_newline = text.find('\n')
        if first_newline == -1:
            return text
        first_line = text[:first_newline]
        # Match: "OK: Read ... lines 123-456/789 (text, 1.2 KB)"
        # or read_logs: "OK: Read ... entries 123-456/789 (simple, ...; file lines ...)"
        m = re.match(r'^(.*?(?:lines|entries) )(\d+)-(\d+)(/\d+)(.*)$', first_line)
        if m:
            prefix = m.group(1)
            start = m.group(2)
            total = m.group(4)  # "/789"
            rest = m.group(5)  # " (text, 1.2 KB)"
            new_first = f"{prefix}{start}+{total}{rest}"
            return new_first + text[first_newline:]
        return text

    def _drain_cache_notifications(
        self,
        instance: 'AgentInstance',
        text: str,
        prepend: bool = False,
    ) -> str:
        """Drain cache pool notifications into a text string."""
        with instance._compression_lock:
            queue = instance._cache_notifications
            items = list(queue)
            instance._cache_notifications = []

        if items:
            if not isinstance(text, str):
                text = str(text)
            block = '\n\n'.join(str(i) for i in items)
            if prepend:
                text = f"[CACHE INFO]\n{block}\n\n{text}"
            else:
                text = f"{text}\n\n[CACHE INFO]\n{block}"
        return text

    # ── List-aware drain helpers for multimodal ContentItem preservation ───────

    def _drain_cache_notifications_into_list(
        self,
        instance: 'AgentInstance',
        items: List[ContentItem],
        prepend: bool = False,
    ) -> List[ContentItem]:
        """Drain cache pool notifications into a ContentItem list as text items."""
        with instance._compression_lock:
            queue = instance._cache_notifications
            notifications = list(queue)
            instance._cache_notifications = []

        if notifications:
            block = '\n\n'.join(str(n) for n in notifications)
            text = f"[CACHE INFO]\n{block}"
            text_item = ContentItem(text=text)
            if prepend:
                items.insert(0, text_item)
            else:
                items.append(text_item)
        return items

    def _drain_tool_warnings_into_list(
        self,
        instance: 'AgentInstance',
        items: List[ContentItem],
        prepend: bool = False,
    ) -> List[ContentItem]:
        """Drain tool warnings into a ContentItem list as text items."""
        with instance._compression_lock:
            queue = instance._tool_warnings
            warnings = list(queue)
            instance._tool_warnings = []

        if warnings:
            self._count_hint_drain(warnings)
            block = '\n\n'.join(str(w) for w in warnings)
            text = f"[SYSTEM NOTIFICATIONS]\n{block}"
            text_item = ContentItem(text=text)
            if prepend:
                items.insert(0, text_item)
            else:
                items.append(text_item)
        return items

    def _drain_tool_warnings_into_system_note(self, instance: 'AgentInstance') -> bool:
        """BUG_0416 Lever 2 (B1): surface undrained tool warnings as a SYSTEM-role note.

        The dominant delivery loss is that ``_tool_warnings`` is drained ONLY while a tool
        result is being assembled (or an external USER message is injected). A hint queued
        after the run's last turn — a text-only final answer — is therefore never drained and
        silently discarded. This method is the end-of-run / text-turn flush: it drains the
        queue and appends a single ``[SYSTEM NOTIFICATIONS]`` block as a **SYSTEM**-role note
        to the persistent working set so the NEXT model call (next run) sees it.

        R1: never user-role. System notes do not break USER/ASSISTANT alternation, so this is
        always API-safe. The note is appended to ``instance.conversation`` under
        ``instance._compression_lock`` (the live conversation-mutation lock) and the turn's
        ``_cached_messages``/``_cached_llm_messages`` build caches are cleared so the next run
        rebuilds from the updated conversation (the current code has no ``_history_version`` /
        token-cache layer; do not reintroduce one). For a run-ending final turn there is no
        subsequent model call within THIS run, so the note is persisted for the next run / user
        transcript and the surfacing counter is still bumped (accepted trade-off, documented).
        Returns True if a note was appended.
        """
        with instance._compression_lock:
            drained = list(instance._tool_warnings)
            instance._tool_warnings = []

        if not drained:
            return False

        # Same surfacing telemetry as the tool-result drains: a hint that reaches model-visible
        # conversation counts, even if this flush is the only path that surfaced it.
        self._count_hint_drain(drained)
        note = '[SYSTEM NOTIFICATIONS]\n' + '\n\n'.join(str(w) for w in drained)

        try:
            with instance._compression_lock:
                instance.conversation.append(Message(role=SYSTEM, content=note))
                # Clear the per-turn message-build caches so the next run rebuilds from the
                # updated conversation and sees this note (no token-cache/version layer here).
                instance._cached_messages = []
                instance._cached_llm_messages = []
            logger.info('[MEMORY_HINT] %s: surfaced undrained warning(s) as SYSTEM note (%d entries)',
                        instance.instance_name, len(drained))
            return True
        except Exception as e:  # noqa: BLE001 — best-effort flush, never break finalize
            logger.debug('[MEMORY_HINT] system-note surfacing failed for %s: %s',
                         getattr(instance, 'instance_name', '?'), e)
            return False

    def _drain_pending_into_list(
        self,
        instance: 'AgentInstance',
        items: List[ContentItem],
    ) -> List[ContentItem]:
        """Drain pending compression notifications into a ContentItem list as text items."""
        with instance._compression_lock:
            pending = instance._pending_notifications
            if pending:
                notif_block = '\n\n'.join(n for n in pending)
                items.append(ContentItem(text=notif_block))
                instance._pending_notifications = []
        return items

    # ── Unified Tool Result Assembly ───────────────────────────────────────────

    def _legacy_drain_tool_result(
        self,
        instance: 'AgentInstance',
        raw_tool_result: Any,
    ) -> str:
        """Fallback drain chain used when _assemble_tool_result fails.

        Ensures notifications and warnings are still drained even if the
        main assembly logic encounters an error.

        Args:
            instance: Agent instance holding notification queues.
            raw_tool_result: Tool output (any type).

        Returns:
            Drained result string.
        """
        if raw_tool_result is None:
            raw_tool_result = ''
        elif not isinstance(raw_tool_result, str):
            raw_tool_result = str(raw_tool_result)
        raw_tool_result = self._drain_cache_notifications(instance, raw_tool_result, prepend=True)
        raw_tool_result = self._drain_tool_warnings(instance, raw_tool_result, prepend=False)
        raw_tool_result = self._drain_pending_into_tool_result(instance, raw_tool_result)
        return raw_tool_result

    def _assemble_tool_result(
        self,
        instance: 'AgentInstance',
        raw_tool_result: Any,
        char_limit: Optional[int],
        instance_name: str,
        tool_name: str,
        base_dir: Path,
        llm_cfg: Optional[dict] = None,
        char_threshold: Optional[int] = None,
    ) -> Union[str, List[ContentItem]]:
        """Assemble a final tool result with consistent layout of warnings, output, and truncation.

        Layout (in order):
          1. [CACHE INFO] block (if any) — prepended (appears at top)
          2. Main tool output (possibly truncated to char_limit)
          3. [SYSTEM NOTIFICATIONS] block (if any) — appended after body
          4. Pending compression notifications (if any) — appended after warnings
          5. [TRUNCATED ...] footer (if truncation occurred)

        This ensures that:
          - Warnings/cache notices are never cut off by truncation.
          - Only the tool output body is subject to character-limit truncation.
          - The truncation footer uses a single consistent format.

        For vision-capable agents receiving multimodal ContentItem lists (e.g., from
        view_image), the list is preserved as-is so images survive into Message.content
        and get converted to base64 by qwenvl_oai.py's convert_messages_to_dicts.

        Args:
            instance: Agent instance holding notification queues.
            raw_tool_result: Raw tool output — string, or ContentItem list from vision tools.
            char_limit: Target size after truncation (how much to keep).
                        None or -1 means no additional truncation.
            instance_name: Agent instance name.
            tool_name: Name of the tool.
            base_dir: Base directory for spillover path resolution.
            llm_cfg: Agent LLM config (for vision capability check).
            char_threshold: Trip threshold — truncation only triggers if output exceeds
                        this. Defaults to char_limit (i.e., trigger and target are the same).
                        Used by wild-read logic where threshold (6k) >> target (2k).

        Returns:
            Assembled tool result — string for text-only, or ContentItem list for vision endpoints.
        """
        # Clear truncation hints unconditionally at entry so they never leak
        # across tool calls, even on early returns (multimodal) or exceptions.
        _hints_total, _hints_shown = get_and_clear_truncation_hints()

        # Step 1: Handle multimodal ContentItem lists for vision-capable agents
        if isinstance(raw_tool_result, list):
            has_multimodal = is_multimodal_content(raw_tool_result)
            # Check vision capability via llm_cfg — endpoint config already defines this.
            # Support both 'model_type' (production configs) and 'model_service_type' (legacy/tests).
            agent_supports_vision = False
            if llm_cfg:
                model_type_key = llm_cfg.get('model_type') or llm_cfg.get('model_service_type', '')
                agent_supports_vision = model_type_key in VISION_MODEL_TYPES

            if has_multimodal and agent_supports_vision:
                # Preserve the ContentItem list so images survive into Message.content
                # and get converted to base64 by qwenvl_oai.py's convert_messages_to_dicts.
                #
                # Design note: char_limit truncation is intentionally bypassed here because:
                # - Truncating image/video/audio data would corrupt it (binary, not text)
                # - Text ContentItems from vision tools (e.g., view_image captions) are small
                # - If a future multimodal tool needs truncation, it should handle it before
                #   returning the ContentItem list. For now, this is a known limitation.

                # Check if tool already marked itself as truncated; clear the flag so it doesn't leak.
                was_truncated = was_tool_call_truncated(instance_name, tool_name)
                clear_truncation_state()

                # Caption uncaptioned images in-place for accessibility. Thread the
                # compression target's name (sticky slot plan change #12d) so the side-call
                # participates in the shared sequential slot (acquire-or-keep, never drop).
                self._caption_tool_result_images(raw_tool_result, instance_name=instance_name)

                # Append notifications/warnings as text ContentItems instead of stringifying.
                raw_tool_result = self._drain_cache_notifications_into_list(instance, raw_tool_result, prepend=True)
                raw_tool_result = self._drain_tool_warnings_into_list(instance, raw_tool_result, prepend=False)
                raw_tool_result = self._drain_pending_into_list(instance, raw_tool_result)

                # If the tool set truncation flag (e.g., a future multimodal tool that does),
                # append a truncation notice as a text ContentItem.
                if was_truncated:
                    raw_tool_result.append(
                        ContentItem(
                            text=f"\n{format_truncation_notice(shown_lines=_hints_shown, total_lines=_hints_total)}"))

                return raw_tool_result

            # Non-vision agent or text-only list: stringify to markdown (existing behavior)
            # Captioning skipped here — non-vision agents can't use image data anyway,
            # and captions are only useful when images survive as ContentItems.

            parts: List[str] = []
            for item in raw_tool_result:
                if isinstance(item, ContentItem):
                    if item.image:
                        cap = getattr(item, 'caption', None)
                        if cap:
                            parts.append(f"![image]({item.image})\nCaption: {cap}")
                        else:
                            parts.append(f"![image]({item.image})")
                    elif item.audio:
                        parts.append(f"[Audio file: {item.audio}]")
                    elif item.video:
                        parts.append(f"[Video file: {item.video}]")
                    elif item.file:
                        parts.append(f"[File: {item.file}]")
                    elif item.text:
                        parts.append(item.text)
                elif isinstance(item, str):
                    parts.append(item)
                else:
                    # Fallback for unexpected types in the list
                    parts.append(str(item))
            raw_tool_result = '\n'.join(parts) if parts else ''

        # Step 1b: Ensure we have a string; handle None and other types explicitly
        if raw_tool_result is None:
            raw_tool_result = ''
        elif not isinstance(raw_tool_result, str):
            raw_tool_result = str(raw_tool_result)

        # Step 2: Check if truncation was already marked via thread-local state.
        # This is the primary signal; we trust the tool's truncation flag.
        was_truncated = was_tool_call_truncated(instance_name, tool_name)
        # Clear immediately so truncation flags don't leak into subsequent tool calls
        # in the same turn (e.g., a later small __wait response after a large truncated one).
        clear_truncation_state()

        # Step 3: If output exceeds the trip threshold, truncate to char_limit.
        # The threshold (when to trigger) may differ from the target (how much to keep).
        # e.g., wild read: threshold=6000, target=2000.
        # truncate_with_spillover adds its own [TRUNCATED ...] footer, so we don't
        # need to track that separately.
        _threshold = char_threshold if char_threshold is not None else char_limit
        if (char_limit is not None and char_limit > 0 and _threshold is not None and _threshold > 0 and
                len(raw_tool_result) > _threshold):
            _before_len = len(raw_tool_result)
            _skip_spill = tool_name in _SKIP_SPILLOVER_TOOLS
            raw_tool_result = truncate_with_spillover(
                raw_tool_result,
                char_limit=char_limit,
                instance_name=instance_name,
                tool_name=tool_name,
                base_dir=base_dir,
                operation_mode='head',
                total_lines_hint=_hints_total,
                # Don't pass shown_lines_hint: the tool's count reflects what IT showed,
                # but we're about to cut it further. Let truncate_with_spillover compute
                # the actual shown lines from the truncated text.
                skip_spillover=_skip_spill,
            )
            if len(raw_tool_result) < _before_len:
                was_truncated = True
                # Fixup line-range header for tools with their own pagination.
                if _skip_spill:
                    raw_tool_result = self._fixup_truncated_header(raw_tool_result)

        # Step 4-7: Drain notifications, warnings, and truncation footer
        raw_tool_result = self._drain_text_notifications(
            instance, raw_tool_result, was_truncated, _hints_shown, _hints_total)

        return raw_tool_result

    def _drain_text_notifications(
        self, instance: 'AgentInstance', raw_tool_result: str,
        was_truncated: bool, hints_shown: int, hints_total: int,
    ) -> str:
        """Drain cache/warning/pending notifications and append truncation footer (text path)."""
        # Step 4: Drain cache notifications first (will be second from top)
        raw_tool_result = self._drain_cache_notifications(instance, raw_tool_result, prepend=True)

        # Step 5: Drain tool warnings at the end (appended)
        raw_tool_result = self._drain_tool_warnings(instance, raw_tool_result, prepend=False)

        # Step 6: Drain pending compression notifications (append after body)
        raw_tool_result = self._drain_pending_into_tool_result(instance, raw_tool_result)

        # Step 7: Add a fallback footer only if truncation happened and no
        # [TRUNCATED marker is present. truncate_with_spillover already adds its own
        # footer; this is a safety net for tools that set the truncation flag but
        # forget to append the marker themselves.
        if was_truncated and '[TRUNCATED' not in raw_tool_result:
            notice = format_truncation_notice(
                shown_lines=hints_shown,
                total_lines=hints_total,
                total_chars=len(raw_tool_result),
            )
            raw_tool_result += f"\n\n{notice}"

        return raw_tool_result

    # ── Logger Sync Helper (unified for all compression paths) ────────────────

    def _sync_logger_after_compression(
        self,
        instance_name: str,
        agent_class: str,
        operation_name: str,
        instance: 'AgentInstance' = None,
    ) -> None:
        """Sync logger state to match pool after compression/rollback operations.

        This is a unified helper for all compression paths (forced compression,
        compress_context tool, /compress command, /rollback command). Using
        reset_history() instead of update_history() ensures exact synchronization:
        - update_history() is ADDITIVE only (can't shrink history)
        - reset_history(rewrite=True) replaces logger state with pool state

        FIX D4: If an `instance` is provided, pending notifications in the queue are
        flushed to JSONL as USER messages after the rewrite sync. This ensures
        compression notifications are persisted even if the agent halts before the
        next tool result drains them into a message.

        IMPORTANT: Call this BEFORE appending any new notification messages via
        _append_and_log(). If you append first, reset_history will re-write those
        same messages to JSONL (double-logging). Correct order:
          1. _sync_logger_after_compression() — resets logger to match conv
          2. _append_and_log(notif_msg) — appends notification atomically

        Args:
            instance_name: Name of the agent instance
            agent_class: Agent class for logger retrieval
            operation_name: Description for logging (e.g., "forced compression", "/compress command")
            instance: Optional agent instance to drain pending notifications from
        """
        try:
            conv = self.pool.get_conversation(instance_name)
            log_inst = self.pool.get_logger(instance_name, agent_class)

            # FIX D4: First rewrite the file with pool state (reset_history overwrites everything)
            logger.debug(f"Logger sync after {operation_name} for '{instance_name}': "
                         f"pool_len={len(conv) if conv else 0}, using reset_history() for full sync")
            log_inst.reset_history(conv, rewrite=True)

            # An in-place compaction rewrite makes every pinned prefix_sha256 for this log
            # stale, so the in-flight snapshots are invalidated (not corrupt). Retire them
            # now so the next boot scan never false-quarantines them; the agent still falls
            # open to the full-lineage JSONL loader. Its own guard: a failure here must not
            # abort this logger sync nor disturb the notification flush below.
            try:
                from agent_cascade.snapshot import retire_snapshots_for_log
                retire_snapshots_for_log(self.pool, log_inst.log_path)
            except Exception as e:
                logger.debug(f"Snapshot retire after {operation_name} sync failed for "
                             f"'{instance_name}': {e}")

            # Then flush pending notifications AFTER rewrite (they'd be lost if written before)
            if instance is not None and getattr(instance, '_pending_notifications', None):
                with instance._compression_lock:
                    pending = list(instance._pending_notifications)
                    instance._pending_notifications = []  # Clear immediately to prevent duplicates
                for notif in pending:
                    try:
                        self.engine._append_and_log(instance, Message(role=USER, content=notif))
                    except Exception as e:
                        logger.error(f"Failed to flush notification for '{instance_name}': {e}")
                if pending:
                    logger.debug(
                        f"Flushed {len(pending)} pending notification(s) for '{instance_name}' after rewrite sync")
                    # Re-fetch conv since _append_and_log may have appended notifications to it
                    conv = self.pool.get_conversation(instance_name)

            # ── Tail sync check after ALL operations complete (design doc §5.2 — D1 fix) ──
            # Runs after pool and JSONL are in final state (notifications flushed).
            # (JSONL keeps full history, pool keeps trimmed working set — counts differ by design.)
            if getattr(self.pool.settings, 'tail_sync_check_enabled', True):
                from agent_cascade.logger.tail_sync_check import check_and_log as _check_tail
                _check_tail(instance_name, conv, log_inst.log_path, context=f"compression/{operation_name}")
        except Exception as e:
            logger.error(f"Logger sync after {operation_name} FAILED for '{instance_name}': {e}. "
                         f"Pool may desync — manual intervention required.")

    # ── Forced Compression Methods (extracted from _force_compression) ────────

    def _measure_and_format(self, instance: AgentInstance, conv, label: str,
                            messages_discarded: int, fallback_tokens: int = 0) -> tuple[str, int, int]:
        """Measure post-compression token usage and format the feedback string.

        Returns ``(feedback_text, tokens_after, max_tokens)``. The caller needs the
        numerator/denominator to re-evaluate a queued context-limit banner against the
        post-compression state (BUG_0549): a same-turn banner is only truthful while the
        context remains above the warning threshold.
        """
        tokens_after, max_tokens = _authoritative_usage(
            self.pool, instance, conv, fallback_tokens, instance._allocated_max_input_tokens or 0)
        text = self._format_compression_feedback(label, messages_discarded, tokens_after, max_tokens)
        return text, tokens_after, max_tokens

    def _finalize_compression(self, instance: AgentInstance, result, conv, label: str) -> str:
        """Build the authoritative post-compression feedback string.

        Shared readout used by all three compression entrypoints
        (``execute_force_compression``, ``handle_compress_tool``,
        ``handle_compress_command``): an authoritative token count over the LLM
        working set (``_authoritative_usage``) formatted by
        ``_format_compression_feedback``. ``result`` is the ``CompressResult``
        produced by the compression call when the path has one; the ``/compress``
        command path has no CompressResult and passes ``None``, so the discarded/
        token fallbacks degrade to 0 exactly as before.

        Returns the notification text and performs no other side effect: the
        CALLER transports it (append to the conversation, append into
        ``response``, or return directly) and sets the loop-suppress flag,
        because that transport is genuinely different per entrypoint and cannot
        be unified without changing behavior (the forced path validates/recovers
        *between* this readout and the append; the tool path returns instead of
        appending and guards the suppress flag under ``if conv``).

        Drops a queued context-limit banner made stale by this compression (BUG_0540 /
        BUG_0549): an earlier-turn banner always, and a same-turn banner once the
        post-compression readout is at/below the warning threshold (a "before forced
        compression" notice is moot after the compression already happened). A same-turn
        banner is kept while the context is still genuinely above the threshold, which
        preserves the BUG_0498 pre-compression notice.

        Must be called BEFORE the notification is appended so the reported count
        excludes the notification itself (see tests/test_bug0446_*.py T8).
        """
        feedback, tokens_after, max_tokens = self._measure_and_format(
            instance,
            conv,
            label,
            result.messages_discarded if result is not None else 0,
            result.tokens_after if result is not None else 0,
        )
        post_usage_pct = (tokens_after / max_tokens * 100.0) if max_tokens > 0 else None
        self.engine._purge_stale_compression_warnings(
            instance, post_compression_usage_pct=post_usage_pct)
        return feedback

    def _inject_usage_warning(self, instance: AgentInstance, llm_messages: List[Message],
                              usage_pct: float) -> None:
        """Count the LLM working set and inject a compression warning with matching A/B ratio."""
        current_tokens = self.engine._count_history_tokens(
            llm_messages, instance,
            functions=self.engine._get_active_functions_for_counting(instance))
        self.engine._inject_compression_warning(instance, usage_pct, current_tokens,
                                               self.engine._get_effective_limit(instance))

    def check_cooldown(self, instance: AgentInstance, llm_messages: List[Message], usage_pct: float,
                       force_bypass_cooldown: bool = False) -> bool:
        """Check if compression cooldown is active.

        Extracted from _check_compression_cooldown() - Phase 3.5

        Args:
            instance: Agent instance
            llm_messages: Working set for warning injection
            usage_pct: Current token usage percentage
            force_bypass_cooldown: If True, skip the cooldown gate (critical
                override path — truncation risk outweighs compression cost).
                The timestamp/counter are still updated under lock.

        Returns:
            True if cooldown active (skip compression this cycle)
        """
        inst_name = instance.instance_name

        with instance._compression_lock:
            now = time.monotonic()
            cooldown = getattr(self.pool.settings, 'compression_force_cooldown', 2.0)
            elapsed = now - instance._last_force_compress_time

            if not force_bypass_cooldown and elapsed < cooldown:
                logger.warning(f"Forced compression cooldown active for {inst_name}: "
                               f"{elapsed:.1f}s / {cooldown:.1f}s — skipping this cycle")
                self._inject_usage_warning(instance, llm_messages, usage_pct)
                return True

            # Mark this compression attempt (under lock for thread safety)
            instance._last_force_compress_time = now
            instance._force_compress_count += 1
            if force_bypass_cooldown:
                logger.warning(
                    f"[{inst_name}] Overriding compression cooldown at {usage_pct:.1f}% usage "
                    f"(elapsed={elapsed:.1f}s/{cooldown:.1f}s). Critical threshold reached — must compress.")

        return False

    def check_overfeeding(self,
                          instance: AgentInstance,
                          llm_messages: List[Message],
                          response: Optional[List[Message]] = None) -> bool:
        """Check if overfeeding threshold exceeded.

        Safety-net only: terminates after max_attempts forced compressions (default 100).
        TRUE overfeeding is detected in core.py via actual token counting of messages
        sent to the compressor — when tokens exceed the compressor's context window.

        Args:
            instance: Agent instance
            llm_messages: Working set for notification injection
            response: Optional list to append notifications for yielding (fixes compress feedback bug)

        Returns:
            True if overfeeding detected (terminate agent)
        """
        inst_name = instance.instance_name
        max_attempts = getattr(self.pool.settings, 'compression_max_attempts', 100)

        if instance._force_compress_count >= max_attempts:
            logger.warning(f"Overfeeding safety net triggered for {inst_name}: "
                           f"{instance._force_compress_count} forced compressions exceeded limit of {max_attempts}. "
                           f"Context keeps filling faster than compression can reduce it. Terminating agent.")
            notification_text = (
                f"[SYSTEM] Overfeeding — {instance._force_compress_count} compressions without relief. "
                f"Terminating.")
            self._inject_compression_notification(instance, notification_text, inst_name)
            self.pool.halt_instance(inst_name)
            return True

        return False

    def execute_force_compression(self,
                                  instance: AgentInstance,
                                  messages: List[Message],
                                  llm_messages: List[Message],
                                  usage_pct: float,
                                  response: Optional[List[Message]] = None,
                                  fraction: Optional[float] = None) -> bool:
        """Execute forced compression and rebuild working set.

        Extracted from _execute_force_compression() - Phase 3.5

        Args:
            instance: Agent instance
            messages, llm_messages: Working message sets
            usage_pct: Current token usage percentage
            response: Optional list to append notifications for yielding (fixes compress feedback bug)
            fraction: Optional compression-fraction override; None keeps the runtime default

        Returns:
            True if compression successful (continue loop)
        """
        inst_name = instance.instance_name

        # ── BUG-7 FIX: failure backoff gate ─────────────────────────────────
        # Back off after a FAILED attempt instead of re-halting the whole pool
        # immediately. Next retry = fresh attempt at a natural checkpoint; it
        # queues at the FIFO tail like any other agent (no reservation).
        # Lives INSIDE execute_force_compression so the critical-threshold
        # cooldown override in compression_exec.py cannot bypass it.
        streak = getattr(instance, '_force_compress_fail_streak', 0)
        if streak > 0:
            elapsed = time.monotonic() - getattr(instance, '_last_force_compress_fail_at', 0.0)
            backoff = min(60.0 * (2**(streak - 1)), 600.0)  # 60s → 600s cap
            if elapsed < backoff:
                logger.warning(f"[COMPRESSION_BACKOFF] {inst_name}: skipping forced compression "
                               f"(attempt failed {elapsed:.0f}s ago, streak={streak}, backoff={backoff:.0f}s)")
                self._inject_usage_warning(instance, llm_messages, usage_pct)
                return False  # Explicit: not compressed, keep going

        # t151b: forced compression no longer halts any sibling. The Compressor is a pure FIFO
        # citizen — it acquires its slot through the endpoint router like every other agent and
        # is bounded by QUEUE_WAIT_TIMEOUT if a pool-mate holds the only permit. This removes the
        # collateral save/drop/sleep/re-acquire/restore reprocess cycle (and the multi-GB model
        # reload) that halting unrelated siblings used to force (todo.md:151). The finally-block
        # resume_all_instances() below is retained as a defensive no-op for symmetry.

        try:
            logger.info(f"Context usage at {usage_pct:.1f}% for {inst_name} — "
                        f"forcing compression (attempt #{instance._force_compress_count}).")

            from agent_cascade.compression.core import compress_context as _compress
            result = _compress(
                agent_pool=self.pool,
                target_agent_name=inst_name,
                fraction=fraction if fraction is not None else _runtime_state.compression_fraction,
                mode='auto',
                force=True,
            )

            if result.success:
                # Rebuild working set from compressed pool state (includes token cache invalidation)
                self.engine._rebuild_working_set(messages, llm_messages, inst_name)

                # Telemetry: record forced compression event (non-blocking)
                if (tel := self.engine._telemetry()) is not None:
                    try:
                        tel.record_compression(
                            inst_name,
                            fraction=_runtime_state.compression_fraction,
                            tokens_before=result.tokens_before,
                            tokens_after=result.tokens_after,
                        )
                    except Exception:
                        pass

                # Use summary_text directly from CompressResult (P2 fix — no fragile tag parsing)
                instance.compression_summary = result.summary_text
                # Update latest_marker_index to point to the new marker in the conversation (P2 fix)
                conv = self.pool.get_conversation(inst_name)
                if conv:
                    for idx, msg in enumerate(conv):
                        c = msg_field(msg, 'content', '')
                        if isinstance(c, str) and '<context_summary>' in c:
                            instance.latest_marker_index = idx

                    # ── Inject compression feedback into last message (in-tool-response pattern) ──
                    # Appending to the last message's content avoids creating a separate USER message
                    # which would violate OpenAI API alternation rules (consecutive USER messages after marker).
                    # Post-compression unload of unused MCP tools (opt-in): queues ONE marker onto the
                    # next tool result (zero new conversation messages; see MCP_TOOLS_UNLOADED_MARKER).
                    self._maybe_unload_unused_mcp_tools(instance, inst_name,
                                                        result.summary_text)
                    self._sync_logger_after_compression(inst_name, instance.agent_class, 'forced compression', instance)

                    # Authoritative post-compression readout, taken over the LLM working set
                    # (the wrapper culls conv before measuring): count AFTER the logger sync and
                    # BEFORE the notification is appended, so it excludes the notification itself.
                    # `conv` was re-fetched above (post-mutation snapshot); reuse it.
                    notification_text = self._finalize_compression(
                        instance, result, conv, 'forced')

                    # Validate BEFORE appending notification to avoid false recovery from notif role alternation
                    conv = self.pool.get_conversation(inst_name)
                    if not validate_message_pool(conv, inst_name):
                        self._recover_or_halt(instance, conv, 'forced compression', messages, llm_messages)

                    # Append notification after validation passes
                    notif_msg = Message(role=USER, content=notification_text)
                    self.engine._append_and_log(instance, notif_msg)

                    # Set cooldown flag to suppress loop detection on next turn after compression
                    instance._suppress_loop_detection_next_turn = True

                    # Force immediate stream update via existing periodic push mechanism (avoids duplicate broadcasts)
                    self.engine.stream_publisher.push_periodic_update(instance.parent_instance or inst_name)

            else:  # Compression failed or returned error
                logger.error(f"Forced compression failed for {inst_name}: {result.error}")
                notification_text = self._format_compression_failure('forced', result.error, usage_pct)
                self._inject_compression_notification(instance, notification_text, inst_name)
                # BUG-7 FIX: honest failure — record streak so the backoff gate
                # suppresses instant re-halt at the next checkpoint.
                with instance._compression_lock:
                    instance._force_compress_fail_streak = getattr(instance, '_force_compress_fail_streak', 0) + 1
                    instance._last_force_compress_fail_at = time.monotonic()
                return False

        except Exception as e:
            logger.error(f"Forced compression raised exception for {inst_name}: {e}")
            # BUG-7 FIX: was `return True` — dishonest (callers treated the
            # failed attempt as compressed). Record streak + report failure.
            with instance._compression_lock:
                instance._force_compress_fail_streak = getattr(instance, '_force_compress_fail_streak', 0) + 1
                instance._last_force_compress_fail_at = time.monotonic()
            return False

        finally:
            # t151b: forced compression no longer populates _compression_halted (no sibling is
            # halted), so this resume is a defensive no-op on the compression path. It is retained
            # for symmetry / idempotency — resume_all_instances() only clears _compression_halted
            # and never touches manually-halted instances, so it cannot resurrect a manual halt.
            self.pool.resume_all_instances()

        # Success path — reset the failure streak under lock.
        with instance._compression_lock:
            instance._force_compress_fail_streak = 0
        return True

    # ── Compress Context Tool Handler ────────────────────────────────────────

    def _unload_unused_mcp_tools(self, instance, target_agent_name: str, summary_text) -> None:
        """Drop discovered MCP (deferred) tools that went unused through the compression window.

        Keep-set = MCP tool names the instance successfully INVOKED since the last compression
        (``instance._mcp_tools_used``, written by engine/tool_execution.py on each successful MCP
        call) ∪ every discovered MCP tool named in the post-compression ``summary_text``.
        Everything else currently discovered but not already unloaded is appended to
        ``instance._unloaded_mcp_tools`` (a separate axis — the discovery list is never mutated)
        and announced via ONE marker notification queued onto the next tool result.

        The compression is the window boundary: ``_mcp_tools_used`` is cleared on every call, so
        the next window starts fresh. After a session reload the set is empty by construction —
        correct, since "nothing has been invoked since the last compression/reload" (aggressive,
        but any dropped tool is recoverable by re-running ``tool_search``). If the queued
        notification never drains (no tool call follows), those names simply re-offer on reload —
        the safe direction. Caller already gated on the live
        ``pool.settings.unload_unused_tools_post_compression`` (env-constant fallback).
        """
        from agent_cascade.tools.mcp_manager import MCPManager

        # Window boundary is the compression itself: snapshot usage, then clear unconditionally so
        # the next window starts fresh even if nothing ends up unloaded.
        used = set(instance._mcp_tools_used)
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
        # Remove from discovered so tool_search can find them again (they are no longer
        # "already discovered" — they need to be re-unlocked via a new search).
        _disc = getattr(instance, '_discovered_mcp_tools', None)
        if _disc:
            unloaded_set = set(unloaded)
            instance._discovered_mcp_tools = [n for n in _disc if n not in unloaded_set]
        # ONE marker line queued onto the next tool result (zero new conversation messages,
        # KV-stable, no prompt-template adjacency hazard). session_io re-derives the unloaded
        # set from this marker when the log is replayed on session reload. MARKER + name list
        # must match the exact-prefix contract in pool/session_io._rederive_discovered_mcp_tools.
        # The #<seq> discriminator makes every marker line unique, so re-unloading an identical
        # set (after a re-unlock popped it in memory) is NOT deduped away by the exact-text guard
        # in _inject_compression_notification (which would silently lose the announcement and
        # over-offer the names on reload).
        instance._mcp_unload_seq += 1
        self._inject_compression_notification(
            instance,
            f'{MCP_TOOLS_UNLOADED_MARKER} #{instance._mcp_unload_seq}: {', '.join(unloaded)}',
            target_agent_name)
        logger.debug(f"[UNLOAD] '{target_agent_name}': unloaded {len(unloaded)} unused MCP "
                     f"tool(s) post-compression: {', '.join(unloaded)}")

    def _maybe_unload_unused_mcp_tools(self, instance, target_agent_name: str, summary_text) -> None:
        """Gate + best-effort wrapper around :meth:`_unload_unused_mcp_tools`.

        Every post-compression success path funnels through here so the hook can never be
        forgotten on a newly added path. The keep-set comes from ``instance._mcp_tools_used``
        (explicit usage tracking), NOT a scan of the dropped messages — so no pre-compression
        snapshot is taken and there is zero overhead when the knob is off (early return).
        An unload failure must never turn a successful compression into a failure, so all
        exceptions are swallowed to a debug log.
        """
        # UI toggle "Unload Unused MCP After Compression"
        # (PoolSettings.unload_unused_tools_post_compression). Read pool.settings LIVE so the UI
        # toggle applies without restart (matches tool_dispatcher.py allow_parallel_agents and the
        # tail-sync/compression gates in this file). The double getattr is pool-safe: a pool-less
        # handler (or one whose settings lacks the field) falls back to the module constant, which
        # keeps env-only contexts and monkeypatched tests meaningful (e.g. object.__new__ doubles).
        _pool_settings = getattr(getattr(self, 'pool', None), 'settings', None)
        if not getattr(_pool_settings, 'unload_unused_tools_post_compression',
                       settings.UNLOAD_UNUSED_TOOLS_POST_COMPRESSION):
            return
        try:
            self._unload_unused_mcp_tools(instance, target_agent_name, summary_text)
        except Exception as e:
            logger.debug(f"[UNLOAD] post-compression unload failed for '{target_agent_name}': {e}")

    def _latest_compression_summary(self, target_agent_name: str):
        """Best-effort newest ``<context_summary>`` body, used as the summary keep-signal when
        no CompressResult is available (the /compress command path only receives the tool's
        feedback string). Scans the conversation from the END; returns None when no marker is
        present, which callers treat as 'no summary keep-signal' (invoked set still honored)."""
        from agent_cascade.compression.helpers import extract_summary_from_marker
        try:
            conv = self.pool.get_conversation(target_agent_name)
            for msg in reversed(list(conv or [])):
                s = extract_summary_from_marker(msg)
                if s:
                    return s
        except Exception as e:
            logger.debug(f"[UNLOAD] summary lookup failed for '{target_agent_name}': {e}")
        return None

    def handle_compress_tool(self, args: Any, instance: AgentInstance, target_agent_name: str) -> str:
        """Handle compress_context tool call — delegates to compression module.

        Extracted from _handle_compress_context() - Phase 4.2

        Args:
            args: Compression arguments (fraction, mode).
            instance: Agent instance for cache invalidation
            target_agent_name: Name of the agent whose context should be compressed.

        Returns:
            Result string with compression outcome.
        """
        if args is None:
            # JSON parsing failed in _resolve_placeholders — return error
            return 'Error: Invalid JSON arguments.'

        # Fix #7: Validate fraction to prevent extreme values
        fraction = max(COMPRESSION_MIN_FRACTION,
                       min(COMPRESSION_MAX_FRACTION, args.get('fraction', _runtime_state.compression_fraction)))
        mode = args.get('mode', 'auto')
        summary_text = args.get('summary_text')
        force = args.get('force', False)

        # NOTE: Do NOT wrap compress_context in _compression_lock — it internally
        # calls agent_pool.get_conversation() which acquires the same lock.
        # Holding the outer lock + inner lock = deadlock (non-reentrant Lock).
        from agent_cascade.compression.core import compress_context as _compress
        result = _compress(
            agent_pool=self.pool,
            target_agent_name=target_agent_name,
            fraction=fraction,
            mode=mode,
            summary_text=summary_text,
            force=force,
        )

        if result.success:
            _invalidate_token_cache(instance)  # Invalidate cache before rebuilding working set (Fix Finding #3)

            # Post-compression unload of unused MCP (deferred) tools — opt-in (see
            # settings.UNLOAD_UNUSED_TOOLS_POST_COMPRESSION). Queues ONE marker onto the next
            # tool result (zero new conversation messages); session_io re-derives the unloaded
            # set on reload from the marker's exact-prefix name list.
            self._maybe_unload_unused_mcp_tools(instance, target_agent_name,
                                                result.summary_text)

            # Telemetry: record compression event from tool handler path (non-blocking)
            if (tel := self.engine._telemetry()) is not None:
                try:
                    tel.record_compression(
                        target_agent_name,
                        fraction=fraction,
                        tokens_before=result.tokens_before,
                        tokens_after=result.tokens_after,
                    )
                except Exception:
                    pass

            # Get current messages for rebuild and validation
            conv = self.pool.get_conversation(target_agent_name)

            if conv:
                self._sync_logger_after_compression(target_agent_name, instance.agent_class, 'compress_context tool',
                                                    instance)

                working_set_rebuilt = False
                if not validate_message_pool(conv, target_agent_name):
                    # Use recovered messages for rebuild_working_set in this path
                    recov_msgs = list(self.pool.get_conversation(target_agent_name)) or conv
                    working_set_rebuilt = self._recover_or_halt(
                        instance,
                        conv,
                        'compress_context tool',
                        recov_msgs,
                        list(self.pool.slice_history_for_llm(conv)),
                    )

                # Rebuild working set from compressed pool state (if not already rebuilt in recovery path)
                if not working_set_rebuilt:
                    messages_list = list(conv)
                    llm_messages_list = list(self.pool.slice_history_for_llm(conv))
                    self.engine._rebuild_working_set(messages_list, llm_messages_list, target_agent_name)

                # Set cooldown flag to suppress loop detection on next turn after compression
                instance._suppress_loop_detection_next_turn = True

                # Force immediate stream update via existing periodic push mechanism (avoids duplicate broadcasts)
                self.engine.stream_publisher.push_periodic_update(instance.parent_instance or instance.instance_name)

            # Authoritative post-compression readout over the LLM working set (the wrapper culls
            # conv before measuring; same effective-limit math as the engine's forced-path
            # warning). `conv` is bound above when non-empty; fall back to a fresh fetch only in
            # the empty case, where the pair degrades to the fallback.
            conv_for_count = conv if 'conv' in locals() and conv else self.pool.get_conversation(target_agent_name)
            # BUG_0116: label the result with the mode that actually ran. `mode` is authoritative
            # here — a manual call without a summary is rejected earlier in core.py and never reaches
            # this success path, so the label always matches what executed.
            comp_type = 'manual' if mode == 'manual' else 'auto'
            return self._finalize_compression(instance, result, conv_for_count, comp_type)
        else:
            return f"Compression failed: {result.error}"

    # ── /compress Command Handler Methods ────────────────────────────────────

    def detect_and_parse_compress_command(self, instance: AgentInstance, messages: List[Message]) -> Optional[float]:
        """Detect /compress command and parse fraction parameter.

        Extracted from _detect_and_parse_compress_command() - Phase 3.7

        Scans the last user message for /compress command pattern.

        Args:
            instance: Current agent instance
            messages: Working message list

        Returns:
            Fraction value (0.1-0.9) if command detected, None otherwise.
        """
        inst_name = instance.instance_name

        # Find the last USER message
        last_user = None
        for msg in reversed(messages):
            role = msg_field(msg, 'role', '')
            if role == USER:
                last_user = msg
                break

        if last_user is None:
            return None

        content = msg_field(last_user, 'content', '')
        if not isinstance(content, str):
            return None

        stripped_content = content.strip()
        if not stripped_content.startswith('/compress'):
            return None

        # Guard against re-detection of notification messages containing "/compress"
        # When a notification is appended with "\n\n{notification_text}", any text starting
        # with "/compress" will have "\n/compress" in the content. This catches such cases.
        if '\n/compress' in content:
            return None  # Skip embedded /compress references (e.g., in notifications)

        # Parse fraction from command before modifying content - default uses live state value
        parts = content.strip().split()
        fraction = _runtime_state.compression_fraction
        if len(parts) > 1:
            try:
                fraction = float(parts[1])
            except ValueError as e:
                logger.warning(f"Invalid fraction in /compress command for {inst_name}: {e}")

        # Clamp fraction to valid range using centralized settings
        fraction = max(COMPRESSION_MIN_FRACTION, min(COMPRESSION_MAX_FRACTION, fraction))

        # Replace the /compress command with a descriptive system message to prevent re-detection
        # Convert decimal fraction to percentage (e.g., 0.5 → "50%")
        percentage = int(round(fraction * 100))
        system_message = f"[SYSTEM] Compressing {percentage}% of context..."
        if isinstance(last_user, dict):
            last_user['content'] = system_message
        else:
            last_user.content = system_message

        return fraction

    def handle_compress_command(self,
                                instance: AgentInstance,
                                messages: List[Message],
                                llm_messages: List[Message],
                                response: Optional[List[Message]] = None) -> bool:
        """Detect and handle /compress [fraction] user command.

        Uses the same single-executor path as forced/auto compression:
        calls compress_context with dry_run=False (no precomputed_summary),
        which triggers LLM summary generation, caption parsing, and set_caption
        in one pass — identical to the invoke_compression_agent flow.

        Args:
            instance: Current agent instance
            messages, llm_messages: Working message sets
            response: Optional list to append notifications for yielding (fixes compress feedback bug)

        Returns True if the command was handled (success or failure).
        """
        inst_name = instance.instance_name

        # Step 1: Detect and parse command
        fraction = self.detect_and_parse_compress_command(instance, messages)
        if fraction is None:
            return False

        # Step 2: Resolve compress_context tool from template
        template = self.pool.get_template(instance.agent_class)
        if not template or 'compress_context' not in getattr(template, 'function_map', {}):
            notification_text = f"[SYSTEM] Compression tool unavailable: Compression command issued but compress_context tool is unavailable for {inst_name}."
            notif_msg = Message(role=USER, content=notification_text)
            self.engine._append_and_log(instance, notif_msg)
            if response is not None:
                response.append(notif_msg)
            return True

        compress_tool = template.function_map['compress_context']

        # Step 3: Execute compression (single pass — same path as forced/auto)
        try:
            params = json.dumps({'fraction': fraction, 'mode': 'auto'})
            # compress_tool.call() returns a str (success feedback or "ERROR: ...").
            result_str = compress_tool.call(
                params,
                messages=messages,
                agent_instance_name=inst_name,
                agent_obj=instance,
                trigger='user',  # /compress is a user action — bypass the min-usage guard
            )
            logger.info(f"/compress applied for {inst_name}: {result_str}")

            # Handle tool-level failure (tool returns error string)
            if result_str.startswith('Compression failed') or result_str.startswith('ERROR'):
                notification_text = f"[SYSTEM] Compression command failed: {result_str}"
                self._inject_compression_notification(instance, notification_text, inst_name)
                return True

            # --- Success side effects (same post-compression sequence as forced compression) ---

            # Validate message pool after compression
            conv = self.pool.get_conversation(inst_name)

            # Post-compression unload of unused MCP tools (opt-in). Knob-gated so the off-path
            # does zero work (byte-identical). Queues ONE marker onto the next tool result;
            # session_io re-derives the unloaded set on reload. /compress has no CompressResult,
            # so recover the newest summary marker as the summary keep-signal.
            # (Knob-gating lives in _maybe_unload_unused_mcp_tools, uniform across all three sites.)
            self._maybe_unload_unused_mcp_tools(instance, inst_name,
                                                self._latest_compression_summary(inst_name))

            self._sync_logger_after_compression(inst_name, instance.agent_class, '/compress command', instance)

            # Telemetry: record /compress command compression event with actual token counts (non-blocking)
            if (tel := self.engine._telemetry()) is not None:
                try:
                    _after = sum(len(msg.content or '') for msg in conv) // TOKEN_ESTIMATE_CHAR_DIVISOR if conv else 0
                    _before = int(_after / (1.0 - fraction)) if fraction < 1.0 else _after * 2
                    tel.record_compression(
                        inst_name,
                        fraction=fraction,
                        tokens_before=_before,
                        tokens_after=_after,
                    )
                except Exception:
                    pass

            # Recovery / working-set rebuild
            working_set_rebuilt = False
            if conv and not validate_message_pool(conv, inst_name):
                working_set_rebuilt = self._recover_or_halt(instance, conv, '/compress command', messages, llm_messages)

            conv = self.pool.get_conversation(inst_name)
            if conv and validate_message_pool(conv, inst_name) and not working_set_rebuilt:
                self.engine._rebuild_working_set(messages, llm_messages, inst_name)

            # Set cooldown flag to suppress loop detection on next turn after compression
            instance._suppress_loop_detection_next_turn = True

            _invalidate_token_cache(instance)

            # Unified feedback notification.
            # Authoritative readout (real tokenizer over the culled LLM working set; the wrapper
            # culls before measuring) replaces the old char-4 heuristic, so /compress now reports
            # an accurate working-set figure rather than the raw-log count. Re-fetch at the point
            # of use: _recover_or_halt above may have replaced the pool contents. Count is taken
            # BEFORE the notification is appended, so it excludes the notification itself.
            conv_for_count = self.pool.get_conversation(inst_name)
            notification_text = self._finalize_compression(instance, None, conv_for_count, 'manual')
            notif_msg = Message(role=USER, content=notification_text)
            self.engine._append_and_log(instance, notif_msg)
            if response is not None:
                response.append(notif_msg)

            # Force immediate stream update via existing periodic push mechanism (avoids duplicate broadcasts)
            self.engine.stream_publisher.push_periodic_update(instance.parent_instance or inst_name)

            return True

        except Exception as e:
            logger.error(f"/compress failed for {inst_name}: {e}")
            notification_text = f"[SYSTEM] Compression command failed: Compression apply failed for {inst_name}: {e}"
            notif_msg = Message(role=USER, content=notification_text)
            self.engine._append_and_log(instance, notif_msg)
            if response is not None:
                response.append(notif_msg)
            return True

    # ── /rollback Command Handler Methods ────────────────────────────────────

    def detect_and_parse_rollback_command(self, instance: AgentInstance, messages: List[Message]) -> Optional[int]:
        """Detect /rollback command and parse count parameter.

        Scans the last user message for /rollback command pattern.
        Also replaces the command content with a descriptive system message to prevent re-detection.

        Args:
            instance: Current agent instance
            messages: Working message list

        Returns:
            Rollback count (positive integer) if command detected, None otherwise.
        """
        inst_name = instance.instance_name

        # Find the last USER message
        last_user = None
        for msg in reversed(messages):
            role = msg_field(msg, 'role', '')
            if role == USER:
                last_user = msg
                break

        if last_user is None:
            return None

        content = msg_field(last_user, 'content', '')
        if not isinstance(content, str):
            return None

        stripped_content = content.strip()
        if not stripped_content.startswith('/rollback'):
            return None

        # Guard against re-detection of notification messages containing "/rollback"
        if '\n/rollback' in content:
            return None  # Skip embedded /rollback references (e.g., in notifications)

        # Parse count from command before modifying content - default 1
        parts = content.strip().split()
        count = 1
        if len(parts) > 1:
            try:
                count = int(parts[1])
                if count < 1:
                    count = 1
            except ValueError as e:
                logger.warning(f"Invalid count in /rollback command for {inst_name}: {e}")
                count = 1

        # Clamp count to reasonable range (1-50) to prevent catastrophic rollbacks
        max_rollback_count = getattr(self.pool.settings, 'rollback_max_count', 50)
        count = max(1, min(max_rollback_count, count))

        # Replace the /rollback command with a descriptive system message to prevent re-detection
        system_message = f"[SYSTEM] Rolling back {count} {'message' if count == 1 else 'messages'}..."
        if isinstance(last_user, dict):
            last_user['content'] = system_message
        else:
            last_user.content = system_message

        return count

    def handle_rollback_command(self,
                                instance: AgentInstance,
                                messages: List[Message],
                                llm_messages: List[Message],
                                response: Optional[List[Message]] = None) -> bool:
        """Detect and handle /rollback [count] user command.

        Args:
            instance: Current agent instance
            messages, llm_messages: Working message sets
            response: Optional list to append notifications for yielding (fixes compress feedback bug)

        Returns True if the command was handled (whether successful or not).
        """
        inst_name = instance.instance_name

        # Step 1: Detect and parse command (also replaces content with descriptive message)
        count = self.detect_and_parse_rollback_command(instance, messages)
        if count is None:
            return False

        # Step 2: Apply rollback using pool's surgical_rollback (unified path)
        # Note: surgical_rollback() handles cache invalidation internally — clears
        # _cached_messages, _cached_llm_messages, and sets _last_token_count_conversation_length = -1
        try:
            actual_count = self.pool.surgical_rollback(inst_name, count, reason='Manual /rollback command')

            # Validate message pool after rollback (Item 10 - same as compress handler lines 602-626)
            conv = self.pool.get_conversation(inst_name)

            self._sync_logger_after_compression(inst_name, instance.agent_class, '/rollback command', instance)

            working_set_rebuilt = False
            if conv and not validate_message_pool(conv, inst_name):
                working_set_rebuilt = self._recover_or_halt(instance, conv, '/rollback command', messages, llm_messages)

            # Rebuild working set after successful validation (if not already rebuilt in recovery path)
            if conv and validate_message_pool(conv, inst_name) and not working_set_rebuilt:
                self.engine._rebuild_working_set(messages, llm_messages, inst_name)

            _invalidate_token_cache(instance)

            instance._suppress_loop_detection_next_turn = True

            notification_text = f"[SYSTEM] Rollback applied: Rolled back {actual_count} message(s) for {inst_name}."
            notif_msg = Message(role=USER, content=notification_text)
            self.engine._append_and_log(instance, notif_msg)
            if response is not None:
                response.append(notif_msg)

            logger.info(f"/rollback command executed for {inst_name}: rolled back {actual_count} message(s)")
            return True

        except Exception as e:
            logger.error(f"/rollback apply failed for {inst_name}: {e}")
            # Append notification as a new Message object (not mutating last message content)
            notification_text = f"[SYSTEM] Rollback command failed: Rollback failed for {inst_name}: {e}"
            notif_msg = Message(role=USER, content=notification_text)
            self.engine._append_and_log(instance, notif_msg)
            if response is not None:
                response.append(notif_msg)  # Keep local list update for streaming
            return True
