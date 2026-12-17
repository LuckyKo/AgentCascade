"""Approval subsystem — types, constants, and mixin for user-approval operations."""

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

# ─── Types ────────────────────────────────────────────────────────────────


class OperationType(Enum):
    """Types of operations that can require user approval."""
    FILE_WRITE = 'file_write'
    FILE_EDIT = 'file_edit'
    FILE_DELETE = 'file_delete'
    FILE_COPY = 'file_copy'
    FILE_REPLACE = 'file_replace'
    CODE_EXECUTE = 'code_execute'
    EXTERNAL_TOOL = 'external_tool'
    CUSTOM = 'custom'


@dataclass
class PendingApproval:
    """Represents a tool call waiting for user approval."""
    request_id: str
    agent_name: str
    tool_name: str
    tool_args: Dict[str, Any]
    description: str
    # Extracted justification from tool_args (e.g., shell_cmd passes 'justification')
    justification: str = ''
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    # Threading primitives for blocking
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False
    outcome_reason: str = ''
    # Batch guard hints (shell_cmd parallel-batch KV optimization). Set by request_user_approval from the
    # dispatch loop's static batch flags; read by the security advisor via get_approval_kv_batch_hints.
    # kv_skip_save: an EARLIER guard already saved this batch's KV, so THIS guard must not save again.
    # kv_defer_restore: this is NOT the batch's last guard, so re-acquire the caller's slot but leave the
    # _state_label PENDING (the last guard does the full restore). Opposite policy of skip_kv_restore,
    # which CLEARS the label — see slot_lifecycle.py defer-vs-skip docstring. Defaults False keep every
    # non-batch path (and the WebUI payload via list_pending_approvals, which never reads these) unchanged.
    kv_skip_save: bool = False
    kv_defer_restore: bool = False
    # BUG_0425 preview-before-commit: a short, human-readable preview of the concrete effect
    # of this tool call (unified diff for write/edit, affected-files+sizes for delete/copy/move,
    # command-echo for shell). Only populated when a preview flag is ON; defaults '' so every
    # existing approval (and the list_pending_approvals payload via getattr) is unchanged.
    preview: str = ''


# ─── Constants (imported by api_server.py — must remain importable from package level) ──

# Timeout for security advisor checks (seconds). If the security advisor takes longer
# than this, it is terminated and the operation is auto-rejected to prevent AFK rejection cascades.
SECURITY_ADVISOR_TIMEOUT_SECONDS = 180  # 3 minutes — gives slow models breathing room
SECURITY_ADVISOR_WARNING_SECONDS = 120  # Warn at 2 minutes — agent gets a nudge via message queue

# ─── Mixin: Approval methods for OperationManager ────────────────────────


