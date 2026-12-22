"""Shared slot-yield helpers for the Security and Compression invokers.

Extracted from security_handler.py (SecurityAdvisorHandler) and
compression/agent_invoker.py so the three-path slot-yield logic and the
pool-holder diagnostic are defined once instead of duplicated nearly verbatim.

This module intentionally depends ONLY on stdlib + logging — it takes the
agent pool / engine as parameters, so no agent_cascade imports are needed and
there is no circular-import risk.

KV save/restore is INJECTED, not imported: callers pass a ``save_fn`` callback
(an ExecutionEngine method) that persists the caller's KV state before the slot
is released. This keeps the module stdlib-only (no state_ops import) while making
every yield caller eviction-safe by construction.
"""
from agent_cascade.log import _AppLoggerProxy
from typing import Any, Callable, Optional

logger = _AppLoggerProxy()


def resolve_effective_slot_info(
    router: Any,
    agent_class: str,
    instance_name: Optional[str] = None,
) -> Optional[dict]:
    """Return cursor-aware slot info, falling back to the chain-head resolver.

    Prefers ``router.get_effective_slot_info(agent_class, instance_name=...)`` when it
    returns a real slot-info dict (one carrying ``needs_slot``). Minimal test doubles or
    older routers that only expose ``get_agent_slot_info`` (or whose cursor-aware stub
    lacks the slot-info shape) fall back to the chain-head lookup. Returns ``None`` when
    neither yields a dict. Never raises.
    """
    if router is None:
        return None
    if hasattr(router, 'get_effective_slot_info'):
        try:
            info = router.get_effective_slot_info(agent_class, instance_name=instance_name)
        except Exception as e:
            logger.debug(f"[SLOT] get_effective_slot_info failed for '{agent_class}': {e}")
            info = None
        if isinstance(info, dict) and 'needs_slot' in info:
            return info
    if hasattr(router, 'get_agent_slot_info'):
        try:
            info = router.get_agent_slot_info(agent_class)
        except Exception as e:
            logger.debug(f"[SLOT] get_agent_slot_info failed for '{agent_class}': {e}")
            return None
        if isinstance(info, dict):
            return info
    return None


def _find_holder_across_scheduler(router: Any, caller_name: str):
    """Look up a holder in the scheduler's authoritative pools.

    Returns ``(pool, holder, authoritative)``. ``authoritative`` is True only when a
    real ``find_slot_holder`` scan ran (holder found or definitively absent); minimal
    test doubles without that method return ``authoritative=False`` so callers can use
    a resolved-pool fallback.
    """
    scheduler = getattr(router, 'scheduler', None)
    finder = getattr(scheduler, 'find_slot_holder', None) if scheduler is not None else None
    if not callable(finder):
        return None, None, False
    try:
        found = finder(caller_name)
    except Exception as e:
        logger.debug(f"[SLOT] Scheduler holder scan failed for '{caller_name}': {e}")
        return None, None, False
    if found is None:
        return None, None, True
    if isinstance(found, tuple) and len(found) == 3:
        _slot_key, pool, holder = found
        if holder is not None and getattr(holder, 'instance_name', None) == caller_name:
            return pool, holder, True
    return None, None, False


def _resolve_leaked_holder(agent_pool: Any, caller_inst: Any, caller_name: str):
    """Find a leaked pool holder for ``caller_name`` (pool-authoritative first).

    Returns ``(pool, holder)`` or ``(None, None)``. A real scheduler scan is
    authoritative across every pool, so a cursor-rotated caller is found without
    relying on endpoint resolution. Minimal test doubles fall back to the
    caller's cursor-aware effective slot info.
    """
    router = getattr(agent_pool, 'api_router', None)
    if router is None:
        return None, None
    pool, holder, authoritative = _find_holder_across_scheduler(router, caller_name)
    if holder is not None:
        return pool, holder
    if authoritative:
        return None, None
    agent_class = getattr(caller_inst, 'agent_class', None)
    if not agent_class:
        return None, None
    slot_info = resolve_effective_slot_info(router, agent_class, instance_name=caller_name)
    if not slot_info or not slot_info.get('needs_slot'):
        return None, None
    scheduler = getattr(router, 'scheduler', None)
    if scheduler is None or not hasattr(scheduler, '_get_or_create_pool'):
        return None, None
    sched_pool = scheduler._get_or_create_pool(
        slot_info.get('api_base'), slot_info.get('concurrency_limit')
    )
    if sched_pool is None:
        return None, None
    return sched_pool, sched_pool._running.get(caller_name)


