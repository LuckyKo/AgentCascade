"""
MessageQueueMixin — per-agent message queues and the active execution stack. Moved verbatim from agent_pool.py (Phase 2).
"""

from __future__ import annotations

from agent_cascade.log import _AppLoggerProxy
from agent_cascade.steering_provenance import SENDER_KIND_AGENT
import time
from typing import List, Optional

logger = _AppLoggerProxy()

_mq_depth_last_warn: float = 0.0


class _DrainedMessages(list):
    """Drained message texts paired with aligned per-message enqueue metadata."""

    __slots__ = ('meta',)

    def __init__(self, items=(), meta=None):
        super().__init__(items)
        self.meta = list(meta) if meta is not None else [None] * len(self)


class MessageQueueMixin:

    @property
    def _state_lock(self):
        """Delegate to ParallelAgentManager's state lock.

        Required by code that references self.agent_pool._state_lock (e.g.,
        agent_invoker.py for thread-safe access).
        """
        return self._execution._state_lock

    @property
    def active_stack(self) -> List[tuple]:
        """Active execution stack — delegates to ParallelAgentManager (thread-safe read).

        Returns a list of (instance_name, nest_depth) tuples.
        Lock is held during copy to ensure a consistent snapshot even under concurrent mutation.
        Writes go through mutation methods which acquire _execution._state_lock.
        """
        with self._execution._state_lock:
            return list(self._execution.active_stack)  # defensive copy for thread safety

    # ── Active stack mutation methods (Fix #2) ────────────────────────────────
    # The active_stack property returns a defensive copy, so mutations must go
    # through these methods to actually modify the underlying stack.

    def active_stack_append(self, name: str, depth: int = 0):
        """Append an instance name with nesting depth to the active execution stack (thread-safe)."""
        with self._execution._state_lock:
            self._execution.active_stack.append((name, depth))

    def active_stack_remove(self, name: str):
        """Remove an instance name from the active execution stack (thread-safe)."""
        with self._execution._state_lock:
            for i, (n, _depth) in enumerate(self._execution.active_stack):
                if n == name:
                    self._execution.active_stack.pop(i)
                    break

    def active_stack_clear(self):
        """Clear the entire active execution stack (thread-safe)."""
        with self._execution._state_lock:
            self._execution.active_stack.clear()

    def active_stack_pop_at(self, index: int):
        """Pop an entry at a specific index from the active execution stack (thread-safe)."""
        with self._execution._state_lock:
            if 0 <= index < len(self._execution.active_stack):
                self._execution.active_stack.pop(index)

    def _warn_queue_depth(self, name: str, depth: int, sender: Optional[str] = None):
        """Rate-limited warning for high message queue depth."""
        if depth >= 5:
            now_mono = time.monotonic()
            global _mq_depth_last_warn
            if now_mono - _mq_depth_last_warn >= 10.0:
                suffix = f" (from '{sender}')" if sender else ''
                logger.warning(
                    f"[MESSAGE_QUEUE] Instance '{name}' message queue depth high: {depth} messages pending execution{suffix}"
                )
                _mq_depth_last_warn = now_mono

    def _message_meta_map(self):
        """Lazily-created map of per-instance message provenance metadata."""
        meta = getattr(self, '_message_queue_meta', None)
        if meta is None:
            meta = {}
            try:
                self._message_queue_meta = meta
            except Exception:
                pass
        return meta

    def _append_message_locked(self, instance_name: str, text, meta_item) -> int:
        q = self.message_queues.setdefault(instance_name, [])
        q.append(text)
        seq = getattr(self, '_message_enqueue_seq', 0) + 1
        self._message_enqueue_seq = seq
        if meta_item is not None:
            meta_item['enqueue_seq'] = seq
        meta_map = self._message_meta_map()
        metas = meta_map.setdefault(instance_name, [])
        target_len = len(q) - 1
        if len(metas) < target_len:
            metas.extend([None] * (target_len - len(metas)))
        elif len(metas) > target_len:
            del metas[target_len:]
        metas.append(meta_item)
        return len(q)

    def send_message(self, from_name: str, to_name: str, text: str):
        """Route a message to an agent."""
        meta_item = None
        if from_name:
            meta_item = {
                'sender': str(from_name),
                'sender_kind': SENDER_KIND_AGENT,
                'enqueued_at': time.monotonic(),
            }
        with self._queue_lock:
            depth = self._append_message_locked(to_name, text, meta_item)
            self._warn_queue_depth(to_name, depth, from_name)

    def enqueue_message(self, instance_name: str, text: str,
                        sender: Optional[str] = None,
                        sender_kind: Optional[str] = None):
        """Push a message into a specific agent's queue.

        When ``sender`` is supplied (external steering ingress: user messages,
        agent ``send_message`` / active-instance ``call_agent``, outbox replay),
        enqueue-time provenance is stored alongside the text so an enclosing
        ``call_agent`` run can report who externally instructed its child.
        Framework/async-result enqueues omit it and stay untagged.
        """
        meta_item = None
        if sender:
            meta_item = {
                'sender': str(sender),
                'sender_kind': sender_kind or 'user',
                'enqueued_at': time.monotonic(),
            }
        with self._queue_lock:
            depth = self._append_message_locked(instance_name, text, meta_item)
            self._warn_queue_depth(instance_name, depth)
            self._message_condition.notify_all()  # Wake any __wait callers
        self._mark_activity(instance_name)

    def drain_queue(self, instance_name: str) -> List[str]:
        """Drain all pending messages for an instance atomically.

        Batched drain operation for efficiency.

        This operation pops the entire queue at once, minimizing lock contention
        and ensuring no messages are missed between drain calls. Returns empty
        list if no messages queued. The returned list also carries aligned
        provenance metadata via its ``meta`` attribute.

        Args:
            instance_name: The agent instance to drain messages for.

        Returns:
            List of message texts (may be empty). Original queue is cleared.
        """
        # Atomic pop ensures thread-safe batched drain
        with self._queue_lock:
            items = self.message_queues.pop(instance_name, [])
            metas = self._message_meta_map().pop(instance_name, None)
            if not isinstance(metas, list):
                metas = []
            if len(metas) != len(items):
                metas = (metas + [None] * len(items))[:len(items)]
            return _DrainedMessages(items, metas)

    def begin_steering_capture(self, instance_name: str):
        """Start recording external steering injected into *instance_name*.

        Returns an opaque token to pass to ``end_steering_capture``. Messages
        enqueued before this call are ignored even if drained during the run
        (idle/pre-run queued messages are not mid-run steering).
        """
        with self._queue_lock:
            caps = getattr(self, '_steering_captures', None)
            if caps is None:
                caps = {}
                self._steering_captures = caps
            token = object()
            caps.setdefault(instance_name, []).append({
                'token': token,
                'started_at': time.monotonic(),
                'start_seq': getattr(self, '_message_enqueue_seq', 0),
                'events': [],
            })
            return token

    def end_steering_capture(self, instance_name: str, token) -> List[dict]:
        """Stop recording for *token* and return its captured steering events."""
        with self._queue_lock:
            caps = getattr(self, '_steering_captures', None)
            active = caps.get(instance_name) if isinstance(caps, dict) else None
            events = []
            if active:
                for i, cap in enumerate(active):
                    if cap.get('token') is token:
                        events = list(cap.get('events') or [])
                        active.pop(i)
                        break
                if not active:
                    caps.pop(instance_name, None)
            return events

    def _record_steering_meta_locked(self, instance_name: str, meta) -> None:
        if not meta or not meta.get('sender'):
            return
        caps = getattr(self, '_steering_captures', None)
        if not isinstance(caps, dict):
            return
        active = caps.get(instance_name)
        if not active:
            return
        seq = meta.get('enqueue_seq')
        enq = meta.get('enqueued_at')
        for cap in active:
            if seq is not None:
                if seq <= cap.get('start_seq', 0):
                    continue
            else:
                started = cap.get('started_at')
                if enq is not None and started is not None and enq < started:
                    continue
            cap.setdefault('events', []).append(dict(meta))

    def record_injected_steering(self, instance_name: str, items, metas=None) -> None:
        """Record provenance for a drained batch being injected into a running agent."""
        if metas is None:
            metas = getattr(items, 'meta', None)
        if not isinstance(metas, list) or not metas:
            return
        with self._queue_lock:
            for meta in metas:
                self._record_steering_meta_locked(instance_name, meta)

    def has_messages(self, instance_name: str) -> bool:
        """Check if there are pending messages for an instance."""
        with self._queue_lock:
            return bool(self.message_queues.get(instance_name))

    def get_queue_messages(self, instance_name: str) -> List[str]:
        """Get queued messages for an instance.

        Args:
            instance_name: The agent instance name to query.

        Returns:
            List of full message strings (empty if no queue).
        """
        with self._queue_lock:
            queue = list(self.message_queues.get(instance_name, []))
        return [str(msg) for msg in queue]

    def dismiss_queue_message(self, instance_name: str, message_index: int) -> bool:
        """Remove a specific message from the queue by index.

        Args:
            instance_name: The agent instance name.
            message_index: Index of the message to remove (0-based).
                          Use -1 to clear all queued messages.

        Returns:
            True if a message was removed, False otherwise.
        """
        with self._queue_lock:
            queue = self.message_queues.get(instance_name)
            if queue is None or len(queue) == 0:
                return False
            meta_map = self._message_meta_map()
            metas = meta_map.get(instance_name)

            if message_index == -1:
                # Clear all queued messages for this instance
                self.message_queues.pop(instance_name, None)
                meta_map.pop(instance_name, None)
                return True

            if 0 <= message_index < len(queue):
                queue.pop(message_index)
                if isinstance(metas, list) and message_index < len(metas):
                    metas.pop(message_index)
                if not queue:
                    self.message_queues.pop(instance_name, None)
                    meta_map.pop(instance_name, None)
                return True

        return False

    def wait_for_message(self, instance_name: str, timeout: float = 30.0, consume_predicate=None) -> Optional[str]:
        """Block until ANY message is available for this instance (or timeout/terminated), then
        decide whether to consume it based on the front-of-queue message.

        Wake-up contract (v2): wake on ANY queued message — user, system, other-tool shell,
        etc. On wake, inspect only the FRONT of the queue (`msgs[0]`):
          - `consume_predicate is None` → pop(0) and return it (unchanged default behavior).
          - else if `consume_predicate(msgs[0])` is True → pop(0) and return it (consumed).
          - else → **peek**: return `msgs[0]` WITHOUT popping, leaving the queue intact for the
            normal drain (`engine/core.py:2320`). The caller re-checks the predicate to tell
            "consumed" from "peeked".

        Used by the shell_cmd `__wait` tool: it wakes on any queued message, intercepts and
        returns its own tool_id's heartbeat/completion verbatim when that is at the front, and
        otherwise leaves the queue untouched so the normal drain delivers everything in sequence.

        Returns None if dismissed/terminated or if the timeout elapses with an EMPTY queue.

        Args:
            instance_name: The agent instance to wait for messages.
            timeout: Maximum seconds to wait. If None, wait indefinitely.
            consume_predicate: Optional callable applied to the FRONT message on wake. When set
                and it returns True, the front message is consumed (popped); when it returns
                False, the front message is returned by reference but left queued (peek).

        Returns:
            A single message string — either a consumed one or a peeked (still-queued) front
            message — or None if the timeout elapses with an empty queue / instance terminated.

            The returned value is the actual queued message object (no copy). On the peek path
            it remains in the queue: returning it does NOT alter the queue (only the consume
            path removes it). Strings are immutable, so holding this reference is safe.
        """
        with self._message_condition:
            deadline = None if timeout is None else time.time() + timeout

            while True:
                # Check termination before each wait iteration
                if self.is_instance_terminated(instance_name):
                    return None  # Dismissed — wake up and let caller handle it

                msgs = self.message_queues.get(instance_name)
                if msgs and len(msgs) > 0:
                    def _pop_front():
                        item = msgs.pop(0)
                        meta_map = self._message_meta_map()
                        metas = meta_map.get(instance_name)
                        meta = None
                        if isinstance(metas, list) and metas:
                            meta = metas.pop(0)
                        if meta is not None:
                            self._record_steering_meta_locked(instance_name, meta)
                        if not msgs:
                            meta_map.pop(instance_name, None)
                        return item

                    if consume_predicate is None:
                        # Take the first available message for this instance
                        return _pop_front()
                    # Consume-vs-peek on the FRONT message only. All under _message_condition
                    # (which holds _queue_lock). The peek path must NOT mutate the list.
                    front = msgs[0]
                    if consume_predicate(front):
                        return _pop_front()
                    return front  # not ours → leave queued; caller re-checks to decide

                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        # Clean up empty list if we created one
                        if instance_name in self.message_queues and not self.message_queues[instance_name]:
                            del self.message_queues[instance_name]
                            self._message_meta_map().pop(instance_name, None)
                        return None
                    self._message_condition.wait(timeout=min(remaining, 1.0))
                else:
                    # For indefinite waits, use a shorter timeout to allow periodic termination checks
                    self._message_condition.wait(timeout=2.0)

    def has_pending(self, instance_name: str) -> bool:
        """Check if there are pending async tool calls for an instance.

        Uses AsyncToolRegistry to track pending background tool entries,
        and AsyncShellTracker for background shell commands.

        Args:
            instance_name: The agent instance to check.

        Returns:
            True if the instance has pending async tools, False otherwise.
        """
        # Check async tool registry (call_agent background tools)
        if self._async_registry.has_pending(instance_name):
            return True
        # Also check async shell tasks (shell commands launched in async execution mode)
        if hasattr(self, '_async_shell_tracker') and self._async_shell_tracker:
            if self._async_shell_tracker.has_active_tasks(instance_name):
                return True
        # Also check background call_cli_agent runs (docker one-shot containers).
        if hasattr(self, '_cli_agent_tracker') and self._cli_agent_tracker:
            if self._cli_agent_tracker.has_active_tasks(instance_name):
                return True
        return False
