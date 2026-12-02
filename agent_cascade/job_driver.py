"""Event-job swap driver for BUG_0377 (event-triggered game-controller flow).

A *job* is one short, self-contained run on a throwaway stack: park the live
interactive (main) stack, mint a job instance from a :mod:`~agent_cascade.job_registry`
definition, run one headless turn to completion, harvest its answer, then always
restore main to the foreground with its conversation intact. ``run_job`` is the
single primitive that guarantees the swap-back even when the job raises or crashes
mid-run.

The thread model is deliberately off the run loop. Everything the driver touches —
park / activate / register — is explicitly safe to call from a worker thread (the
REST stack-swap surface already dispatches them via ``asyncio.to_thread``), and the
kick below (:func:`agent_cascade.api_integration_pkg.runner.execute_agent_turn`) is
loop-free: it enqueues a user message and drives ``ExecutionEngine.run`` to
generator exhaustion, with no WebSocket or send-queue dependency.

Seriality is load-bearing. ``engine.run`` aborts a run whose captured
``_run_generation`` no longer matches the pool's, and breaks out on a set
swap-latch. Because the main stack is parked (out of the pool) for the whole job
and no other trigger runs concurrently, nothing can bump the generation or latch
the pool while the job is live, so the job neither preempts others nor is
superseded. The trigger layer (see :func:`trigger_job`) enforces that one-at-a-time
discipline.
"""

from __future__ import annotations

import atexit
import collections
import json
import os
import re
import threading
from typing import Optional

from agent_cascade import settings, snapshot
from agent_cascade.agent_instance import ACTIVE_STATES
from agent_cascade.job_registry import _ensure_job_registry
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, Message
from agent_cascade.log import _AppLoggerProxy
from agent_cascade.session_state_store import save_active_stack_id

#: Live delegate to the current app logger: resolves ``log.logger`` lazily on every
#: attribute access so records follow the ``init_logging()`` rebind to the
#: per-instance child that actually carries the handlers. The eager
#: ``from agent_cascade.log import logger`` form instead freezes the pre-init,
#: handler-less base parent, whose INFO/DEBUG records fall to ``logging.lastResort``
#: and never reach ``console_<id>.log`` under ``AGENT_CASCADE_INSTANCE_ID``.
logger = _AppLoggerProxy()

#: Result status when nothing could be parked (no live fleet, or swap disabled):
#: the pool is left exactly as it was and no job runs.
STATUS_SKIPPED = 'skipped'
#: Result status after a job ran and its answer was harvested.
STATUS_OK = 'ok'
#: Result status when the job raised or was otherwise aborted; main is still restored.
STATUS_ERROR = 'error'

#: Namespace prefix for throwaway job-stack instance names (see :func:`_job_instance_name`).
#: Used only to BUILD a name. Identification must NOT use this bare prefix: a legitimate
#: main stack's root instance name is free-form and may itself start with ``job-`` (e.g. the
#: orchestrator's own ``job-v1-build-N`` spawns), so boot reconciliation keys on the full
#: producer shape below instead.
JOB_INSTANCE_PREFIX = 'job-'

#: Full shape emitted by :func:`_job_instance_name`: ``job-{slug}_{epoch_ms}``. The trailing
#: machine-generated ``_{epoch_ms}`` tail is the reliable discriminator between a job persona
#: and a human/orchestrator-named main stack that merely shares the ``job-`` prefix.
_JOB_STACK_ID_RE = re.compile(r'^job-.+_\d{13,}$')


def _is_job_stack_id(stack_id) -> bool:
    """True iff ``stack_id`` was minted by :func:`_job_instance_name` (a throwaway job persona).

    Keys on the producer's full shape, not the bare ``job-`` prefix, so a legitimate main
    stack whose free-form root instance name happens to start with ``job-`` (the deployment
    names spawns ``job-v1-build-N``) is never mistaken for a crashed job and wiped at boot.
    Only ids ending in the machine-generated ``_<epoch-ms>`` tail are treated as job personas.
    """
    return isinstance(stack_id, str) and bool(_JOB_STACK_ID_RE.match(stack_id))


def _render_prompt(template: str, payload) -> str:
    """Render a run prompt from a job's template and the trigger payload.

    ``'{payload}'`` is the default template, so a bare payload is its own prompt.
    A dict payload is expanded into named fields plus a JSON-encoded ``payload``
    (so ``{text}`` and ``{payload}`` both work from one template); any other
    payload is exposed as the single ``payload`` field. A template that asks for a
    field the payload cannot supply falls back to the raw payload text rather than
    aborting the job — a malformed template is a config bug, not a reason to strand
    the parked session.
    """
    try:
        if isinstance(payload, dict):
            return template.format(payload=json.dumps(payload), **payload)
        return template.format(payload=payload)
    except (KeyError, IndexError, ValueError):
        logger.warning('[JOB] prompt template %r did not match payload; using raw payload', template)
        return str(payload)


