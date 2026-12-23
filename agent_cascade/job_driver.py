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
import re
import threading
from typing import Optional

from agent_cascade import settings, snapshot
from agent_cascade.agent_instance import ACTIVE_STATES, AgentState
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


def _envelope_reissue_names(envelope, pool) -> list:
    """Restored REISSUE members present in the live pool (freeze-the-stack authority).

    The captured envelope — not the pre-park live gate — is the authority for WHO the
    re-drive driver must wake: every ``park_state == REISSUE`` member it holds. The legacy
    gate above reads ``active_stack``, which only tracks SYSTEM agents (the root/main
    agent is never appended), so a main agent parked mid-turn with no system agent
    running yields ``was_mid_turn=False`` — relying on that gate alone left every REISSUE
    member resting in its driver-owned SLEEPING forever (BUG_0494).
    """
    if not settings.park_exact_preservation_active():
        return []
    snaps = getattr(envelope, 'instances', None) or {}
    names = []
    for name, snap in snaps.items():
        if getattr(snap, 'park_state', None) != snapshot.ParkState.REISSUE.value:
            continue
        inst = pool.instances.get(name)
        # Restore keeps terminated members in ``pool.instances``; the driver skips them,
        # so counting one here would spawn a no-op driver and hold the UI ``generating``
        # latch for a member that can never be driven.
        if inst is None or getattr(inst, 'is_terminated', False):
            continue
        names.append(name)
    return names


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
                # Plain FUNCTION record: the canonical per-message key set that
                # ``_format_message`` projects (role/content/name/function_call/extra/...);
                # a per-message ``metadata`` key is the JSONL header-line shape and would be
                # dropped on the next restore/rewrite.
                logger_obj.log_message({
                    'role': FUNCTION, 'name': name, 'content': result,
                    'extra': fn_msg.extra,
                })
    except Exception:  # noqa: BLE001 — logging the recovered result is non-critical
        logger.warning('[JOB] failed to log re-dispatched tool result for %s', inst.instance_name, exc_info=True)
    return True


def _append_open_call_agent_result(parent_inst, answer: str, *,
                                   tool_success: bool = True,
                                   function_id: Optional[str] = None) -> Optional[Message]:
    """Delivery step 3-4: append the leaf's REAL answer as the parent's open ``call_agent`` result.

    ``tool_success=False`` marks a FAILURE delivery (BUG_0483 A5: the child died before
    answering) so the parent's replay distinguishes a real result from a dead-child close.

    Finds the parent's still-open ``call_agent`` and appends
    ``Message(role=FUNCTION, name='call_agent', content=answer, extra={'function_id': fid,
    'tool_success': tool_success})`` under the parent's ``_compression_lock``, deduped against a
    single ``answered`` set built under the same lock (one check — no re-scan).
    ``function_id`` pairs the delivery to a SPECIFIC open edge: a parent holding several
    ``call_agent`` calls at once needs each answer on its own edge, and the trailing call
    is not necessarily the right target. Without it, the trailing-edge scan is the
    single-edge fallback. Returns the appended Message (the JSONL mirror logs the exact
    delivered record) or ``None`` when there is nothing to answer: no matching open
    ``call_agent``, its id is already answered, or the conversation is not an appendable
    list. Appending anyway would be a dangling or duplicate FUNCTION result — an invalid
    shape on the next replay — so the caller must leave the parent open.

    Scan delta vs the capture-side dangling predicate ``snapshot._conversation_ends_dangling``:
    this scan SKIPS a plain-text trailing assistant to find an EARLIER unanswered
    ``call_agent``; that predicate reads only the trailing-most assistant. The difference is
    load-bearing (a parent may have already continued with prose since its call), so the
    scan is expressed here via ``snapshot._msg_get`` rather than reusing it.
    """
    from contextlib import nullcontext

    lock = getattr(parent_inst, '_compression_lock', None)
    with (lock if lock is not None else nullcontext()):
        conv = list(getattr(parent_inst, 'conversation', []) or [])
        answered = {
            (snapshot._msg_get(m, 'extra') or {}).get('function_id')
            for m in conv if snapshot._msg_get(m, 'role') == FUNCTION
        }
        answered.discard(None)
        if function_id is not None:
            # Pair THIS delivery to its own open edge: the assistant message whose
            # extra.function_id matches, wherever it sits in the conversation (the
            # trailing one is not necessarily the target when several calls are open).
            target = next(
                (m for m in conv
                 if snapshot._msg_get(m, 'role') == ASSISTANT
                 and snapshot._msg_get(m, 'function_call')
                 and (snapshot._msg_get(m, 'extra') or {}).get('function_id') == function_id),
                None,
            )
            fc = snapshot._msg_get(target, 'function_call') if target is not None else None
            fc_name = snapshot._msg_get(fc, 'name') if fc else None
            fid = function_id
        else:
            trailing = next(
                (m for m in reversed(conv)
                 if snapshot._msg_get(m, 'role') == ASSISTANT and snapshot._msg_get(m, 'function_call')),
                None,
            )
            fc = snapshot._msg_get(trailing, 'function_call') if trailing is not None else None
            fc_name = snapshot._msg_get(fc, 'name') if fc else None
            fid = ((snapshot._msg_get(trailing, 'extra') or {}).get('function_id')
                   if trailing is not None else None)
        if fc_name != 'call_agent' or not fid or fid in answered:
            # Not an open call_agent edge for this delivery — never append a
            # dangling/duplicate FUNCTION.
            logger.debug('[JOB] parent %s has no open call_agent edge to answer; no delivery',
                         getattr(parent_inst, 'instance_name', '?'))
            return None
        conv_obj = getattr(parent_inst, 'conversation', None)
        if conv_obj is None or not hasattr(conv_obj, 'append'):
            return None
        fn_msg = Message(
            role=FUNCTION, name='call_agent', content=answer,
            extra={'function_id': fid, 'tool_success': tool_success},
        )
        conv_obj.append(fn_msg)
    return fn_msg


