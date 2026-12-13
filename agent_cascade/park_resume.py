"""Freeze-the-stack re-drive driver (BUG_0483 §9 QPL).

When a stack is parked mid-turn, the capture side records ONE durable
classification per member (``park_state``: ``reissue`` when the member was cut at
the barrier) and ONE ``pending_op_ledger`` of what it left open — ``async_tool``
ops (re-dispatchable tool calls, A3), ``call_agent_child`` ops (open
``call_agent`` edges (liveness decided from the live pool at drive time, A4) and
``approval`` ops (popped under the approval lock at capture, A2). Restore lands
REISSUE members SLEEPING and skips them in both normalization passes; this module
is the SOLE wake source: after activation it re-enters each member's turn at its
captured ops and unwinds the chain bottom-up so every open ``call_agent`` lands
exactly once.

Edges are derived from the OPEN-CALL GRAPH — the parent's conversation, scanned
for an unanswered ``call_agent`` whose arguments name the child (function_id
pairing) — never from stack membership, persisted edges, or stale markers.

Consume-once (A6, §9.2): every ledger op carries ``resolved_on_restore`` — the
driver sets it True after re-dispatching (``async_tool``) or after closing /
deferring the edge (``call_agent_child``), and flipping the member's
``park_state`` back to ``idle_parked``; the mutated envelope is written back to
the session file after the drive, so neither a second in-process pass nor a
post-restart reload double-fires. A DEAD child (absent or terminated at
restore) never strands the parent: A5's
:func:`agent_cascade.job_driver._deliver_child_failure_to_parent` closes the
open ``call_agent`` with a failure result instead of hanging.

Threading: activation is synchronous and the headless kick is a blocking full
turn, so the driver never runs inline on the caller's thread; :func:`
spawn_resume_driver` hands the work to a daemon thread.
"""

from __future__ import annotations

import threading
import time

from agent_cascade import settings
from agent_cascade.agent_instance import AgentState
from agent_cascade.log import _AppLoggerProxy

logger = _AppLoggerProxy()

#: Driver threads spawned so far (pruned on completion). :func:`wait_for_drivers`
#: is the test seam that lets a synchronous caller observe the hand-off settle.
_DRIVER_THREADS: list[threading.Thread] = []
_DRIVER_LOCK = threading.Lock()

#: Captured run states whose member still owed an engine re-entry (the legacy
#: ``awaiting_llm`` boundary): a REISSUE member with NO open ledger op is woken and
#: kicked only when its captured state was mid-turn.
_MID_TURN_STATES = ('RUNNING', 'SLEEPING', 'COMPLETING')


def spawn_resume_driver(pool, envelope, *, ui_cfg=None,
                        send_queue=None, loop=None, on_complete=None) -> threading.Thread:
    """Hand the frozen chain's re-drive to a background daemon thread.

    Returns the already-started thread so a caller CAN join it (the
    :func:`wait_for_drivers` test seam does); production callers ignore the
    return — fire-and-forget, a driver failure is logged, never raised into
    the activation caller. ``send_queue``/``loop`` wire the WS-streaming kick
    (``run_agent_thread_unified``); headless callers leave them None.

    ``on_complete`` fires exactly once — success, no-op,
    or failure — when the drive settles: the WS caller releases the session's
    ``generating`` latch (which gates message intake) from it. A raising
    callback is logged, never propagated into the driver's exit.
    """
    thread = threading.Thread(
        target=_run_driver,
        args=(pool, envelope, ui_cfg, send_queue, loop, on_complete),
        name=f'park-resume-{getattr(envelope, 'stack_id', '?')}', daemon=True)
    with _DRIVER_LOCK:
        _DRIVER_THREADS[:] = [t for t in _DRIVER_THREADS if t.is_alive()]
        _DRIVER_THREADS.append(thread)
    thread.start()
    return thread


