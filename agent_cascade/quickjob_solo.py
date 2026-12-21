"""Solo-agent quick-job driver — replaces the park/swap/restore path.

A ``/quick <task>`` run is a self-contained, stateless task: it must NOT depend on the
root session's in-turn KV/context, so it does not need main parked and the live stack
swapped. This module runs it as a parent-less solo agent minted with
``create_main_agent_instance`` (``parent_instance=None``) and NOT registered on the
active stack, giving it foreground endpoint capacity by COOPERATIVELY halting only the
streams that compete for the job's endpoint slot — not by parking main or by toggling
the process-wide ``effort_level`` / ``pool.stopped`` dials (which would corrupt
concurrent non-halted streams).

Target flow:
  1. Mint the solo job instance (parent-less, no ``register_active_stack``).
  2. Resolve the job's endpoint ``slot_key`` and compute the halt set = holders AND
     waiters of that slot (holders via ``scheduler.get_slot_holders``; waiters via
     ``scheduler.get_slot_waiters``). Halt BOTH so a freed slot is not stolen by a
     waiter queued behind the halted holder.
  3. Cooperative-halt the set via ``pool.halt_instances_by_names`` (adds each to
     ``_compression_halted`` → the run loop's ``_wait_for_compression_to_clear`` saves
     KV and releases the endpoint slot; the solo job then acquires the freed slot).
  4. Run the turn (``run_agent_thread_unified(preserve_active_stack=True)`` when WS-
     wired, else headless ``execute_agent_turn``). Delivery is automatic: the job is a
     root instance so TG-STREAM pushes its answer, and the UI caller receives the result
     through ``on_complete`` (GHOST_MESSAGE).
  5. GUARANTEED resume the halted set in a ``finally`` (success, error, and timeout all
     hit the same unconditional resume). A watchdog force-resumes any stream still
     stranded in ``_compression_halted`` past the job's ceiling even if the finally
     somehow did not run.
  6. Terminate the (ephemeral) solo instance.

The halted stream's tool-loop is checked BEFORE dispatch, so on resume it re-enters and
runs the pending tool exactly ONCE — it does not double-dispatch a completed tool. Only
the halted holder's KV is saved/restored by the engine; the solo agent is discarded.
"""

from __future__ import annotations

import asyncio
import threading

from agent_cascade import settings
from agent_cascade.log import _AppLoggerProxy
from agent_cascade.job_driver import (
    STATUS_ERROR,
    STATUS_OK,
    _harvest_last_assistant,
    _job_instance_name,
    _render_prompt,
)

logger = _AppLoggerProxy()


_WATCHDOG_DEFAULT_SECONDS = 120.0


def _watchdog_ceiling() -> float:
    """Live ceiling from ``settings.QUICK_JOB_WATCHDOG_SECONDS`` (read per call so a
    test or runtime knob change takes effect without re-import). A missing/unset value
    falls back to ``_WATCHDOG_DEFAULT_SECONDS`` so the backstop is ALWAYS armed; an
    explicit non-positive setting (0) still disables it (user opt-out)."""
    try:
        value = float(getattr(settings, 'QUICK_JOB_WATCHDOG_SECONDS', _WATCHDOG_DEFAULT_SECONDS))
    except (TypeError, ValueError):
        return _WATCHDOG_DEFAULT_SECONDS
    return value if value > 0 else 0.0



