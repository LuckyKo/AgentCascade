"""Security advisor handler for tool approval checks.

Extracted from api_server.py ask_security block (~400 lines) as Phase 3 of the
API server refactoring plan.  Preserves exact behavior — identical verdict
parsing, timeout handling, auto-apply/reject logic, and cleanup sequence.
"""
import asyncio
import copy
import hashlib
import json
import os
import platform
import re
import threading
import time
from typing import Any, Dict, Optional

# Shared slot-yield helper (three-path yield + pool-holder diagnostic), deduplicated
# from compression/agent_invoker.py. Depends only on stdlib+logging — no circular import.
from agent_cascade.slot_yield_utils import describe_pool_holders, yield_caller_slot
from agent_cascade import settings

# Process-level claim registry for Security instance reuse (BUG_0029 Phase 3). The claim is
# taken by ExecutionEngine._acquire_reusable_system_agent and released in this handler's
# finally (after _cleanup) so it covers the whole run. security_reuse has no project deps,
# so importing it here cannot create a circular import.
import agent_cascade.security_reuse as security_reuse

# ── Deadlock protection constants ───────────────────────────────────────────
# NOTE: The system-launched Security advisor is bounded by a turn budget
# (SECURITY_AGENT_MAX_TURNS in settings.py), which lets the model finish its
# reasoning and forces a final verdict on its last turn. The user-facing
# approval_timeout_seconds still governs the "taking longer than expected" warning.

# Timeout for acquiring the security check lock.
# Security checks are FIFO-serialized via this global lock — a waiting check must
# wait as long as the previous one legitimately runs (up to ~300s inactivity window + turns).
# Set well beyond max legitimate hold time so concurrent requests queue properly.
# The ResettableRLock dead-holder detection still recovers from truly leaked locks.
SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS = int(os.getenv('AGENT_CASCADE_SECURITY_LOCK_ACQUIRE_TIMEOUT', 600))

# Dead-man's switch (BUG_0040): sliding INACTIVITY window on the security advisor's
# streaming loop. A generator yield is the liveness signal; the window resets on every
# yield and trips (auto-reject) only after 300s of total silence. Kept at 300s — not the
# engine's 180s stream-silence bound — so endpoints that go silent during long tool calls
# are not false-positived. NO hard cap: every case a cap would cover is already bounded by
# the engine's stream watchdog, which runs INSIDE the generator (engine/llm_call.py:583-603)
# and stays active even while the security loop is blocked in next(). Plain module constant
# (read at import) so tests can patch it — do NOT resolve it from pool.settings first
# (that would silently defeat test patching; see .agent_lessons/dead-mans-switch-timeout-
# is-activity-relative.md, Trap 3).
SECURITY_CHECK_INACTIVITY_WINDOW_SECONDS = int(os.getenv('AGENT_CASCADE_SECURITY_INACTIVITY_WINDOW', 300))

# Max characters of the BUG_0425 dry-run preview appended to the guard's prompt (BUG_0429).
# Pure safety bound: a large diff must not bloat the guard's single-review prompt. The preview
# block is only ever appended when ap['preview'] is non-empty (i.e. the preview-attach flag is
# ON), so with the feature off this value is unused and the guard prompt is byte-identical.
SECURITY_PREVIEW_MAX_CHARS = 4000

# ── Module-level helpers used by the security handler ───────────────────────


def _get_ws_loop(agent_pool):
    """Get the running WebSocket event loop from the agent pool.

    The security handler runs in background threads that have no event loop.
    We use the pool's stored reference to the main event loop (set by
    run_agent_unified.py) so that run_coroutine_threadsafe() can actually
    execute scheduled coroutines on a running loop.

    Returns None if unavailable — callers should skip WebSocket notifications
    (they are best-effort UI feedback). Aligns with codebase-wide pattern used
    in api_integration.py, stream_publisher.py, and api_server.py.
    """
    if agent_pool is None:
        return None

    ws_loop = getattr(agent_pool, '_ws_loop', None)
    if ws_loop is not None:
        try:
            if not ws_loop.is_closed():
                return ws_loop
        except Exception:
            pass  # Loop object may be corrupted; treat as unavailable

    return None


def _get_security_check_lock(app):
    """Get the process-level security prompt lock (BUG_0029 Phase 2 Step 4).

    Returns ``state.security_check_lock`` — an RLock constructed once in
    ``RuntimeState.__init__``. The ``app`` parameter is retained for call-site
    compatibility but is no longer used as storage.

    DEADLOCK FIX: Uses RLock to allow reentrant acquisition. If a Security agent
    triggers another security check, the same thread can acquire this lock again
    without deadlocking.
    """
    from agent_cascade.runtime_state import state as _runtime_state
    return _runtime_state.security_check_lock


# BUG_0029 Phase 2 Step 4: ResettableRLock moved to runtime_state.py (single owner).
# Re-exported here for backward-compatible imports (tests, external consumers).
from agent_cascade.runtime_state import ResettableRLock  # noqa: E402,F401


def _get_security_execution_lock(app):
    """Get the process-level security execution lock (BUG_0029 Phase 2 Step 4).

    Returns ``state.security_execution_lock`` — a ResettableRLock constructed once
    in ``RuntimeState.__init__``. The ``app`` parameter is retained for call-site
    compatibility but is no longer used as storage.

    DEADLOCK FIX: Uses a ResettableRLock to allow reentrant acquisition during
    engine.run() while also recovering from a leaked lock left behind by a killed
    daemon thread.
    """
    from agent_cascade.runtime_state import state as _runtime_state
    return _runtime_state.security_execution_lock


def _get_active_checks_state(app):
    """Get the process-level active checks tracking set + its lock (BUG_0029 Phase 2 Step 4).

    Returns:
        (active_checks_set, active_checks_lock) tuple from ``state``.
    """
    from agent_cascade.runtime_state import state as _runtime_state
    return _runtime_state._active_checks, _runtime_state._active_checks_lock


async def auto_start_pending_security_checks(
        agent_pool,
        session: Dict[str, Any],
        app_state,
        send_queue,
        pending: list,
        attempted: set,
) -> int:
    """BUG_0211: start Auto-Ask Security checks without a browser attached.

    ``ask_security`` used to be sent exclusively by the Web UI's ``renderApprovals``
    loop. In headless / Telegram-only mode no tab exists, so no check ever started and
    every approval sat until the timeout. The server now drives the same handler from
    its approval poll instead.

    Each request id is attempted once (``attempted`` is caller-owned and persists for
    the process lifetime). An open browser may still send ``ask_security`` for the same
    approval; ``SecurityAdvisorHandler``'s active-check guard rejects the duplicate, so
    the two drivers cannot run overlapping checks for one id.

    Returns the number of checks this call started. A per-check failure is logged and
    does not stop the remaining approvals from being checked.
    """
    if not pending:
        return 0

    from agent_cascade.runtime_state import state as _runtime_state
    if not _runtime_state.auto_security:
        return 0

    # Mirror the Web UI's one-at-a-time trigger: _execute_check serializes on a global
    # execution lock, so queueing several workers per poll would only add contention.
    active_checks, active_lock = _get_active_checks_state(app_state)
    with active_lock:
        if active_checks:
            return 0

    started = 0
    handler = None
    for ap in pending:
        rid = ap.get('request_id')
        if not rid or rid in attempted:
            continue
        attempted.add(rid)
        try:
            if handler is None:
                # broadcast_fn is unused by the handler (it pushes via send_queue).
                handler = SecurityAdvisorHandler(
                    agent_pool, session, app_state, send_queue, None)
            await handler.run_check({'request_id': rid, 'auto_apply': True})
            started += 1
        except Exception as e:  # noqa: BLE001 - one bad approval must not stall the rest
            from agent_cascade.log import logger
            logger.warning('[SECURITY] headless auto-ask failed for %s: %s', rid, e)
        break  # one check per poll; the next tick picks up the next approval
    return started


def _get_security_approval_cache(app):
    """Get the process-level Security-approval verdict cache (BUG_0180 follow-up).

    Returns ``state.security_approval_cache`` — a thread-safe TTL+LRU cache
    constructed once in ``RuntimeState.__init__`` (same storage pattern as
    ``_get_security_check_lock`` / ``_get_active_checks_state``). The ``app``
    parameter is retained for call-site compatibility but is unused.
    """
    from agent_cascade.runtime_state import state as _runtime_state
    return _runtime_state.security_approval_cache


def _security_approval_signature(ap: dict) -> str:
    """Approval-cache signature: ``tool_name`` + sha1 of the canonical tool_args.

    Identical tool calls produce identical signatures (the cache win); ANY
    argument difference changes the digest, so near-identical calls each get
    one review. ``default=str`` keeps the digest from crashing on any
    non-JSON-serializable argument — the cache must never take the guard down.
    """
    tool_name = str(ap.get('tool_name', 'unknown'))
    tool_args = ap.get('tool_args', {}) or {}
    canonical = json.dumps(tool_args, sort_keys=True, default=str)
    digest = hashlib.sha1(canonical.encode('utf-8')).hexdigest()
    return f'{tool_name}:{digest}'


def _get_auto_security_enabled(app) -> bool:
    """Check whether Auto-Ask security mode is still enabled."""
    return getattr(app, 'current_auto_security', True)


# ── Deterministic "prefer built-in tool" hint (BUG_0180 follow-up) ─────────
# Maps a lowercased shell primary to the built-in tool that does the same job
# more directly. SINGLE SOURCE OF TRUTH for the hint: when a read-only shell
# command's primary matches this map, the guard auto-approves it with a hint
# (a [SECURITY_HINT] log line) and SKIPS the LLM review — collapsing the
# "denied in favor of built-in tool" round-trips into a deterministic decision.
# Conservative: it only fires when the command is structurally read-only; any
# doubt falls through to the LLM guard.
_BUILTIN_TOOL_HINTS: dict = {
    'get-content': 'read_file',
    'type': 'read_file',
    'dir': 'list_dir',
    'get-childitem': 'list_dir',
    'ls': 'list_dir',
    'find': 'list_dir',
    'select-string': 'grep',
    'findstr': 'grep',
    'grep': 'grep',
    'egrep': 'grep',
    'fgrep': 'grep',
}