def _harvest_last_assistant(pool, instance_name: str):
    """Return the text of the job instance's final assistant message, or None.

    Walks the conversation backwards for the last non-empty assistant turn — that
    is the job's answer. The conversation is snapshotted under the instance's
    compression lock so a concurrent compaction can't race the read.
    """
    inst = pool.get_instance(instance_name)
    if inst is None:
        return None
    lock = getattr(inst, '_compression_lock', None)
    if lock is not None:
        with lock:
            conv = list(inst.conversation)
    else:
        conv = list(getattr(inst, 'conversation', []) or [])
    for msg in reversed(conv):
        if getattr(msg, 'role', None) != ASSISTANT:
            continue
        content = getattr(msg, 'content', None)
        if isinstance(content, str) and content.strip():
            return content
    return None


def _job_instance_name(job_id: str) -> str:
    """Compose a unique instance name for a job run.

    The ``job-`` prefix is what boot reconciliation (Commit 5) keys on to detect a
    crash mid-job; the timestamp suffix keeps successive runs of the same job from
    colliding on a still-live instance name.
    """
    import time

    slug = ''.join(c if c.isalnum() else '_' for c in job_id)[:32] or 'job'
    return f'{JOB_INSTANCE_PREFIX}{slug}_{int(time.time() * 1000)}'


def _main_chain_gate(pool, root_id):
    """Pre-park gate for the leaf-resume: ``(leaf, was_mid_turn)`` over the live pool.

    Must be called on the LIVE pool BEFORE ``park_active_stack`` (which force-halts every
    in-flight turn to IDLE BEFORE capture, so the envelope can never report the interruption
    — hence this live read). ``_force_halt_turn`` normalizes to IDLE pre-capture, so the gate
    source cannot be the captured snapshot.

    ``(leaf, was_mid_turn)``:
      * ``leaf`` — the deepest non-terminated descendant of ``root_id`` (``chain[-1]``). In the
        single-active-child nested-call shape (MAIN -> CHILD -> GRANDCHILD) this is the
        grandchild — where the parked ``call_agent`` work is waiting — so kicking it resumes
        the in-flight work without re-entering an already-blocked ancestor (kicking the root
        would restart the whole chain from the top). The leaf, never the root, is the target.
      * ``was_mid_turn`` — whether ANY instance on that chain is currently in ``ACTIVE_STATES``
        (``RUNNING``/``SLEEPING``/``COMPLETING``). Enum membership is robust: a non-enum state
        simply won't match, where a ``.name`` string compare would silently read ``None`` and
        misclassify. Scoping the scan to the root chain (not the whole pool) keeps a
        deliberately-idle main session — or an idle unrelated fleet — from triggering the kick.

    NOTE on "active" vs "non-terminated": the LEAF WALK descends to non-terminated children (a
    completed-but-not-yet-terminated sibling is still a leaf candidate), whereas the ``was_mid_turn``
    gate is the separate ``ACTIVE_STATES`` in-flight check — the two use different notions of "active".
    With several non-terminated children we take the first branch (the common nested case); parallel
    sibling branches are unsupported. The descent itself is shared with ``park_active_stack`` via
    :func:`agent_cascade.snapshot._single_active_child_chain` so the gate and the park pick the SAME leaf.
    """
    chain = snapshot._single_active_child_chain(pool.instances, root_id)
    was_mid_turn = any(
        getattr(pool.instances.get(n), 'state', None) in ACTIVE_STATES
        for n in chain
    )
    return chain[-1], was_mid_turn


def _complete_parent_call_agent(pool, parent_name: str, child_name: str, child_output: str) -> bool:
    """Close a suspended parent's open ``call_agent`` tool call with ``child_output``.

    Finds the trailing unpaired ``call_agent`` call on ``parent_name`` under its
    ``_compression_lock``, appends the matching ``FUNCTION`` result (and mirrors it
    to the parent's JSONL logger), and pops ``child_name`` from ``active_stack``.
    Returns ``True`` when an open call was closed, ``False`` otherwise.
    """
    parent_inst = pool.get_instance(parent_name)
    if parent_inst is None:
        return False
    conv = getattr(parent_inst, 'conversation', None)
    if conv is None:
        return False

    from contextlib import nullcontext
    lock = getattr(parent_inst, '_compression_lock', None)
    injected = None
    with (lock if lock is not None else nullcontext()):
        answered_ids = set()
        for m in conv:
            role = m.get('role') if isinstance(m, dict) else getattr(m, 'role', None)
            if role == FUNCTION:
                extra = (m.get('extra') if isinstance(m, dict) else getattr(m, 'extra', None)) or {}
                fid = extra.get('function_id')
                if fid:
                    answered_ids.add(fid)

        open_call_id = None
        for m in reversed(conv):
            role = m.get('role') if isinstance(m, dict) else getattr(m, 'role', None)
            if role != ASSISTANT:
                continue
            fc = m.get('function_call') if isinstance(m, dict) else getattr(m, 'function_call', None)
            if fc is None:
                continue
            fc_name = fc.get('name') if isinstance(fc, dict) else getattr(fc, 'name', None)
            if fc_name != 'call_agent':
                continue
            extra = (m.get('extra') if isinstance(m, dict) else getattr(m, 'extra', None)) or {}
            fid = extra.get('function_id')
            if fid and fid not in answered_ids:
                open_call_id = fid
                break

        if not open_call_id:
            return False

        fn_msg = Message(
            role=FUNCTION,
            name='call_agent',
            content=child_output,
            extra={'function_id': open_call_id, 'tool_success': True},
        )
        conv.append(fn_msg)
        injected = fn_msg

    # Mirror to parent's on-disk JSONL outside _compression_lock.
    loggers = getattr(pool, 'instance_loggers', None)
    if injected is not None and loggers is not None and hasattr(loggers, 'get'):
        try:
            logger_obj = loggers.get(parent_name)
            if logger_obj is not None and hasattr(logger_obj, 'log_message'):
                logger_obj.log_message({
                    'role': FUNCTION,
                    'name': 'call_agent',
                    'content': child_output,
                    'extra': injected.extra,
                    'metadata': {'instance_name': parent_name},
                })
        except Exception:
            logger.debug('[JOB] failed to log call_agent completion for %s', parent_name, exc_info=True)

    # Pop finished child from active_stack.
    exec_obj = getattr(pool, '_execution', None)
    if exec_obj is not None and hasattr(exec_obj, 'active_stack'):
        with exec_obj._state_lock:
            exec_obj.active_stack[:] = [
                entry for entry in exec_obj.active_stack if entry[0] != child_name
            ]
    return True


