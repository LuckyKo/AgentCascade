"""Freeze-the-stack re-drive driver.

When a stack is parked mid-turn, the capture side records WHY each interrupted
member must be re-driven (``resume_needed``), at which boundary
(``mid_turn_boundary``: ``awaiting_llm`` / ``open_tool_call`` / ``security_await``),
and what its open tool calls are. Restore lands those members SLEEPING and skips
them in both normalization passes; this module is the SOLE wake source: after
activation it re-enters each member's turn at its captured boundary and unwinds
the chain bottom-up so every open ``call_agent`` lands exactly once.

Edges are derived from the OPEN-CALL GRAPH — the parent's conversation, scanned
for an unanswered ``call_agent`` whose arguments name the child (function_id
pairing) — never from stack membership, persisted edges, or stale markers.

Threading: activation is synchronous and the headless kick is a blocking full
turn, so the driver never runs inline on the caller's thread; :func:`
spawn_resume_driver` hands the work to a daemon thread. Each member is consumed
exactly once (``_park_resume_driven``), mirroring the ``_pending_tool_call``
consume in :func:`agent_cascade.job_driver.resume_restored_chain`.
"""

from __future__ import annotations

import json
import threading
import time
from typing import List

from agent_cascade.agent_instance import AgentState
from agent_cascade.log import _AppLoggerProxy

logger = _AppLoggerProxy()

#: Driver threads spawned so far (pruned on completion). :func:`wait_for_drivers`
#: is the test seam that lets a synchronous caller observe the hand-off settle.
_DRIVER_THREADS: List[threading.Thread] = []
_DRIVER_LOCK = threading.Lock()


def spawn_resume_driver(pool, envelope, *, ui_cfg=None) -> threading.Thread:
    """Hand the frozen chain's re-drive to a background daemon thread.

    Returns the already-started thread so a caller CAN join it (the
    :func:`wait_for_drivers` test seam does); production callers ignore the
    return — fire-and-forget, a driver failure is logged, never raised into
    the activation caller.
    """
    thread = threading.Thread(
        target=_run_driver, args=(pool, envelope, ui_cfg),
        name=f'park-resume-{getattr(envelope, 'stack_id', '?')}', daemon=True)
    with _DRIVER_LOCK:
        _DRIVER_THREADS[:] = [t for t in _DRIVER_THREADS if t.is_alive()]
        _DRIVER_THREADS.append(thread)
    thread.start()
    return thread


def _run_driver(pool, envelope, ui_cfg) -> None:
    try:
        resume_parked_chain(pool, envelope, ui_cfg=ui_cfg)
    except Exception:  # noqa: BLE001 — a driver failure must not surface into activation
        logger.exception('[PARK_RESUME] resume driver failed for stack %s',
                         getattr(envelope, 'stack_id', '?'))


def wait_for_drivers(timeout: float = 30.0) -> bool:
    """Join every spawned driver thread; True when all settled within ``timeout``.

    Test seam for the synchronous hand-off: callers that assert on post-drive
    state wait here instead of racing the background thread.
    """
    with _DRIVER_LOCK:
        threads = list(_DRIVER_THREADS)
    deadline = time.monotonic() + timeout
    settled = True
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            settled = False
    with _DRIVER_LOCK:
        _DRIVER_THREADS[:] = [t for t in _DRIVER_THREADS if t.is_alive()]
    return settled


def resume_parked_chain(pool, envelope, *, ui_cfg=None) -> None:
    """Re-drive every frozen member of ``envelope`` bottom-up (deepest first).

    Consume-once: a member already marked ``_park_resume_driven`` (or terminated,
    or absent from the pool) is skipped, so a second activation of the same
    envelope can never double-fire a kick.
    """
    members = []
    for name, snap in envelope.instances.items():
        if getattr(snap, 'resume_needed', False) is not True:
            continue
        inst = pool.instances.get(name)
        if inst is None or inst.is_terminated:
            continue
        if getattr(inst, '_park_resume_driven', None) is True:
            continue
        members.append((getattr(inst, '_nest_depth', 0), name))
    members.sort(key=lambda item: item[0], reverse=True)
    if not members:
        return
    if getattr(pool, 'stopped', False):
        logger.warning('[PARK_RESUME] pool stopped — %d resume member(s) left frozen: %s',
                       len(members), [name for _, name in members])
        return
    logger.info('[PARK_RESUME] re-driving %d frozen member(s) bottom-up: %s',
                len(members), [name for _, name in members])
    for _depth, name in members:
        _drive_member(pool, name, ui_cfg=ui_cfg)