def resolve_halt_set(pool, job_instance_name: str, job_agent_class: str) -> set:
    """Return the instance names competing for the job's endpoint slot.

    Resolves the slot the router will actually allocate the job (cursor-aware
    ``get_effective_slot_info`` → the same ``slot_key`` space the slot pool uses:
    ``normalize_api_base`` or ``'_shared_sequential_slot_'``) so holders and waiters
    are read under the SAME key the job acquires under — never the router's
    ``(base, model)`` identity, which would mis-attribute across models sharing a base.
    ``slot_key is None`` (unlimited / no endpoint) → empty halt set. Excludes the job
    instance itself.
    """
    router = getattr(pool, 'api_router', None)
    if router is None or not hasattr(router, 'get_effective_slot_info'):
        return set()
    try:
        info = router.get_effective_slot_info(job_agent_class, job_instance_name)
    except Exception:
        logger.exception('[QUICKJOB] slot resolution failed for %r; halting nothing', job_instance_name)
        return set()
    slot_key = info.get('slot_key') if isinstance(info, dict) else None
    if not slot_key:  # unlimited (None) or missing endpoint → no contention to resolve
        return set()
    scheduler = getattr(router, 'scheduler', None)
    if scheduler is None:
        return set()
    halted = set()
    # Holders: tuple (instance_name, agent_name, granted_at, acquisition_id).
    try:
        holders = scheduler.get_slot_holders(slot_key).get(slot_key, [])
        for entry in holders:
            halted.add(entry[0])
    except Exception:
        logger.exception('[QUICKJOB] holder enumeration failed for slot %r', slot_key)
    # Waiters: tuple (instance_name, agent_class). Halt them too so a freed slot is
    # not grabbed by a waiter queued behind the halted holder.
    try:
        waiters = scheduler.get_slot_waiters(slot_key).get(slot_key, [])
        for entry in waiters:
            halted.add(entry[0])
    except Exception:
        logger.exception('[QUICKJOB] waiter enumeration failed for slot %r', slot_key)
    halted.discard(job_instance_name)
    return halted


