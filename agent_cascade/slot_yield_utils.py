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
import time

logger = _AppLoggerProxy()


def _classify_save_result(ret: Any) -> tuple:
    """Return ``(status, failure_kind)`` for a save callback's return value.

    A result-aware callback (``engine.save_before_slot_yield_result``) returns a
    ``state_ops.KvSaveResult`` whose ``status`` is ``saved`` / ``skipped`` / ``failed``.
    Legacy bool/None callbacks are mapped to ``saved`` / ``skipped``: a bare ``False``
    cannot distinguish "not applicable" from "failed", so it must NEVER block a swap
    (byte-identical legacy behavior for callers that have not opted into the contract).
    """
    status = getattr(ret, 'status', None)
    if status in ('saved', 'skipped', 'failed'):
        return status, getattr(ret, 'failure_kind', None)
    return ('saved' if ret else 'skipped'), None


def _invoke_save(save_fn, caller_inst, release_reason, log_prefix, caller_name):
    """Run the injected save callback once; never raises. Returns its raw result."""
    if save_fn is None:
        return None
    try:
        return save_fn(caller_inst, release_reason)
    except Exception as e:  # noqa: BLE001 — a missed save degrades to legacy behavior
        logger.debug(f"[{log_prefix}] KV save before yield failed for '{caller_name}': {e}")
        return None


def _gate_permits_swap(result, gate, save_fn, caller_inst, release_reason,
                       log_prefix, caller_name, retry_wait_s) -> bool:
    """Decide whether a slot swap may proceed given the save outcome (BUG_0481).

    ``off``      — legacy: always proceed.
    ``transient``— retry a transient failure once; if it still fails, refuse the swap.
                   A permanent failure proceeds with an explicit ``[KV_SWAP_UNSAVED]`` log
                   (defensive — no current code path emits a permanent failure; blocking
                   cannot recover it).
    ``strict``   — never proceed on any ``failed`` save.

    ``skipped`` / ``saved`` never block, in any mode.
    """
    if result is None or gate == 'off':
        return True
    status, failure_kind = _classify_save_result(result)
    if status != 'failed':
        return True

    if failure_kind == 'permanent':
        if gate == 'strict':
            logger.warning('[KV_SWAP_BLOCKED] %s — session no longer retained (permanent '
                           'failure); strict gate refuses the slot swap', caller_name)
            return False
        logger.warning('[KV_SWAP_UNSAVED] %s — session no longer retained (permanent '
                       'failure); proceeding cold', caller_name)
        return True

    # Transient failure: one bounded retry, then refuse (strict and transient both).
    if save_fn is not None:
        if retry_wait_s > 0:
            time.sleep(retry_wait_s)
        retry = _invoke_save(save_fn, caller_inst, release_reason, log_prefix, caller_name)
        if retry is not None:
            retry_status, retry_kind = _classify_save_result(retry)
            if retry_status != 'failed':
                return True
            if retry_kind == 'permanent':
                if gate == 'strict':
                    logger.warning('[KV_SWAP_BLOCKED] %s — session no longer retained '
                                   '(permanent failure); strict gate refuses the slot '
                                   'swap', caller_name)
                    return False
                logger.warning('[KV_SWAP_UNSAVED] %s — session no longer retained (permanent '
                               'failure); proceeding cold', caller_name)
                return True

    logger.warning('[KV_SWAP_BLOCKED] %s — KV save failed transiently; refusing the slot swap '
                   '(the caller keeps its warm KV; retry the action)', caller_name)
    return False