def _redispatch_pending_tool(pool, inst, pending) -> bool:
    """Re-dispatch a park-suspended leaf's single recorded tool call once, so its
    interrupted turn completes against its REAL result instead of a killed-close.

    Best-effort. Runs the recorded tool through the existing ``ToolDispatcher.execute_tool``
    seam off the resume thread (no full turn-loop re-entry; for a generic leaf tool it does
    not re-acquire a held slot — only ``call_agent`` spawn would, which is never the leaf's
    own pending tool). The FUNCTION result is appended under the instance's
    ``_compression_lock`` after a conversation ``function_id`` dedup scan — post-park the
    halt-set and instances are cleared by ``_clear_pool_state``, so the conversation is the
    only valid "already answered" gate. Returns True if the result is now present (recorded
    or already there); False on any failure so the caller falls back to the current
    re-drive-only behavior (never worse than before the fix).
    """
    name = pending.get('name')
    function_id = pending.get('function_id')
    arguments = pending.get('arguments')
    if not name or not function_id or name == 'call_agent':
        return False
    engine = getattr(pool, '_execution', None)
    dispatcher = getattr(engine, 'tool_dispatcher', None) if engine is not None else None
    if dispatcher is None:
        return False

    from agent_cascade.llm.schema import FUNCTION, Message
    from contextlib import nullcontext
    lock = getattr(inst, '_compression_lock', None)

    def _answered(conv) -> bool:
        for m in conv:
            role = m.get('role') if isinstance(m, dict) else getattr(m, 'role', None)
            if role == FUNCTION:
                extra = (m.get('extra') if isinstance(m, dict) else getattr(m, 'extra', None)) or {}
                if extra.get('function_id') == function_id:
                    return True
        return False

    with (lock if lock is not None else nullcontext()):
        if _answered(getattr(inst, 'conversation', None) or []):
            return True
        snapshot_conv = list(getattr(inst, 'conversation', []) or [])

    # Dispatch OFF the lock (a blocking tool must never hold the compression lock).
    try:
        result = dispatcher.execute_tool(inst, name, arguments, snapshot_conv, function_id=function_id)
    except Exception:
        logger.exception('[JOB] pending-tool re-dispatch raised for %s (call %s)',
                         inst.instance_name, name)
        return False
    if not isinstance(result, str):
        result = str(result)
    success = True
    detect = getattr(engine, '_detect_tool_result_failure', None)
    if callable(detect):
        try:
            success, _ = detect(result)
        except Exception:  # noqa: BLE001 — heuristic only; default to success on a clean return
            pass

    with (lock if lock is not None else nullcontext()):
        conv = getattr(inst, 'conversation', None)
        if conv is None or not hasattr(conv, 'append'):
            return False
        if _answered(conv):  # re-check under the lock before appending
            return True
        fn_msg = Message(
            role=FUNCTION, name=name, content=result,
            extra={'function_id': function_id, 'tool_success': success},
        )
        conv.append(fn_msg)

    # Mirror to the on-disk JSONL outside the compression lock, best-effort (coherent log).
    loggers = getattr(pool, 'instance_loggers', None)
    try:
        if loggers is not None and hasattr(loggers, 'get'):
            logger_obj = loggers.get(inst.instance_name)
            if logger_obj is not None and hasattr(logger_obj, 'log_message'):
                logger_obj.log_message({
                    'role': FUNCTION, 'name': name, 'content': result,
                    'extra': fn_msg.extra, 'metadata': {'instance_name': inst.instance_name},
                })
    except Exception:  # noqa: BLE001 — logging the recovered result is non-critical
        logger.debug('[JOB] failed to log re-dispatched tool result for %s', inst.instance_name, exc_info=True)
    return True


