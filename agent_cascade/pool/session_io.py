"""
SessionIOMixin — session loading from logs and instance state save/restore.
"""

from __future__ import annotations

import datetime
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Optional, Tuple

from agent_cascade import settings
from agent_cascade.agent_identity import (get_display_name, is_birth_stamped,
                                          strip_birth_stamp)
from agent_cascade.llm.schema import CONTENT, ROLE, SYSTEM, USER, FUNCTION, Message
from agent_cascade.log import logger
from agent_cascade.prompts.dna import COMPRESSION_MARKER
from agent_cascade.settings import DEFAULT_WORKSPACE
from agent_cascade.shared_init import maybe_check_stale_tool_modules

from ..agent_instance import AgentInstance, is_quick_job_instance


def _rederive_discovered_mcp_tools(messages, unloaded_out: 'list | None' = None,
                                   unload_seq_out: 'list | None' = None) -> list:
    """Re-derive ``_discovered_mcp_tools`` and the currently-unloaded subset from a log.

    Two independent signals, applied in log order (last-writer-wins):

    1. DISCOVERY — the trailing JSON envelope ``tool_search`` emits. Strict filter:
       ``role==FUNCTION`` and ``name==TOOL_SEARCH_ENVELOPE_KEY``; walk content lines from the
       END to the first json-loadable line containing the envelope, read its ``DISCOVERED_KEY``
       list, add each name to first-seen order and mark it present. The strict filter is the
       discovery contract — never loosen it (arbitrary tool output must not false-match).

    2. UNLOAD — the post-consolidation unload marker. The consolidation hook
       (compression/core.py) queues it onto the
       NEXT tool result, so it lands inside that tool's FUNCTION content, NOT in a tool_search
       message. Scan every message's content lines for the exact ``MCP_TOOLS_UNLOADED_MARKER``
       prefix and parse the comma-separated names that follow it (after a per-unload ``#<n>:``
       discriminator), removing each from present. Within a message the marker is scanned BEFORE
       the discovery envelope: the marker is queued at compression, and a tool_search envelope that
       co-locates in that same tool result is produced after it, so the envelope (add) must win.
       Targeted to the unique marker prefix, so it needs no role/name filter.

    Returns first-seen order minus names still unloaded. When ``unloaded_out`` is a list, the
    remaining unloaded names are appended so the caller can seed ``instance._unloaded_mcp_tools``
    (keeping the offer path correct after reload). When ``unload_seq_out`` is a list, the number of
    unload markers seen is appended so the caller can seed ``instance._mcp_unload_seq`` — keeping
    the next emitted discriminator strictly greater than any already in the log (no dedup collision
    after a reload). Best-effort: if a marker notification never drained into a logged message,
    those names simply re-offer on reload — the safe direction. Any parse failure degrades to
    skipping the message (never raises into load).
    """
    from agent_cascade.tools.search_tools.tool_search import (
        TOOL_SEARCH_ENVELOPE_KEY, DISCOVERED_KEY,
    )
    from agent_cascade.compression.handler import MCP_TOOLS_UNLOADED_MARKER

    # ``tool_search``'s registered name == its envelope key by design (the envelope is keyed by
    # the tool's own name); imported rather than hardcoded so the two never drift.
    order: list = []      # first-seen discovery order (never reordered)
    present: set = set()  # names currently unlocked (not currently unloaded)
    seq_seen: int = 0     # count of unload markers in the log — seed for the instance unload counter
    for msg in messages:
        try:
            if not isinstance(msg, dict):
                continue
            content = msg.get('content')
            content_lines = content.splitlines() if isinstance(content, str) else []
            # (1) Unload marker FIRST — establishes WITHIN-message chronology. The handler queues a
            #     drained marker onto the NEXT tool result; when that tool result is itself a
            #     tool_search, the marker and that call's re-unlock discovery envelope co-locate in
            #     ONE message. The marker is queued at compression, the envelope is produced after it,
            #     so the envelope (later in time) must win: discard here, add in (2) below. Processing
            #     every marker line (no break) also lets several markers drained into one result all be
            #     honored in line order. Cross-message order stays log order (last-writer-wins).
            for line in content_lines:
                line = line.strip()
                if line.startswith(MCP_TOOLS_UNLOADED_MARKER):
                    seq_seen += 1
                    # Strip the per-unload discriminator ("#<n>: ") between the marker and the names
                    # so re-unloads of an identical set get unique lines (see handler unload hook).
                    payload = re.sub(r'^\s*(?:#\d+\s*)?:\s*', '', line[len(MCP_TOOLS_UNLOADED_MARKER):])
                    for raw in payload.split(','):
                        name = raw.strip()
                        if not name:
                            continue
                        if name not in order:
                            order.append(name)  # surface as unloaded even if no envelope preceded
                        present.discard(name)
            # (2) Discovery envelope AFTER the marker — strict role+name contract (see docstring).
            if msg.get(ROLE) == FUNCTION and msg.get('name') == TOOL_SEARCH_ENVELOPE_KEY:
                for line in reversed(content_lines):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict) and TOOL_SEARCH_ENVELOPE_KEY in parsed:
                        env = parsed[TOOL_SEARCH_ENVELOPE_KEY]
                        for name in (env.get(DISCOVERED_KEY) or []):
                            if name not in order:
                                order.append(name)  # first-seen position, never reordered
                            present.add(name)
                        break
        except Exception as e:  # defensive: a malformed history must never abort a load
            logger.debug(f'_rederive_discovered_mcp_tools: skipping message due to parse error: {e}')
    discovered = [n for n in order if n in present]
    if unloaded_out is not None:
        unloaded_out.extend(n for n in order if n not in present)
    if unload_seq_out is not None:
        # Seed the instance unload counter so the NEXT emitted marker discriminator strictly
        # exceeds every one already in the log (no dedup collision after reload).
        unload_seq_out.append(seq_seen)
    return discovered


