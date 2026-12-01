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

import json

from agent_cascade import snapshot
from agent_cascade.llm.schema import ASSISTANT
from agent_cascade.log import logger

#: Result status when nothing could be parked (no live fleet, or swap disabled):
#: the pool is left exactly as it was and no job runs.
STATUS_SKIPPED = 'skipped'
#: Result status after a job ran and its answer was harvested.
STATUS_OK = 'ok'
#: Result status when the job raised or was otherwise aborted; main is still restored.
STATUS_ERROR = 'error'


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
    return f'job-{slug}_{int(time.time() * 1000)}'


def run_job(pool, job_def: dict, payload, ui_cfg=None) -> dict:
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

    Args:
        pool: The live ``AgentPool``.
        job_def: A normalized job definition (``system_prompt`` / ``prompt_template``
            / ``max_turns`` / ``job_id``), from :class:`~agent_cascade.job_registry.JobRegistry`.
        payload: The trigger payload; rendered into the prompt by :func:`_render_prompt`.
        ui_cfg: Optional per-run UI config forwarded to ``execute_agent_turn``.

    Returns:
        dict with ``status`` (``ok`` / ``skipped`` / ``error``); ``ok`` also carries
        ``output`` (the harvested answer, may be ``None`` if the job produced none).
    """
    from agent_cascade.api_integration import create_main_agent_instance
    from agent_cascade.api_integration_pkg.runner import execute_agent_turn

    job_id = job_def.get('job_id')

    # 1. Park main. Nothing parkable -> abort before the swap-back finally runs.
    main_env = snapshot.park_active_stack(pool, trigger='job')
    if main_env is None:
        logger.debug('[JOB] no parkable active stack; job %r skipped', job_id)
        return {'status': STATUS_SKIPPED, 'reason': 'no-parkable-active-stack'}

    # From here the pool is parked+cleared; the finally MUST restore main.
    result = {'status': STATUS_ERROR, 'job_id': job_id}
    try:
        # 2. Mint the job instance (new-session pattern) and make it foreground.
        created = create_main_agent_instance(
            pool=pool,
            instance_name=_job_instance_name(job_id or 'job'),
            system_message_content=job_def.get('system_prompt', ''),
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
            if pool.stopped:
                pool.stopped = False

            # 3. Headless run — generator exhaustion == engine.run returned == done.
            prompt = _render_prompt(job_def.get('prompt_template', '{payload}'), payload)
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
            snapshot.activate_stack(pool, main_env, gate_checked=True)
        except Exception:
            logger.critical(
                '[JOB] MAIN RESTORE FAILED for job %r — manual recovery required',
                job_id, exc_info=True)

    return result