def resume_restored_chain(
    pool,
    leaf_name: str,
    blocking_calls: list,
    ui_cfg=None,
    *,
    send_queue=None,
    loop=None,
) -> None:
    """Resume a restored ``call_agent`` chain from ``leaf_name`` up to the root.

    Continues ``leaf_name`` without injecting a synthetic user prompt, then unwinds
    each ``blocking_calls`` edge bottom-up: saving the child's KV, closing the
    parent's open ``call_agent`` call with the child's answer, and continuing the
    parent. Streams via ``run_agent_thread_unified`` when ``send_queue`` and
    ``loop`` are provided; otherwise runs headlessly via ``execute_agent_turn``.
    """
    from agent_cascade.api_integration_pkg.runner import execute_agent_turn
    from agent_cascade.run_agent_unified import run_agent_thread_unified
    from agent_cascade import state_ops

    parent_of = {
        e['child']: e['parent']
        for e in (blocking_calls or [])
        if isinstance(e, dict) and 'child' in e and 'parent' in e
    }
    cur = leaf_name
    seen = set()
    while cur and cur not in seen and cur in pool.instances and not pool.stopped:
        seen.add(cur)
        latch = getattr(pool, '_pending_swap_event', None)
        if latch is not None and latch.is_set():
            break

        has_parent = cur in parent_of and parent_of[cur] in pool.instances
        # A park-suspended leaf carries an open pending tool call; re-dispatch it ONCE so
        # the turn completes against its real result before we drive the continuation.
        # Best-effort: on failure we fall through to the current re-drive-only behavior.
        cur_inst = pool.get_instance(cur)
        pending = getattr(cur_inst, '_pending_tool_call', None) if cur_inst is not None else None
        if pending is not None:
            if not _redispatch_pending_tool(pool, cur_inst, pending):
                logger.warning('[JOB] leaf %s pending-tool re-dispatch failed; falling back to re-drive', cur)
            if cur_inst is not None:
                try:
                    cur_inst._pending_tool_call = None  # consume: do not re-dispatch on a later pass
                except Exception:
                    pass
        if send_queue is not None and loop is not None:
            run_agent_thread_unified(
                pool=pool,
                instance_name=cur,
                system_message_content=None,
                ui_cfg=ui_cfg or {},
                send_queue=send_queue,
                loop=loop,
                preserve_active_stack=True,
                emit_done=not has_parent,
            )
        else:
            list(execute_agent_turn(pool, cur, None, ui_cfg))

        if pool.stopped or (latch is not None and latch.is_set()):
            break
        if not has_parent:
            break

        parent = parent_of[cur]
        cur_inst = pool.get_instance(cur)
        if cur_inst is not None:
            try:
                state_ops.save_instance_state(cur_inst)
            except Exception:
                logger.debug('[JOB] failed to save child KV for %s during unwind', cur, exc_info=True)
        child_out = _harvest_last_assistant(pool, cur) or '(completed)'
        if not _complete_parent_call_agent(pool, parent, cur, child_out):
            # Parent has no open call_agent (e.g., synthetic test chain): stop cleanly.
            break
        cur = parent