def _mirror_function_record(pool, parent_name: str, fn_msg: Message) -> None:
    """Best-effort JSONL mirror of the delivered FUNCTION record (coherence contract).

    The record carries exactly the canonical per-message key set ``_format_message``
    projects (role/content/name/function_call/extra/timestamp/reasoning_blocks —
    logger/agent_instance_logger.py). No extra keys (e.g. ``metadata``): those belong
    to other line shapes and are not part of the message rows a restore reader replays.
    """
    loggers = getattr(pool, 'instance_loggers', None)
    try:
        if loggers is not None and hasattr(loggers, 'get'):
            logger_obj = loggers.get(parent_name)
            if logger_obj is not None and hasattr(logger_obj, 'log_message'):
                logger_obj.log_message({
                    'role': FUNCTION, 'name': 'call_agent',
                    'content': snapshot._msg_get(fn_msg, 'content'),
                    'extra': snapshot._msg_get(fn_msg, 'extra'),
                })
    except Exception:  # noqa: BLE001 — the mirror must never abort the delivery path
        logger.warning('[JOB] failed to mirror delivered answer for %s', parent_name, exc_info=True)


def _deliver_child_failure_to_parent(pool, parent_inst, op: dict) -> None:
    """BUG_0483 A5 (§9.5): close the parent's still-open ``call_agent`` against a DEAD child.

    When the re-drive driver finds a captured ``call_agent_child`` op whose child is gone
    (absent from the pool) or terminated at restore, the parent would otherwise hang
    forever on an open call that can never be answered. Append a FAILURE result
    (``tool_success=False``) naming the child so the parent's turn can complete, and
    mirror the record. Best-effort: no open ``call_agent`` edge for this op → no append
    (the helper's shape/dedup guard owns that), logged not raised.
    """
    child_name = snapshot._call_agent_child_name(op) or '<child>'
    answer = (f"WARNING: Sub-agent '{child_name}' failed before delivering an answer "
              f"(no live instance at restore). Closing this call_agent with a failure "
              'result — continue without it.')
    fn_msg = _append_open_call_agent_result(parent_inst, answer, tool_success=False,
                                            function_id=op.get('function_id'))
    if fn_msg is None:
        logger.warning('[PARK_RESUME] A5: parent %s has no open trailing call_agent for '
                       'dead child %s — failure delivery skipped',
                       getattr(parent_inst, 'instance_name', '?'), child_name)
        return
    _mirror_function_record(pool, getattr(parent_inst, 'instance_name', ''), fn_msg)