def run_solo_job(
    pool,
    job_def: dict,
    payload,
    ui_cfg=None,
    effort=None,
    *,
    agent_class=None,
    on_start=None,
    on_complete=None,
    send_queue=None,
    loop=None,
) -> dict:
    """Run one quick job on a parent-less solo agent, halting only endpoint competitors.

    Returns a result dict with ``status`` (``ok`` / ``error``); ``ok`` carries
    ``output``. ``effort`` (per-trigger override) is applied as a PER-INSTANCE
    ``effort_level_override`` on the solo instance, never by mutating the global
    ``effort_level`` dial — concurrent non-halted streams keep their notch. The
    guaranteed-resume of the halted set runs in ``finally`` on every exit path.
    ``agent_class`` is a per-trigger/schedule override for the soul minted at the
    solo instance; when absent the job definition's own ``agent_class`` (else
    ``settings.QUICK_JOB_AGENT_CLASS``) is used.
    """
    from agent_cascade.api_integration import create_main_agent_instance

    job_id = job_def.get('job_id')
    job_name = None
    halted = set()
    watchdog = None
    result = {'status': STATUS_ERROR, 'job_id': job_id}
    try:
        # Resolve the class to mint: a per-trigger/schedule override wins, then the
        # job definition's own agent_class (now persisted by _normalize_job_def), then
        # the global settings default, then the final literal. Empty values fall through
        # (so an omitted schedule/job field never mints a blank class). Case preserved.
        job_agent_class = (
            agent_class
            or job_def.get('agent_class')
            or getattr(settings, 'QUICK_JOB_AGENT_CLASS', 'generalist')
            or 'generalist'
        ).strip() or 'generalist'
        # Parent-less solo instance (root): no call-graph edge to the main stack, and
        # deliberately NO snapshot.register_active_stack (that is only the boot pointer).
        mint_kwargs = {
            'pool': pool,
            'instance_name': _job_instance_name(job_id or 'job'),
            'system_message_content': (job_def.get('system_prompt') or ''),
            'max_turns': job_def.get('max_turns'),
        }
        # Always forward the resolved class. The prior guard skipped 'orchestrator' and
        # relied on create_main_agent_instance's own default — a constant independent of
        # the user's selection that can drift (BUG_0524: a selected class was silently
        # replaced). Passing it explicitly makes the selection authoritative.
        mint_kwargs['agent_class'] = job_agent_class
        created = create_main_agent_instance(**mint_kwargs)
        if created is None:
            logger.error('[QUICKJOB] failed to mint solo instance for job %r', job_id)
            result['reason'] = 'mint-failed'
            return result
        job_name = created.instance_name

        # Per-instance effort notch — do NOT touch settings.effort_level (process-wide).
        effective_effort = effort if effort is not None else job_def.get('effort')
        if effective_effort is not None:
            try:
                created.effort_level_override = settings.normalize_effort_level(effective_effort)
            except Exception:
                logger.exception('[QUICKJOB] effort override failed for %r', job_name)

        # Compute and cooperative-halt the endpoint competitors (holders + waiters).
        # Keep halted as the FULL claim set so the finally releases every name this job
        # claimed (incl. holders another job joined); the refcounted primitive clears each
        # halt flag only at its own reference count reaching 0, and a name this job never
        # gained a compression ref on (pre-existing manual halt) is skipped.
        halted = resolve_halt_set(pool, job_name, job_agent_class)
        if halted:
            newly = pool.halt_instances_by_names(halted)
            if newly:
                # Watchdog backstop keyed on this job's fresh halts; it releases exactly
                # these names through the refcount-aware primitive (its own reference only).
                watchdog = _start_resume_watchdog(pool, newly)

        if on_start is not None:
            try:
                on_start(job_name)
            except Exception:
                logger.exception('[QUICKJOB] on_start failed for %r', job_id)

        prompt = _render_prompt(job_def.get('prompt_template', '{payload}'), payload)
        if send_queue is not None and loop is not None:
            from agent_cascade.run_agent_unified import run_agent_thread_unified
            pool.enqueue_message(job_name, prompt)
            run_agent_thread_unified(
                pool=pool,
                instance_name=job_name,
                system_message_content=None,
                ui_cfg=ui_cfg or {},
                send_queue=send_queue,
                loop=loop,
                preserve_active_stack=True,
                emit_done=False,
                bump_generation=False,
            )
        else:
            from agent_cascade.api_integration_pkg.runner import execute_agent_turn
            list(execute_agent_turn(pool, job_name, prompt, ui_cfg))

        result = {
            'status': STATUS_OK,
            'job_id': job_id,
            'output': _harvest_last_assistant(pool, job_name),
        }
    except Exception:
        logger.exception('[QUICKJOB] job %r failed', job_id)
        result = {'status': STATUS_ERROR, 'job_id': job_id}
    finally:
        # GUARANTEED resume — the single highest-risk step. Must fire on success,
        # failure, and timeout; unconditional so a raising body cannot strand a halted
        # stream in _wait_for_compression_to_clear forever.
        _stop_watchdog(watchdog)
        if halted:
            try:
                resumed = pool.resume_instances_by_names(halted)
                logger.debug('[QUICKJOB] resumed %d halted endpoint stream(s) for job %r',
                             resumed, job_id)
                # BUG_0482: pool resume is pure bookkeeping — nothing reaches the UI, so a
                # client whose active tab was cooperatively halted (it competed for this
                # job's endpoint slot) keeps is_halted=true and its stream_update gate
                # discards every later frame. Push one status frame so applyServerStatus
                # (app.js) clears is_halted. Best-effort: failures are swallowed internally.
                _broadcast_resume_status(pool, send_queue, loop)
            except Exception:
                logger.critical('[QUICKJOB] HALTED-STREAM RESUME FAILED for job %r — '
                                'manual recovery required', job_id, exc_info=True)
        # Terminate the ephemeral solo instance (releases its slot; no KV save).
        if job_name is not None:
            try:
                pool.terminate_instance(job_name)
            except Exception:
                logger.exception('[QUICKJOB] terminate of solo instance %r failed', job_name)
        if on_complete is not None:
            try:
                on_complete(result)
            except Exception:
                logger.exception('[QUICKJOB] on_complete callback failed for %r', job_id)
    return result