def run_job(
    pool,
    job_def: dict,
    payload,
    ui_cfg=None,
    effort=None,
    *,
    on_start=None,
    on_complete=None,
    send_queue=None,
    loop=None,
) -> dict:
    """Run one job to completion and guarantee main is restored afterwards.

    Sequence (main restoration is unconditional once a park succeeds):

      1. Park the active (main) stack. A ``None`` envelope means there was nothing
         parkable (empty fleet, or swap disabled) — return ``skipped`` and leave the
         pool untouched (we never mint into a half-parked pool).
      2. Mint a throwaway job instance from ``job_def`` (the new-session path),
         register it as active, and clear the swap latch — parking set it, and
         without clearing it the job's first turn would break on the turn-boundary
         gate and strand the queued prompt.
      3. Kick a single headless turn via ``execute_agent_turn``; exhausting the
         generator IS completion (``engine.run`` returned).
      4. Harvest the final assistant message as the job result.
      5. Always: park the job stack and re-activate main with ``gate_checked=True``
         so a mid-swap flag flip can't silently no-op the restore and leave the pool
         empty. This runs even when steps 2-4 raised.

    The job's ``effort`` notch (per-trigger ``effort`` override if given, else
    ``job_def['effort']``) is forced onto the live pool setting ``effort_level`` for
    the run and restored afterwards. The engine reads that setting live
    (``run_loop._effort_level``), so this reuses the existing effort machinery —
    turn caps, nesting depth, budgeting — rather than a job-local limit. The toggle
    is skipped when the pool exposes no settings object or the job defines no notch,
    leaving the dial exactly as it was.

    Args:
        pool: The live ``AgentPool``.
        job_def: A normalized job definition (``system_prompt`` / ``prompt_template``
            / ``max_turns`` / ``effort`` / ``job_id``), from :class:`~agent_cascade.job_registry.JobRegistry`.
        payload: The trigger payload; rendered into the prompt by :func:`_render_prompt`.
        ui_cfg: Optional per-run UI config forwarded to ``execute_agent_turn``.
        effort: Optional per-trigger effort notch override; when ``None`` the job
            definition's own ``effort`` is used.
        on_complete: Optional callback invoked ONCE on the worker thread, in the
            ``finally``, after the swap-back has completed (successfully or not), with
            the final result dict as its sole argument. The restored main stack's root
            id is surfaced to it as ``result['main_stack_root']`` when the restore
            succeeded, so a WebUI ``/quick`` caller can re-sync its routing identity to
            the resumed session. It runs off the caller's event loop, so any async work
            must hop back via ``asyncio.run_coroutine_threadsafe``; a raising callback
            is logged and swallowed — it can never corrupt the result or the pool.

    Returns:
        dict with ``status`` (``ok`` / ``skipped`` / ``error``); ``ok`` also carries
        ``output`` (the harvested answer, may be ``None`` if the job produced none).
    """
    from agent_cascade.api_integration import create_main_agent_instance
    from agent_cascade.api_integration_pkg.runner import execute_agent_turn

    if on_start is None and on_complete is not None:
        on_start = getattr(on_complete, '_on_start', None)
    if send_queue is None and on_complete is not None:
        send_queue = getattr(on_complete, '_send_queue', None)
    if loop is None and on_complete is not None:
        loop = getattr(on_complete, '_loop', None)

    job_id = job_def.get('job_id')

    # 0. Pre-park leaf-resume gate (BUG_0377). ``park_active_stack`` force-halts every
    # in-flight turn to IDLE *before* capture, so the envelope's captured state can never
    # say "was mid-turn" — that fact must be read off the LIVE pool now, before the park.
    # ``_resume_leaf`` is the deepest live descendant of the active-stack root (the parked
    # call_agent chain's working end); ``_resume_mid_turn`` is the recoverable-vs-idle gate.
    # Instance names are preserved verbatim on restore, so the leaf name stays valid.
    _resume_leaf = None
    _resume_mid_turn = False
    _active = getattr(pool, 'active_stack', None)
    if _active:
        try:
            _resume_leaf, _resume_mid_turn = _main_chain_gate(pool, _active[0][0])
        except Exception:
            logger.exception('[JOB] leaf-resume pre-park gate failed; skipping resume')
            _resume_leaf, _resume_mid_turn = None, False

    # 1. Park main. Nothing parkable -> abort before the swap-back finally runs.
    main_env = snapshot.park_active_stack(pool, trigger='job')
    if main_env is None:
        # park_active_stack latched the turn-boundary swap event before returning
        # None (capture-None path). Un-latch so the fleet is not stranded — mirrors
        # swap_stack's abort path (snapshot.py:2059-2061).
        latch = getattr(pool, '_pending_swap_event', None)
        if latch is not None:
            latch.clear()
        logger.debug('[JOB] no parkable active stack; job %r skipped', job_id)
        return {'status': STATUS_SKIPPED, 'reason': 'no-parkable-active-stack'}

    # From here the pool is parked+cleared; the finally MUST restore main.
    # Toggle state initialized before the try so the finally can always restore it,
    # even if the notch-set itself raises. Effort correctness (and the global dial's
    # process-wide mutation) relies on the seriality invariant: single worker + parked
    # main means no other engine turn runs during the job window (see module docstring).
    effort_ps = None
    prev_effort = None
    effort_toggled = False
    # The job run needs an un-stopped pool (execute_agent_turn short-circuits on a
    # stopped pool), so we may clear pool.stopped for the run window. Preserve the
    # prior value so the finally restores it — otherwise a pool that was stopped
    # before the job would resume with main silently running un-stopped.
    _prior_stopped = False
    stopped_toggled = False
    result = {'status': STATUS_ERROR, 'job_id': job_id}
    try:
        # Force the job's effort notch for this run; the engine reads effort_level
        # live (run_loop._effort_level), so this reuses the global effort dial. Done
        # inside the try so a settings-setter fault cannot strand the parked main.
        # A per-trigger override wins over the job's configured notch; the toggle is
        # skipped when the pool has no settings object or no notch is in play.
        effort_ps = getattr(pool, 'settings', None)
        effective_effort = effort if effort is not None else job_def.get('effort')
        if effort_ps is not None and effective_effort is not None:
            prev_effort = getattr(effort_ps, 'effort_level', None)
            effort_ps.effort_level = settings.normalize_effort_level(effective_effort)
            effort_toggled = True

        # 2. Mint the job instance (new-session pattern) and make it foreground.
        # An empty (or absent) system prompt makes the engine build the default
        # orchestrator system prompt from the agent class, so a job runs as a full
        # agent rather than being pinned to a bespoke prompt.
        created = create_main_agent_instance(
            pool=pool,
            instance_name=_job_instance_name(job_id or 'job'),
            system_message_content=(job_def.get('system_prompt') or ''),
            max_turns=job_def.get('max_turns'),
        )
        if created is None:
            logger.error('[JOB] failed to mint instance for job %r', job_id)
            result['reason'] = 'mint-failed'
        else:
            job_name = created.instance_name
            snapshot.register_active_stack(pool, job_name)
            # Parking latched the turn-boundary gate; a fresh instance (not an
            # activate_stack) must clear it or its first turn breaks immediately.
            latch = getattr(pool, '_pending_swap_event', None)
            if latch is not None:
                latch.clear()
            # Mirrors the new-session mint path (ws_handlers): a freshly minted
            # instance must not inherit a stopped pool, else execute_agent_turn
            # short-circuits. Cleared here so the headless job can run.
            if pool.stopped:
                _prior_stopped = pool.stopped
                pool.stopped = False
                stopped_toggled = True

            # 3. Run job turn — stream to WS when send_queue+loop are provided, else headless.
            if on_start is not None:
                try:
                    on_start(job_name)
                except Exception:
                    logger.exception('[JOB] on_start callback failed for %r', job_id)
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
                )
            else:
                list(execute_agent_turn(pool, job_name, prompt, ui_cfg))

            # 4. Harvest the job's answer.
            result = {
                'status': STATUS_OK,
                'job_id': job_id,
                'output': _harvest_last_assistant(pool, job_name),
            }
    except Exception:
        logger.exception('[JOB] job %r failed', job_id)
        result = {'status': STATUS_ERROR, 'job_id': job_id}
    finally:
        # 5. Swap-back guarantee: park the (now-done) job, then always restore main.
        try:
            snapshot.park_active_stack(pool, trigger='job')
        except Exception:
            logger.exception('[JOB] job-stack park during swap-back failed for %r', job_id)
        try:
            snapshot.activate_stack(pool, main_env, gate_checked=True, normalize_states=True)
            # Surface the restored main stack's root id so an on_complete consumer
            # (the WebUI /quick path) can re-sync its routing identity to the resumed
            # session. ``main_env.stack_id`` is exactly the id activate_stack re-pointed
            # the registry at; getattr-guarded so an opaque test envelope never faults
            # the restoration path.
            _main_sid = getattr(main_env, 'stack_id', None)
            if _main_sid:
                result['main_stack_root'] = _main_sid
        except Exception:
            logger.critical(
                '[JOB] MAIN RESTORE FAILED for job %r — manual recovery required',
                job_id, exc_info=True)
        # Restore the effort notch we forced for this run (best-effort, after main is
        # back so a notch-restoration fault can never mask a main-restore failure).
        if effort_toggled:
            try:
                effort_ps.effort_level = prev_effort
            except Exception:
                logger.exception('[JOB] effort notch restore failed for %r', job_id)
        # Restore the stopped state we cleared for the run window, after main is back
        # (mirroring the effort-notch restoration above). A pool stopped before the job
        # must still be stopped afterwards, so the resumed main session does not silently
        # run un-stopped. Only touched when we actually cleared it.
        if stopped_toggled:
            pool.stopped = _prior_stopped
        # 5b. Auto-resume the interrupted nested chain (BUG_0377).
        # No synthetic user prompt is injected into the leaf's conversation; the leaf
        # continues directly and unwinds any suspended call_agent parents bottom-up.
        # When WS streaming is wired (send_queue + loop), on_complete handles UI resync
        # and launches the streaming resume thread; otherwise run headlessly here.
        blocking_calls = list(getattr(getattr(main_env, 'pool_state', None), 'blocking_calls', []) or [])
        will_resume = bool(_resume_mid_turn and not pool.stopped and _resume_leaf in pool.instances)
        if will_resume and send_queue is not None and loop is not None:
            result['will_resume'] = True
            result['resume_leaf'] = _resume_leaf
            result['blocking_calls'] = blocking_calls
        elif will_resume:
            try:
                resume_restored_chain(pool, _resume_leaf, blocking_calls, ui_cfg)
            except Exception:
                logger.exception('[JOB] leaf-resume kick failed for job %r', job_id)
        # 6. Notify the caller (if any) that the job finished and the swap-back ran.
        # This is the LAST step of the finally so it fires regardless of whether the
        # job itself raised, the job-stack park failed, or main's activation failed —
        # the one thing every consumer (the WebUI /quick path above all) must be able
        # to rely on is "the foreground is back, here is what the job produced". It
        # runs on this worker thread, never the caller's event loop, so a WebUI
        # consumer hops back via run_coroutine_threadsafe; a raising callback is logged
        # and swallowed so it can never corrupt the result or the (restored) pool.
        if on_complete is not None:
            try:
                on_complete(result)
            except Exception:
                logger.exception('[JOB] on_complete callback failed for %r', job_id)

    return result