class SessionIOMixin:
    def _resolve_log_path(self, log_input: str) -> Path:
        """Resolve a log path: if relative, prefix with workspace dir (or DEFAULT_WORKSPACE)."""
        p = Path(log_input)
        if not p.is_absolute():
            ws = self._logger.workspace_dir if self._logger.workspace_dir else Path(DEFAULT_WORKSPACE)
            p = ws / p
        return p

    def _resolve_manifest_input(self, log_input: str) -> str:
        """Resolve a session-file manifest path to the ``*.jsonl`` it references (BUG_0473 P3).

        When ``log_input`` points at a ``*.session.json`` manifest, return the ``*.jsonl`` it
        points at via ``active_log_path`` so the rest of ``load_session_from_log`` parses a
        JSONL exactly as always. Relative pointers resolve against the log dir (the manifest's
        own parent's parent). Returns ``log_input`` unchanged whenever nothing usable resolves, so
        the caller's existing parse/error handling applies — it never mints a false load.
        """
        p = self._resolve_log_path(log_input)
        if p.suffix != '.json' or not p.name.endswith('.session.json') or not p.is_file():
            return log_input
        try:
            from agent_cascade.session_file import load_session_file, resolve_active_log_path
            sf = load_session_file(p)
            if sf is None:
                return log_input
            # Single source of truth for base semantics (absolute / log_dir-relative / co-location).
            return resolve_active_log_path(sf, p.parent.parent) or log_input
        except Exception as e:  # never let manifest resolution abort a load
            logger.debug(f'[SESSION_FILE] manifest resolution failed for {log_input}: {e}')
            return log_input

    def missing_log_path_error(self, log_input: str) -> Optional[str]:
        """Return an actionable error when a path-like ``log_input`` cannot be read.

        ``None`` means the input is either not path-like (inline JSON/JSONL, decided by the
        normal parse path) or resolves to an existing file. Used by the import modal
        (BUG_0477) to reject a typo BEFORE the current stack is parked — parking first would
        record a spurious snapshot of the live session for a load that cannot succeed.
        """
        candidate = (log_input or '').strip()
        if not candidate:
            return None
        looks_like_path = ('/' in candidate or '\\' in candidate
                           or candidate.lower().endswith(('.jsonl', '.json', '.session.json')))
        if not looks_like_path:
            return None
        # A *.session.json manifest resolves to the *.jsonl it references; both are valid.
        resolved = self._resolve_manifest_input(candidate)
        path = self._resolve_log_path(resolved)
        if path.is_file():
            return None
        return f'Error: Log file not found: {path}'

    @staticmethod
    def _filter_dicts(items: list, source_tag: str) -> list:
        """Keep only dict items; log a debug message if any non-dict items were dropped."""
        filtered = [msg for msg in items if isinstance(msg, dict)]
        if len(filtered) != len(items):
            logger.debug(f"{source_tag}: filtered {len(items) - len(filtered)} non-dict items")
        return filtered

    def _save_instance_state(self, names: set) -> dict:
        """Save state for a set of instance names before bulk dismissal.

        Returns a dict with keys: state, terminated, children, summaries,
        halted, compression_halted, conversations.
        """
        saved = {
            'state': {n: self.instance_state.get(n) for n in names},
            'terminated': {n for n in names if n in self.terminated_instances},
            'children': {n: self.children.get(n) for n in names},
            'summaries': {n: self.instance_summaries.get(n) for n in names},
            'halted': {n for n in names if n in self._halted_instances},
            'compression_halted': {n for n in names if n in self._compression_halted},
            'conversations': {},
        }
        for n in names:
            inst = self.instances.get(n)
            if inst:
                saved['conversations'][n] = list(inst.conversation)
        return saved

    def _restore_instance_state(self, saved: dict) -> None:
        """Restore previously saved instance state after _clear_all_state_dicts()."""
        # Restore pool-level state dicts
        for n, s in saved['state'].items():
            if s is not None:
                self.instance_state[n] = s
        self.terminated_instances.update(saved['terminated'])
        for n, c in saved['children'].items():
            if c is not None:
                self.children[n] = c
        for n, s in saved['summaries'].items():
            if s is not None:
                self.instance_summaries[n] = s
        self._halted_instances.update(saved['halted'])
        self._compression_halted.update(saved['compression_halted'])

        # Restore conversations using proper API for cache invalidation
        for n, conv in saved['conversations'].items():
            inst = self.instances.get(n)
            if inst is not None:
                if hasattr(self, '_instance_conversations'):
                    self._instance_conversations[n] = conv
                else:
                    inst.rebuild_conversation(conv)

        # Sync per-instance _child_instances with restored pool.children (atomic snapshot under lock)
        with self._children_lock:
            child_lists = {k: list(v) for k, v in self.children.items()}
        for n in saved['conversations']:
            inst = self.instances.get(n)
            if inst is not None and n in child_lists:
                try:
                    with inst._state_lock:
                        inst._child_instances = child_lists[n]
                except Exception as e:
                    logger.debug(f"Syncing _child_instances for {n} failed during session load (non-critical): {e}")

    def _dismiss_all_instances(self, exclude: Optional[set] = None):
        """Dismiss ALL instances from the pool, including root orchestrator(s).

        Unlike clear_sub_agents() which preserves roots, this wipes everything clean.
        Used internally by load_session_from_log() to prevent duplicate root tabs when
        loading a non-orchestrator session (the loaded agent is created as a root too).

        Mirrors the bulk dismissal pattern used in clear_sub_agents() and reset(),
        dismissing every instance via dismiss_instance() followed by full state dict clearing.
          1. Suppress dismissal callbacks (prevents premature broadcasts)
          2. Dismiss every instance via dismiss_instance() (handles cascade + logger close)
          3. Clear per-instance state dicts (instance_state, terminated_instances, children,
             halted_instances, compression_halted, instance_conversations)
          4. Increment _instances_version to signal the change
          5. Restore dismissal callbacks

        Thread safety: Suppresses dismissal callbacks; safe to call from any thread.

        Does NOT reset async infrastructure or performance caches — those are left alone
        so that the loaded session can reuse existing executors and idle checkers.

        Args:
            exclude: Optional set of instance names to skip during dismissal.
                     Excluded instances have their state saved, cleared, and restored.
        """
        if exclude is None:
            exclude = set()

        # Suppress callbacks during bulk cleanup (same pattern as clear_sub_agents)
        _callbacks = self._on_dismissed_callbacks.copy()
        self._on_dismissed_callbacks = []

        try:
            # Save state of excluded instances BEFORE the dismissal loop
            if exclude:
                saved = self._save_instance_state(exclude)

            for name in list(self.instances.keys()):
                if name in exclude:
                    continue
                self.dismiss_instance(name)

            # Clean up per-instance state dicts to prevent stale entries.
            if exclude:
                self._clear_all_state_dicts()
                self._restore_instance_state(saved)
            else:
                self._clear_all_state_dicts()

            # Clear pending approvals to unblock threads waiting for user input.
            # Mirrors the pattern in reset() / stop_session().
            if self.operation_manager:
                try:
                    with self.operation_manager._lock:
                        for approval in self.operation_manager.pending.values():
                            if not approval.event.is_set():
                                approval.approved = False
                                approval.outcome_reason = 'All instances dismissed'
                                approval.event.set()
                        self.operation_manager.pending.clear()
                except Exception as e:
                    logger.warning(
                        f"clear_pending failed during _dismiss_all_instances (threads may hang): {e}"
                    )

            self._instances_version += 1
        finally:
            self._on_dismissed_callbacks = _callbacks

    def stop_session(self, release_slots: bool = True, *, dismiss_sub_agents: bool = True):
        """Minimal interrupt for "Stop" action — halts execution but preserves sessions.

        This method is used when the user clicks "Stop" to halt all streaming and put
        agents in IDLE state WITHOUT dismissing them (unlike reset() which dismisses
        sub-agents, setting them to TERMINATED).

        The key design principle: Stop is NON-DESTRUCTIVE. It should only interrupt
        execution — NOT clear conversations, summaries, or any user-visible session data.
        The user expects to be able to Resume exactly where they left off.

        Order of operations:
          1. Set _stopped_event (to halt threads)
          2. Cancel all queue tickets (FIFO scheduler cleanup) — must run BEFORE slot release so a woken waiter is cancelled, not granted the freed slot
          3. Release concurrency slots for all active instances (NEW — prevents stuck API slots)
          4. Clear cached message sets / message queues / async results
          5. Clear pending approvals (unblocks any threads waiting for user approval)
          6. Dismiss sub-agent instances (prevents stale context across sessions) — only when
             dismiss_sub_agents is True; the Stop path passes False to keep this NON-DESTRUCTIVE.

        Does NOT:
          - Clear conversations of root orchestrator (user expects to Resume from the same point)
          - Clear instance_summaries, terminated_instances, or any session data
          - Create a new logger session
          - Shutdown/recreate async infrastructure

        Args:
            release_slots: If True, immediately release concurrency slots for all instances.
                         This ensures API endpoints are freed even if execution threads
                         haven't noticed the stop signal yet. Default is True.
            dismiss_sub_agents: If True (default), Step 6 dismisses sub-agent instances so they
                         don't carry stale context into the next generation. Pass False on the
                         user-facing Stop path so idle sub-agents are PRESERVED (Stop is
                         generation-only). Default preserves every legacy caller's behavior.

        See reset() for full session reset that dismisses sub-agents and clears everything.
        """
        # Step 1: Set stopped event to signal threads to halt (use property setter for side effects)
        self.stopped = True

        # Also clear pause flag so agents don't hang in pause wait loops. Setting _paused
        # directly (not via resume()) would otherwise skip stream-cache invalidation, so
        # force it here to keep the frontend's is_halted/paused state fresh.
        self._paused.set()
        self._invalidate_stream_cache_on_pause_change()

        # ── Step 2: Cancel all queue tickets (FIFO scheduler cleanup) ─────────
        # Clean up any pending waiters to prevent blocked grants on resume.
        # MUST run before slot release: a woken FIFO waiter must be cancelled, not
        # granted the slot that is about to be freed (see stop-session race fix).
        if self.api_router:
            try:
                cancelled = self.api_router.scheduler.cancel_all()
                if cancelled > 0:
                    logger.info(f"[STOP_SESSION] Cancelled {cancelled} pending queue ticket(s)")
            except Exception as e:
                logger.debug(f"Queue cancellation during stop_session (non-critical): {e}")

        # ── Step 3: Release concurrency slots for all active instances ──────────────
        # This ensures API endpoints are freed immediately, even if execution threads
        # haven't noticed the stop signal yet. Prevents "stuck slot" issues where
        # agents transitioned to IDLE still hold their semaphores.
        # Uses instance._state_lock for thread safety against concurrent slot acquisition/release.
        released_count = 0
        held_count = 0
        if release_slots:
            try:
                from agent_cascade.slot_queue import release_slot_permit
                for inst_name, instance in list(self.instances.items()):
                    # Shared capture-nullify-release-log helper: atomic check-and-clear
                    # under _state_lock prevents double-release with execution threads.
                    # The drop-stop line is emitted only when a live permit was held;
                    # the waiter count is snapshotted from the pool when resolvable.
                    _stop_pool = None
                    try:
                        _sched = getattr(self, 'api_router', None) and self.api_router.scheduler
                        if _sched is not None:
                            _held_key = getattr(instance, '_slot_key', None)
                            _stop_pool = _sched._pools.get(_held_key) if _held_key else None
                    except Exception:
                        pass
                    if release_slot_permit(instance, inst_name, action='drop-stop',
                                           context='on stop_session', pool=_stop_pool):
                        released_count += 1
                    elif instance.state.name not in ('IDLE', 'TERMINATED'):
                        held_count += 1
            except Exception as e:
                logger.warning(f"slot_release failed during stop_session (non-critical): {e}")

        # ── Step 3.5: Best-effort generator process interrupt ─────────────────
        # There is no fast LLM cancellation below the process level in the available
        # llama-server builds, so unloading/terminating the active model's resident
        # process is the reliable way to halt generation during Stop. It may cause a
        # fresh JIT load on resume, but it never blocks the normal Stop path.
        try:
            _held_map = getattr(self.api_router, '_instance_held_endpoint', {}) if self.api_router else {}
            for inst_name, instance in list(self.instances.items()):
                if not getattr(instance, '_llm_call_active', False):
                    continue
                _held = _held_map.get(inst_name)
                if not _held:
                    continue
                _base, _model = (tuple(_held) + ('',))[:2]
                if not _base or not _model:
                    continue
                _url = f"{str(_base).rstrip('/')}/models/{urllib.parse.quote(str(_model), safe='')}/interrupt"
                try:
                    _req = urllib.request.Request(_url, data=b'{}', method='POST', headers={'Content-Type': 'application/json'})
                    with urllib.request.urlopen(_req, timeout=3.0) as _resp:
                        logger.debug(f"[STOP_SESSION] interrupt {inst_name} model={_model} status={_resp.getcode()}")
                except Exception as _e:
                    logger.debug(f"[STOP_SESSION] interrupt unavailable for {inst_name} model={_model}: {_e}")
        except Exception as e:
            logger.debug(f"generator_interrupt failed during stop_session (non-critical): {e}")

        # ── Step 4: Clear cached message sets, message queues, and async results ──
        # After stop, the cached working sets may be stale (from interrupted turns).
        # Clear them so the next turn rebuilds from current conversation state.
        # Also drain message queues and async results buffers to prevent stale data.
        cache_cleared = 0
        queue_cleared = 0
        async_cleared = 0
        try:
            for inst_name, instance in list(self.instances.items()):
                # Use compression lock for thread-safe cache clearing
                with instance._compression_lock:
                    if instance._cached_messages or instance._cached_llm_messages:
                        instance._cached_messages = []
                        instance._cached_llm_messages = []
                        instance._last_config_version = 0  # Force rebuild
                        cache_cleared += 1
                # Clear message queue for this instance
                with self._queue_lock:
                    if inst_name in self.message_queues:
                        try:
                            self.message_queues[inst_name].clear()
                            self._message_meta_map().pop(inst_name, None)
                            queue_cleared += 1
                        except Exception as e:
                            logger.debug(f"Queue clear failed for {inst_name}: {e}")
        except Exception as e:
            logger.debug(f"Cache clear during stop_session (non-critical): {e}")

        # ── Step 5: Clear pending approvals ────────────────────────────────────────
        # Prevent dangling threads waiting for user approval.
        approval_count = 0
        if self.operation_manager:
            try:
                with self.operation_manager._lock:
                    for approval in self.operation_manager.pending.values():
                        if not approval.event.is_set():
                            approval.approved = False
                            approval.outcome_reason = 'Session stopped'
                            approval.event.set()
                            approval_count += 1
                    self.operation_manager.pending.clear()
            except Exception as e:
                logger.warning(f"clear_pending failed during stop_session (threads may hang): {e}")

        # ── Step 6: Dismiss sub-agent instances ───────────────────────────────────
        # Stop session should clean up delegated workers (Security, coder, researcher, etc.)
        # so they don't carry stale conversation context into the next generation.
        # Root orchestrator(s) are preserved for potential resume.
        try:
            # Count sub-agents before dismissal for logging
            with self._pool_lock:
                sub_agent_count = sum(1 for inst in self.instances.values() if inst.parent_instance is not None)
            if sub_agent_count > 0 and dismiss_sub_agents:
                self.clear_sub_agents()
                logger.info(f"[STOP_SESSION] Dismissed {sub_agent_count} sub-agent instance(s)")
        except Exception as e:
            logger.warning(f"clear_sub_agents failed during stop_session (non-critical): {e}")

        # ── Instrumentation: Report stop state ──────────────────────────────────────
        with self._execution._state_lock:
            stack_len = len(self._execution.active_stack)
        slot_info = ''
        if self.api_router:
            sched = self.api_router.scheduler
            status = sched.get_status()
            totals = {k: v['active_count'] for k, v in status.items() if v['active_count'] > 0}
            if totals:
                slot_info = f" active_slots={totals}"

        logger.info(
            f"Stop session done: released={released_count} slots, "
            f"cache_cleared={cache_cleared}, "
            f"queue_cleared={queue_cleared}, "
            f"async_cleared={async_cleared}, "
            f"active_instances={len(self.instances)}, "
            f"active_stack={stack_len}{slot_info}, "
            f"approvals_cleared={approval_count}"
        )
        if held_count > 0:
            logger.warning(f"[STOP_SESSION] {held_count} instance(s) were active but held no slot — possible slot leak")
    @staticmethod
    def _extract_last_session(messages: List[dict]) -> List[dict]:
        """Extract only the messages from the last session in a merged log.

        When server restarts and loads the same orchestrator, multiple sessions'
        messages can accumulate in a single log file. Each session starts with
        a system message. This method finds all system messages and returns
        only messages from the last session (after the last system message).

        If zero or one system message exists, returns all messages unchanged.

        Args:
            messages: List of message dicts (may contain messages from multiple sessions)

        Returns:
            List of message dicts from the last session only
        """
        # Find indices of all system messages (ROLE/SYSTEM imported at module level)
        sys_indices = [i for i, msg in enumerate(messages)
                       if msg.get(ROLE) == SYSTEM]

        if len(sys_indices) <= 1:
            # Normal case: single session, return all messages
            return messages

        # Multiple sessions detected: keep only messages from the last session
        last_sys_idx = sys_indices[-1]
        logger.debug(f"Session boundary detected: {len(sys_indices)} system messages found, "
                     f"keeping only last session (discarding {last_sys_idx} messages before index {last_sys_idx})")
        return messages[last_sys_idx:]

    def _parse_json_input(self, log_input: str) -> Tuple[List[dict], dict]:
        """Parse log input as file path, multi-line JSONL, or single JSON block.

        Tries each strategy in order and returns the first successful parse.
        Filters to only dict items (BOOL_LEAK guard). Extracts metadata entries.

        Session boundary detection: If multiple system messages are found
        (indicating merged sessions from server restarts), only messages from
        the LAST session (after the last system message) are returned.

        Returns:
            Tuple of (messages_list, metadata_dict)
        """
        messages = []
        metadata = {}

        # Resolve potential file path
        potential_path = self._resolve_log_path(log_input)

        # --- Strategy 1: File path ---
        if potential_path.exists() and potential_path.is_file():
            try:
                with open(potential_path, 'r', encoding='utf-8') as f:
                    for line in f:
                        item = self._parse_json_line(line.strip())
                        messages.extend(item['messages'])
                        metadata.update(item['metadata'])
                # Session boundary detection: keep only last session's messages
                messages = self._extract_last_session(messages)
                return messages, metadata
            except Exception as e:
                logger.debug(f"Error reading log file '{potential_path.name}': {e}")

        # --- Strategy 2: Multi-line JSONL (one JSON object per line) ---
        lines = [l.strip() for l in log_input.split('\n') if l.strip()]
        parse_messages, parse_metadata = [], {}
        single_line = len(lines) == 1
        for line in lines:
            item = self._parse_json_line(line)
            parse_messages.extend(item['messages'])
            parse_metadata.update(item['metadata'])
        # Session boundary detection: keep only last session's messages
        parse_messages = self._extract_last_session(parse_messages)
        if parse_messages or parse_metadata:
            return parse_messages, parse_metadata

        # --- Strategy 3: Single JSON block (array or object) ---
        if not single_line:
            return [], {}  # Already tried line-by-line above; don't double-try
        try:
            item = json.loads(log_input)
            if isinstance(item, list):
                filtered = self._filter_dicts(item, '_parse_json_input')
                # Session boundary detection: keep only last session's messages
                return self._extract_last_session(filtered), {}
            elif isinstance(item, dict):
                if 'history' in item:
                    history = item['history']
                    if isinstance(history, list):
                        filtered = self._filter_dicts(history, '_parse_json_input')
                        meta = {}
                        if 'metadata' in item:
                            meta.update(item['metadata'])
                        # Session boundary detection: keep only last session's messages
                        return self._extract_last_session(filtered), meta
                    elif isinstance(history, dict):
                        return [history], {}
                else:
                    meta = {}
                    if 'metadata' in item:
                        meta.update(item['metadata'])
                    return [item], meta
        except json.JSONDecodeError:
            pass

        return [], {}

    @staticmethod
    def _parse_json_line(line: str) -> dict:
        """Parse a single JSON line and return {'messages': [...], 'metadata': {...}}.

        Handles plain dicts, metadata wrappers, and inline lists.
        Filters to only dict items (BOOL_LEAK guard).
        """
        result = {'messages': [], 'metadata': {}}
        if not line:
            return result
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            return result

        if isinstance(item, dict):
            if 'metadata' in item:
                # Metadata wrapper: extract the metadata payload and any messages
                if isinstance(item['metadata'], dict):
                    result['metadata'].update(item['metadata'])
                elif not item.get('event'):  # Skip event markers
                    result['messages'].append(item)
            elif 'event' in item:
                pass  # Skip COMPRESSION/ROLLBACK event markers
            else:
                result['messages'].append(item)
        elif isinstance(item, list):
            filtered = SessionIOMixin._filter_dicts(item, '_parse_json_line')
            result['messages'].extend(filtered)

        return result

    def load_session_from_log(
        self,
        log_input: str,
        target_instance: Optional[str] = None,
        clear_sub_agents_before_load: bool = True,
        caller_name: Optional[str] = None,
    ) -> str:
        """Load session history from a JSONL log file.

        Simplified flow: clear sub-agents → read JSONL → extract last session boundary
        → filter valid messages → delete old instance → create fresh one → set up logger.

        Returns a status message string.

        Args:
            log_input: Path to the JSONL log file (or JSON string).
            target_instance: Name for the instance (default: from metadata or 'RecoveredSession').
            clear_sub_agents_before_load: If True, dismiss stale sub-agents first.
            caller_name: Optional instance name to preserve during dismissal (prevents
                the caller from being dismissed, which would cause UI tab loss).
        """
        # BUG_0480 stale-daemon guard (throttled re-check): this is the moment a session
        # comes back to life and will use the code. If the daemon has been left alive
        # while tool-module files were edited on disk, warn here instead of only at boot.
        # Non-fatal; at most one mtime scan per STALE_RECHECK_INTERVAL (throttled).
        maybe_check_stale_tool_modules()

        # --- 1. Parse log early to determine target_instance name -------------
        log_input = log_input.strip()
        if not log_input:
            return 'Error: Empty log input.'

        # BUG_0473 P3: a session-file manifest (*.session.json) is loadable — resolve it to its
        # active *.jsonl before parsing. A non-manifest (or unresolvable) input is returned unchanged.
        log_input = self._resolve_manifest_input(log_input)

        messages, metadata = self._parse_json_input(log_input)
        if not messages:
            # A missing path is not "no messages" — surface a distinct, path-inclusive
            # error. Only reached when parsing yielded nothing, so a JSON/JSONL string that
            # parses (even with a '/' inside its content, e.g. a URL in a message body) is
            # consumed by _parse_json_input and never misrouted here.
            _p = self._resolve_log_path(log_input)
            if _p.is_file():
                # A real file that yielded no messages: say so explicitly — a user-typed
                # import path (BUG_0477) must not get the vague "no valid messages" text.
                return f'Error: Not a valid AC session log (no messages found): {_p}'
            if ('/' in log_input or '\\' in log_input
                    or log_input.lower().endswith(('.jsonl', '.json'))):
                return f'Error: Log file not found: {_p}'
            return 'Error: No valid messages found in log input.'

        # --- 2b. Determine instance name early for exclusion check ----------
        resolved_identity, restore_display_name = self._resolve_restore_identity(metadata, target_instance)
        instance_name = self._resolve_instance_name(resolved_identity)

        # --- 3. Dismiss ALL instances (sub-agents + roots) -------------------
        if clear_sub_agents_before_load:
            # Exclude caller only if it exists and isn't the target being loaded
            if caller_name is not None and caller_name != instance_name and caller_name in self.instances:
                self._dismiss_all_instances(exclude={caller_name})
            else:
                self._dismiss_all_instances()

        # --- 4. Filter to valid conversation messages (skip events/metadata) --
        cleaned = [
            msg for msg in messages
            if isinstance(msg, dict) and 'event' not in msg
               and ROLE in msg and CONTENT in msg
        ]
        if not cleaned:
            return 'Error: No valid conversation messages found.'

        # --- 4b. Determine agent class (instance_name already determined above) -
        agent_class = (metadata.get('agent_class') or 'Orchestrator').strip().lower()

        # --- 5. Build working set per design spec §5.2: [SYS][U0][COMP...][tail] -
        # Pure extraction lives in _build_working_set (shared with _reattach_instance_log).
        working_set, marker_summary = _build_working_set(cleaned)
        # Store latest summary in instance_summaries (for UI display) — caller-only side effect.
        if marker_summary is not None:
            self.instance_summaries[instance_name] = marker_summary

        # --- 6. Convert dicts -> Message objects (skip bad entries gracefully) -
        msg_objects = self._build_restored_messages(cleaned)

        # --- 7. Delete old instance, create a fresh one --------------------
        normalized_agent_class = agent_class.strip().lower()
        key = (instance_name, normalized_agent_class)

        # Remove stale logger so the new one doesn't conflict
        with self._logger._lock:
            if key in self._logger._loggers:
                try:
                    self._logger._loggers[key].close()
                except Exception as e:
                    logger.warning(f"Logger close during load (non-critical): {e}")
            self._logger._loggers.pop(key, None)

        # Swap instance under state lock to prevent races with concurrent callers
        # (lifecycle_manager.py and ws_handlers.py can call this at runtime). Both the
        # instance swap and the metadata self-heal run atomically under the lock; the
        # self-heal must precede any downstream consumer of the frozen system prompt.
        with self._execution._state_lock:
            new_inst = self._create_and_hydrate_restored_instance(
                instance_name=instance_name,
                agent_class=agent_class,
                msg_objects=msg_objects,
                restore_display_name=restore_display_name,
                cleaned=cleaned,
                metadata=metadata,
                restored_log_path=log_input,
            )
            self._self_heal_restored_metadata(new_inst, cleaned, instance_name)

        # Clear any orphaned terminated_instances membership for the (re)loaded root.
        # A prior termination can leave the NAME in pool.terminated_instances while the
        # freshly created instance object is clean (state=IDLE, is_terminated=False); the
        # terminated-check's "name-in-set" term then reports the root terminated, so its
        # turn loop short-circuits with no LLM call and the root stays stuck IDLE.
        # Discard AFTER _state_lock is released: _pool_lock must never be nested inside
        # _state_lock (lock-ordering invariant).
        with self._pool_lock:
            self.terminated_instances.discard(instance_name)

        # --- 8. Set up logger pointing to the log file ---------------------
        self._setup_logger_after_load(
            key=key,
            instance_name=instance_name,
            agent_class=agent_class,
            normalized_agent_class=normalized_agent_class,
            new_inst=new_inst,
            metadata=metadata,
            cleaned=cleaned,
        )

        # ── Skills System: inject the loaded instance's per-class always-load skills ──
        # On restart, only inject the class's always-load skills (default: self-augmentation,
        # the root skill) — never AUTO-match against the restored history.
        # Do NOT run AUTO matching against old conversation history — that would
        # match stale tasks from the previous session. AUTO matching is handled
        # by _create_and_run_agent when a new agent is spawned with a fresh task.
        try:
            from agent_cascade.execution_engine import _inject_self_augmentation_skill
            _inject_self_augmentation_skill(self, new_inst)
        except Exception as e:
            logger.warning(f"[SKILLS] Skill injection on load failed for {instance_name}: {e}")

        log_source = 'file' if Path(log_input).exists() else 'JSON input'

        # ── Session-loaded notification (in-tool result / _tool_warnings channel) ──
        # Tell the freshly-restored instance its context came from disk, so the next turn
        # knows to re-read key files/logs. Fires for user load (WS/API) and restart alike,
        # because every load path funnels through this method. Best-effort, never raises.
        try:
            from agent_cascade.operation_manager.path_security import _queue_tool_warning
            _queue_tool_warning(
                self, instance_name,
                f"[SESSION LOADED]: Session '{instance_name}' ({agent_class}) was restored from "
                f"{log_source} — {len(msg_objects)} conversation messages reloaded from disk. "
                f"Context was reloaded and all agents were dismissed; re-load them from their logs if you need them again.",
            )
        except Exception as e:
            logger.warning(f"[SESSION LOADED] notification failed for {instance_name} (non-critical): {e}")

        return f"Loaded {len(msg_objects)} messages for '{instance_name}' ({agent_class}) from {log_source}."

    def _resolve_restore_identity(
        self, metadata: dict, target_instance: Optional[str]
    ) -> Tuple[str, Optional[str]]:
        """Resolve (resolved_identity, restore_display_name) for a restored session.

        Under ENABLE_STACK_SWAP the persisted birth-stamped identity is authoritative:
        a display-name target for a stamped log must resolve back to the persisted
        stamp (legacy-only branch) and never mint a new one on restore. Returns the
        resolved identity plus the display name (None when stack-swap is off).
        """
        if settings.ENABLE_STACK_SWAP:
            persisted_identity = str(metadata.get('instance_name') or '').strip()
            if target_instance is not None:
                requested = str(target_instance).strip()
                if persisted_identity and requested != persisted_identity and \
                        strip_birth_stamp(requested).lower() == strip_birth_stamp(persisted_identity).lower():
                    # Legacy-only branch: a display-name target for a stamped log must
                    # resolve back to the persisted stamp — never mint a new one on
                    # restore. Clean identities never reach here because
                    # requested == persisted_identity.
                    resolved_identity = persisted_identity if is_birth_stamped(persisted_identity) else requested
                else:
                    resolved_identity = requested
            else:
                resolved_identity = persisted_identity or 'RecoveredSession'
            restore_display_name = str(metadata.get('display_name') or '').strip() or \
                strip_birth_stamp(resolved_identity)
        else:
            resolved_identity = (target_instance if target_instance is not None
                                 else metadata.get('instance_name') or 'RecoveredSession')
            restore_display_name = None
        return resolved_identity, restore_display_name

    def _build_restored_messages(self, cleaned: list) -> List[Message]:
        """Convert raw log dicts to Message objects, skipping malformed entries gracefully.

        Builds from ``cleaned`` (the RAW log, original order). The stacked
        [SYS][U0][markers][tail] working set is LLM-transient — slice_history_for_llm
        derives it on the fly. Persisting it into the conversation makes the log (raw)
        and the in-memory history (stacked) diverge, so the logger's resume-reconcile
        re-emits the tail markers as new ones on every restart (compounding duplicates).
        """
        msg_objects: List[Message] = []
        for msg_dict in cleaned:
            try:
                msg = Message(**msg_dict)
            except Exception as e:
                logger.warning(f"Skipping malformed message on load: {e}")
                continue
            # Backfill ts from the log's ISO 'timestamp' string so restored
            # messages carry a completion timestamp (never overwrite existing).
            self._backfill_ts_from_dict(msg, msg_dict)
            msg_objects.append(msg)
        return msg_objects

    def _create_and_hydrate_restored_instance(
        self,
        instance_name: str,
        agent_class: str,
        msg_objects: List[Message],
        restore_display_name: Optional[str],
        cleaned: list,
        metadata: dict,
        restored_log_path: Optional[str] = None,
    ) -> AgentInstance:
        """Pop any stale instance and install a fresh AgentInstance from the restored history.

        MUST be called while holding self._execution._state_lock: lifecycle_manager.py
        and ws_handlers.py can call this concurrently, so the pop + install must be
        atomic. Also carries the prior KV birth TS, arms deferred KV restore, re-derives
        the deferred-MCP discovery tail, and bumps _instances_version. Returns the new instance.
        """
        self.instances.pop(instance_name, None)

        now = time.monotonic()
        new_inst = AgentInstance(
            instance_name=instance_name,
            agent_class=agent_class,
            conversation=msg_objects,
            max_turns=None,
            parent_instance=None,
            display_name=restore_display_name,
            created_at=now,
            last_activity=now,
            compression_summary=None,
            latest_marker_index=-1,
        )
        # A top-level resumed main is the session root; quick-job personas (also parentless)
        # keep is_root=False so they remain reappable.
        new_inst.is_root = not is_quick_job_instance(instance_name)
        self.instances[instance_name] = new_inst
        _known = getattr(self, '_known_instance_names', None)
        if _known is not None:
            _known.add(instance_name)
        # Carry the per-session KV birth TS from the PRIOR snapshot envelope — the
        # envelope is the single home for kv_birth_ts (E1b); the JSONL is NOT. Without
        # this the instance keeps its freshly-minted __post_init__ stamp and saves under
        # a new key, so the prior session's <name>_<oldTS> KV can never be loaded (cold
        # start). Falls back to that fresh mint only when no prior envelope references
        # this log (genuinely brand-new). The JSONL filename TS is never read or written.
        try:
            from agent_cascade.snapshot import find_birth_ts_for_log
            _carried = find_birth_ts_for_log(self, (metadata or {}).get('current_log_path'))
            if _carried:
                new_inst.kv_birth_ts = _carried
        except Exception as e:  # KV-identity plumbing must never abort a load
            logger.debug(f'[KV_LABEL] carry kv_birth_ts from snapshot failed for {instance_name}: {e}')
        # Carry the per-instance prompt-cache key from the same envelope (BUG_0788) so a
        # restored session keeps its backend cache identity; absent -> fresh __post_init__ mint.
        try:
            from agent_cascade.snapshot import find_prompt_cache_key_for_log
            _carried_pck = find_prompt_cache_key_for_log(self, (metadata or {}).get('current_log_path'))
            if _carried_pck:
                new_inst.prompt_cache_key = _carried_pck
        except Exception as e:  # identity plumbing must never abort a load
            logger.debug(f'[PCK] carry prompt_cache_key from snapshot failed for {instance_name}: {e}')
        # A session-restored instance must carry _pool_ref,
        # or release_slot_permit's router recovery (_get_router_from_holder) returns None and
        # the single _last_released_endpoint write is skipped — leaving the global marker stale
        # so the next endpointless agent would be handed a foreign model. Mirrors create_instance()
        # and find_or_create_instance(), which set it on `self` (the AgentPool); done inside the
        # same state lock that installs the instance.
        new_inst._pool_ref = self
        # Arm deferred KV restore: the engine will issue state/load by stable
        # instance-name label on the first slot-held turn (turn_setup.py boot path).
        new_inst._boot_kv_restore_pending = True
        # Re-derive the deferred-MCP discovery tail from the FULL prior history (``cleaned``)
        # so a resumed instance offers the tools it had already unlocked, without needing to
        # re-search. Read from ``cleaned`` (the full loaded dict list), not the in-memory
        # working set. Set even when empty so the attribute is always a plain list.
        try:
            _unloaded: list = []
            _seq: list = []
            new_inst._discovered_mcp_tools = _rederive_discovered_mcp_tools(cleaned, _unloaded, _seq)
            new_inst._unloaded_mcp_tools = _unloaded  # names unloaded (and not re-unlocked) in the log
            new_inst._mcp_unload_seq = _seq[0] if _seq else 0  # next emitted marker #N stays unique
        except Exception as e:  # defensive: discovery restore must never abort a load
            logger.debug(f'[DISCOVERY] re-derive _discovered_mcp_tools failed for {instance_name}: {e}')
            new_inst._discovered_mcp_tools = []
            new_inst._unloaded_mcp_tools = []

        # Restore per-session work folders from the log's machine-readable metadata dict
        # (written at save time by logger.AgentInstanceLogger). Two planes, both needed:
        #   Display — stash on the instance so the display builder shows the SAVED folders,
        #             not the (possibly divergent) current global OM.
        #   Enforcement — swap the live operation_manager so path_security's allow-list +
        #             code-interpreter mounts (which read the live OM) grant the SAME set the
        #             prompt claims. A display-only restore would leave the restored agent
        #             told one folder set while being granted another.
        # This runs under self._execution._state_lock (caller contract), which is exactly
        # where mutating the single pool-wide OM singleton is safe. It is the single-active-
        # session enforcement path: with concurrent live sessions holding different folder
        # sets, this clobbers the global; per-instance folder views are the multi-session-safe
        # future enhancement, noted here rather than silently ignored.
        saved_ro = (metadata or {}).get('extra_work_folders_ro') or []
        saved_rw = (metadata or {}).get('extra_work_folders_rw') or []
        if saved_ro or saved_rw:
            new_inst._saved_work_folders = {'ro': saved_ro, 'rw': saved_rw}
            om = getattr(self, 'operation_manager', None)
            if om is not None:
                try:
                    om.set_extra_work_folders(saved_ro, saved_rw)
                except Exception as e:  # must never abort a load
                    logger.warning(f'[WORK FOLDERS] global OM swap on load failed for {instance_name}: {e}')
        # Restore a session's own per-agent-class endpoint fallback lists. Persisted by
        # logger.AgentInstanceLogger as a normalized {class: [endpoint_id]} snapshot at save
        # time. Unlike work folders there is NO display plane (endpoint lists never render into
        # the Session Metadata block) — this is a persist + enforcement fix. Two steps:
        #   Stash — keep the raw snapshot on the instance so callers / a future per-instance
        #           override can see what THIS session actually saved.
        #   Swap — single-session global: for each class, trim the saved list against the LIVE
        #           api_router.endpoints keys + USE_LAST_ENDPOINT (endpoint ids are uuid4s, so a
        #           recreated endpoint has a new id and any stale saved id must be dropped), then
        #           feed it through api_router.set_agent_priorities so the normal validation /
        #           _agent_types_with_priorities bookkeeping / cursor reset / _save run — never
        #           poke the dict directly. Opt-in gate: restore a class ONLY when its trimmed
        #           list EQUALS the current global for that class, i.e. the user did NOT change
        #           the fallback config since save. If they differ, the current global is newer —
        #           leave it untouched (prefer current, no clobber).
        # Like the folder swap above, this mutates the one global router under _state_lock, so
        # concurrent sessions holding a different snapshot would clobber each other; per-instance
        # overrides are the multi-session-safe future, noted here not hidden.
        saved_priorities = (metadata or {}).get('agent_priorities_snapshot')
        # BUG_0567 A.1: when a session-file manifest exists for THIS load, it is the
        # authoritative source for the per-class endpoint fallback map; the line-1 metadata
        # above becomes the legacy mirror, read only when no (or an empty) manifest carries
        # it. Mirrors _hydrate_metadata_from_session_file. A non-path input (a raw JSON
        # string fed to load_session_from_log) or any resolution failure falls through to
        # line-1, so the legacy no-manifest contract is untouched.
        if restored_log_path and Path(restored_log_path).is_file():
            try:
                from agent_cascade.session_file import resolve_session_file
                sf = resolve_session_file(restored_log_path)
                manifest_priorities = (
                    getattr(sf, 'agent_priorities_snapshot', None) if sf is not None else None)
                if isinstance(manifest_priorities, dict) and manifest_priorities:
                    saved_priorities = manifest_priorities
            except Exception as e:  # never let manifest hydrate break a load; keep line-1
                logger.debug(f'[ENDPOINT PRIORITIES] manifest hydrate failed, keeping line-1: {e}')
        # isinstance(dict) guard: fresh logs carry no key (None) and MagicMock test doubles
        # auto-create a truthy NON-dict attribute; both must fall through to a strict no-op.
        if isinstance(saved_priorities, dict) and saved_priorities:
            new_inst._saved_agent_priorities = dict(saved_priorities)  # stash plane
            api_router = getattr(self, 'api_router', None)
            if api_router is not None:
                # BUG_0567 A.4: mute endpoint-snapshot refresh for the duration of the
                # restore-time set_agent_priorities calls — these LOAD the config, they do
                # not change it, so they must never trigger a manifest write back into the
                # very file being hydrated. Depth counter so a nested refresh is also gated.
                prev_muted = getattr(self, '_endpoint_snapshot_muted', 0)
                self._endpoint_snapshot_muted = prev_muted + 1
                try:
                    from agent_cascade.api_router_pkg.router import USE_LAST_ENDPOINT
                    live_eps = getattr(api_router, 'endpoints', None)
                    live_ids = set(live_eps.keys()) if isinstance(live_eps, dict) else set()
                    to_restore = {}
                    for cls, ids in saved_priorities.items():
                        if not isinstance(ids, list):
                            continue
                        trimmed = [eid for eid in ids
                                   if eid in live_ids or eid == USE_LAST_ENDPOINT]
                        # Empty trimmed = every saved id is stale → leave global untouched
                        # (set_agent_priorities on an empty list would DELETE current config).
                        if trimmed and trimmed == api_router.get_agent_priorities(cls):
                            to_restore[cls] = trimmed
                    for cls, trimmed in to_restore.items():
                        api_router.set_agent_priorities(cls, trimmed)
                except Exception as e:  # must never abort a load
                    logger.warning(
                        f'[ENDPOINT PRIORITIES] snapshot restore on load failed for {instance_name}: {e}')
                finally:
                    self._endpoint_snapshot_muted = prev_muted
        # BUG_0568: re-stash a bespoke root's caller-authored base so the single builder
        # keeps it (instead of re-deriving from the template) on any later soul refresh.
        # isinstance(str) guard: fresh logs carry no key (None) and MagicMock doubles
        # auto-create a truthy NON-str attribute; both must fall through to a strict no-op.
        saved_bespoke = (metadata or {}).get('bespoke_base_override')
        if isinstance(saved_bespoke, str) and saved_bespoke:
            new_inst._bespoke_base_override = saved_bespoke
        self._instances_version += 1
        return new_inst

    def _self_heal_restored_metadata(self, new_inst: AgentInstance, cleaned: list, instance_name: str) -> None:
        """Re-inject the Session Metadata block on restore, then freeze the system prompt.

        Must be called immediately after _create_and_hydrate_restored_instance, still
        holding self._execution._state_lock. On RESTART the root agent is restored here,
        NOT via create_main_agent_instance — so the fresh-creation metadata injection never
        runs. Inject the Session Metadata block into the restored system message and sync it
        back into the DICT list ``cleaned`` (the rewrite_log_with_history call later persists
        from ``cleaned``, not from msg_objects), so a restart self-heals the block on disk.
        Idempotent: the helper is a no-op if '## Session Metadata' is already present, and
        _system_prompt_frozen defaults to False for a freshly built new_inst so it will
        NOT skip. ``sys_msg`` is the system message only when ``system_msg`` (cleaned[0]) is
        set, so isinstance(sys_msg, Message) alone is the correct guard.
        """
        try:
            from agent_cascade.lifecycle_manager import _inject_metadata_into_message
            sys_msg = new_inst.conversation[0]
            if isinstance(sys_msg, Message):
                _inject_metadata_into_message(sys_msg, self, new_inst)
                # rewrite_log_with_history writes from the dict list `cleaned`; sync the
                # injected content back so the block actually reaches the rewritten log file.
                # Invariant: `cleaned[0]` is the system dict whenever `sys_msg` (= conversation[0])
                # is a system Message — see working-set construction above.
                cleaned[0]['content'] = sys_msg.content
        except Exception as e:
            logger.warning(f"[METADATA] Session metadata injection on restore failed for {instance_name}: {e}")

        # Freeze the system prompt AFTER metadata self-heal so the
        # KV cache prefix is preserved. The prompt was already persisted in the
        # log; regenerating it (timestamps, log paths, resources) would change
        # the KV cache prefix and force a full re-prefill of the restored context.
        # Must come after the injection block above because _inject_metadata_into_message
        # early-returns when _system_prompt_frozen is True, which would skip the
        # restart self-heal.
        new_inst._system_prompt_frozen = True

    def _setup_logger_after_load(
        self,
        key: Tuple[str, str],
        instance_name: str,
        agent_class: str,
        normalized_agent_class: str,
        new_inst: AgentInstance,
        metadata: dict,
        cleaned: list,
    ) -> None:
        """Reattach an AgentInstanceLogger to the restored session (best-effort, never raises).

        Reuses the source log IN PLACE by default (BUG_0472 P1): the filename is the
        session's stable identity, so a restart of the same logical instance reuses the
        file and "load a session twice" never mints a new top-level *.jsonl. A copy is made
        ONLY on positive evidence of a cross-identity clone/import — the source's recorded
        instance_name is present AND differs (modulo birth-stamp) from the name loaded
        under. An empty/stale recorded name falls back to in-place reuse. The log retains
        the FULL conversation history (``cleaned``), never the LLM-transient working set.
        """
        try:
            from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger

            src = metadata.get('current_log_path')
            if src and Path(src).exists():
                # Reattach IN PLACE by default (BUG_0472 P1): the source log's filename is
                # the session's stable identity, so a restart of the same logical instance
                # reuses the file and "load a session twice" never mints a new top-level
                # *.jsonl (copying on every load was the root cause of the log multiplying).
                # Copy only on POSITIVE evidence of a cross-identity clone/import: the
                # source's recorded instance_name is present AND differs (modulo birth-stamp)
                # from the name we are loading under. An empty/stale recorded name (the
                # common restart case) means we cannot prove a clone, so we reuse in place.
                src_name = strip_birth_stamp(metadata.get('instance_name', '')).lower()
                cur_name = strip_birth_stamp(instance_name).lower()
                if src_name and src_name != cur_name:
                    new_log_path = AgentInstanceLogger.copy_session_file(
                        source_path=src,
                        log_dir=str(self._logger.log_dir),
                        agent_class=normalized_agent_class,
                        instance_name=instance_name,
                    )
                else:
                    new_log_path = src
            else:
                new_log_path = None

            # Update metadata for the new session context
            updated_metadata = dict(metadata) if metadata else {}
            updated_metadata['current_log_path'] = new_log_path or src
            if settings.ENABLE_STACK_SWAP:
                updated_metadata['display_name'] = get_display_name(new_inst)
            # Record the source filename only when a copy was made (clone/legacy import).
            if new_log_path and new_log_path != src:
                updated_metadata['original_log_path'] = str(Path(src or '').name)

            log_inst = AgentInstanceLogger(
                agent_class=agent_class,
                instance_name=instance_name,
                log_dir=str(self._logger.log_dir),
                base_metadata=updated_metadata if updated_metadata else None,
                log_path=new_log_path,
            )
            # Rewrite log with cleaned (full history), not working_set.
            # Design §5.2: "Agent memory and JSONL are NOT in full sync — the logs retain
            # the full conversation history at all times." Only in-memory gets [SYS][U0][COMP][tail].
            log_inst.rewrite_log_with_history(cleaned, caller='load_session_from_log')

            with self._logger._lock:
                self._logger._loggers[key] = log_inst
        except Exception as e:
            logger.warning(f"Logger setup after load (non-critical): {e}")

    @staticmethod
    def _backfill_ts_from_dict(msg: Message, msg_dict: dict) -> None:
        """Backfill ``msg.ts`` from the log dict's ISO 'timestamp' field.

        Log entries store a naive local-time ISO string (e.g. "2026-09-07T12:54:00.071151"),
        not the in-memory unix ``ts`` field. Parsing it with ``datetime.fromisoformat`` and
        calling ``.timestamp()`` interprets it in LOCAL time, matching how ``time.time()``
        stamps ts at commit time — so restored and live timestamps stay on the same clock.

        Non-fatal and idempotent: only sets ``msg.ts`` when it is currently None; a
        malformed/missing timestamp leaves ``msg.ts`` unchanged and never raises.
        """
        if msg.ts is not None:
            return
        ts_raw = msg_dict.get('timestamp')
        if not isinstance(ts_raw, str) or not ts_raw:
            return
        try:
            msg.ts = datetime.datetime.fromisoformat(ts_raw).timestamp()
        except (ValueError, TypeError, OSError):
            logger.debug(f"Could not backfill Message.ts from timestamp={ts_raw!r}")

    def _reattach_instance_log(self, instance: AgentInstance, log_ref: dict,
                               *, mcp_block: Optional[dict] = None,
                               snapshot_id: Optional[str] = None) -> int:
        """Re-attach an instance to its referenced log (append-tolerant restore).

        Unlike :meth:`load_session_from_log` this does NOT dismiss siblings or recreate
        the instance. It validates the snapshot's log reference (``validate_log_reference``),
        writes a provenance event marker, parses the log to rebuild the in-memory conversation,
        and reopens the logger in append mode. The referenced log is reopened IN PLACE (stable
        identity, no top-level *.jsonl growth per restore). The log is read to its live EOF, so
        a restore lands at the current message count, not the checkpoint's.

        Raises :class:`SnapshotIntegrityError` if the referenced log diverged from
        the snapshot's recorded offset/hash. Returns the message count restored.
        """
        # BUG_0480: snapshot/stack-swap restore is the OTHER session-revival site — it
        # creates fresh instances without going through load_session_from_log, so the
        # throttled re-check covers it here too. Non-fatal.
        maybe_check_stale_tool_modules()

        from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger
        from agent_cascade.snapshot import SnapshotIntegrityError, validate_log_reference

        reason = validate_log_reference(log_ref)
        if reason:
            raise SnapshotIntegrityError(f'{instance.instance_name}: {reason}')

        origin = log_ref['path']
        agent_class = getattr(instance, 'agent_class', '') or 'orchestrator'
        agent_class = agent_class.strip().lower()
        log_dir = str(self._logger.log_dir)

        # Reattach strategy (BUG_0473 P1, == BUG_0472 P1; unconditional since BUG_0476): reopen
        # the referenced log IN PLACE — the filename is its stable identity, so re-keying stays
        # sound and "restore a session twice" never multiplies top-level *.jsonl (copying on every
        # boot was the root cause of the log growing on each restart). This is safe because
        # validate_log_reference is append-tolerant (prefix hash is append-invariant, size >= offset
        # is accepted), so the appended provenance marker below and any later writes never invalidate
        # an existing snapshot reference.
        new_path = origin
        offset = int(log_ref['offset'])
        with open(new_path, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({
                'event': 'restored_from',
                'path': origin,
                'offset': offset,
                'snapshot_id': snapshot_id,
                'ts': time.time(),
            }) + '\n')

        messages, metadata = self._parse_json_input(str(new_path))
        cleaned = [
            msg for msg in messages
            if isinstance(msg, dict) and 'event' not in msg
               and ROLE in msg and CONTENT in msg
        ]
        # Rebuild the in-memory conversation from the RAW log (``cleaned``), NOT the
        # stacked [SYS][U0][markers][tail] working set. The stacked form is LLM-transient
        # (derived on the fly by slice_history_for_llm) and must never reach the
        # conversation/log: feeding it here made the log (raw, scattered markers) and the
        # conversation (stacked) diverge, so the logger's resume-reconcile re-emitted the
        # tail-region markers as new ones on every restore — compounding duplicates.
        msg_objects = []
        for msg_dict in cleaned:
            try:
                msg = Message(**msg_dict)
            except Exception as e:
                logger.warning(f'[FLEET_RESTORE] Skipping malformed message on re-attach: {e}')
                continue
            self._backfill_ts_from_dict(msg, msg_dict)
            msg_objects.append(msg)
        instance.rebuild_conversation(msg_objects)

        # Reopen the logger on the new materialised path (append mode).
        key = (instance.instance_name, agent_class)
        with self._logger._lock:
            stale = self._logger._loggers.pop(key, None)
            if stale is not None:
                try:
                    stale.close()
                except Exception as e:
                    logger.debug(f'[FLEET_RESTORE] closing stale logger for {instance.instance_name}: {e}')
            try:
                # Hydrate the reopened logger's metadata so the l2_spine manifest (and
                # caption/display_name) survive the restart. base_metadata=None (the old
                # behavior) dropped them, blanking the spine ToC after every restore. With
                # a manifest present, the manifest is the authoritative source
                # (BUG_0473 R6) and line-1 metadata is the per-field
                # fallback; no manifest → line-1 exactly as before. __init__ re-asserts
                # current_log_path to the new copy and carries the old path to original_log_path.
                base_metadata = self._hydrate_metadata_from_session_file(metadata, origin)
                self._logger._loggers[key] = AgentInstanceLogger(
                    agent_class, instance.instance_name, log_dir,
                    base_metadata=base_metadata, log_path=new_path)
                # The fresh logger starts with empty tracked history, but the conversation was
                # just rebuilt from the full (materialised) log. Reconcile them so FINAL_SYNC's
                # already_logged_count == len(conversation) and it stops re-logging the entire
                # conversation every turn (huge I/O op + unbounded JSONL growth). Warn-only so a
                # restore is never aborted by this.
                self._logger._loggers[key].sync_tracked_history(
                    msg_objects, caller='reattach_instance_log')
            except Exception as e:
                logger.warning(f'[FLEET_RESTORE] logger re-attach failed for {instance.instance_name}: {e}')

        if mcp_block:
            instance._discovered_mcp_tools = list(mcp_block.get('discovered_mcp_tools') or [])
            instance._unloaded_mcp_tools = list(mcp_block.get('unloaded_mcp_tools') or [])
            instance._mcp_unload_seq = int(mcp_block.get('mcp_unload_seq') or 0)

        return len(msg_objects)

    def refresh_session_endpoint_snapshot(self) -> int:
        """BUG_0567 A.2: write the live endpoint fallback map to every live ROOT manifest.

        ``api_router.agent_priorities`` is one global map; after a UI-driven reassignment the
        currently-live root sessions' session-file manifests must carry the new map so a
        reload sees it (the manifest is authoritative on restore — see the A.1 read site).
        Only live roots (in ``self.instances`` with no ``parent_instance``) are refreshed:
        parked stacks are absent from the pool and must keep whatever they saved, and
        subagent manifests never carry endpoint config. A manifest that does not yet exist
        is skipped (the lazy mint owns first creation), so this only ever updates state the
        pool already loaded. Best-effort and leaf-locked — the manifest lock is a LEAF, so
        the 4 handler call sites must (and do) invoke this WITHOUT holding the router lock.
        Never raises into a handler. Returns the number of manifests refreshed.
        """
        if getattr(self, '_endpoint_snapshot_muted', 0):
            return 0
        api_router = getattr(self, 'api_router', None)
        priorities = getattr(api_router, 'agent_priorities', None) if api_router is not None else None
        if not isinstance(priorities, dict):
            return 0
        snapshot_map = {k: list(v) for k, v in priorities.items()}
        now_iso = datetime.datetime.now().isoformat()
        try:
            from agent_cascade.session_file import (locked_session_rmw,
                                                    resolve_session_file,
                                                    session_files_dir_for_log_dir,
                                                    write_session_file)
            from agent_cascade.snapshot import _resolve_instance_log_path
            roots = [name for name, inst in getattr(self, 'instances', {}).items()
                     if inst is not None and not getattr(inst, 'parent_instance', None)]
        except Exception as e:  # setup must never raise into the handler
            logger.debug(f'[ENDPOINT PRIORITIES] refresh setup failed: {e}')
            return 0
        count = 0
        for name in roots:
            try:
                log_path = _resolve_instance_log_path(self, name)
                if not log_path:
                    continue  # no logger registered → nothing to refresh
                sessions_dir = session_files_dir_for_log_dir(Path(log_path).parent)

                def _rmw(_lp=log_path, _sd=sessions_dir):  # bind loop vars; snapshot_map/now_iso are stable
                    sf = resolve_session_file(_lp)
                    if sf is None:
                        return 0
                    sf.agent_priorities_snapshot = snapshot_map
                    sf.last_update = now_iso
                    write_session_file(sf, _sd)
                    return 1

                count += locked_session_rmw(sessions_dir, _rmw) or 0
            except Exception as e:  # best-effort: one failed root never aborts the refresh
                logger.debug(f'[ENDPOINT PRIORITIES] manifest refresh failed for {name}: {e}')
        return count

    def _hydrate_metadata_from_session_file(self, metadata, log_path):
        """Hydrate ``l2_spine`` / ``caption`` / ``display_name`` from the session-file manifest.

        BUG_0473 R6: when a manifest exists for ``log_path``'s
        session, the manifest is authoritative for these three fields and overlays the line-1
        ``metadata`` dict. Per-field fallback: a field empty/absent in the manifest keeps its
        line-1 value, so a manifest never blanks a field the legacy path would have filled. No
        manifest or any resolution failure returns ``metadata`` unchanged — the line-1
        hydrate stays as before. Rotation-aware: ``resolve_session_file`` maps the
        (possibly rotated) log to its manifest — a single disk read from a single base (the log's
        own parent, already instance-scoped); ``None`` when nothing references the log.
        """
        try:
            from agent_cascade.session_file import resolve_session_file
            sf = resolve_session_file(log_path)  # single base = Path(log_path).parent, one read
            if sf is None:
                return metadata
            base = dict(metadata) if metadata else {}
            if sf.display_name:
                base['display_name'] = sf.display_name
            if sf.caption:
                base['caption'] = sf.caption
            if sf.l2_spine:
                base['l2_spine'] = list(sf.l2_spine)
            return base
        except Exception as e:  # never let manifest hydration break a reattach; keep line-1
            logger.debug(f'[FLEET_RESTORE] session-file hydrate failed, keeping line-1: {e}')
            return metadata