def _broadcast_resume_status(pool, send_queue, loop) -> None:
    """Push ONE lightweight ``status`` frame so clients clear stale ``is_halted``.

    ``pool.resume_instances_by_names`` is pure bookkeeping — it never notifies the UI.
    A client whose active tab this quick job cooperatively halted (the tab competed for
    the job's endpoint slot) therefore keeps ``is_halted=true`` after the job ends, and
    the frontend's ``stream_update`` gate then discards every later frame for it — only a
    full page refresh recovers (BUG_0482). ``applyServerStatus`` (app.js) clears
    ``is_halted`` straight from an ``instances[*].is_halted`` snapshot, so a single
    ``status`` frame carrying the post-resume snapshot heals every client without paying
    for a full ``state`` build (which serializes history).

    Runs on the serial job-worker THREAD, so it hops onto the event loop via
    ``run_coroutine_threadsafe`` (mirrors ``ws_handlers``' UI-push pattern) and never
    touches the queue/loop directly. Best-effort: every failure is logged and swallowed —
    a missed heal frame must never mask or fail the guaranteed resume.
    """
    if send_queue is None or loop is None:
        return
    try:
        from agent_cascade.api_integration_pkg.state_builder import (
            _pool_has_active_instance, build_instance_status_from_pool)
        frame = {'type': 'status', 'generating': _pool_has_active_instance(pool)}
        try:
            snapshot = build_instance_status_from_pool(pool)
            if snapshot is not None:
                frame['instances'] = snapshot
        except Exception:
            # Omit `instances` entirely: the client never heals is_halted/generating on
            # incomplete evidence, so a missing map just means "no heal this round".
            logger.debug('[QUICKJOB] resume-status snapshot failed (non-critical)')
        coro = send_queue.put(frame)
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception:
            # run_coroutine_threadsafe raised (loop closed, etc.) — the coroutine was
            # created but will never be driven, so close it rather than leak an
            # un-awaited coroutine to GC (ResourceWarning).
            coro.close()
            raise
    except Exception:
        logger.debug('[QUICKJOB] resume-status broadcast failed (non-critical)', exc_info=True)


def _start_resume_watchdog(pool, halted: set):
    """Backstop that force-resumes stranded ``_compression_halted`` names past the ceiling.

    The finally above is the primary wake source; this watchdog is insurance against a
    stream left in ``_wait_for_compression_to_clear`` if the finally somehow did not run.
    Returns the timer, or ``None`` when the watchdog is disabled (ceiling 0)."""
    ceiling = _watchdog_ceiling()
    if ceiling <= 0:
        return None
    names = frozenset(halted)

    def _fire():
        try:
            stranded = pool.resume_instances_by_names(names)
            if stranded:
                logger.warning('[QUICKJOB] resume watchdog force-resumed %d stranded stream(s)',
                               stranded)
        except Exception:
            logger.exception('[QUICKJOB] resume watchdog failed')

    timer = threading.Timer(ceiling, _fire)
    timer.daemon = True
    timer.start()
    return timer


def _stop_watchdog(timer) -> None:
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            logger.exception('[QUICKJOB] resume watchdog cancel failed')


def trigger_solo_quick(
    pool,
    job_id: str,
    payload,
    ui_cfg=None,
    effort=None,
    *,
    agent_class=None,
    on_complete=None,
    on_start=None,
    send_queue=None,
    loop=None,
) -> int:
    """Validate a quick trigger and queue it on the serial worker's SOLO path.

    Mirrors :func:`agent_cascade.job_driver.trigger_job` (same ``JobNotFound`` /
    ``JobStackFull`` rejections and serial-LIFO backpressure) but flags the queued
    trigger so the worker runs :func:`run_solo_job` (parent-less solo agent + selective
    endpoint halt) instead of the park/swap/restore :func:`run_job`. The park path stays
    fully intact for every other trigger; only the ``/quick`` entry points call this.
    """
    from agent_cascade.job_driver import _ensure_job_registry, _ensure_job_worker, JobNotFound

    job_def = _ensure_job_registry(pool).get(job_id)
    if job_def is None or not job_def.get('enabled', True):
        raise JobNotFound(f'job {job_id!r} not found or disabled')
    return _ensure_job_worker(pool).push(
        job_id, payload, ui_cfg, effort, on_complete,
        on_start=on_start, send_queue=send_queue, loop=loop, solo=True,
        agent_class=agent_class,
    )