def _warn_park_truncated_strand(pool, leaf_name: str, parent_name: Optional[str], reason: str) -> None:
    """BUG_0471 F3b: make a barrier-truncated leaf's undelivered answer LOUD, never silent.

    When the delivery path cannot hand the leaf's answer to its parent (no parent edge,
    no deliverable answer, or no open ``call_agent`` to answer), the parent would otherwise
    keep its stale state and its dangling ``call_agent`` with nothing in the log to show
    for it. Only a BARRIER-TRUNCATED leaf is reported: for every other shape (a clean
    chain whose leaf simply has no answer, a terminated parent, a flag-off pool) the
    bail-out is by design and stays silent.

    The re-drive of a truncated leaf's interrupted turn belongs to the seamless
    park/restore driver (it needs the leaf's execution frame re-created), so this reports
    and leaves the parent as-is rather than forcing a half-resume.
    """
    leaf_inst = pool.get_instance(leaf_name)
    # BUG_0483 (§10): the ONE durable "was truncated at the barrier" trace is the
    # _park_state_before stamp. isinstance-checked so a MagicMock double (whose
    # getattr auto-creates a truthy mock) cannot fire the warning leg.
    from agent_cascade.agent_instance import AgentState
    if not isinstance(getattr(leaf_inst, '_park_state_before', None), AgentState):
        return
    logger.warning(
        '[JOB] leaf %s was park-truncated and its answer could not be delivered to %s '
        '(%s); parent left with its open call_agent for the seamless park/restore re-drive.',
        leaf_name, parent_name or '<no parent edge>', reason,
    )


def _harvest_deliverable_answer(pool, leaf_inst, leaf_name: str):
    """The leaf's deliverable finished answer, or ``None`` when it has none.

    Single source of truth for the harvest + validity filter, shared by the
    positive delivery path (:func:`_deliver_leaf_answer_to_parent`) and the
    BUG_0483 capture-side harvest (``snapshot._capture_prepared_child_ops``), so
    both accept exactly the same answers. A placeholder harvest — empty, the
    swap-suppressed empty string, or a "WARNING: ... no text output" fallback —
    is not an answer. The conversation copy is taken under the leaf's own
    ``_compression_lock``.
    """
    from agent_cascade.compression.helpers import extract_instance_output
    from contextlib import nullcontext

    leaf_lock = getattr(leaf_inst, '_compression_lock', None)
    with (leaf_lock if leaf_lock is not None else nullcontext()):
        leaf_conv = list(getattr(leaf_inst, 'conversation', []) or [])
    answer = extract_instance_output(leaf_conv, leaf_name, pool=pool, instance=leaf_inst)
    if not answer or not answer.strip() or answer.startswith('WARNING:'):
        return None
    return answer