class ApprovalMixin:
    """Approval-related instance methods. Expects self to have __init__-set attributes."""

    def set_approval_timeout(self, seconds):
        """Set the approval timeout duration in seconds (clamped 10s–2h).

        BUG_0029 Phase 2: delegate to runtime_state.state (single owner of UI-settable
        state); clamping semantics are preserved verbatim.
        """
        from agent_cascade.runtime_state import state as _runtime_state
        _runtime_state.set_approval_timeout(seconds)

    def set_enable_timeout(self, enabled):
        """Enable or disable approval timeout."""
        from agent_cascade.runtime_state import state as _runtime_state
        _runtime_state.set_enable_timeout(enabled)

    def set_afk(self, enabled: bool, message: Optional[str] = None,
                mode: Optional[str] = None) -> None:
        """Set the server-backed AFK flag (shared by WebUI and Telegram bridge).

        ``message`` is optional; when absent the stored afk_message is left untouched
        so a toggle-only caller (e.g. Telegram /afk) cannot clobber a UI-set message.
        ``mode`` (``'basic' | 'admin'``) follows the same rule: ``None`` leaves the
        stored afk_mode untouched.
        Unrelated to the time-based approval timeout (enable_timeout).

        BUG_0029 Phase 2: delegate to runtime_state.state; message/mode-preservation
        semantics are preserved verbatim.
        """
        from agent_cascade.runtime_state import state as _runtime_state
        _runtime_state.set_afk(enabled, message, mode)

    # ─── Auto-Approval for Agent-Owned Files ──────────────────────────────

    def _is_auto_approved(self, path: str, agent_name: str, creating_new: bool = False) -> bool:
        """
        Check if this operation can skip user approval.
        Auto-approved when:
          - The file was created by this agent during the current session.
          - The agent is creating a brand new file (doesn't exist yet).
        """
        if creating_new:
            resolved = self._resolve_path(path, mode='rw')
            if not resolved.exists():
                return True  # New file — no existing work affected

        resolved = self._resolve_path(path, mode='rw')
        owner = self._get_owner(resolved)
        return owner == agent_name

    # ─── Preview-Verified Auto-Confirm (BUG_0425) ───────────────────────────

    def preview_auto_confirms(self, *, preview: str, affected_paths, agent_name: str,
                              low_risk: bool = True) -> bool:
        """Decide whether a computed preview lets this op skip the human gate (BUG_0425).

        Deliberately NOT ``_is_auto_approved`` (11 callers, no preview param — see plan R5):
        this is a separate, bounded policy consulted only at the in-scope file/shell gates.
        Returns True ONLY when ALL hold:
          - settings.TOOL_AUTO_CONFIRM_ENABLED is on;
          - the scope policy is the conservative 'owned-in-workspace';
          - a non-empty ``preview`` exists and is bounded (line count ≤
            settings.TOOL_AUTO_CONFIRM_MAX_DIFF_LINES);
          - ``low_risk`` (caller-supplied: True for bounded owned file ops, False to force
            escalation, e.g. a non-read-only shell command that reached the gate);
          - EVERY path in ``affected_paths`` resolves inside the workspace (self._resolve_path
            does not raise) AND is owned by ``agent_name`` (self._get_owner == agent_name).

        Reads only settings.<FLAG>, self._resolve_path, and self._get_owner, so it can be
        driven unbound with a minimal self-double in tests.
        """
        from agent_cascade import settings
        if not settings.TOOL_AUTO_CONFIRM_ENABLED:
            return False
        if (settings.TOOL_AUTO_CONFIRM_SCOPE or '').strip().lower() != 'owned-in-workspace':
            return False
        if not preview or not low_risk:
            return False
        if len(preview.splitlines()) > settings.TOOL_AUTO_CONFIRM_MAX_DIFF_LINES:
            return False
        if not affected_paths:
            return False
        for p in affected_paths:
            try:
                resolved = self._resolve_path(str(p), mode='rw')
            except Exception:
                return False  # outside the allowed RW directories → not in-workspace
            if self._get_owner(resolved) != agent_name:
                return False  # not owned by this agent
        return True

    # ─── Blocking Approval API ────────────────────────────────────────────

    def request_user_approval(
        self,
        agent_name: str,
        tool_name: str,
        tool_args: Dict[str, Any],
        description: str = '',
        kv_skip_save: bool = False,
        kv_defer_restore: bool = False,
        preview: str = '',
    ) -> Tuple[bool, str]:
        """
        Block the calling thread until the user approves or rejects.

        kv_skip_save / kv_defer_restore carry the shell_cmd parallel-batch guard hints
        (see PendingApproval); they are stored on the record and read back by the security
        advisor via get_approval_kv_batch_hints. Both default False so every non-batch
        caller (and list_pending_approvals' WebUI payload) is unchanged.

        preview is an optional human-readable preview of the call's concrete effect
        (BUG_0425 preview-before-commit). It defaults '' so callers that do not compute a
        preview are byte-identical to before; when non-empty it is surfaced in the Telegram
        push and the list_pending_approvals payload.

        Returns:
            (True, "") if approved
            (False, reason) if rejected or timed out
        """
        request_id = f"op_{uuid.uuid4().hex[:8]}"

        # Extract justification from tool_args if present (e.g., shell_cmd passes 'justification')
        just = ''
        if isinstance(tool_args, dict):
            just = tool_args.get('justification', '') or ''

        # str() guards against non-string values (e.g., integers from malformed tool_args)
        approval = PendingApproval(
            request_id=request_id,
            agent_name=agent_name,
            tool_name=tool_name,
            tool_args=tool_args,
            description=description,
            justification=str(just),
            kv_skip_save=kv_skip_save,
            kv_defer_restore=kv_defer_restore,
            preview=str(preview or ''),
        )

        with self._lock:
            self.pending[request_id] = approval

        # ── AFK auto-reject (server-side; replaces the browser's renderApprovals loop) ──
        # Fires once, at registration, so the rejection is deterministic and race-free.
        # SKIPPED while Auto-Ask Security is active: the pending approval must reach the security
        # advisor, which vetts it and auto-applies a YES/NO verdict. Only when no automated review
        # will handle it (security off) does AFK reject immediately so the call never waits on an
        # absent user.
        # BUG_0029: reads the LIVE pool flag via the back-ref (same defensive pattern as the
        # pool.stopped checks below) — no manual mirror attribute exists anymore. When no pool is
        # attached (tests/REST paths), security is assumed ON (default True) so AFK does not
        # pre-empt approvals that an automated review would handle.
        _auto_security = True  # default: assume security active when pool unavailable
        if self.agent_pool is not None and hasattr(self.agent_pool, 'auto_security'):
            _auto_security = bool(self.agent_pool.auto_security)

        # ── YOLO auto-approve (--yolo, BUG_0488) ──
        # Gated on BOTH yolo-on AND security-OFF: when the Security Advisor is active its
        # verdict path is unchanged (yolo is a no-op). When active, short-circuit before the
        # AFK auto-reject and the Telegram push/blocking wait — every user-bound approval is
        # treated as an unconditional YES and logged for audit.
        _yolo = bool(getattr(self.agent_pool, 'yolo_mode', False)) if self.agent_pool else False
        if _yolo and not _auto_security:
            from agent_cascade.log import logger
            logger.warning('[YOLO] auto-approved tool=%s agent=%s request_id=%s',
                           tool_name, agent_name, request_id)
            with self._lock:
                self.pending.pop(request_id, None)
            return True, ''

        if self.afk_enabled and not _auto_security:
            self.user_reject(request_id, self._afk_reject_reason())
            return False, self._afk_reject_reason()

        # ── Telegram approval notification (fire-and-forget; the phone can reply /yes or /no) ──
        # Only push when a human will actually be asked: the AFK auto-reject above already
        # returned, and when Auto-Ask Security is active the security advisor vets the approval
        # and auto-applies a verdict — no human decision is pending, so skip the push. Sub-agent
        # approvals DO push (a sub-agent's approval is still a real user decision). No dedup:
        # approvals are unique events. Mirrors the send_message.py / engine/core.py bridge idiom
        # (hasattr guard + try/except) so a bridge failure never breaks the approval flow.
        # request_id is embedded in the body because notify_user's instance_name is log-only.
        if not _auto_security:
            sup = getattr(self.agent_pool, 'telegram_supervisor', None) if self.agent_pool else None
            if sup is not None and hasattr(sup, 'notify_user'):
                try:
                    label = f'{tool_name} ({request_id})'
                    msg_lines = [f'⚠️ Approval needed: {label}']
                    if description:
                        msg_lines.append(description)
                    if just:
                        msg_lines.append(f'Reason: {just}')
                    if approval.preview:
                        msg_lines.append('Preview:\n' + approval.preview)
                    msg_lines.append('Reply /yes to approve or /no to reject.')
                    sup.notify_user('\n'.join(msg_lines), instance_name=agent_name)
                except Exception:
                    from agent_cascade.log import logger
                    logger.warning('[APPROVAL-TG] approval notify failed (non-fatal) for %s',
                                   agent_name, exc_info=True)

        # Block until user responds, timeout, or agent is stopped (FIX 5)
        timeout_val = self.approval_timeout_seconds if self.enable_timeout else 3600
        start_time = time.time()
        got_response = False
        parked = False
        terminated = False

        # A park latches ``_pending_swap_event`` so every run loop stops at its next turn
        # boundary. An approval wait is INSIDE a turn, so it must observe the same latch:
        # otherwise the interrupted tool keeps the turn alive through the whole grace
        # window and can run on into a FRESH LLM dispatch / security check while the fleet
        # is being captured (BUG_0494). Returning "not approved" closes the tool call so
        # the loop reaches the boundary and parks coherently. The latch is set for the
        # WHOLE park (entry -> capture), so a 0.1s poll cannot miss it; the pop signal is
        # deliberately NOT used here — mutating the waiter's conversation during capture
        # would race the snapshot.
        swap_event = (getattr(self.agent_pool, '_pending_swap_event', None)
                      if self.agent_pool is not None else None)

        while time.time() - start_time < timeout_val:
            # FIX 5: Check _stopped_event to unblock threads waiting on approval
            # REVIEWER FIX: Use .stopped directly instead of getattr - it's a well-defined property
            if self.agent_pool and self.agent_pool.stopped:
                from agent_cascade.log import logger
                logger.debug(f"[APPROVAL_STOPPED] Approval wait interrupted for {agent_name} due to pool stop")
                break

            # BUG_0494: park cancellation — the latch is latched at park entry and stays
            # set through capture. End the wait without a verdict so the turn can reach
            # its boundary.
            if swap_event is not None and swap_event.is_set():
                parked = True
                break

            # BUG_0611: user "Terminate Tool" must unblock this wait immediately, not
            # sit until timeout. Peek (non-consuming) so the engine's post-dispatch
            # consume in tool_execution.py still owns the [TOOL TERMINATED] marker
            # emission; returning "not approved" closes the tool call safely, mirroring
            # the park return below. The `getattr` guard + `is True` identity check keep
            # it correct — and inert — for a host whose pool predates the signal or is a
            # MagicMock whose auto-fabricated method returns a truthy non-True Mock
            # (magicmock-pool-setting-truthy-default): only a real True terminates.
            peek_terminate = getattr(
                self.agent_pool, 'has_terminate_tools_requested', None)
            if peek_terminate is not None and peek_terminate(agent_name) is True:
                terminated = True
                break

            # MINOR-3 FIX: Reduce polling from 1s to 0.1s for more responsive stop detection
            if approval.event.wait(timeout=0.1):
                got_response = True
                break

        # Clean up
        with self._lock:
            self.pending.pop(request_id, None)

        if terminated:
            # User pressed "Terminate Tool": the tool call is cancelled by request, not
            # judged — approved stays False. The engine's post-dispatch consume (still set,
            # we only peeked) then replaces the result with the schema-valid [TOOL
            # TERMINATED] marker.
            return False, 'Tool terminated by user request'

        if parked:
            # The caller's turn is being parked/swapped: the tool call is cancelled, not
            # judged. A still-needed call is re-presented on restore as a fresh approval.
            return False, 'Approval cancelled: session parked/swapped'

        if not got_response:
            # Check if we exited due to stop (FIX 5) or timeout
            # REVIEWER FIX: Use .stopped directly instead of getattr
            if self.agent_pool and self.agent_pool.stopped:
                return False, 'Session stopped by user'
            else:
                # Timed out - user is AFK
                return False, 'User is AFK, try another method if possible'

        if approval.approved:
            return True, approval.outcome_reason
        else:
            return False, approval.outcome_reason or 'Rejected by user.'

    def _afk_reject_reason(self) -> str:
        """Reason string for AFK auto-rejects (verbatim from the old browser loop)."""
        msg = (getattr(self, 'afk_message', '') or '').strip()
        return f'Auto-rejected (AFK): {msg}' if msg else 'Auto-rejected (AFK mode active)'

    def user_approve(self, request_id: str, reason: str = '') -> str:
        """Called by WebUI when user clicks Approve."""
        with self._lock:
            approval = self.pending.pop(request_id, None)

        if not approval:
            return f"ERROR: Request '{request_id}' not found or already resolved."

        approval.approved = True
        approval.outcome_reason = reason
        approval.event.set()
        return f"Approved: {request_id}"

    def user_reject(self, request_id: str, reason: str = '') -> str:
        """Called by WebUI when user clicks Reject."""
        with self._lock:
            approval = self.pending.pop(request_id, None)

        if not approval:
            return f"ERROR: Request '{request_id}' not found or already resolved."

        approval.approved = False
        approval.outcome_reason = reason or 'Rejected by user.'
        approval.event.set()
        return f"Rejected: {request_id}"

    def list_pending_approvals(self) -> List[dict]:
        """List all currently pending approvals (for the WebUI to poll)."""
        with self._lock:
            return [{
                'request_id': a.request_id,
                'agent_name': a.agent_name,
                'tool_name': a.tool_name,
                'tool_args': a.tool_args,
                'description': a.description,
                'justification': getattr(a, 'justification', ''),
                'preview': getattr(a, 'preview', ''),
                'timestamp': a.timestamp,
            } for a in self.pending.values()]

    def pop_parked_approval(self, agent_name: str):
        """BUG_0483 A2: atomically pop + capture this agent's pending approval at park time.

        Returns the minimal capture — ``request_id`` and ``resolved_before_pop``, plus
        the verdict (``approved`` / ``outcome_reason``) ONLY when it already landed —
        or ``None`` when the agent has no pending approval. The audit payload (tool
        name/args/description/preview/timestamp) is deliberately NOT carried: the pop
        IS the consumption and the capture rides the park envelope, so unread keys
        would be dead payload.

        The pop and the capture happen under ``self._lock`` as ONE atomic step, so the
        rid can never survive the park to dangle against the restored conversation (the
        §3 loop root cause: a restored member re-presents against a stale verdict).
        ``resolved_before_pop`` distinguishes a verdict that already landed (the AFK
        auto-reject path sets the event before the caller's cleanup pop) from a truly
        unresolved pop, which restore re-presents exactly once.
        """
        with self._lock:
            for rid, approval in list(self.pending.items()):
                if approval.agent_name != agent_name:
                    continue
                self.pending.pop(rid, None)
                resolved = approval.event.is_set()
                capture = {'request_id': rid, 'resolved_before_pop': resolved}
                if resolved:
                    capture['approved'] = approval.approved is True
                    capture['outcome_reason'] = approval.outcome_reason
                return capture
        return None

    def _get_approval_kv_batch_hints(self, request_id: str) -> Tuple[bool, bool]:
        """Return ``(kv_skip_save, kv_defer_restore)`` for a pending approval record.

        PRIVATE internal seam for the shell_cmd parallel-batch guard optimization: the
        security advisor reads the batch hints stamped by request_user_approval without
        these fields ever entering ``list_pending_approvals`` (the WebUI poll payload and
        the advisor's own ``ap`` dict). Deliberately underscore-prefixed and kept out of
        the public payload so a UI/transport change can never depend on them.

        Returns ``(False, False)`` (full save + full restore — the conservative default)
        when the record is absent or already popped, so a mis-prediction or a race that
        resolves the approval before the advisor starts degrades to today's behavior,
        never a wrong deferral.
        """
        with self._lock:
            approval = self.pending.get(request_id)
            if approval is None:
                return False, False
            return (bool(getattr(approval, 'kv_skip_save', False)),
                    bool(getattr(approval, 'kv_defer_restore', False)))