def _run_driver(pool, envelope, ui_cfg, send_queue, loop, on_complete=None) -> None:
    try:
        resume_parked_chain(pool, envelope, ui_cfg=ui_cfg,
                            send_queue=send_queue, loop=loop)
    except Exception:  # noqa: BLE001 — a driver failure must not surface into activation
        logger.exception('[PARK_RESUME] resume driver failed for stack %s',
                         getattr(envelope, 'stack_id', '?'))
    finally:
        # The natural exit point — the latch owner (WS handler) waits
        # on this, so it must fire on EVERY path (success, failure, no-op).
        if on_complete is not None:
            try:
                on_complete()
            except Exception:  # noqa: BLE001
                logger.exception('[PARK_RESUME] on_complete callback failed for stack %s',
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


def _arm_deferred_resume(pool, envelope) -> None:
    """Queue ``envelope`` for a re-drive the next time the pool is resumed.

    Best-effort: the queue is an in-memory list on the pool (``_deferred_resume``) so a
    test double without the attribute still works. Identity de-dup keeps a second parked
    restore of the same envelope from stacking two drivers (consume-once already makes a
    duplicate pass a no-op, this just avoids a pointless thread).
    """
    try:
        queue = getattr(pool, '_deferred_resume', None)
        if queue is None:
            queue = []
            pool._deferred_resume = queue
        if not any(item is envelope for item in queue):
            queue.append(envelope)
    except Exception:  # noqa: BLE001 — arming must never break the drive path
        logger.debug('[PARK_RESUME] could not arm deferred resume', exc_info=True)


def wake_deferred_resume(pool) -> None:
    """Spawn the re-drive for envelopes deferred while the pool was stopped.

    Called by the pool's ``stopped`` setter on the stop->run transition. Drains the queue
    first so a driver that re-arms (another park during the same window) starts from a
    clean slate. The wake is headless: the original WS request/session that owned the
    parked turn is gone by now, so there is no stream to attach to. A driver failure is
    logged by :func:`_run_driver` and never raised here.
    """
    queue = getattr(pool, '_deferred_resume', None)
    if not queue:
        return
    try:
        envelopes = list(queue)
        queue.clear()
    except Exception:  # noqa: BLE001 — a malformed queue must not break resume
        pool._deferred_resume = []
        logger.debug('[PARK_RESUME] could not drain deferred resume queue', exc_info=True)
        return
    for envelope in envelopes:
        logger.info('[PARK_RESUME] pool resumed — waking deferred re-drive for stack %s',
                    getattr(envelope, 'stack_id', '?'))
        spawn_resume_driver(pool, envelope)


def resume_parked_chain(pool, envelope, *, ui_cfg=None,
                        send_queue=None, loop=None) -> None:
    """Re-drive every frozen member of ``envelope`` bottom-up (deepest first).

    Consume-once (A6): :func:`_drive_member` flips each driven member's
    ``park_state`` to ``idle_parked`` and marks its open ledger ops
    ``resolved_on_restore``, so a second pass over the same envelope can never
    double-fire a kick; the mutated envelope is persisted afterwards so a
    restart cannot re-fire either. Terminated or absent members are skipped.
    """
    from agent_cascade.snapshot import ParkState, _write_stack_state

    members = []
    for name, snap in envelope.instances.items():
        if snap.park_state != ParkState.REISSUE.value:
            continue
        inst = pool.instances.get(name)
        if inst is None or inst.is_terminated:
            continue
        members.append((getattr(inst, '_nest_depth', 0), name))
    members.sort(key=lambda item: item[0], reverse=True)
    if not members:
        return
    if getattr(pool, 'stopped', False):
        # A stopped pool refuses turns (``execute_agent_turn`` short-circuits), so the
        # drive cannot run now — but the members are already landed SLEEPING and would
        # be stranded forever once the operator resumes (nothing else wakes a REISSUE
        # member). Arm a one-shot deferred wake that the ``stopped`` setter fires on
        # resume. The envelope rides in memory (consume-once still applies); a process
        # restart reloads the on-disk REISSUE state and the boot driver owns it.
        _arm_deferred_resume(pool, envelope)
        logger.warning('[PARK_RESUME] pool stopped — %d resume member(s) deferred until '
                       'resume: %s', len(members), [name for _, name in members])
        return
    logger.info('[PARK_RESUME] re-driving %d frozen member(s) bottom-up: %s',
                len(members), [name for _, name in members])
    for _depth, name in members:
        _drive_member(pool, name, envelope.instances[name],
                      ui_cfg=ui_cfg, send_queue=send_queue, loop=loop)

    # A6 (§9.2) persistence: the consume-once marks live on the envelope, so the
    # mutated copy must be written back — otherwise a restart reloads the stale
    # envelope and the driver fires again. ``_write_stack_state`` is the routed
    # RMW writer (A7); like every caller it is best-effort (False + warning when
    # no manifest resolves) and the in-memory marks stay valid for this process.
    # ``only_if_current``: a park completing mid-drive persists a
    # NEWER envelope — the A7 dir lock serializes individual RMWs, not this
    # cross-time compare-and-write, so the currency check runs INSIDE it.
    _write_stack_state(pool, envelope, only_if_current=True)

    # BUG_0494 post-swap health check: after the drive, no NON-REISSUE member may be
    # left SLEEPING with no live owner. A transient Security advisor (or any stray) in
    # that state is unresponsive forever (the dispatcher only wakes IDLE), so settle it
    # IDLE and report. REISSUE members are excluded: this driver / their own settle
    # block owns that wake.
    check_post_swap_health(pool, envelope)


def check_post_swap_health(pool, envelope=None) -> list:
    """BUG_0494: settle + report SLEEPING instances that no thread will ever wake.

    The dispatcher invariant is "SLEEPING implies a live draining thread"
    (``relaunch_idle_agent`` gates on IDLE), so a restored member left SLEEPING with
    no owner and no driver is permanently unresponsive. After a swap, a transient
    Security advisor is the common such stray. This check is idempotent and
    best-effort: it never raises into the restore/drive path, never touches a
    REISSUE member the driver still owns, and returns the names it settled.
    """
    if not settings.park_exact_preservation_active():
        return []
    from agent_cascade.snapshot import ParkState

    reissue = set()
    snaps = getattr(envelope, 'instances', None) if envelope is not None else None
    if snaps:
        reissue = {n for n, s in snaps.items()
                   if getattr(s, 'park_state', None) == ParkState.REISSUE.value}

    threads = getattr(pool, '_instance_threads', None) or {}
    stranded = []
    for name, inst in list(getattr(pool, 'instances', {}).items()):
        if name in reissue or getattr(inst, 'is_terminated', False):
            continue
        if getattr(inst, 'state', None) is not AgentState.SLEEPING:
            continue
        owner = threads.get(name)
        if (owner is not None and owner.is_alive()
                and owner is not threading.current_thread()):
            continue
        lock = getattr(inst, '_state_lock', None)
        if lock is not None:
            with lock:
                if inst.state is AgentState.SLEEPING:
                    inst.state = AgentState.IDLE
                    # Drop the mirrored resume carrier: this instance is settled, so a
                    # later boot/boot-normalization must not skip it as "frozen".
                    inst._park_state = None
        else:
            inst.state = AgentState.IDLE
            inst._park_state = None
        stranded.append(name)
        logger.warning('[FLEET_HEALTH] %s landed SLEEPING with no driver/owner — '
                       'settled IDLE (post-swap health check)', name)
    return stranded


def _drive_member(pool, name: str, snap, *, ui_cfg=None,
                  send_queue=None, loop=None) -> None:
    """One member: ledger re-entry, single wake transition, kick, delivery.

    BUG_0483 (§9): the LEDGER — never live markers — decides what the member left
    open. ``async_tool`` ops are re-dispatched against their real results;
    ``call_agent_child`` ops defer to the child's own bottom-up re-drive when the
    child is alive and are closed with a failure result when it is dead (A5, §9.5).
    A REISSUE member with no open op is still kicked when its captured state was
    mid-turn (the legacy ``awaiting_llm`` boundary).
    """
    from agent_cascade.job_driver import (
        _append_open_call_agent_result, _deliver_child_failure_to_parent,
        _deliver_leaf_answer_to_parent, _mirror_function_record,
        _redispatch_pending_tool)
    from agent_cascade.snapshot import ParkState, _call_agent_child_name

    inst = pool.instances.get(name)
    if inst is None or inst.is_terminated:
        return

    # Consume-once (A6): the envelope is this driver's in-memory copy — a second
    # pass skips the member outright (park_state no longer REISSUE).
    snap.park_state = ParkState.IDLE_PARKED.value

    open_ops = [op for op in (snap.pending_op_ledger or [])
                if isinstance(op, dict) and not op.get('resolved_on_restore')]
    kicked = False
    for op in open_ops:
        kind = op.get('kind')
        if kind == 'async_tool':
            # Re-dispatch BEFORE the wake: the tool runs against its REAL result,
            # and a security-gated tool then blocks as a FRESH caller awaiting a
            # FRESH verdict (the server-side approval loop drives it — A2 popped
            # the stale one at capture).
            if op.get('name') and op.get('function_id'):
                # BUG_0566: honour _redispatch_pending_tool's documented bool contract
                # (False on failure so the caller falls back to the re-drive-only path).
                # A re-dispatch failure must NOT force a kick: captured-IDLE members fall
                # through to the idle guard below (stay parked), while genuine
                # mid-turn members still kick via that state leg.
                kicked = _redispatch_pending_tool(pool, inst, {
                    'name': op.get('name'),
                    'function_id': op.get('function_id'),
                    'arguments': op.get('arguments'),
                })
            else:
                # Malformed op: consumed below (resolved_on_restore) but never
                # re-dispatched — log it so the op loss is not silent.
                logger.warning('[PARK_RESUME] malformed async_tool op consumed '
                               'unresolvable (member %s): %r', name, op)
        elif kind == 'call_agent_child':
            child_name = _call_agent_child_name(op)
            child = pool.instances.get(child_name) if child_name else None
            if child is None or child.is_terminated:
                # A5 (§9.5): the child is gone — close this member's open
                # call_agent with a failure result so its turn can complete
                # instead of hanging on an edge that can never be answered.
                _deliver_child_failure_to_parent(pool, inst, op)
                kicked = True
            elif op.get('captured_result'):
                # BUG_0483 follow-up: the capture harvested this quiescent child's
                # finished answer into the op. The child parks IDLE_PARKED (its
                # turn already ended) and is never re-driven, so deferring to "its
                # own bottom-up re-drive" would strand both members — deliver the
                # captured answer into THIS member's open call_agent directly (the
                # same steps _deliver_leaf_answer_to_parent uses), then kick.
                fn_msg = _append_open_call_agent_result(inst, op['captured_result'],
                                                        function_id=op.get('function_id'))
                if fn_msg is not None:
                    _mirror_function_record(pool, name, fn_msg)
                    # The child's async registry entry is closed in the shared
                    # settle block below (BUG_0471 follow-on) — it covers the
                    # harvested-answer leg here too, so the close is not duplicated.
                    kicked = True
                # fn_msg None: the edge is already answered/closed — the wake gate
                # below decides; there is nothing left to deliver or defer to.
            # Child alive, no captured result: a true in-flight child — its own
            # bottom-up re-drive (deepest-first) delivers the real answer into
            # THIS op's edge; nothing to do here.
            # BUG_0471 follow-on: a SLEEPING security child is never itself a driven
            # member, so the member-local _settle_dispatchable (final act) never reaches
            # it — it would wake later and run a wasted turn for an edge the parent has
            # already closed. Settle the child (thread-guarded SLEEPING->IDLE) and cut
            # its registry wake source in one place (covers both the harvested-answer
            # and the in-flight legs; abandon_child is idempotent).
            if (child is not None and not child.is_terminated
                    and settings.park_exact_preservation_active()):
                registry = getattr(pool, '_async_registry', None)
                if registry is not None:
                    try:
                        registry.abandon_child(child_name)  # no-op if already closed
                    except Exception:  # noqa: BLE001 — best-effort close
                        logger.exception('[PARK_RESUME] registry close failed for child %s',
                                         child_name)
                _settle_dispatchable(pool, child, child_name)
        op['resolved_on_restore'] = True  # consume-once (A6)

    if not kicked and (snap.state or {}).get('state') not in _MID_TURN_STATES:
        # Nothing open AND the captured turn had already ended — stay parked; a
        # later user turn drives the member from IDLE.
        return

    # Single wake transition (SLEEPING -> IDLE) immediately before engine re-entry
    # (_run_preflight raises on a non-IDLE entry).
    with inst._state_lock:
        if inst.state is not AgentState.IDLE:
            inst.state = AgentState.IDLE

    # The kick is a blocking full turn; lazy imports so the runner seams stay
    # monkeypatchable at call time. A failed kick must not wedge the member
    # RUNNING with no live thread — restore IDLE (the dispatchable state). The
    # consume-once marks above already fired, so this is CONSUME-ONCE even on
    # failure: this driver will not retry the kick; a later user turn (or a fresh
    # park/restore cycle) re-drives the member from IDLE.
    try:
        if send_queue is not None and loop is not None:
            from agent_cascade.run_agent_unified import run_agent_thread_unified
            # emit_done only when the member tops its own turn (no parent awaiting
            # its result); a nested member feeds its parent's open call_agent
            # through the delivery below instead of closing the user-facing turn.
            run_agent_thread_unified(
                pool=pool,
                instance_name=name,
                system_message_content=None,
                ui_cfg=ui_cfg or {},
                send_queue=send_queue,
                loop=loop,
                preserve_active_stack=True,
                emit_done=not _chain_edges(pool, name),
            )
        else:
            from agent_cascade.api_integration_pkg.runner import execute_agent_turn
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
    # sweep exempts blocked parents from suspend/force-halt (no REISSUE ledger),
    # and a parent mid-call_agent dispatch never reaches a turn boundary, so the
    # two sets are disjoint in every park-minted topology — no double-fire.
    # Multi-child pairing: each edge carries the function_id of the open
    # call_agent it names, so a parent holding several simultaneously-open
    # children gets every answer on its OWN edge even after the parent's tail
    # moves on. An edge minted without an id (older envelope) falls through to
    # the trailing-edge scan.
    edges = _chain_edges(pool, name)
    if edges:
        _deliver_leaf_answer_to_parent(pool, name, edges, ui_cfg,
                                       send_queue=send_queue, loop=loop)
    else:
        logger.info('[PARK_RESUME] %s re-driven; no open call_agent edge above it — '
                    'turn completed in place', name)

    # BUG_0483 follow-up #2 (B1): the kick above is a blocking full turn and this
    # driver thread exits when _drive_member returns — after that point NO draining
    # thread exists for the member, yet a re-driven turn can still land SLEEPING
    # (pending registry work the delivery above could not close). relaunch_idle_agent
    # refuses non-IDLE states on the "SLEEPING has a live draining thread" invariant,
    # so such a landing strands the member permanently. As the final act, hand the
    # member back IDLE (the dispatchable state) when no live engine thread owns it.
    if settings.park_exact_preservation_active():
        _settle_dispatchable(pool, inst, name)


def _settle_dispatchable(pool, inst, name: str) -> None:
    """Leave a re-driven member IDLE when no live engine thread can drain it.

    BUG_0483 follow-up #2 (B1): the dispatcher invariant is "SLEEPING implies a live
    draining thread" (relaunch_idle_agent gates on IDLE). The resume driver's kick is
    blocking and its thread exits with _drive_member, so a SLEEPING landing here has
    no drain source and would never wake. If no OTHER thread owns the member, settle
    it to IDLE — the state the dispatcher can wake from.
    """
    threads = getattr(pool, '_instance_threads', None) or {}
    owner = threads.get(name)
    live = (owner is not None and owner.is_alive()
            and owner is not threading.current_thread())
    if live:
        return
    with inst._state_lock:
        if inst.state is AgentState.SLEEPING:
            logger.info('[PARK_RESUME] %s re-driven to SLEEPING with no live engine '
                        'thread — settling IDLE (driver-owned wake)', name)
            inst.state = AgentState.IDLE


def _chain_edges(pool, name: str) -> list:
    """The member's ancestor delivery edges, child-first, from the open-call graph.

    Each edge ``{'parent': P, 'child': C, 'function_id': FID}`` is included only
    when P's restored conversation still carries an unanswered ``call_agent`` whose
    arguments name C — the matched call's own ``function_id`` rides on the edge so
    delivery pairs each answer to its OWN open edge. Walking up while edges resolve
    gives the full chain, so :func:`agent_cascade.job_driver._deliver_leaf_answer_to_parent`
    can recurse and every open call_agent lands exactly once.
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
        matched = next(
            (c for c in opens
             if c.get('name') == 'call_agent' and _call_agent_targets(c, current)),
            None,
        )
        if matched is None:
            break
        edges.append({'parent': parent_name, 'child': current,
                      'function_id': matched.get('function_id')})
        seen.add(parent_name)
        current = parent_name
    return edges


def _call_agent_targets(call: dict, child_name: str) -> bool:
    """True when an open ``call_agent``'s arguments name ``child_name``."""
    from agent_cascade.snapshot import _call_agent_child_name
    return _call_agent_child_name(call) == child_name