def _builtin_tool_hint(command: str):
    """Return the built-in tool to prefer for a read-only shell command, or None.

    Deterministic (no LLM, no cache): the command's primary (lowercased) must be
    in :data:`_BUILTIN_TOOL_HINTS` AND the command must be strictly read-only.
    The strict predicate — not the structural one — is used so a redirect to a
    real file (a write, e.g. ``dir > existing.txt``) does NOT get auto-approved:
    it falls through to the LLM guard. Any doubt → None.

    Defensive fast-path: a strictly-read-only ``shell_cmd`` is normally
    auto-approved upstream (``evaluate_shell_command_safety``), so this hint is a
    safety net that fires only if a read-only mapped primary ever reaches the
    guard (restricted-mode agent, manual approval, future code path). It never
    auto-approves a write.
    """
    cmd = (command or '').strip()
    if not cmd:
        return None
    primary = cmd.split()[0].lower()
    tool = _BUILTIN_TOOL_HINTS.get(primary)
    if tool is None:
        return None
    # Lazy import avoids a security_handler → operation_manager import cycle.
    from agent_cascade.operation_manager.shell import ShellMixin
    if not ShellMixin._is_safe_readonly_shell_command(cmd):
        return None
    return tool


def _shell_cmd_targets_out_of_ro(command: str, extra_roots: Optional[Any] = None) -> bool:
    """Return True if a read-only shell command targets a path the built-in file
    tools cannot reach (outside the allowed RO roots), so the "prefer built-in
    tool" hint would not be actionable (BUG_0182).

    Extracts absolute path tokens from ``command`` and checks each against the
    allowed roots (``_get_allowed_file_roots(extra_roots)``). Returns True if ANY
    extracted absolute path is outside ALL allowed roots; False if no absolute
    path is found (conservative - CWD is likely in-workspace) or every path is
    within some root. Any error -> False (do not suppress the hint).

    Path extraction is platform-aware: on Windows only drive-lettered absolute
    paths (``C:\\...`` / ``C:/...``) count, so a cmd flag like ``/b`` is not
    mistaken for a root-level path; on POSIX, ``/...`` multi-segment tokens count.
    """
    try:
        from pathlib import Path

        from agent_cascade.path_security import _get_allowed_file_roots, _is_within

        if os.name == 'nt':
            # Drive-lettered absolute paths: N:\work\... or N:/work/...
            paths = re.findall(r'[A-Za-z]:[\\/][^\s"\'|;&()]*', command or '')
        else:
            # POSIX absolute paths: /usr/... A bare flag like /b is not matched
            # (no second segment) - conservative, avoids false suppression.
            paths = re.findall(r'/(?:[\w.-]+/)+[\w.-]*', command or '')
        if not paths:
            return False  # no absolute path -> conservative (CWD likely in-workspace)

        root_paths = []
        for root in _get_allowed_file_roots(extra_roots):
            try:
                root_paths.append(root.resolve())
            except (OSError, ValueError):
                continue
        if not root_paths:
            return False  # cannot determine reachability -> conservative

        for token in paths:
            try:
                resolved = Path(token).resolve()
            except (OSError, ValueError):
                continue
            if not any(_is_within(resolved, rp) for rp in root_paths):
                return True  # this path is outside every allowed root
        return False
    except Exception:
        return False  # any error -> do not suppress the hint


def _get_session_extra_roots(agent_pool: Any) -> Optional[Any]:
    """Best-effort: return the session's extra work folders for path-RO checks.

    Mirrors ``api_server._current_extra_roots``: collects
    ``operation_manager.extra_work_folders_ro/rw`` plus the live ``base_dir``
    (when it differs from ``DEFAULT_WORKSPACE``). Returns ``None`` on any error
    (or when there are no extra roots) so the caller falls back to the built-in
    media + workspace roots only.
    """
    try:
        om = getattr(agent_pool, 'operation_manager', None) if agent_pool else None
        if om is None:
            return None
        roots = (list(getattr(om, 'extra_work_folders_ro', []) or [])
                 + list(getattr(om, 'extra_work_folders_rw', []) or []))
        base_dir = getattr(om, 'base_dir', None)
        if base_dir is not None and str(base_dir).strip():
            from pathlib import Path

            from agent_cascade.settings import DEFAULT_WORKSPACE

            def _norm(p):
                try:
                    return os.path.normcase(os.path.normpath(str(Path(p).resolve())))
                except (OSError, ValueError):
                    return None
            base_norm = _norm(base_dir)
            default_norm = _norm(DEFAULT_WORKSPACE)
            if base_norm is None or default_norm is None or base_norm != default_norm:
                roots.insert(0, base_dir)
        return roots or None
    except Exception:
        return None


def _reason_body(text: str, justification: str) -> str:
    """Full caller-visible reject reason from a security-advisor answer (BUG_0719).

    ``_parse_verdict`` reads only the marker line, so an advisor that emits a short
    header followed by the actual reasons::

        [NO] Two issues:
        1. nested quoting in cmd.exe
        2. writes outside workspace [END]

    reaches the caller as the bare header ``'Two issues:'``. This helper widens exactly
    that case WITHOUT modifying ``_parse_verdict`` (its exact-equality pins stay intact),
    and is used ONLY on the reject path — approvals keep using ``justification`` verbatim.

    Contract:
    - Widening is *header-based*: the marker line's justification must be a bare marker
      (empty) or a short header ending with ``':'`` AND be followed by further non-empty
      lines. Any normal single-line verdict is returned UNCHANGED, so the pinned reason
      tests and the single-line approval-side contract stay byte-identical.
    - The body is the already marker-stripped ``justification`` plus the following
      non-empty lines, so for a normal single-verdict answer the ``[NO]``/``[YES]`` token
      never leaks into it (degenerate multi-marker text is outside the prompt contract;
      ``_parse_verdict``'s last-wins heuristic governs the verdict there regardless).
    - The trigger keys on the verdict marker, so text carrying no marker — e.g. the
      approval cache replaying its own widened reason — passes through unchanged
      (replay-idempotent). A bare marker with nothing after it returns ``''`` so the
      caller's ``or <generic>`` fallback lands on the generic literal.
    - Any internal error falls back to ``justification``.
    """
    try:
        if not text:
            return justification
        from agent_cascade.utils.thinking_block import (_JUSTIFICATION_PREFIX_RE, _MARKDOWN_BOLD_RE,
                                                        _THINK_BLOCK_BRACKET_RE, _THINK_BLOCK_RE)

        # Mirror _parse_verdict's cleaning so the line structure aligns with its verdict line.
        cleaned = text
        if '<think' in cleaned.lower() or '<thought' in cleaned.lower():
            cleaned = _THINK_BLOCK_RE.sub('', cleaned)
        if '[think' in cleaned.lower() or '[thought' in cleaned.lower():
            cleaned = _THINK_BLOCK_BRACKET_RE.sub('', cleaned).strip()
        cleaned = re.sub(r'\s*\[END\]\s*', ' ', cleaned, flags=re.IGNORECASE).strip()

        lines = [l.strip() for l in cleaned.split('\n') if l.strip()]
        if not lines:
            return justification

        # Locate the verdict-marker line using the same token match _parse_verdict uses.
        marker_idx = None
        for i, ln in enumerate(lines):
            line_upper = _MARKDOWN_BOLD_RE.sub('', ln).strip().upper()
            if line_upper.startswith('[YES]') or line_upper.startswith('[NO]'):
                marker_idx = i
                break
        if marker_idx is None:
            # Fallback 2 shape: marker embedded mid-line.
            for i, ln in enumerate(lines):
                line_upper = _MARKDOWN_BOLD_RE.sub('', ln).strip().upper()
                if '[YES]' in line_upper or '[NO]' in line_upper:
                    marker_idx = i
                    break
        if marker_idx is None:
            return justification  # no marker (e.g. cache replay): pass through unchanged

        following = lines[marker_idx + 1:]

        # Widen only when the marker line is a bare header that expects a list below it.
        header = re.sub(r'\[YES\]', '', lines[marker_idx], count=1, flags=re.IGNORECASE)
        header = re.sub(r'\[NO\]', '', header, count=1, flags=re.IGNORECASE).strip()
        header = _JUSTIFICATION_PREFIX_RE.sub('', header).strip()
        if not (following and (header == '' or header.endswith(':'))):
            return justification

        if justification:
            return '\n'.join([justification] + following)
        return '\n'.join(following)
    except Exception:
        return justification