def _drive_member(pool, name: str, *, ui_cfg=None) -> None:
    """One member: boundary re-entry, single wake transition, kick, delivery."""
    from agent_cascade.job_driver import _deliver_leaf_answer_to_parent, _redispatch_pending_tool

    inst = pool.instances.get(name)
    if inst is None or inst.is_terminated:
        return
    boundary = getattr(inst, '_park_resume_boundary', None)

    # Boundary re-entry BEFORE the wake: re-dispatch re-runs the captured call
    # through its tool implementation, and a security-gated tool then blocks as a
    # FRESH caller awaiting a FRESH verdict (the server-side approval loop drives
    # it). SCOPING DECISION (BUILD #4): the captured rid is deliberately NOT wired
    # in here as a dedup key — verdict dedup is the conversation function_id scan
    # inside _redispatch_pending_tool (the process-lifetime `attempted` set does
    # not survive a park), so the rid stays observability-only, matching the field
    # docstring in snapshot.py.
    if boundary in ('open_tool_call', 'security_await'):
        calls = list(getattr(inst, '_park_open_tool_calls', None) or [])
        pending = getattr(inst, '_pending_tool_call', None)
        if not calls and pending:
            calls = [pending]
        for call in calls:
            if call and call.get('name') and call.get('function_id'):
                _redispatch_pending_tool(pool, inst, call)
        inst._pending_tool_call = None  # consume-once, mirrors resume_restored_chain

    # Single wake transition (SLEEPING -> IDLE) immediately before engine re-entry
    # (_run_preflight raises on a non-IDLE entry), paired with the consume-once
    # driven mark so this member is never re-driven. MIRRORS the wake in
    # job_driver.resume_restored_chain (the WS-wired path's single-leaf wake) —
    # keep the two in sync; see the cross-reference comment there.
    with inst._state_lock:
        if inst.state is not AgentState.IDLE:
            inst.state = AgentState.IDLE
        inst._park_resume_driven = True

    # The headless kick is a blocking full turn; lazy import so the runner seam
    # stays monkeypatchable at call time. A failed kick must not wedge the member
    # RUNNING with no live thread — restore IDLE (the dispatchable state). The
    # driven mark above already fired, so this is CONSUME-ONCE even on failure:
    # this driver will not retry the kick; a later user turn (or a fresh
    # park/restore cycle) re-drives the member from IDLE.
    from agent_cascade.api_integration_pkg.runner import execute_agent_turn
    try:
        list(execute_agent_turn(pool, name, None, ui_cfg))
    except Exception:
        logger.exception('[PARK_RESUME] re-drive kick failed for %s — restoring IDLE', name)
        with inst._state_lock:
            if inst.state is not AgentState.IDLE:
                inst.state = AgentState.IDLE
        return

    # Delivery up the open-call graph: the member's real answer closes the parent's
    # still-open call_agent and the existing cascade kicks/unwinds each ancestor.
    # A cascade-kicked ancestor can never also be a resume member here: park's
    # sweep exempts blocked parents from suspend/force-halt (no freeze marker),
    # and a parent mid-call_agent dispatch never reaches a turn boundary, so the
    # two sets are disjoint in every park-minted topology — no double-fire.
    # ACCEPTED LIMITATION (BUILD #3, sibling multi-member topology): delivery
    # closes the parent's open TRAILING call_agent only. If two frozen children
    # share one parent, the first answer closes one edge and kicks the parent —
    # its tail moves on — so the SECOND child's answer can strand (no open
    # trailing call_agent left to close). Park mints a single suspended leaf per
    # chain, so this is a residual for force-halt-minted sibling sets, not a
    # regression; tracked as a follow-up.
    edges = _chain_edges(pool, name)
    if edges:
        _deliver_leaf_answer_to_parent(pool, name, edges, ui_cfg)
    else:
        logger.info('[PARK_RESUME] %s re-driven; no open call_agent edge above it — '
                    'turn completed in place', name)


def _chain_edges(pool, name: str) -> list:
    """The member's ancestor delivery edges, child-first, from the open-call graph.

    Each edge ``{'parent': P, 'child': C}`` is included only when P's restored
    conversation still carries an unanswered ``call_agent`` whose arguments name C
    (function_id pairing). Walking up while edges resolve gives the full chain, so
    :func:`agent_cascade.job_driver._deliver_leaf_answer_to_parent` can recurse and
    every open call_agent lands exactly once.
    """
    from agent_cascade.snapshot import _find_open_tool_calls

    edges = []
    current = name
    seen = {current}
    while True:
        inst = pool.instances.get(current)
        parent_name = getattr(inst, 'parent_instance', None) if inst is not None else None
        if not parent_name or parent_name in seen or parent_name not in pool.instances:
            break
        parent = pool.instances[parent_name]
        opens = _find_open_tool_calls(parent, include_call_agent=True)
        if not any(c.get('name') == 'call_agent' and _call_agent_targets(c, current)
                   for c in opens):
            break
        edges.append({'parent': parent_name, 'child': current})
        seen.add(parent_name)
        current = parent_name
    return edges


def _call_agent_targets(call: dict, child_name: str) -> bool:
    """True when an open ``call_agent``'s arguments name ``child_name``."""
    args = call.get('arguments')
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, TypeError):
            return False
    return isinstance(args, dict) and args.get('instance_name') == child_name
