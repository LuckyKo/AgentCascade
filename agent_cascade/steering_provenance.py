"""External-steering provenance helpers (BUG_0752).

When a user or another agent steers a running child agent, the child's result is
tagged with a ``<system-notification>`` block naming the external sender(s) and
pointing the parent at the child's log. Sender provenance is captured at ingress
(enqueue time) and recorded onto the enclosing ``call_agent`` run when the message
is actually injected into the child.

This module is a leaf: it has no imports from the pool/engine packages at import
time so ingress sites can import it without creating cycles.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from agent_cascade.prompts import dna

#: Sender kinds stored in per-message metadata.
SENDER_KIND_USER = 'user'
SENDER_KIND_AGENT = 'agent'


def enqueue_steering_message(pool, instance_name: str, text, *,
                             sender: str, sender_kind: str = SENDER_KIND_USER) -> None:
    """Enqueue *text* tagged with its external sender provenance.

    Falls back to the legacy two-argument ``enqueue_message`` for minimal test
    fakes that do not accept the optional metadata keyword arguments.
    """
    enqueue = getattr(pool, 'enqueue_message', None)
    if not callable(enqueue):
        return
    try:
        enqueue(instance_name, text, sender=sender, sender_kind=sender_kind)
    except TypeError:
        enqueue(instance_name, text)


def begin_child_steering_capture(pool, instance_name: str):
    """Start collecting steering events for a child run; returns an opaque token."""
    begin = getattr(pool, 'begin_steering_capture', None) if pool is not None else None
    if not callable(begin):
        return None
    try:
        return begin(instance_name)
    except Exception:
        return None


def end_child_steering_capture(pool, instance_name: str, token) -> List[Dict[str, Any]]:
    """Stop collecting and return the captured events (always a list)."""
    if pool is None or token is None:
        return []
    end = getattr(pool, 'end_steering_capture', None)
    if not callable(end):
        return []
    try:
        events = end(instance_name, token)
    except Exception:
        return []
    return events if isinstance(events, list) else []


def record_injected_steering(pool, instance_name: str, drained) -> None:
    """Record provenance carried by a drained queue batch being injected."""
    if pool is None:
        return
    metas = getattr(drained, 'meta', None)
    if not isinstance(metas, list) or not any(metas):
        return
    recorder = getattr(pool, 'record_injected_steering', None)
    if not callable(recorder):
        return
    try:
        recorder(instance_name, drained, metas)
    except Exception:
        pass


def unique_steering_senders(events: Optional[Iterable[Any]]) -> List[str]:
    """Deduplicated, order-preserving display labels for steering senders."""
    labels: List[str] = []
    seen = set()
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        sender = ev.get('sender')
        if not sender:
            continue
        sender = str(sender)
        kind = ev.get('sender_kind') or SENDER_KIND_USER
        key = (kind, sender)
        if key in seen:
            continue
        seen.add(key)
        if kind == SENDER_KIND_AGENT:
            labels.append(f"agent '{sender}'")
        else:
            labels.append(sender)
    return labels


def format_steering_notice(instance_name: str, events: Optional[Iterable[Any]],
                           log_path: Optional[str] = None,
                           log_exact: bool = False) -> str:
    """Build the fenced ``<system-notification>`` steering notice, or ''."""
    labels = unique_steering_senders(events)
    if not labels:
        return ''
    if log_path and log_exact:
        pointer = dna.steering_log_pointer_exact.format(log_path=log_path)
    elif log_path:
        pointer = dna.steering_log_pointer_hint.format(log_path=log_path)
    else:
        pointer = dna.steering_log_pointer_missing.format(instance_name=instance_name)
    text = dna.steering_notification_text.format(
        instance_name=instance_name,
        senders=', '.join(labels),
        log_pointer=pointer,
    )
    from agent_cascade.compression.handler import CompressionHandler
    return CompressionHandler._wrap_system_note(text)


def format_steering_failure_summary(events: Optional[Iterable[Any]]) -> str:
    """One-line sender summary for failure payloads ('' when no steering)."""
    labels = unique_steering_senders(events)
    if not labels:
        return ''
    return dna.steering_failure_summary.format(senders=', '.join(labels))