# ──────────────────────────────────────────────────────────────────────────────
# Trigger entry point + bounded LIFO worker queue
# ──────────────────────────────────────────────────────────────────────────────

#: Default cap on the trigger stack when ``settings.JOB_STACK_DEPTH`` is unavailable.
_DEFAULT_JOB_STACK_DEPTH = 8


class JobTriggerError(Exception):
    """Base class for a rejected job trigger (unknown/disabled job, or overflow)."""


class JobNotFound(JobTriggerError):
    """The requested job id is unknown or disabled."""


class JobStackFull(JobTriggerError):
    """The LIFO trigger stack is at capacity; the caller should back off (503)."""


class _JobWorker:
    """Serial LIFO executor that drains queued job triggers on a daemon thread.

    Exactly one daemon thread pops the most-recently-pushed job and runs it to
    completion via :func:`run_job` before touching the next, so a burst of triggers
    never runs two stack swaps concurrently (seriality is required for the swap
    primitives — see the module docstring). Pending jobs live in a bounded LIFO
    ``deque`` (max length ``settings.JOB_STACK_DEPTH``): a push into a full deque
    raises :class:`JobStackFull` rather than evicting, so a caller can back off
    instead of silently dropping an event. LIFO ordering matches the game-controller
    use case (a newer interrupt runs before an older queued one).
    """

    def __init__(self, pool) -> None:
        self._pool = pool
        self._depth = int(getattr(settings, 'JOB_STACK_DEPTH', _DEFAULT_JOB_STACK_DEPTH))
        self._stack = collections.deque()  # (job_id, payload, ui_cfg, effort); push/pop at the right = LIFO
        self._cv = threading.Condition()
        self._stop = False
        self._thread = threading.Thread(target=self._run, name='JobWorker', daemon=True)
        self._thread.start()

    def push(self, job_id: str, payload, ui_cfg, effort=None, on_complete=None,
             *, on_start=None, send_queue=None, loop=None) -> int:
        """Queue a trigger. Raises :class:`JobStackFull` if the stack is at capacity.

        ``effort`` is an optional per-trigger notch override carried to ``run_job``;
        ``None`` means "use the job definition's own effort". ``on_complete`` is an
        optional callback forwarded to ``run_job`` and invoked there on the worker
        thread after the swap-back; ``None`` for REST/Telegram triggers that have no
        UI to notify.

        Returns the resulting stack depth on success.
        """
        with self._cv:
            if len(self._stack) >= self._depth:
                raise JobStackFull(f'job stack full (depth {self._depth})')
            self._stack.append((job_id, payload, ui_cfg, effort, on_complete, on_start, send_queue, loop))
            self._cv.notify()
            return len(self._stack)

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._stack and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return  # clean shutdown: drop any pending queue
                job_id, payload, ui_cfg, effort, on_complete, on_start, send_queue, loop = self._stack.pop()  # LIFO: most-recent first
            job_def = _ensure_job_registry(self._pool).get(job_id)
            if job_def is None or not job_def.get('enabled', True):
                logger.debug('[JOB] queued job %r vanished/disabled; skipped', job_id)
                continue
            try:
                run_job(
                    self._pool, job_def, payload, ui_cfg,
                    effort=effort, on_start=on_start, on_complete=on_complete,
                    send_queue=send_queue, loop=loop,
                )
            except Exception:
                logger.exception('[JOB] worker run_job failed for %r', job_id)

    def stop(self, timeout: float = 2.0) -> None:
        """Signal shutdown and join the worker thread (best-effort, bounded wait)."""
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        if self._thread.is_alive():
            self._thread.join(timeout)