def describe_pool_holders(agent_pool: Any, caller_name: str) -> str:
    """Short string of current holders on the caller's endpoint pool for slot diagnostics.

    Low-cost and non-blocking; returns a short 'n/a'/'error' marker on any failure.
    Mirrors SecurityAdvisorHandler._describe_pool_holders (security_handler.py).
    """
    try:
        router = agent_pool.api_router
        if not router or not caller_name:
            return 'n/a (no router)'
        inst = agent_pool.get_instance(caller_name)
        agent_class = inst.agent_class if inst else None
        if not agent_class:
            return 'n/a (caller instance gone)'
        slot_info = router.get_agent_slot_info(agent_class)
        if not slot_info or not slot_info.get('needs_slot'):
            return 'none (unlimited endpoint — no slot needed)'
        sched_pool = router.scheduler._get_or_create_pool(
            slot_info['api_base'], slot_info['concurrency_limit']
        )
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
    save_gate: Optional[str] = None,
    save_result: Any = None,
    gate_outcome: Optional[dict] = None,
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
            no save is performed — preserving legacy behavior.
        save_gate: BUG_0481 swap gate: ``off`` | ``transient`` | ``strict``. None (default)
            resolves to the ``KV_SWAP_SAVE_GATE`` setting. Only an explicit
            ``failed`` result (from a result-aware save_fn or ``save_result``) can block;
            legacy bool ``False`` is classified ``skipped`` and never blocks.
        save_result: Pre-computed save outcome to gate on when the save already happened
            upstream (the call_agent delegation path saves the parent before dispatch).
            Ignored when ``save_fn`` is provided.
        gate_outcome: Optional out-dict; set to ``{'blocked': bool, 'reason': str}`` so a
            caller can distinguish "gate refused the swap" from "nothing to yield" (both
            return False).

    Returns:
        True if a slot was yielded (so the caller knows to reacquire in its finally
        block), else False. If caller_inst is None, returns False with no logging —
        matching the callers' `if caller_inst:` guard.
    """
    if not caller_inst:
        return False

    from agent_cascade.settings import KV_SWAP_SAVE_GATE, KV_SWAP_SAVE_GATE_RETRY_WAIT_S

    gate = save_gate if save_gate is not None else KV_SWAP_SAVE_GATE

    # Persist KV state once, BEFORE any release decision: at this instant the caller still
    # owns the endpoint, so the save lands on its held endpoint and the label survives any
    # model swap that happens while it is slotless. Best-effort; never raises.
    raw_result = save_result if save_result is not None else _invoke_save(
        save_fn, caller_inst, release_reason, log_prefix, caller_name)

    # BUG_0481: gate the swap on a *classified* save failure. A transient failure is
    # retried once; a persistent one refuses the release so the caller can abort/retry
    # instead of evicting a model whose state we failed to capture. A permanent 409
    # fails open (the session is already gone — blocking cannot recover it).
    if not _gate_permits_swap(raw_result, gate, save_fn, caller_inst, release_reason,
                              log_prefix, caller_name, KV_SWAP_SAVE_GATE_RETRY_WAIT_S):
        if gate_outcome is not None:
            gate_outcome['blocked'] = True
            gate_outcome['reason'] = getattr(raw_result, 'reason', '') or 'transient save failure'
        return False
    if gate_outcome is not None:
        gate_outcome['blocked'] = False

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
    _leaked_holder = None
    try:
        router = agent_pool.api_router
        slot_info = router.get_agent_slot_info(caller_inst.agent_class)
        if slot_info and slot_info.get('needs_slot'):
            sched_pool = router.scheduler._get_or_create_pool(
                slot_info['api_base'], slot_info['concurrency_limit']
            )
            _leaked_holder = sched_pool._running.get(caller_name)
    except Exception as e:
        logger.debug(
            f"[{log_prefix}] Failed to inspect pool for '{caller_name}': {e}"
        )

    if _leaked_holder is not None:
        # Path 2 — force-release the leaked permit directly from the pool.
        logger.warning(
            f"[{log_prefix}] LEAKED PERMIT DETECTED for '{caller_name}' "
            f"— force-releasing"
        )
        try:
            sched_pool.release(_leaked_holder)
            # release() is silent on stale/no-op (returns None), so verify
            # the holder actually left the pool before flagging a yield —
            # otherwise we'd wrongly reacquire and leave the pool inconsistent.
            if _leaked_holder.instance_name not in sched_pool._running:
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
    if raw_result is not None and _classify_save_result(raw_result)[0] == 'saved':
        logger.info(f"[{log_prefix}] KV saved on skip-path for '{caller_name}' (no slot to yield)")
    logger.debug(
        f"[{log_prefix}_SKIPPED] No slot to yield for "
        f"'{caller_name}' — Pool holders: {describe_pool_holders(agent_pool, caller_name)}"
    )
    return False