def _deliver_leaf_answer_to_parent(pool, leaf_name: str, blocking_calls: list[dict], ui_cfg,
                                   *, send_queue=None, loop=None) -> None:
    """BUG_0471 F2: deliver the finished leaf's REAL answer into its parent's still-open
    ``call_agent``, then drive the parent so the chain unwinds bottom-up.

    The re-drive driver (``park_resume``) kicks only the leaf via ``run_agent_thread_unified`` /
    ``execute_agent_turn``, which bypass ``run_child_core`` — the sole path that ever
    wrote a child's result into the parent's ``call_agent`` FUNCTION slot. Without this
    step the parent's open ``call_agent`` dangles forever: the leaf's finished answer
    has no delivery target (the BUG_0471 stranding).

    Contract (plan change C):
      1. resolve ``leaf_name``'s parent edge from the persisted ``blocking_calls``;
      2. harvest the leaf's finished answer (``extract_instance_output``);
      3. find the parent's open ``call_agent`` paired to this edge by
         ``function_id`` when the edge carries one, else its still-open TRAILING
         ``call_agent`` (older envelopes); if there is no such open call (already
         answered, a different tool, or absent) do NOTHING — never append a dangling
         or duplicate FUNCTION result;
      4. append the REAL answer as that call's ``FUNCTION`` result (mirrors
         ``_inject_killed_tool_result``'s pairing shape, under the parent's
         ``_compression_lock`` with answered-id dedup);
      5. drive the parent so it continues past the call; if the parent itself sits on a
         parked parent edge, recurse — the whole chain resolves bottom-up.

    Gated on ``ENABLE_STACK_SWAP``: with the flag off nothing parks/restores and the
    swap-interrupted chain shapes never arise, so this is a no-op (byte-identity).
    """
    if not settings.ENABLE_STACK_SWAP:
        return

    from agent_cascade.api_integration_pkg.runner import execute_agent_turn
    from agent_cascade.run_agent_unified import run_agent_thread_unified
    from contextlib import nullcontext

    edge = next(
        (e for e in (blocking_calls or [])
         if isinstance(e, dict) and e.get('child') == leaf_name and e.get('parent')),
        None,
    )
    parent_name = edge.get('parent') if edge is not None else None
    # The edge's own function_id when it carries one: pairs THIS answer to its
    # own open call_agent edge (a parent holding several simultaneously-open
    # children needs each answer on its own edge). None (older envelope) falls
    # through to the trailing-edge scan unchanged.
    edge_fid = edge.get('function_id') if edge is not None else None
    if parent_name is None:
        _warn_park_truncated_strand(pool, leaf_name, None, 'no parent edge in blocking_calls')
        return
    parent_inst = pool.get_instance(parent_name)
    leaf_inst = pool.get_instance(leaf_name)
    if parent_inst is None or leaf_inst is None or getattr(parent_inst, 'is_terminated', False):
        _warn_park_truncated_strand(
            pool, leaf_name, parent_name,
            'parent or leaf missing/terminated at delivery time')
        return

    # 2. Harvest the leaf's finished answer (the shared helper reads the
    # conversation under the leaf's compression lock and applies the same validity
    # filter the capture-side harvest uses). A placeholder harvest — empty, the
    # swap-suppressed empty string, or a "WARNING: ... no text output" fallback —
    # is not an answer; never deliver one.
    answer = _harvest_deliverable_answer(pool, leaf_inst, leaf_name)
    if answer is None:
        # Accepted limitation (BUILD Minor #2): a REAL leaf answer that legitimately
        # begins with "WARNING:" is indistinguishable from the terminated-turn
        # fallback, so it is rejected here too — the parent is left open rather
        # than delivered a wrong/garbled answer.
        logger.debug('[JOB] leaf %s produced no deliverable answer; parent %s left open',
                     leaf_name, parent_name)
        _warn_park_truncated_strand(pool, leaf_name, parent_name, 'no deliverable answer')
        return

    # 3-4. Append the answer under the parent's open call_agent — paired to this
    # edge's function_id when present, else the still-open trailing one (the scan +
    # pairing live in the helper — see its docstring for the delta vs
    # snapshot._conversation_ends_dangling), then mirror the delivered record to the
    # parent's JSONL log (best-effort; WARNING on failure — the mirror is
    # coherence-load-bearing, a silent miss re-strands the chain).
    fn_msg = _append_open_call_agent_result(parent_inst, answer, function_id=edge_fid)
    if fn_msg is None:
        _warn_park_truncated_strand(pool, leaf_name, parent_name,
                                    'parent has no open call_agent edge for this delivery')
        return
    _mirror_function_record(pool, parent_name, fn_msg)

    # 5. Drive the parent so it continues past the (now answered) call.
    parent_has_parent = any(
        isinstance(e, dict) and e.get('child') == parent_name
        for e in (blocking_calls or [])
    )
    # The restore path leaves the parent in a stale live state with NO live thread
    # (Phase 5d re-blocks parents RUNNING; a swap-preserved ancestor restores SLEEPING).
    # Clear it to IDLE so the engine's IDLE->RUNNING entry guard (run_loop._run_preflight)
    # accepts the continuation kick — the same stale-state semantics as
    # snapshot._normalize_restored_run_states.
    state_lock = getattr(parent_inst, '_state_lock', None)
    with (state_lock if state_lock is not None else nullcontext()):
        if parent_inst.state in ACTIVE_STATES:
            parent_inst.state = AgentState.IDLE
    try:
        if send_queue is not None and loop is not None:
            run_agent_thread_unified(
                pool=pool,
                instance_name=parent_name,
                system_message_content=None,
                ui_cfg=ui_cfg or {},
                send_queue=send_queue,
                loop=loop,
                preserve_active_stack=True,
                emit_done=not parent_has_parent,
            )
        else:
            list(execute_agent_turn(pool, parent_name, None, ui_cfg))
    except Exception:  # noqa: BLE001 — a failed kick must not undo the delivered answer
        logger.exception('[JOB] parent continuation kick failed for %s (answer already delivered)',
                         parent_name)
        # Intentional bare return: skip the bottom-up cascade — never cascade off a half-kick.
        return
    # 5b. Bottom-up cascade: if the parent itself was parked on a parent edge, deliver
    # ITS finished answer upward once its continuation completes.
    if parent_has_parent:
        _deliver_leaf_answer_to_parent(pool, parent_name, blocking_calls, ui_cfg,
                                       send_queue=send_queue, loop=loop)