def _invoke_save(save_fn, caller_inst, release_reason, log_prefix, caller_name):
    """Run the injected save callback once; never raises. Returns its raw result."""
    if save_fn is None:
        return None
    try:
        return save_fn(caller_inst, release_reason)
    except Exception as e:  # noqa: BLE001 — a missed save degrades to legacy behavior
        logger.debug(f"[{log_prefix}] KV save before yield failed for '{caller_name}': {e}")
        return None


def describe_pool_holders(agent_pool: Any, caller_name: str) -> str:
    """Short string of current holders on the caller's endpoint pool for slot diagnostics.

    Consults the scheduler's authoritative pool scan first (when the caller holds a
    permit anywhere), falling back to the cursor-aware effective endpoint pool when it
    holds none. Low-cost and non-blocking; returns a short 'n/a'/'error' marker on any
    failure. Mirrors SecurityAdvisorHandler._describe_pool_holders (security_handler.py).
    """
    try:
        router = getattr(agent_pool, 'api_router', None)
        if not router or not caller_name:
            return 'n/a (no router)'
        inst = agent_pool.get_instance(caller_name)
        agent_class = getattr(inst, 'agent_class', None) if inst else None
        if not agent_class:
            return 'n/a (caller instance gone)'
        sched_pool = None
        # Pool-authoritative first: if this caller actually holds a permit (leaked or
        # in-flight), its owning pool is the one acquisition used, regardless of endpoint
        # resolution. Fall back to the cursor-aware effective pool when it holds none.
        sched_pool, _holder, _ = _find_holder_across_scheduler(router, caller_name)
        if sched_pool is None:
            slot_info = resolve_effective_slot_info(router, agent_class, instance_name=caller_name)
            if not slot_info or not slot_info.get('needs_slot'):
                return 'none (unlimited endpoint — no slot needed)'
            scheduler = getattr(router, 'scheduler', None)
            if scheduler is None:
                return 'n/a (no scheduler)'
            sched_pool = scheduler._get_or_create_pool(
                slot_info.get('api_base'), slot_info.get('concurrency_limit')
            )
        if sched_pool is None:
            return 'none (no scheduler pool)'
        holders = [
            f"{h.instance_name} ({h.agent_name})"
            for h in sched_pool._running.values()
        ]
        return ', '.join(holders) if holders else 'empty'
    except Exception as e:
        return f"error ({e})"