# ── Pure working-set builder (shared: load_session_from_log + _reattach_instance_log) ──
# Extracted verbatim from load_session's step-5 block (behavior-preserving); the
# instance_summaries side effect STAYS in the caller. Single source of truth so the
# rehydration path and the manual load path can never build the set differently.


def _is_compression_marker(msg: dict) -> bool:
    content = msg.get(CONTENT, '')
    return (msg.get(ROLE) == USER and isinstance(content, str)
            and content.startswith(COMPRESSION_MARKER))


def _build_working_set(cleaned: List[dict]) -> Tuple[List[dict], Optional[str]]:
    """Reconstruct ``[SYS][U0][markers...][tail]`` from cleaned conversation dicts.

    Returns ``(working_set, marker_summary)``. ``marker_summary`` is the text between
    ``<context_summary>``/``</context_summary>`` of the LAST marker, or ``None`` if
    absent/malformed — the caller decides whether to store it. The last-marker index is
    used only internally to split the tail and is not returned.
    """
    markers = []
    last_marker_index = -1
    for i, msg in enumerate(cleaned):
        if _is_compression_marker(msg):
            markers.append(msg)
            last_marker_index = i

    marker_summary = None
    if markers:
        text = markers[-1].get(CONTENT, '')
        start_tag = '<context_summary>'
        end_tag = '</context_summary>'
        s = text.find(start_tag) + len(start_tag)
        e = text.find(end_tag, s)
        if s > len(start_tag) - 1 and e > s:
            marker_summary = text[s:e].strip()

    system_msg = cleaned[0] if cleaned and cleaned[0].get(ROLE) == SYSTEM else None
    first_user = next(
        (m for m in cleaned if m.get(ROLE) == USER and not _is_compression_marker(m)), None)

    if markers:
        # Tail = messages after the last marker; markers are stacked in full
        tail = cleaned[last_marker_index + 1:]
        working_set = (
            ([system_msg] if system_msg else [])
            + ([first_user] if first_user else [])
            + markers
            + tail
        )
    else:
        # No compression — full history is the working set
        working_set = cleaned

    return working_set, marker_summary