def run_job(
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
        # An empty (or absent) system prompt loads the assigned agent class's soul
        # file at mint (BUG_0497), so a job runs as that class's full agent rather
        # than being pinned to a bespoke prompt or a generic default.
        # Resolve the class to mint: per-trigger/schedule override > job_def's own
        # agent_class (persisted by _normalize_job_def) > global settings default > literal.
        # Case preserved; empty values fall through (see quickjob_solo.run_solo_job).
        job_agent_class = (
            agent_class
            or job_def.get('agent_class')
            or getattr(settings, 'QUICK_JOB_AGENT_CLASS', 'generalist')
            or 'generalist'
        ).strip() or 'generalist'
        mint_kwargs = {
            'pool': pool,
            'instance_name': _job_instance_name(job_id or 'job'),
            'system_message_content': (job_def.get('system_prompt') or ''),
            'max_turns': job_def.get('max_turns'),
        }
        # Always forward the resolved class (see quickjob_solo.run_solo_job / BUG_0524).
        # The prior guard skipped 'orchestrator' and relied on create_main_agent_instance's
        # own default, a constant independent of the user's selection that can drift.
        mint_kwargs['agent_class'] = job_agent_class
        created = create_main_agent_instance(**mint_kwargs)
        if created is None:
            logger.error('[JOB] failed to mint instance for job %r', job_id)
            result['reason'] = 'mint-failed'
        else:
            job_name = created.instance_name
            snapshot.register_active_stack(job_name)
            # BUG_0388: register is telemetry-blind, so the collector would otherwise
            # keep recording this job's turns into main's file/aggregates (the finally's
            # activate_stack(main_env) is an idempotent no-op because the collector never
            # moved off main). Re-point to the job so it gets its own keyed file; the
            # finally's activate_stack(main_env) then re-keys cleanly back to main.
            snapshot.attach_active_stack_telemetry(pool, job_name)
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
                    bump_generation=False,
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
            # Headless swap-back: hand the frozen chain to the re-drive driver at
            # activation (it is the sole wake source for REISSUE members). On the
            # WS-wired path the streaming driver is spawned in 5b below, so the
            # activation-side driver must NOT fire there — that would double-drive.
            snapshot.activate_stack(pool, main_env, gate_checked=True, normalize_states=True,
                                    resume_on_activate=(send_queue is None or loop is None))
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
        # 5b. Auto-resume the interrupted nested chain (BUG_0483 §10: the SOLE wake
        # source is the park_resume re-drive driver — resume_restored_chain is deleted).
        # No synthetic user prompt is injected into the leaf's conversation; the driver
        # re-enters each member's ledger ops and unwinds any open call_agent parents
        # bottom-up. Headless: activate_stack above already spawned the driver at
        # activation (resume_on_activate); WS-wired (send_queue + loop): spawn it here
        # so the streaming kick stays ordered, and on_complete only does the UI resync.
        blocking_calls = list(getattr(getattr(main_env, 'pool_state', None), 'blocking_calls', []) or [])
        # The envelope's REISSUE set is the authority for whether (and whom) to drive.
        # Fall back to the legacy live gate only for its leaf NAME when the envelope is
        # opaque (test doubles) or the freeze gate is off.
        reissue_names = _envelope_reissue_names(main_env, pool)
        resume_leaf = (_resume_leaf if _resume_leaf in pool.instances
                       else (reissue_names[0] if reissue_names else None))
        will_resume = bool(
            not pool.stopped
            and resume_leaf is not None
            and (reissue_names or _resume_mid_turn)
        )
        if will_resume and send_queue is not None and loop is not None:
            result['will_resume'] = True
            result['resume_leaf'] = resume_leaf
            result['blocking_calls'] = blocking_calls
            if settings.park_exact_preservation_active():
                # The driver owns the UI ``generating`` latch release —
                # hand the WS consumer an event that is set exactly once when the
                # drive settles (spawn failure sets it up front: nothing to wait
                # for, and the latch must not strand).
                resume_done = threading.Event()
                result['resume_done'] = resume_done
                try:
                    from agent_cascade import park_resume
                    park_resume.spawn_resume_driver(
                        pool, main_env, ui_cfg=ui_cfg,
                        send_queue=send_queue, loop=loop,
                        on_complete=resume_done.set)
                except Exception:
                    resume_done.set()
                    logger.exception('[JOB] resume-driver spawn failed for job %r', job_id)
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
             *, on_start=None, send_queue=None, loop=None, solo=False, agent_class=None) -> int:
        """Queue a trigger. Raises :class:`JobStackFull` if the stack is at capacity.

        ``effort`` is an optional per-trigger notch override carried to the runner;
        ``None`` means "use the job definition's own effort". ``agent_class`` is an
        optional per-trigger soul override (same semantics: ``None`` -> the job def's
        own / the global default). ``on_complete`` is an
        optional callback forwarded to the runner and invoked there on the worker
        thread after the job settles; ``None`` for REST/Telegram triggers that have no
        UI to notify. ``solo`` selects the parent-less solo quick-job runner
        (:func:`agent_cascade.quickjob_solo.run_solo_job`) instead of the park/swap
        :func:`run_job`; ``False`` (default) keeps the legacy park path byte-for-byte.

        Returns the resulting stack depth on success.
        """
        with self._cv:
            if len(self._stack) >= self._depth:
                raise JobStackFull(f'job stack full (depth {self._depth})')
            self._stack.append((job_id, payload, ui_cfg, effort, on_complete, on_start, send_queue, loop, solo, agent_class))
            self._cv.notify()
            return len(self._stack)

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._stack and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return  # clean shutdown: drop any pending queue
                (job_id, payload, ui_cfg, effort, on_complete, on_start,
                 send_queue, loop, solo, agent_class) = self._stack.pop()  # LIFO: most-recent first
            job_def = _ensure_job_registry(self._pool).get(job_id)
            if job_def is None or not job_def.get('enabled', True):
                logger.debug('[JOB] queued job %r vanished/disabled; skipped', job_id)
                continue
            try:
                if solo:
                    from agent_cascade.quickjob_solo import run_solo_job
                    run_solo_job(
                        self._pool, job_def, payload, ui_cfg,
                        effort=effort, on_start=on_start, on_complete=on_complete,
                        send_queue=send_queue, loop=loop, agent_class=agent_class,
                    )
                else:
                    run_job(
                        self._pool, job_def, payload, ui_cfg,
                        effort=effort, on_start=on_start, on_complete=on_complete,
                        send_queue=send_queue, loop=loop, agent_class=agent_class,
                    )
            except Exception:
                logger.exception('[JOB] worker run failed for %r (solo=%s)', job_id, solo)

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