#: Guards lazy creation of ``pool._job_worker`` so two concurrent trigger paths
#: (e.g. two REST requests dispatched via ``asyncio.to_thread``) cannot both observe a
#: ``None`` worker and each spawn its own daemon thread. Two workers sharing one LIFO
#: stack would run two ``run_job`` swaps concurrently, breaking the seriality invariant
#: the swap primitives depend on (see module docstring). A bare read-check-write is not
#: enough: the check must be repeated under the lock.
_worker_init_lock = threading.Lock()


def _ensure_job_worker(pool) -> _JobWorker:
    """Return the pool's job worker, attaching a daemon thread on first use.

    Mirrors :func:`_ensure_job_registry`: lazily attached and persisted on the pool.
    An ``atexit`` hook requests a clean shutdown so the daemon thread is joined before
    the interpreter tears down. Double-checked under :data:`_worker_init_lock` so a
    race between two first-use triggers yields exactly one worker (and one thread).
    """
    worker = getattr(pool, '_job_worker', None)
    if worker is None:
        with _worker_init_lock:
            worker = getattr(pool, '_job_worker', None)  # re-check under lock
            if worker is None:
                worker = _JobWorker(pool)
                pool._job_worker = worker
                atexit.register(worker.stop)
    return worker


def trigger_job(
    pool,
    job_id: str,
    payload,
    ui_cfg=None,
    effort=None,
    *,
    on_complete=None,
    on_start=None,
    send_queue=None,
    loop=None,
) -> int:
    """Validate a job trigger and stack it for serial execution.

    Rejects an unknown or disabled job with :class:`JobNotFound` and an at-capacity
    stack with :class:`JobStackFull`. On success the trigger is queued and runs later,
    most-recently-triggered-first, on the worker thread. Returns the resulting stack
    depth. The trigger is non-blocking (it only validates and pushes), so callers never
    wait on the job itself. ``effort`` is an optional per-trigger notch override; when
    ``None`` the job definition's own effort is used at run time. ``on_complete`` is an
    optional callback carried to ``run_job`` and invoked there on the worker thread after
    the swap-back — the WebUI ``/quick`` path uses it to push the result and re-sync the
    session; REST and Telegram pass nothing (``None``).
    """
    job_def = _ensure_job_registry(pool).get(job_id)
    if job_def is None or not job_def.get('enabled', True):
        raise JobNotFound(f'job {job_id!r} not found or disabled')
    return _ensure_job_worker(pool).push(
        job_id, payload, ui_cfg, effort, on_complete,
        on_start=on_start, send_queue=send_queue, loop=loop,
    )