def yield_caller_slot(
    agent_pool: Any,
    engine: Any,
    caller_inst: Any,
    caller_name: str,
    *,
    log_prefix: str,
    release_reason: str,
    before_action: str,
    save_fn: Optional[Callable[[Any, str], Any]] = None,
) -> bool:
    """Yield the caller's endpoint slot before running a system-launched agent.

    The system-launched agent (Security / Compressor) acquires its OWN endpoint
    slot (no borrowing), so the caller must free its permit first or it deadlocks
    on the shared sequential slot. Three distinct paths:
      1. Normal yield   — caller holds a live _slot_release callback.
      2. Force-release  — callback was cleared but the pool still shows the caller
                          holding a permit (leaked/stale state).
      3. Skip           — nothing to yield (pool already free); still persist KV so a
                           later restore has something to consume, then log diagnostic.

    Args:
        agent_pool: The AgentPool instance (used for pool diagnostics / force-release).
        engine: The ExecutionEngine (provides _release_slot()).
        caller_inst: The resolved caller AgentInstance, or None if it is gone.
        caller_name: The caller's instance name (used in log messages and as the
            holder key in the pool).
        log_prefix: Log tag prefix, e.g. "SECURITY_SLOT_YIELD" / "COMPRESSION_SLOT_YIELD".
            The skip diagnostic uses f"{log_prefix}_SKIPPED]".
        release_reason: String passed to engine._release_slot() (e.g. "before_security_check").
        before_action: Human-readable action phrase for the Path-1 log
            (e.g. "Security check" / "compression").
        save_fn: Optional injected callback ``(instance, reason) -> bool | KvSaveResult``
            that persists the caller's KV state BEFORE the slot is released
            (eviction-safety). Called once, before any release decision, so it covers all
            three paths. Production callers pass ``engine.save_before_slot_yield`` (bool)
            or ``engine.save_before_slot_yield_result`` (classified). When None (default)
            no save is performed — preserving legacy behavior. The swap proceeds
            regardless of the save outcome (KV state is a best-effort warm-context
            optimization, not a requirement).

    Returns:
        True if a slot was yielded (so the caller knows to reacquire in its finally
        block), else False. If caller_inst is None, returns False with no logging —
        matching the callers' `if caller_inst:` guard.
    """
    if not caller_inst:
        return False

    # Persist KV state once, BEFORE any release decision: at this instant the caller still
    # owns the endpoint, so the save lands on its held endpoint and the label survives any
    # model swap that happens while it is slotless. Best-effort; never raises. The swap
    # proceeds regardless of the save outcome — KV state is a warm-context optimization,
    # not a requirement, so a failed save never blocks the child (it just starts cold).
    save_outcome = _invoke_save(save_fn, caller_inst, release_reason, log_prefix, caller_name)

    if getattr(caller_inst, '_slot_release', None) is not None:
        # Path 1 — normal yield via the live release callback.
        logger.debug(
            f"[{log_prefix}] Releasing slot for '{caller_name}' before {before_action}"
        )
        # Structured drop-handoff event (sticky slot plan change #9/#10c): system agents
        # (Security/Compressor) use the same yield/reacquire path as sync children.
        engine._release_slot(caller_inst, caller_name, release_reason, action='drop-handoff')
        return True

    # Callback is None. Check whether the pool STILL shows the caller as a
    # holder — if so the permit leaked (callback cleared without releasing).
    # Pool-authoritative scan first: the caller's cursor may point at a rotated
    # endpoint whose pool differs from the chain head, so endpoint resolution alone
    # could inspect the wrong pool and miss the leaked holder.
    _leaked_pool = None
    _leaked_holder = None
    try:
        _leaked_pool, _leaked_holder = _resolve_leaked_holder(
            agent_pool, caller_inst, caller_name
        )
    except Exception as e:
        logger.debug(
            f"[{log_prefix}] Failed to inspect pool for '{caller_name}': {e}"
        )

    if _leaked_holder is not None:
        # Path 2 — force-release the leaked permit directly from its owning pool.
        logger.warning(
            f"[{log_prefix}] LEAKED PERMIT DETECTED for '{caller_name}' "
            f"— force-releasing"
        )
        try:
            _leaked_pool.release(_leaked_holder)
            # release() is silent on stale/no-op (returns None), so verify
            # the holder actually left the pool before flagging a yield —
            # otherwise we'd wrongly reacquire and leave the pool inconsistent.
            if _leaked_holder.instance_name not in _leaked_pool._running:
                return True
            else:
                logger.error(
                    f"[{log_prefix}] Force-release did not remove "
                    f"holder for '{caller_name}' — leaving slot as-is"
                )
        except Exception as e:
            logger.error(
                f"[{log_prefix}] Force-release check failed for "
                f"'{caller_name}': {e}", exc_info=True
            )
        return False

    # Path 3 — no slot to yield; the KV save above already ran so a later restore has
    # something to consume. Without it the whole save/restore pair was a silent no-op
    # whenever the caller is already slotless. The success is logged at INFO (unlike
    # Paths 1/2) because this skip path used to be invisible — operators need to see
    # that a save actually happened here.
    _saved = save_outcome
    if _saved is not None:
        _saved = _saved.saved if hasattr(_saved, 'saved') else bool(_saved)
    if _saved:
        logger.info(f"[{log_prefix}] KV saved on skip-path for '{caller_name}' (no slot to yield)")
    logger.debug(
        f"[{log_prefix}_SKIPPED] No slot to yield for "
        f"'{caller_name}' — Pool holders: {describe_pool_holders(agent_pool, caller_name)}"
    )
    return False