def _nearest_main_stack_id(pool) -> Optional[str]:
    """Return the id of the most recently parked non-job stack, or None.

    A crash mid-job leaves the persisted ``active_stack_id`` pointing at a dead
    ``job-*`` instance. The session we want back is the non-job stack whose newest
    embedded state was written last — the main stack ``run_job`` parked just before
    minting the job. Since BUG_0478 the candidate stacks are the ROOT session files
    carrying a non-empty ``stack_state``; ranking each candidate by its manifest
    mtime is robust across several parked stacks without loading every envelope.
    ``job-*`` stacks are job personas, never a restore target, so they are skipped
    by prefix.
    """
    from agent_cascade.snapshot import _iter_root_session_files

    best_sid = None
    best_mtime = -1.0
    for path, sf in _iter_root_session_files(pool):
        raw = sf.stack_state
        if not isinstance(raw, dict) or not raw:
            continue
        stack_id = raw.get('stack_id') or sf.instance_name
        if _is_job_stack_id(stack_id):  # skip job personas; job-prefixed MAINS are valid targets
            continue
        try:
            mtime = path.stat().st_mtime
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
    from agent_cascade.session_state_store import load_active_stack_id
    active = load_active_stack_id() or None
    if not _is_job_stack_id(active):
        return {'reconciled': False}   # normal boot — incl. a job-prefixed MAIN: inert, no side effects

    main_sid = _nearest_main_stack_id(pool)
    if main_sid is not None:
        save_active_stack_id(main_sid)
        resolved, outcome = main_sid, 'restored-main'
    else:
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