class SecurityAdvisorHandler:
    """Handles ask_security WebSocket messages.

    Lifecycle per check:
      1. Build prompt from approval data + workspace info
      2. Create unique Security agent instance (keyed by request_id)
      3. Run ExecutionEngine with streaming updates via broadcast helper
      4. Parse [YES]/[NO] verdict using multiple fallback strategies
      5. Auto-approve or auto-reject based on verdict
      6. Clean up instance state

    Thread-safe: uses two RLock-based locks for deadlock prevention:
      - security_prompt_lock (via _get_security_check_lock): protects prompt building phase,
        allows reentrant acquisition if Security agent triggers nested check.
      - security_execution_lock: protects engine execution loop with acquire timeout,
        prevents permanent block on crash and supports reentrancy.
    Plus active_security_checks tracking set to prevent duplicate/overlapping checks.
    """

    # ── Constructor ───────────────────────────────────────────────────────
    def __init__(
            self,
            agent_pool,  # AgentPool instance
            session: Dict[str, Any],  # Session dict (source of truth for session state)
            app_state,  # FastAPI app object (holds locks/semaphores)
            send_queue,  # asyncio.Queue for WebSocket sends
            broadcast_fn,  # async broadcast(data) -> None  (websocket sender)
    ):
        self.agent_pool = agent_pool
        self.session = session
        self.app_state = app_state
        self.send_queue = send_queue

    # ── Public entry point (async — spawns a background thread for the check) ──
    async def run_check(self, data: dict) -> None:
        """Execute a security advisor check.

        Spawns a daemon thread that runs the full check lifecycle.
        Duplicate request_id checks are guarded by an active-checks tracking set.

        Args:
            data: The parsed WebSocket message payload containing request_id,
                  auto_apply flag, and optionally target_agent.
        """
        # Lazy imports — avoid top-level circular dependencies
        from agent_cascade.log import logger
        from agent_cascade.prompts.dna import SECURITY_ADVISOR_PROMPT

        instance_name = self.session.get('session_name', 'Maine')
        inst = self.agent_pool.get_instance(instance_name) if self.agent_pool else None

        # ── Determine target instance for the security check ───────────────
        sec_target = data.get('target_agent') or instance_name
        sec_inst = (self.agent_pool.get_instance(sec_target) if
                    (self.agent_pool and sec_target != instance_name) else inst)

        # ── Get pending approvals ──────────────────────────────────────────
        pending = self.agent_pool.operation_manager.list_pending_approvals()

        rid = data.get('request_id')
        auto_apply = data.get('auto_apply', False)

        if not rid:
            ap = pending[0] if pending else None
        else:
            ap = next((a for a in pending if a.get('request_id') == rid), None)

        if not ap:
            return

        rid = ap['request_id']

        # Resolve the true caller from the approval (the agent that requested the tool).
        # Fall back to session name if missing or not in pool. This fixes deadlock where
        # Security always inherited slot 0 instead of the caller's endpoint.
        caller_agent = ap.get('agent_name')
        if not caller_agent or (self.agent_pool and self.agent_pool.get_instance(caller_agent) is None):
            caller_agent = instance_name

        # Duplicate check guard — prevent overlapping checks for the same request
        active_checks, checks_lock = _get_active_checks_state(self.app_state)
        with checks_lock:
            if rid in active_checks:
                logger.debug(f"Security check already active for request {rid}, ignoring duplicate.")
                return
            active_checks.add(rid)

        # ── Compute timeout from operation manager settings ──────────────
        if self.agent_pool and self.agent_pool.operation_manager:
            op_mgr = self.agent_pool.operation_manager
            if not op_mgr.enable_timeout:
                timeout_seconds = 3600  # Match request_user_approval behavior when disabled
            else:
                timeout_seconds = op_mgr.approval_timeout_seconds
        else:
            timeout_seconds = 3600  # Safe fallback
        timeout_seconds = max(10, timeout_seconds)
        warning_seconds = timeout_seconds * 2 / 3  # Warn at ~67% of timeout (matches 120/180 ratio)

        # Spawn background thread to run the full check lifecycle
        threading.Thread(
            target=self._run_check_worker,
            args=(ap, sec_inst, rid, auto_apply, instance_name, caller_agent, SECURITY_ADVISOR_PROMPT, timeout_seconds,
                  warning_seconds),
            daemon=True,
        ).start()

    # ── Worker function (runs in the spawned thread) ───────────────────────
    def _run_check_worker(
        self,
        ap: dict,
        sec_inst,
        rid: str,
        auto_apply: bool,
        instance_name: str,
        caller_agent: str,
        prompt_template: str,
        timeout_seconds: float,
        warning_seconds: float,
    ) -> None:
        """Background thread worker — executes the full security check lifecycle."""
        from agent_cascade.log import logger

        _worker_thread = threading.current_thread()
        logger.debug(f"[SECURITY] Check worker started for request {rid}, "
                     f"thread={_worker_thread.name} (id={_worker_thread.ident})")
        logger.info(f"[SECURITY] Checking request {rid} for tool '{ap.get('tool_name', 'unknown')}'")

        try:
            self._execute_check(
                ap,
                sec_inst,
                rid,
                auto_apply,
                instance_name,
                caller_agent,
                prompt_template,
                timeout_seconds,
                warning_seconds,
            )
        except Exception as e:
            logger.error(f"Security check failed: {e}")
            if auto_apply:
                self.agent_pool.operation_manager.user_reject(rid, f"Security check error: {e}")
            else:
                loop = _get_ws_loop(self.agent_pool)
                if loop:
                    asyncio.run_coroutine_threadsafe(
                        self.send_queue.put({
                            'type': 'security_response',
                            'response': f"Error during security check: {e}",
                        }),
                        loop,
                    )
        finally:
            # Traces whether the worker thread reached its natural end. If a killed
            # daemon thread skips this line, the execution lock it held is leaked —
            # the stale-holder recovery in _execute_check will detect and reset it.
            logger.debug(f"[SECURITY] Check worker finished for request {rid}")

    # ── Core execution (extracted from the ~400-line inline block) ────────
    def _try_builtin_tool_hint(self, ap: dict, rid: str, auto_apply: bool,
                               active_checks, checks_lock) -> bool:
        """Try the deterministic "prefer built-in tool" hint (BUG_0180 follow-up).

        A read-only shell command whose primary maps to a built-in tool
        (Get-Content→read_file, dir→list_dir, Select-String→grep, ...) is
        auto-approved WITHOUT an LLM review. This runs BEFORE the cache (it is
        fully deterministic and cache-independent) and acquires no prompt/
        execution lock, engine, agent, or slot — it returns before any of that,
        so there is nothing to unwind. Conservative: only fires when the command
        is structurally read-only; any doubt falls through to the LLM guard.

        Returns True if the request was handled (caller should return), False to
        fall through.
        """
        from agent_cascade.log import logger

        hint_tool = None
        if ap.get('tool_name') == 'shell_cmd':
            command = ap.get('tool_args', {}).get('command', '')
            hint_tool = _builtin_tool_hint(command)
            # BUG_0182: suppress the "prefer built-in tool" hint when the command
            # targets a path the built-in file tools cannot reach (outside the
            # allowed RO roots) - otherwise the hint is not actionable and the agent
            # is stuck (out-of-workspace catch-22). Conservative: only suppresses
            # when a concrete absolute path is outside every allowed root; no
            # absolute path (or all in-workspace) -> the hint still fires.
            if hint_tool is not None and _shell_cmd_targets_out_of_ro(
                    command, _get_session_extra_roots(self.agent_pool)):
                hint_tool = None
        if hint_tool is not None:
            hint_reason = (f"[SECURITY_HINT] prefer {hint_tool} for this read-only "
                           f"shell command; auto-approved deterministically (no LLM review)")
            logger.info(f"[SECURITY_HINT] prefer {hint_tool} for {rid} "
                        f"(command: {ap.get('tool_args', {}).get('command', '')[:80]!r})")
            loop = _get_ws_loop(self.agent_pool)
            try:
                self._handle_verdict(rid, auto_apply, True, False,
                                     hint_reason, hint_reason, loop)
            finally:
                # run_check() added this rid to active_checks; no full check ran,
                # so release it here even if _handle_verdict raised.
                with checks_lock:
                    active_checks.discard(rid)
            return True
        return False

    def _try_approval_cache(self, ap: dict, rid: str, auto_apply: bool,
                            active_checks, checks_lock) -> bool:
        """Try the approval cache fast path (BUG_0180 follow-up).

        Repeated identical tool calls collapse into one guard review: a
        within-TTL cached verdict is returned WITHOUT running the LLM guard.
        This path acquires no prompt/execution lock, engine, agent, or slot —
        it returns before any of that, so there is nothing to unwind. Only
        clear [YES]/[NO] verdicts are ever cached (ambiguous/timeout are not),
        so the guard stays authoritative for anything the cache does not know.

        Returns True if a cache hit handled the request (caller should return),
        False to fall through.
        """
        from agent_cascade.log import logger
        from agent_cascade.settings import (SECURITY_APPROVAL_CACHE_ENABLED,
                                            SECURITY_APPROVAL_CACHE_TTL_SECONDS)

        if SECURITY_APPROVAL_CACHE_ENABLED:
            sig = _security_approval_signature(ap)
            cached = _get_security_approval_cache(self.app_state).get(
                sig, SECURITY_APPROVAL_CACHE_TTL_SECONDS)
            if cached is not None:
                cached_yes, cached_reason = cached
                logger.info(f"[SECURITY_CACHE] hit sig={sig[:16]}… tool={ap.get('tool_name', 'unknown')} "
                            f"→ {'APPROVED' if cached_yes else 'DENIED'} (request {rid})")
                # Same verdict/reason shape a fresh check returns: _handle_verdict
                # auto-applies (approve/reject + approvals broadcast) in auto-apply
                # mode and sends the verdict to the UI for manual confirmation
                # otherwise. In manual mode the UI card's response body is the
                # cached justification (the raw LLM text is not reproduced).
                loop = _get_ws_loop(self.agent_pool)
                try:
                    self._handle_verdict(
                        rid, auto_apply,
                        cached_yes, not cached_yes,
                        cached_reason, cached_reason, loop)
                finally:
                    # run_check() added this rid to active_checks; no full check
                    # ran, so release it here even if _handle_verdict raised
                    # (mirrors the full path's finally → _cleanup guarantee).
                    with checks_lock:
                        active_checks.discard(rid)
                return True
        return False

    def _build_prompt_and_engine(self, ap: dict, rid: str, caller_agent: str,
                                 prompt_template: str,
                                 warning_seconds: float) -> tuple:
        """Build the guard prompt, create the engine, acquire and configure the
        Security agent, and arm the warning timer — all inside the prompt lock.

        Extracted verbatim from ``_execute_check``. The prompt build runs under
        ``sec_prompt_lock`` to prevent race conditions, and the engine is created
        inside the same lock to avoid lifecycle collisions.

        Returns the bundle ``(engine, sec_instance, sec_state_key, sec_was_reused,
        reuse_name, sec_warning_timer, sec_start_time)``.
        """
        from agent_cascade.constants import NON_LLM_KEYS
        from agent_cascade.execution_engine import ExecutionEngine
        from agent_cascade.log import logger
        from agent_cascade.settings import (SECURITY_AGENT_MAX_TURNS,
                                            SECURITY_REUSE_ENABLED,
                                            SECURITY_REUSE_APPROVAL_NAME)

        sec_prompt_lock = _get_security_check_lock(self.app_state)
        # Build prompt inside lock to prevent race conditions
        with sec_prompt_lock:
            workspace_info = f"Main workspace: {self.agent_pool.operation_manager.base_dir}\n"
            if self.agent_pool.operation_manager.extra_work_folders_ro:
                extra = [str(p) for p in self.agent_pool.operation_manager.extra_work_folders_ro]
                workspace_info += f"Additional RO folders: {', '.join(extra)}\n"
            if self.agent_pool.operation_manager.extra_work_folders_rw:
                extra = [str(p) for p in self.agent_pool.operation_manager.extra_work_folders_rw]
                workspace_info += f"Additional RW folders: {', '.join(extra)}\n"

            prompt = prompt_template.format(
                tool_name=ap.get('tool_name', 'unknown'),
                description=ap.get('description', ''),
                arguments=json.dumps(ap.get('tool_args', {})),
                os_info=f"{platform.system()} {platform.release()}",
                workspace_info=workspace_info,
            )

            # BUG_0429: surface the BUG_0425 dry-run preview to the guard — the same concrete
            # effect shown to the human approver — so a guard that does most of the approving
            # judges the real diff, not just the declared args. Naturally config-gated:
            # ap['preview'] is only non-empty when the preview-attach flag is ON, so with the
            # feature off nothing is appended and the prompt stays byte-identical.
            preview = (ap.get('preview') or '').strip()
            if preview:
                prompt += ('\n\n[CONCRETE EFFECT PREVIEW (dry-run; NOT yet committed)]\n'
                           + preview[:SECURITY_PREVIEW_MAX_CHARS]
                           + ('\n…(truncated)' if len(preview) > SECURITY_PREVIEW_MAX_CHARS else ''))

            # Create engine INSIDE the lock (prevents lifecycle collisions)
            engine = ExecutionEngine(self.agent_pool)

            # BUG_0029 Phase 3 (Security instance reuse): prefer a warm, fixed-name Security
            # instance so the LLM prompt prefix stays byte-identical across checks and hits
            # the server-side KV cache. The claim + eligibility predicate live in the engine;
            # on any miss (no warm instance / ineligible / claim held) we fall back to today's
            # untouched per-rid fresh-spawn path. sec_state_key tracks the ACTUAL instance
            # name so _handle_timeout/_cleanup target the right object (not a string guess).
            reuse_name = None if not SECURITY_REUSE_ENABLED else SECURITY_REUSE_APPROVAL_NAME
            # caller=caller_agent attributes this check to the true caller for logging/telemetry
            # and drives the yield/reacquire slot pattern below. (Security resolves its OWN
            # endpoint pool — no caller inheritance.) The fallback name is the legacy per-rid one,
            # byte-for-byte as before; sec_state_key tracks the ACTUAL instance name so
            # _handle_timeout/_cleanup target the right object (not a string guess).
            sec_instance, sec_was_reused, sec_instance_name = security_reuse.acquire_security_agent(
                engine=engine,
                agent_class='Security',
                reuse_name=reuse_name,
                fallback_name=f'Security_{rid}',  # e.g., 'Security_op_091f048b'
                task=prompt,
                caller=caller_agent,
                rid=rid,
            )
            sec_state_key = sec_instance_name

            # The warm-Security claim acquired above is held from here onward. Every step
            # below (max_turns set, config deepcopy/template lookup, warning-timer creation)
            # can raise. If it does, the tuple-unpack in _execute_check never runs, so the
            # caller's reuse_name stays None and its outer finally calls release_claim(None, rid)
            # — a no-op that leaks the claim and wedges Security reuse for the process lifetime
            # (see [[security-reuse-claim-leak-lesson]]). Release the claim we took here before
            # re-raising so the failure path performs exactly one release. The release is
            # best-effort (wrapped in try/except) so a release error never masks the original
            # build failure. On the success path, the return below hands reuse_name to the caller,
            # which releases it normally in its finally.
            try:
                if sec_was_reused:
                    # Q4 (plan §7.3): a log-line separator in the shared warm Security log file so
                    # each check's output is visually delimited across runs. Log-only — it does NOT
                    # insert anything into the conversation (the system prefix must stay byte-identical).
                    logger.info('[SECURITY_REUSE] --- new check rid=%s ---', rid)

                # Primary bound: turn budget (see top-of-file NOTE for the full design).
                sec_instance.max_turns = SECURITY_AGENT_MAX_TURNS

                # Configure with UI settings (defense-in-depth tool filtering).
                # disabled_tools is deliberately NOT derived from the UI per-agent map: the Security
                # guard uses the fixed settings.ADVISOR_AGENT_DISABLED_TOOLS set so a UI edit cannot
                # widen or narrow its capabilities; the UI set keeps governing user-/agent-called
                # sub-agents. All other LLM keys stay UI-derived as before.
                ui_cfg = copy.deepcopy(self.session.get('generate_cfg', {}))
                llm_safe_cfg = {k: v for k, v in ui_cfg.items() if k not in NON_LLM_KEYS}
                llm_safe_cfg['disabled_tools'] = sorted(settings.ADVISOR_AGENT_DISABLED_TOOLS)

                template = self.agent_pool.get_template('Security')
                if template and hasattr(template, 'llm'):
                    cfg = (template.llm.generate_cfg or {}).copy()
                    cfg.update(llm_safe_cfg)
                    sec_instance._generate_cfg_override = cfg
                else:
                    logger.warning(f"[SECURITY] Template missing for '{sec_state_key}'")
                    sec_instance._generate_cfg_override = {'disabled_tools': llm_safe_cfg['disabled_tools']}
                # Opt the instance out of the live UI per-agent union in the offered-schema gate
                # (engine/helpers._get_active_functions_from_template), so the guard is offered only
                # the fixed set above.
                sec_instance._exclusive_disabled_tools = True

                # BUG_0493: log Reused vs Created based on the actual outcome — the old
                # unconditional "Created" line read as "every check spawns a new instance"
                # even when the warm Security_guard was genuinely reused.
                if sec_was_reused:
                    logger.info(f"[SECURITY] Reused warm AgentInstance '{sec_state_key}' for request {rid}")
                else:
                    logger.info(f"[SECURITY] Created fresh AgentInstance '{sec_state_key}' for request {rid}")

                sec_start_time = time.monotonic()

                # Schedule warning timer (tracked for cleanup)
                def _sec_warning_injector():
                    try:
                        self.agent_pool.enqueue_message(
                            sec_state_key,
                            '[SYSTEM WARNING] Your analysis is taking longer than expected. '
                            'Please provide a verdict as soon as possible — the approval request may timeout soon.',
                        )
                    except Exception as e:
                        logger.debug(f"Security advisor warning injection failed (non-critical): {e}")

                sec_warning_timer = threading.Timer(warning_seconds, _sec_warning_injector)
                sec_warning_timer.daemon = True
                sec_warning_timer.start()
            except Exception:
                # Release the warm-Security claim acquired above so the caller's outer
                # release_claim(None, rid) does NOT leak it. Best-effort: swallow release
                # errors (debug-log only) so they can't mask the original build failure.
                if reuse_name:
                    try:
                        security_reuse.release_claim(reuse_name, rid)
                    except Exception as _rel_exc:
                        logger.debug(
                            f"[SECURITY] release_claim after build failure raised (ignored): {_rel_exc}"
                        )
                raise

        return (engine, sec_instance, sec_state_key, sec_was_reused, reuse_name,
                sec_warning_timer, sec_start_time)

    def _execute_check(
        self,
        ap: dict,
        sec_inst,
        rid: str,
        auto_apply: bool,
        instance_name: str,
        caller_agent: str,
        prompt_template: str,
        timeout_seconds: float,
        warning_seconds: float,
    ) -> None:
        """Run the full security check lifecycle.

        This is the meat of the handler — prompt building, engine creation,
        streaming execution loop, verdict parsing, auto-apply/reject, and cleanup.
        """
        from agent_cascade.api_integration import broadcast_stream_update
        from agent_cascade.log import logger

        sec_state_key = None
        sec_instance = None
        _sec_gen = None  # MUST be pre-bound: assigned inside the try below, but the finally
                         # closes it — if prompt build / ExecutionEngine raise first, an unbound
                         # local would raise UnboundLocalError and mask the real error.
        reuse_name = None  # MUST be pre-bound: assigned inside the try below, but the finally
                           # dereferences it (release_claim) — if prompt build / ExecutionEngine raise
                           # first, an unbound local would raise UnboundLocalError and mask the real error.
        sec_warning_timer = None  # Track for cleanup in finally block
        _yielded_slot = False  # True if we released the caller's slot → must reacquire in finally

        active_checks, checks_lock = _get_active_checks_state(self.app_state)

        # Only the cache flag is read directly here (the post-run cache PUT below);
        # the other constants moved into the extracted helpers alongside their code.
        from agent_cascade.settings import SECURITY_APPROVAL_CACHE_ENABLED

        if self._try_builtin_tool_hint(ap, rid, auto_apply, active_checks, checks_lock):
            return

        if self._try_approval_cache(ap, rid, auto_apply, active_checks, checks_lock):
            return

        try:
            engine, sec_instance, sec_state_key, sec_was_reused, reuse_name, sec_warning_timer, sec_start_time = \
                self._build_prompt_and_engine(ap, rid, caller_agent, prompt_template, warning_seconds)

            # Result-tracking flags. sec_timeout_reached is set True when the dead-man's
            # switch (sliding inactivity window, below) trips: the advisor went silent
            # past the window and we break out so _handle_result can auto-reject with the
            # real reason (_dm_reason). Normal completion is governed by the turn budget
            # (sec_instance.max_turns). sec_start_time comes from the engine build above.
            sec_timeout_reached = False
            sec_elapsed_at_timeout = None

            # ── Slot yield for Security advisor ────────────────────────────
            # Design: NO slot borrowing — every agent acquires its own slot. Release the
            # caller's slot so Security can acquire via the normal FIFO queue.
            caller_inst_sec = self.agent_pool.get_instance(caller_agent) if caller_agent else None

            # ── shell_cmd parallel-batch guard hints (plan kv-batch-guard-shellcmd §3.2.5) ──
            # The dispatch loop pre-scanned the turn's guard-needing shell_cmd calls and stamped
            # (kv_skip_save, kv_defer_restore) on THIS approval's PendingApproval record. Read them
            # back through the PRIVATE accessor — NOT list_pending_approvals(), which is the WebUI
            # payload and the advisor's usual `ap` view and must not carry these internal hints. The
            # hints are strict reducers: they can only SKIP a save or DEFER a restore the code would
            # otherwise do, never enable one — so the "State KV Save/Restore" OFF case stays a free
            # no-op (kv_save_effectively_enabled still gates both engine seams downstream).
            _om = getattr(self.agent_pool, 'operation_manager', None)
            _hints_fn = getattr(_om, '_get_approval_kv_batch_hints', None)
            # The real accessor always returns a (bool, bool) 2-tuple. The ONLY non-tuple case that
            # must degrade is an operation_manager that does not expose the accessor at all (a
            # hand-built fake pool object): callable() is then False and we keep today's full
            # save/restore. A MagicMock-backed operation_manager is NOT special-cased in production —
            # every such harness binds _get_approval_kv_batch_hints.return_value=(False, False)
            # (see tests/e2e_security_slot_deadlock.py, test_security_slot_leak_wiring.py,
            # test_security_instance_reuse.py, test_security_handler_deadlock_fixes.py), so the
            # accessor is never asked to launder a mock return value.
            if callable(_hints_fn):
                _kv_skip_save, _kv_defer_restore = _hints_fn(rid)
            else:
                _kv_skip_save = _kv_defer_restore = False
            _kv_skip_save = bool(_kv_skip_save)
            _kv_defer_restore = bool(_kv_defer_restore)
            _safe_kv = bool(getattr(caller_inst_sec, '_safe_mode_kv', False))
            # TRAP §4.4: safe mode owns its own save AND its post-command stable-label restore, so
            # it FORCES the save on (kv_skip_save suppressed) and forces defer OFF — its
            # skip_kv_restore CLEARS the pending label (slot_lifecycle.py:277-287), and defer vs
            # skip are OPPOSITE marker policies that must not be conflated (slot_lifecycle.py:200-211).
            _batch_skip_save = _kv_skip_save and not _safe_kv
            _save_fn = None if _batch_skip_save else engine.save_before_slot_yield
            # PLAN §3.2.5 binding formula: defer_kv_restore == kv_defer_restore and not
            # skip_kv_restore, where skip_kv_restore is SAFE MODE ONLY (the tool's _safe_mode_kv).
            # The pending _state_label this guard keeps alive belongs to the FIRST guard's save;
            # SKIPPING this guard's save (_batch_skip_save) is exactly what PRESERVES that label for
            # the last guard — it must NOT trigger a full mid-batch restore. The only condition that
            # may force defer off is safe mode, because safe mode's skip_kv_restore CLEARS the label
            # and it does its own stable-label restore after the command. (The old extra
            # `and not _batch_skip_save` was the CSSSSC defect: guard2 skipped its save but its
            # defer was forced off, so it did a full restore that consumed guard1's label, guard3's
            # restore then no-op'd, and the batch ended with the caller KV unrestored — strictly
            # WORSE than pre-fix.)
            _batch_defer = _kv_defer_restore and not _safe_kv

            # Fix 4 — Defensive fallback: ensure execution lock exists before using it.
            # DEADLOCK FIX #2: Use RLock instead of Semaphore(1).
            # Note: This is a SEPARATE lock from sec_prompt_lock (_get_security_check_lock).
            # sec_prompt_lock protects the prompt-building phase (short hold, released before execution).
            # security_execution_lock protects the execution loop (longer hold with its own timeout semantics).
            # Both are RLocks to handle nested security checks safely.
            exec_lock = _get_security_execution_lock(self.app_state)

            # DEADLOCK FIX #3: Acquire with timeout instead of blocking forever.
            # If a previous check crashed without releasing, we don't want to hang indefinitely.
            acquired = exec_lock.acquire(timeout=SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS)
            if not acquired:
                # LEAK RECOVERY: the lock timed out. Distinguish between:
                #   (a) a LIVE holder — another check is genuinely running; we must NOT
                #       steal its lock, so raise as before (caller cleans up + resubmits).
                #   (b) a DEAD holder — a previous daemon thread was killed before reaching
                #       release(), leaking the lock. Reset it so this check can proceed.
                #
                # Defensive: only a ResettableRLock exposes owner tracking. If a plain
                # RLock is present (e.g. injected by tests, or legacy state), we cannot
                # tell live from dead — treat it conservatively as LIVE and raise, which
                # preserves the original timeout behavior without risking a spurious reset.
                if isinstance(exec_lock, ResettableRLock) and not exec_lock.owner_is_alive:
                    logger.warning(f"[SECURITY] Execution lock held >{SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS}s "
                                   f"by a dead holder for request {rid}. A previous check was likely killed "
                                   f"without releasing the lock — force-resetting to recover.")
                    exec_lock.force_reset(reason=f"dead-holder leak detected on acquire timeout for request {rid}")
                    # Re-acquire on the fresh lock. Should succeed immediately since we
                    # just swapped in a brand-new RLock with no other live holders.
                    acquired = exec_lock.acquire(timeout=1.0)
                    if not acquired:
                        raise RuntimeError(f"[SECURITY] Failed to acquire security execution lock even after "
                                           f"reset for request {rid}. A live check is contending; manual restart "
                                           f"may be required.")
                else:
                    # Live holder (or untracked lock) — do not steal. Raise as before.
                    raise RuntimeError(f"[SECURITY] Failed to acquire security execution lock within "
                                       f"{SECURITY_LOCK_ACQUIRE_TIMEOUT_SECONDS}s for request {rid}. "
                                       f"A previous check is still running (live holder). "
                                       f"Manual restart may be required.")

            try:
                # Telemetry: track Security agent call latency (non-blocking)
                _call_start = time.perf_counter()

                # ── Slot yield: release caller's slot before Security agent runs ──
                # The Security agent acquires its OWN endpoint slot (no borrowing), so the
                # caller must free its permit first or the check deadlocks on the shared
                # sequential slot. Three distinct paths (see slot_yield_utils.yield_caller_slot):
                #   1. Normal yield      — caller holds a live _slot_release callback.
                #   2. Force-release     — callback was cleared but the pool still shows the
                #                          caller holding a permit (leaked/stale state).
                #   3. Skip              — nothing to yield (pool already free); log diagnostic.
                # If we released anything, _yielded_slot is set so the finally block re-acquires.
                _yielded_slot = yield_caller_slot(
                    self.agent_pool,
                    engine,
                    caller_inst_sec,
                    caller_agent,
                    log_prefix='SECURITY_SLOT_YIELD',
                    release_reason='before_security_check',
                    before_action='Security check',
                    save_fn=_save_fn,  # None => this (non-first) guard reuses the batch's earlier save
                )

                # ── Engine execution loop with streaming ───────────────────
                _last_sec_send = 0.0
                _sec_tick_num = 0
                _sec_last_resp_len = 0

                # ── Acquire-time diagnostic (Fix 6) ────────────────────────────
                # Log who currently holds the shared sequential slot right before the
                # Security agent tries to acquire it. Low-cost, non-blocking; makes a
                # future "Timed out ... Currently held by: X" timeout immediately
                # diagnosable from logs alone (the 2026-08-16 incident had no such log).
                if settings.DEBUG_SLOTS:
                    logger.debug(f"[SECURITY_SLOT_ACQUIRE] About to run Security agent; current pool holders: "
                                 f"{self._describe_pool_holders(caller_agent)}")

                # ── DEAD-MAN'S SWITCH state (BUG_0040; analogous to slot_queue.py but with
                #    fail-fast BEFORE reset and no hard cap — see ordering note below) ──
                # The one-shot first-yield timer is replaced by a sliding inactivity window.
                # Activity = a generator yield from engine.run() (each streaming tick). The
                # window is NOT started until the first yield arrives, so the slot-wait phase
                # (already bounded by the slot-queue dead-man's switch) does not trigger a
                # false timeout. NO hard cap: every case it would have covered is already
                # bounded by the engine watchdog, which runs inside the generator and stays
                # active even while this loop is blocked in next() (llm_call.py:583-603).
                # Plain locals, read/written only on this worker thread — NO lock is acquired
                # here (slot-queue lock-inversion trap; see
                # .agent_lessons/dead-mans-switch-timeout-is-activity-relative.md).
                _last_yield_ts = 0.0   # 0.0 = "no activity observed yet" (first-yield sentinel)
                _dm_reason = ''        # real reason for a window trip (threaded into _handle_timeout)

                _sec_gen = engine.run(sec_instance)
                for resp in _sec_gen:
                    if self.agent_pool.stopped:
                        break

                    now_mono = time.monotonic()

                    # ① FAIL FAST — inactivity window elapsed since the last yield.
                    #    Skipped on the first yield (_last_yield_ts == 0.0) so the baseline is
                    #    established, not tripped. Also tolerates endpoints that go silent during
                    #    long tool calls (300s threshold, not 180s).
                    if _last_yield_ts > 0.0 and (now_mono - _last_yield_ts) > SECURITY_CHECK_INACTIVITY_WINDOW_SECONDS:
                        sec_timeout_reached = True
                        sec_elapsed_at_timeout = now_mono - sec_start_time
                        _dm_reason = (f"security advisor produced no output for "
                                      f"{now_mono - _last_yield_ts:.0f}s (window="
                                      f"{SECURITY_CHECK_INACTIVITY_WINDOW_SECONDS:.0f}s, request {rid})")
                        logger.warning(f"[SECURITY] {_dm_reason}")
                        break

                    # ② RESET — a yield arrived ⇒ healthy ⇒ slide the window forward.
                    #    Must run AFTER ①: a yield has just arrived on every pass, so resetting
                    #    first would clear the gap on the same tick and make the window
                    #    un-tripable (deliberately different from the slot queue's
                    #    reset-before-fail-fast ordering, where activity is an external read).
                    _last_yield_ts = now_mono

                    now_sec = now_mono

                    # Unpack (turn_output, is_streaming_tick) from engine.run() yield
                    if isinstance(resp, tuple) and len(resp) == 2:
                        sec_turn_output, sec_is_streaming_tick = resp
                    else:
                        sec_turn_output, sec_is_streaming_tick = resp, False

                    # PROBE: capture the moment the engine yielded this tick (yield→enqueue timing).
                    _sec_t_yield = time.monotonic()

                    # WebSocket broadcast for Security agent (shared helper)
                    _last_sec_send, _sec_last_resp_len = broadcast_stream_update(
                        pool=self.agent_pool,
                        instance_name=sec_state_key,
                        turn_output=sec_turn_output,
                        is_streaming_tick=sec_is_streaming_tick,
                        tick_num=_sec_tick_num,
                        now_sec=now_sec,
                        last_send=_last_sec_send,
                        last_resp_len=_sec_last_resp_len,
                        yield_time=_sec_t_yield,  # PROBE: ignored when STREAM_BACKEND_DEBUG is False
                    )

                    _sec_tick_num += 1

                    # Update instance_state for UI visibility (thread-safe)
                    with self.agent_pool._execution._state_lock:
                        if sec_state_key in self.agent_pool.instance_state:
                            self.agent_pool.instance_state[sec_state_key]['message_count'] = len(
                                sec_instance.conversation)

                    # Early termination: [END] token signals the model considers its
                    # response complete. Break the collection loop so we don't burn
                    # turns on post-verdict tool calls (e.g. calculate(1)).
                    # Optional token — models that don't emit it run to max_turns as before.
                    if self._signals_completion(sec_turn_output, sec_is_streaming_tick):
                        logger.debug(f"[SECURITY] [END] token detected in turn {_sec_tick_num} — breaking collection loop (request {rid})")
                        break

            except Exception as e:
                logger.error(f"Security agent execution error: {e}")
                raise
            finally:
                # Deterministic cleanup on every exit path (break on timeout / pool stopped /
                # exception): best-effort close of the run() generator + explicit release of any
                # slot permit the abandoned generator left behind. When the generator is abandoned
                # while blocked in acquire(), the run() exit-finally that would normally release
                # the permit never runs, so _slot_release/_slot_key stay set and pin the shared
                # conc=0 pool forever. Centralized in security_reuse.release_permit_on_abandon
                # (idempotent; releases the permit only, does NOT force state=IDLE).
                security_reuse.release_permit_on_abandon(
                    _sec_gen, sec_instance, sec_state_key,
                    context='security timeout/abandon')

                # Telemetry: record Security agent instance call (non-blocking, always fires even on timeout/error)
                _call_latency_ms = (time.perf_counter() - _call_start) * 1000
                if (tel := engine._telemetry()) is not None:
                    try:
                        tel.record_agent_instance_call(
                            sec_state_key,
                            'Security',
                            caller_agent,
                            latency_ms=_call_latency_ms,
                        )
                    except Exception:
                        pass

                # No re-acquire needed — the next turn acquires its own slot naturally.
                # Release concurrency lock for Security checks
                exec_lock.release()

            # ── BUG_0155: re-acquire the caller's slot + restore its KV BEFORE the verdict ──
            # The caller is unblocked ONLY by approval.event.set() inside user_approve/user_reject,
            # which _handle_result (below) delivers. Doing the existing reacquire+restore HERE —
            # after the advisor's permit was released (inner finally) and BEFORE the verdict is
            # handed to the operation manager — makes the main agent's next LLM dispatch hit a warm
            # cache instead of re-prefilling the whole conversation (the measured 0 % cache miss).
            # The outer finally stays ONLY as the exception-path fallback (the execution loop re-raised
            # → this early call is skipped there).
            #
            # Safety on the AUTO path: the caller issues NO LLM request between save_before_slot_yield
            # and its resume — it is blocked in request_user_approval — so the saved snapshot IS its
            # current KV and re-applying it is not a rollback ([[bug-0101-media-gen-restore-prefix-cache-verified-fixed]]).
            # The MANUAL path (Auto-Ask off: ws_handlers user_approve / api_server approve route + the
            # inner-finally release) has a PRE-EXISTING user-click / timeout race window; this change
            # strictly NARROWS it (the restore now lands before the verdict card is sent) but does NOT
            # eliminate it.
            if _yielded_slot and caller_inst_sec:
                try:
                    if self._reacquire_caller_slot(engine, caller_inst_sec, caller_agent, defer_kv_restore=_batch_defer):
                        # Success (slot re-acquired; a stop/dismiss is also returned True so the finally
                        # does NOT retry after a user stop): clear the flag so the finally does not repeat
                        # it. A repeat is itself safe via the sticky-keep fast path in reacquire_for
                        # (already-holds-permit → returns True without acquiring); the flag keeps it to one
                        # attempt.
                        _yielded_slot = False
                    # A False return (could not re-acquire, e.g. no router at slot_lifecycle.py:442-443)
                    # leaves _yielded_slot set so the finally re-attempts; preserve_label_on_failure keeps
                    # the KV label pending too (see reacquire_after_slot_yield).
                except Exception as e:
                    # Any hard failure (TimeoutError from the acquire phase, or ANY exception
                    # reacquire_after_slot_yield re-raises) must NOT skip the verdict — _handle_result
                    # still runs. Leave _yielded_slot set so the finally re-attempts; preserve_label_on_failure
                    # keeps the KV label pending too (see reacquire_after_slot_yield). A transient early
                    # failure may be recovered by the finally (self-healing).
                    logger.warning(f"[SECURITY_SLOT_REACQUIRE] early restore deferred for '{caller_agent}': {e} — "
                                   f"the finally will re-attempt the slot AND the KV restore (label kept pending)")

            # ── Extract output and parse verdict ───────────────────────────
            from agent_cascade.compression.helpers import extract_instance_output
            parsing_response = extract_instance_output(sec_instance.conversation, sec_state_key)

            is_yes, is_no, justification = self._parse_verdict(parsing_response)

            # ── Populate the approval cache (BUG_0180 follow-up) ───────────
            # Cache ONLY clear verdicts from a check that COMPLETED normally
            # (a repeated denied command should not be re-reviewed either);
            # ambiguous results and dead-man's-switch timeouts are deliberately
            # NOT stored, so the guard re-reviews those.
            if (is_yes or is_no) and not sec_timeout_reached and SECURITY_APPROVAL_CACHE_ENABLED:
                # BUG_0719: for NO verdicts cache the widened reject body so a cached replay
                # does not re-truncate the caller-visible reason; YES keeps justification
                # verbatim (approval-side text stays single-line).
                cache_reason = justification
                if is_no:
                    cache_reason = _reason_body(parsing_response, justification) or justification
                _get_security_approval_cache(self.app_state).put(
                    _security_approval_signature(ap), is_yes, cache_reason)

            # ── Handle result: timeout / verdict / ambiguous ───────────────
            loop = _get_ws_loop(self.agent_pool)
            self._handle_result(
                rid,
                auto_apply,
                sec_state_key,
                parsing_response,
                is_yes,
                is_no,
                justification,
                sec_timeout_reached,
                sec_elapsed_at_timeout,
                timeout_seconds,
                loop,
                reason=_dm_reason,
            )

        except RuntimeError as e:
            # DEADLOCK FIX #2b: If execution lock acquire times out and raises RuntimeError,
            # we need to clean up active_checks before re-raising. The rid was added in run_check()
            # but _cleanup won't be called if we never created sec_state_key.
            logger.error(f"[SECURITY] Request {rid} failed: {e}")
            # Clean up active_checks entry even if sec_state_key was never created
            with checks_lock:
                active_checks.discard(rid)
            # NOTE (Security instance reuse): the claim is NOT released here. This handler and the
            # outer finally below are siblings under the SAME try (try@324 / except RuntimeError /
            # finally), so the finally runs even when we re-raise — it releases the claim there.
            raise

        finally:
            # ── Timer cleanup (CRITICAL — must always run) ──────────────────
            # sec_warning_timer is created inside the prompt-building lock but may leak if
            # an exception occurs before the execution lock's finally block. Cancel here to be safe.
            if sec_warning_timer is not None:
                try:
                    sec_warning_timer.cancel()
                except Exception:
                    pass  # Timer may have already fired

            # ── Slot reacquire (FALLBACK: exception route OR a failed early attempt) ─────────────
            # BUG_0155: on the normal path the early call site re-acquires + restores the caller's slot
            # BEFORE the verdict and clears _yielded_slot, so this finally is reached ONLY when the early
            # call did NOT succeed: either the execution loop re-raised (early call skipped) OR the early
            # call returned False (could not re-acquire, e.g. no router) and left the flag set. It is
            # therefore NOT dead code. Delegates to the same helper, so the raise position and the
            # _cleanup / release_claim ordering below are unchanged.
            if _yielded_slot and caller_inst_sec:
                self._reacquire_caller_slot(engine, caller_inst_sec, caller_agent, defer_kv_restore=_batch_defer)

            # ── Cleanup: always remove instance state and release tracking ──
            self._cleanup(sec_state_key, rid=rid)

            # BUG_0029 Phase 3 (Security instance reuse): release the claim so the next check can
            # take it. release_claim no-ops on a None/empty name AND on a mismatched rid, so this is
            # safe on every path. Three cases:
            #  - Success: _build_prompt_and_engine returned, so reuse_name holds the claim's name and
            #    this releases it normally (the only release for a completed check).
            #  - Build failure: the helper already released the claim in its own except before
            #    re-raising, so reuse_name here is still None and this call is a safe no-op — it does
            #    NOT double-release, and the claim is never leaked to wedge Security reuse.
            #  - Fresh-spawn fallback: reuse_name is None, so this no-ops (no warm claim was taken).
            security_reuse.release_claim(reuse_name, rid)

    def _reacquire_caller_slot(self, engine, caller_inst_sec, caller_agent, defer_kv_restore: bool = False) -> bool:
        """Re-acquire the caller's slot after a Security yield and restore its saved KV.

        BUG_0155: shared by the early call site in ``_execute_check`` (run BEFORE the approval
        verdict is delivered, so the main agent's next LLM dispatch hits a warm cache instead of
        re-prefilling) and by the outer ``finally`` (the exception-path fallback only). Delegates
        VERBATIM to ``engine.reacquire_after_slot_yield`` — same context tag; the state label is
        consumed from ``_state_label`` inside ``reacquire_after_slot_yield`` ('after_security_check' is a
        log/context tag, NOT the state label) — so the existing safety-gate chain (toggle / pending-label
        / slot-ownership / safe-mode skip) is reused unchanged and the restore never clobbers a warm
        cache ([[bug-0101-media-gen-restore-prefix-cache-verified-fixed]]). No new restore path, no residency
        probe. ``defer_kv_restore`` is threaded through for the shell_cmd parallel-batch case (a non-last
        guard re-acquires the slot but leaves the label pending for the last guard); it is NEVER passed
        together with ``skip_kv_restore`` — the caller forces defer off whenever safe mode is set.

        Returns:
            The bool from ``reacquire_after_slot_yield`` (True = slot re-acquired; False = could not
            re-acquire, e.g. no router at ``slot_lifecycle.py:442-443``). The early call site clears
            ``_yielded_slot`` ONLY on True; a False return leaves it set so the finally retries the SLOT.

        Raises / error handling:
            ``reacquire_after_slot_yield`` is called with ``tolerate_failure=False``, so a hard failure
            (e.g. a SlotQueueTimeout from the acquire phase, or any error at ``slot_lifecycle.py:231``)
            re-raises out of THIS helper. At the EARLY call site that raise is caught by a broad
            ``except Exception``: the verdict is still delivered and the finally MAY recover the slot on
            the next attempt — a TRANSIENT early failure is therefore SELF-HEALING (an improvement over
            the pre-BUG_0155 behavior). A hard failure is swallowed at the EARLY call site, but the
            finally re-attempt is unguarded — so the raise-out-of-``_execute_check`` is preserved via the
            finally on the early-failure route AND via the execution-loop route (which skips the early
            call). ``SlotCancelled`` (a stop/dismiss
            during the reacquire) is swallowed and returns True (do NOT retry the slot after a user stop):
            it must never propagate (D-6: it made a successful APPROVED check report "Security check failed").
        """
        from agent_cascade.log import logger
        # Local import: SlotCancelled lives in slot_queue and is not imported at module scope
        # here, so the except clause below would otherwise NameError.
        from agent_cascade.slot_queue import SlotCancelled

        if settings.DEBUG_SLOTS:
            logger.debug(f"[SECURITY_SLOT_REACQUIRE] Restoring slot for '{caller_agent}' after Security check")
        try:
            # Shared yield/reacquire helper: re-acquires via bounded FIFO AND restores the KV
            # saved by save_before_slot_yield (only when a label is pending and we actually hold
            # the slot). tolerate_failure=False makes a hard failure re-raise out of this helper; the
            # CALLER decides whether to swallow it (see Raises above). The bool return tells the early
            # call site whether the slot was actually re-acquired.
            #
            # Inside a shell_cmd ``safe`` window the tool unloads the model right before the
            # command and restores by the stable label afterwards, so restoring here would land
            # inside the command window and race that unload (the autoloader cold-reloads the model
            # mid-command). _safe_mode_kv is set before execute_shell_command and cleared only in
            # the tool's finally AFTER this approval returns, so it is still True here. Every other
            # caller (plain security check) keeps the default False.
            # defer_kv_restore is always False whenever skip_kv_restore is True here: the caller
            # computes it as `kv_defer_restore and not safe_kv` (PLAN §3.2.5), so safe mode (the
            # only thing that sets skip_kv_restore True) forces defer off. The two are opposite
            # marker policies — skip CLEARS the label, defer PRESERVES it (slot_lifecycle.py:200-211).
            return engine.reacquire_after_slot_yield(
                caller_inst_sec, caller_agent, 'after_security_check', tolerate_failure=False,
                skip_kv_restore=bool(getattr(caller_inst_sec, '_safe_mode_kv', False)),
                defer_kv_restore=defer_kv_restore,
                # preserve_label_on_failure: keeps the KV label pending on a genuine failure so the outer
                # finally's retry restores the KV too (see reacquire_after_slot_yield).
                preserve_label_on_failure=True)
        except SlotCancelled:
            # A stop/dismiss cancelled the reacquire. EXPECTED, not a failure. Do not let it
            # propagate — doing so made a successful APPROVED check report "Security check failed".
            # Return True so the finally does NOT retry the slot after a user-initiated stop.
            logger.info(f"[SECURITY_SLOT_REACQUIRE] Cancelled by stop for '{caller_agent}' — "
                        f"reacquire skipped, verdict handling continues")
            return True
        except TimeoutError:
            # Hard reacquire failure re-raises: the early call site swallows it (self-healing via the
            # finally); the execution-loop route lets it propagate out of _execute_check.
            raise

    # ── Slot diagnostics helper ────────────────────────────────────────────
    def _describe_pool_holders(self, caller_agent: str) -> str:
        """Thin wrapper delegating to the shared slot_yield_utils.describe_pool_holders."""
        return describe_pool_holders(self.agent_pool, caller_agent)

    # ── [END] terminal token detection ─────────────────────────────────────
    @staticmethod
    def _signals_completion(turn_output, is_streaming_tick: bool) -> bool:
        """True if this engine yield carries the optional [END] terminal token.

        Two guards keep this both effective and backward compatible:
          * Streaming yields are ignored. A streaming tick carries *uncommitted*
            partial text; breaking there abandons run() before Phase 4 (engine/core.py)
            commits the assistant message, so the verdict would never reach
            instance.conversation and the check would degrade to ambiguous/reject.
          * Only assistant content is scanned, and the verdict token and [END] must appear
            on the SAME line, as the prompt contract specifies ("append [END] on the same
            line"). Scanning every message for two independent substrings would let a
            tool-result containing a literal "[END]" (e.g. grep output that echoes the
            security prompt, or a JSONL log line from a previous check that already ends
            with "[END]") pair up with an unrelated "[YES]" and break the loop before
            the real verdict exists.

        Returns False for any yield without a same-line, assistant-authored verdict+[END]
        pair.
        """
        if is_streaming_tick:
            return False

        from agent_cascade.llm.schema import ASSISTANT
        from agent_cascade.utils.utils import msg_field

        # Join real message content (not repr): str() of a message list escapes newlines
        # as the two-character sequence "\n", which would defeat the same-line check below.
        # Only assistant text can carry the token — without the role filter, a tool result
        # echoing a prior "[YES] ... [END]" line (the advisor is pointed at the supervisor
        # log precisely so it can read past checks, and JSONL renders such a line as one
        # physical line) would trip the break before the model has decided.
        msgs = turn_output if isinstance(turn_output, (list, tuple)) else [turn_output]
        text = '\n'.join(c for m in msgs
                         if msg_field(m, 'role', '') == ASSISTANT
                         and isinstance(c := msg_field(m, 'content', ''), str))
        return re.search(r'(?m)^\[(YES|NO)\][^\n]*\[END\]', text, re.IGNORECASE) is not None

    # ── Verdict parsing (multiple fallback strategies) ────────────────────
    def _parse_verdict(self, text: str) -> tuple[bool, bool, str]:
        """Parse the security advisor response for [YES]/[NO] verdict.

        Uses multiple fallback strategies to handle various LLM output formats:
          1. Check last non-empty line for [YES]/[NO] prefix (primary)
          2. Fallback: single-word responses (YES/SAFE, NO/UNSAFE)
          3. Fallback: find the LAST occurrence of [YES]/[NO] in text

        Returns:
            (is_yes, is_no, justification) tuple.
        """
        from agent_cascade.log import logger
        from agent_cascade.utils.thinking_block import (_JUSTIFICATION_PREFIX_RE, _MARKDOWN_BOLD_RE,
                                                        _THINK_BLOCK_BRACKET_RE, _THINK_BLOCK_RE)

        # Clean thinking blocks before parsing
        clean_text = text
        try:
            if '<think' in clean_text.lower() or '<thought' in clean_text.lower():
                clean_text = _THINK_BLOCK_RE.sub('', clean_text)
            if '[think' in clean_text.lower() or '[thought' in clean_text.lower():
                clean_text = _THINK_BLOCK_BRACKET_RE.sub('', clean_text).strip()
        except Exception as e:
            logger.debug(f"Thinking block stripping failed (non-critical): {e}")

        # Strip optional [END] terminal token (case-insensitive, with optional surrounding whitespace).
        # The token signals the model considered its response complete; it carries no semantic
        # content and must not interfere with verdict extraction.
        # NOTE: the strip is global, so a model that writes "[END]" mid-justification has that
        # literal removed too. Accepted trade-off: the prompt only ever suggests it as a trailing
        # token on the verdict line, and models that never emit it are unaffected.
        clean_text = re.sub(r'\s*\[END\]\s*', ' ', clean_text, flags=re.IGNORECASE).strip()

        is_yes = False
        is_no = False
        justification = ''

        try:
            # ── Strategy 1: Check last non-empty line ─────────────────────
            lines = [l.strip() for l in clean_text.split('\n') if l.strip()]
            last_line = lines[-1] if lines else ''

            # Remove markdown bolding (e.g. **[YES]** → [YES])
            last_line_clean = _MARKDOWN_BOLD_RE.sub('', last_line).strip()
            last_line_upper = last_line_clean.upper()

            is_yes = last_line_upper.startswith('[YES]')
            is_no = last_line_upper.startswith('[NO]')

            if is_yes:
                justification = last_line_clean[5:].strip()
            elif is_no:
                justification = last_line_clean[4:].strip()

            # Strip "Reason:", "Justification:", etc.
            if is_yes or is_no:
                justification = _JUSTIFICATION_PREFIX_RE.sub('', justification).strip()

            # ── Fallback 1: Single-word responses ────────────────────────
            if not is_yes and not is_no and len(lines) == 1:
                if last_line_upper == 'YES' or last_line_upper == 'SAFE':
                    is_yes = True
                    justification = last_line
                elif last_line_upper == 'NO' or last_line_upper == 'UNSAFE':
                    is_no = True
                    justification = last_line

            # ── Fallback 2: Find LAST [YES]/[NO] in text ─────────────────
            if not is_yes and not is_no:
                upper_text = clean_text.upper()
                yes_pos = upper_text.rfind('[YES]')
                no_pos = upper_text.rfind('[NO]')
                if yes_pos > no_pos:
                    is_yes = True
                elif no_pos > yes_pos:
                    is_no = True

                if is_yes or is_no:
                    # line_upper drives the case-insensitive [YES]/[NO] match; line_orig
                    # preserves original casing so the reason isn't rendered in ALL CAPS.
                    for line in lines:
                        line_orig = _MARKDOWN_BOLD_RE.sub('', line).strip()
                        line_upper = line_orig.upper()
                        if (is_yes and '[YES]' in line_upper) or (is_no and '[NO]' in line_upper):
                            just_text = re.sub(r'\[YES\]', '', line_orig, count=1, flags=re.IGNORECASE)
                            just_text = re.sub(r'\[NO\]', '', just_text, count=1, flags=re.IGNORECASE).strip()
                            justification = _JUSTIFICATION_PREFIX_RE.sub('', just_text).strip()
                            break

        except Exception as e:
            logger.error(f"Error extracting security verdict: {e}")
            is_yes = False
            is_no = False
            justification = ''

        return is_yes, is_no, justification

    # ── Result handling (timeout / auto-apply / notify) ───────────────────
    def _handle_result(
        self,
        rid: str,
        auto_apply: bool,
        sec_state_key: str,
        parsing_response: str,
        is_yes: bool,
        is_no: bool,
        justification: str,
        timeout_reached: bool,
        elapsed_at_timeout: Optional[float],
        timeout_seconds: float,
        loop,
        reason: str = '',
    ) -> None:
        """Handle the security check result.

        Routes to the appropriate action based on verdict and mode:
          - Timeout → auto-reject + UI notification
          - YES/NO with auto_apply → approve/reject + broadcast approvals
          - YES/NO without auto_apply → send verdict for manual confirmation
          - Ambiguous in auto-apply mode → reject + notify

        ``reason`` carries the dead-man's-switch trip reason (BUG_0040) into
        ``_handle_timeout``; the default '' preserves the legacy message verbatim.
        """

        if timeout_reached:
            self._handle_timeout(rid, auto_apply, elapsed_at_timeout, timeout_seconds,
                                 sec_state_key, reason=reason)
        elif is_yes or is_no:
            self._handle_verdict(rid, auto_apply, is_yes, is_no, justification, parsing_response, loop)
        else:
            self._handle_ambiguous(rid, auto_apply, parsing_response, loop)

    def _broadcast_approvals(self, loop) -> None:
        """Broadcast the refreshed pending-approvals list to the UI (dedup helper).

        Byte-identical to the inline block it replaces in ``_handle_timeout`` and
        ``_handle_verdict``. Performs NO security decision: it only re-renders the
        read-only ``list_pending_approvals()`` payload. ``loop`` is the running WS
        event loop the caller already resolved and guarded with ``if loop:``.
        """
        asyncio.run_coroutine_threadsafe(
            self.send_queue.put({
                'type': 'approvals',
                'approvals': self.agent_pool.operation_manager.list_pending_approvals(),
            }),
            loop,
        )

    def _handle_timeout(self, rid: str, auto_apply: bool, elapsed: float, timeout_seconds: float,
                        sec_instance_name: Optional[str] = None, reason: str = '') -> None:
        """Handle security check timeout — reject and notify UI.

        ``reason`` (BUG_0040) is the dead-man's-switch trip reason, appended as a
        trailing clause to the rejection message (mirrors SlotQueueTimeout,
        slot_queue.py:102-107). The default '' keeps the shipped message verbatim.
        """
        from agent_cascade.log import logger

        logger.info(f"[SECURITY] Timeout after {elapsed:.0f}s for request {rid}. "
                    f"Auto-rejecting to prevent AFK rejection cascade.")

        # Halt the security advisor instance (best-effort). Use the ACTUAL instance name — with
        # reuse it is the fixed warm name, not a per-rid guess; fall back to the legacy pattern
        # only if the caller didn't supply one.
        target = sec_instance_name or f'Security_{rid}'
        if self.agent_pool:
            self.agent_pool.halt_instance(target)

        # Shipped transient/retry-first wording — preserve byte-for-byte. The real
        # dead-man's-switch reason is appended as a trailing clause (BUG_0040).
        reject_msg = ('SECURITY ADVISOR TIMEOUT: The security check did not reach a verdict within its time limit. '
                      'This is usually transient (the advisor was slow on this turn) and does NOT mean the request '
                      'is unsafe or that your justification was wrong. Simply RETRY the same request — it often '
                      'passes on the next attempt. If timeouts keep recurring, a clearer, more specific '
                      'justification can help the advisor decide faster.')
        if reason:
            reject_msg += f' — {reason}'
        self.agent_pool.operation_manager.user_reject(rid, reject_msg)

        # Notify UI about the timeout
        response_text = f"[TIMEOUT] Security check exceeded {timeout_seconds:.0f}s limit after {elapsed:.0f}s."
        if not auto_apply:
            response_text += ' This is usually transient — retry the same request.'

        loop = _get_ws_loop(self.agent_pool)
        if loop:
            asyncio.run_coroutine_threadsafe(
                self.send_queue.put({
                    'type': 'security_response',
                    'request_id': rid,
                    'response': response_text,
                    'verdict': 'TIMEOUT',
                }),
                loop,
            )

            # Broadcast updated approval list so stale card is removed from frontend
            self._broadcast_approvals(loop)

    def _handle_verdict(
        self,
        rid: str,
        auto_apply: bool,
        is_yes: bool,
        is_no: bool,
        justification: str,
        parsing_response: str,
        loop,
    ) -> None:
        """Handle a clear YES/NO verdict."""
        from agent_cascade.log import logger

        # Check if Auto-Ask is still enabled BEFORE auto-applying
        auto_ask_still_on = _get_auto_security_enabled(self.app_state)

        if auto_apply and auto_ask_still_on:
            if is_yes:
                logger.info(f"[SECURITY] Automatic Approval for {rid} with justification: {justification[:50]}...")
                self.agent_pool.operation_manager.user_approve(rid, reason=justification)
            else:
                logger.info(f"[SECURITY] Automatic Rejection for {rid} with reason: {justification[:50]}...")
                # BUG_0719: widen a multi-issue reason so the caller sees every line, not
                # just the header. Falls back to justification, then the generic literal
                # (a bare marker yields '' from _reason_body). Log line keeps [:50] (log-only).
                reject_msg = _reason_body(parsing_response, justification) \
                    or justification or 'The security advisor flagged this operation as unsafe.'
                self.agent_pool.operation_manager.user_reject(rid, reject_msg)

            # Broadcast updated approvals list to UI after auto-apply
            if loop:
                self._broadcast_approvals(loop)
        else:
            # Auto-Ask toggled off — send to UI for manual confirmation
            if loop:
                asyncio.run_coroutine_threadsafe(
                    self.send_queue.put({
                        'type': 'security_response',
                        'request_id': rid,
                        'response': parsing_response,
                        'verdict': 'YES' if is_yes else 'NO',
                        'reason': justification if is_no else '',
                    }),
                    loop,
                )

    def _handle_ambiguous(
        self,
        rid: str,
        auto_apply: bool,
        parsing_response: str,
        loop,
    ) -> None:
        """Handle ambiguous verdict (no clear [YES]/[NO] found)."""
        from agent_cascade.log import logger

        if auto_apply:
            # Strict enforcement: Invalid format = Automatic NO
            logger.info(f"[SECURITY] Automatic Rejection for {rid} (Ambiguous/Invalid Format)")
            reject_msg = (
                'The security advisor provided an ambiguous response '
                'without a clear [YES] or [NO] verdict. Please try a different method or provide a clearer justification.'
            )
            self.agent_pool.operation_manager.user_reject(rid, reject_msg)

            if loop:
                asyncio.run_coroutine_threadsafe(
                    self.send_queue.put({
                        'type': 'security_response',
                        'request_id': rid,
                        'response': parsing_response + '\n\n**[AUTO-REJECTED: Ambiguous Format]**',
                        'verdict': 'AMBIGUOUS',
                    }),
                    loop,
                )
        else:
            logger.info(f"[SECURITY] Ambiguous response for {rid} in manual mode. Waiting for user decision.")
            if loop:
                asyncio.run_coroutine_threadsafe(
                    self.send_queue.put({
                        'type': 'security_response',
                        'request_id': rid,
                        'response': parsing_response,
                        'verdict': 'AMBIGUOUS',
                    }),
                    loop,
                )

    # ── Cleanup ───────────────────────────────────────────────────────────
    def _cleanup(self, sec_state_key: Optional[str], rid: Optional[str] = None) -> None:
        """Clean up security advisor instance state."""
        from agent_cascade.log import logger

        if not sec_state_key:
            return

        # Mark instance as inactive in instance_state
        if sec_state_key in self.agent_pool.instance_state:
            with self.agent_pool._execution._state_lock:
                self.agent_pool.instance_state[sec_state_key]['active'] = False

        try:
            self.agent_pool.active_stack_remove(sec_state_key)
        except Exception as e:
            logger.debug(f"Active stack removal failed for {sec_state_key} (non-critical): {e}")

        # Release active check tracking. Use the explicit rid when supplied — with instance reuse
        # sec_state_key is a FIXED name, so string-surgery to recover the rid would be wrong.
        released_rid = rid if rid is not None else sec_state_key.replace('Security_', '', 1)
        active_checks, checks_lock = _get_active_checks_state(self.app_state)
        if released_rid:
            with checks_lock:
                active_checks.discard(released_rid)
            logger.debug(f"[SECURITY] Released active check for {released_rid}")