# ──────────────────────────────────────────────────────────────────────────────
# Boot reconciliation (crash-mid-job recovery)
# ──────────────────────────────────────────────────────────────────────────────


def _nearest_main_stack_id(reg) -> Optional[str]:
    """Return the id of the most recently parked non-job stack, or None.

    A crash mid-job leaves ``reg.active_stack_id`` pointing at a dead ``job-*``
    instance. The session we want back is the non-job stack whose newest snapshot
    was written last — the main stack ``run_job`` parked just before minting the
    job. Ranking each candidate stack's newest snapshot by mtime is robust across
    several parked stacks without loading every envelope; the registry only lists
    snapshots that passed integrity checks, so every resolved path is a readable
    file. ``job-*`` stacks are job personas, never a restore target, so they are
    skipped by prefix.
    """
    best_sid = None
    best_mtime = -1.0
    for stack_id in reg._snapshots:
        if _is_job_stack_id(stack_id):     # skip job personas; job-prefixed MAINS are valid targets
            continue
        path_str = reg.resolve_path(stack_id)          # newest snapshot for this stack
        if not path_str:
            continue
        try:
            mtime = os.path.getmtime(path_str)
        except OSError:                                # vanished mid-scan; try the rest
            continue
        if mtime > best_mtime:
            best_mtime, best_sid = mtime, stack_id
    return best_sid


def _reset_job_worker(pool) -> None:
    """Stop and detach any job worker attached to ``pool`` (boot hygiene).

    The worker is lazily attached on the first trigger, so at a fresh process boot
    there is none and this is a no-op — the in-memory LIFO stack is inherently
    empty. It is still cleared explicitly so a pool surviving a restart hook can
    never carry a stale daemon worker (and its queued jobs) into a new session.
    """
    worker = getattr(pool, '_job_worker', None)
    if worker is not None:
        try:
            worker.stop()
        except Exception:
            logger.exception('[JOB] failed to stop a stale job worker during boot reconciliation')
        # Drop the atexit hook so a later re-init does not stack another handler on a
        # dead worker. unregister is a no-op when stop() was never registered.
        try:
            atexit.unregister(worker.stop)
        except Exception:
            logger.exception('[JOB] failed to unregister a stale job worker atexit hook')
        pool._job_worker = None


def reconcile_job_boot(pool) -> dict:
    """Recover from a crash that left a job stack foregrounded (BUG_0377 Commit 5).

    If the previous process died while a job (not the interactive main stack) was
    active, the persisted ``active_stack_id`` still names that now-dead ``job-*``
    instance; booting straight into it would restore a throwaway job persona
    instead of the user's session. Detect that state and repoint the active pointer
    to the nearest parked main (non-job) snapshot so the ordinary boot-restore path
    resumes the session correctly. When no main snapshot exists, clear the pointer
    to a fresh start. The job worker (in-memory LIFO stack) is reset unconditionally
    on the reconciled path, and the turn-boundary swap latch is cleared so the
    resumed session's first run loop is not stopped at a turn boundary.

    Inert by design for a normal boot: when the active stack is not ``job-*`` (or
    there is no active stack) this returns immediately — no log, no pool mutation,
    no latch or worker touched. Only the crash case acts, so existing boot paths
    are byte-identical.

    Returns a result dict: ``{'reconciled': False}`` for a normal (or swap-off) boot;
    for an actual reconciliation ``{'reconciled': True, 'from', 'to', 'outcome'}``
    describing the transition (``outcome`` is ``restored-main`` or
    ``cleared-no-main-snapshot``).
    """
    if not settings.ENABLE_STACK_SWAP:
        return {'reconciled': False, 'reason': 'swap-disabled'}
    reg = snapshot.ensure_registry_loaded(pool)
    active = reg.active_stack_id
    if not _is_job_stack_id(active):
        return {'reconciled': False}   # normal boot — incl. a job-prefixed MAIN: inert, no side effects

    main_sid = _nearest_main_stack_id(reg)
    if main_sid is not None:
        reg.set_active(main_sid)
        save_active_stack_id(main_sid)
        resolved, outcome = main_sid, 'restored-main'
    else:
        reg.set_active(None)
        save_active_stack_id(None)
        resolved, outcome = None, 'cleared-no-main-snapshot'

    latch = getattr(pool, '_pending_swap_event', None)
    if latch is not None:
        latch.clear()
    _reset_job_worker(pool)

    logger.warning(
        '[JOB] boot reconciliation: prior session crashed on job stack %r (%s); active now %r',
        active, outcome, resolved)
    return {'reconciled': True, 'from': active, 'to': resolved, 'outcome': outcome}
