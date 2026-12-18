"""Stream-update broadcasting helpers (moved verbatim from api_integration.py).

Phase 3b pure-move refactor. ``broadcast_stream_update`` calls
``build_stream_update_from_pool`` (state_builder) and ``_put_stream_update`` (this module).
"""

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent_cascade.agent_pool import AgentPool
from agent_cascade.api_integration_pkg.cache import _STREAM_TOKEN_STATS_CACHE_MAXSIZE, _cache_mgr
from agent_cascade.api_integration_pkg.state_builder import build_stream_update_from_pool
from agent_cascade.llm.schema import Message
from agent_cascade.log import logger
from agent_cascade.settings import STREAM_FORCE_FULL_INTERVAL

# ────────────────────────────────────────────────────────────────────────────
# FORCE_FULL time-based tracker (replaces tick_num % 100)
# Keyed by instance name; value = monotonic timestamp of last force_full push.
# Module-level so no caller changes are needed — broadcast_stream_update looks
# up/updates internally. Default 0.0 means "force on first call".
# Lock protects concurrent access from multiple worker threads + event loop.
# Stale entries (instance not seen for >5 min) are evicted lazily to prevent
# unbounded growth with high instance churn (security agents, temp workers).
# ────────────────────────────────────────────────────────────────────────────
_last_force_full: Dict[str, float] = {}
_last_force_full_lock = threading.Lock()
# Seconds between periodic full (force_full) frames per instance — configurable via
# AGENT_CASCADE_STREAM_FORCE_FULL_INTERVAL (see agent_cascade.settings).
_FORCE_FULL_INTERVAL = STREAM_FORCE_FULL_INTERVAL
_FORCE_FULL_STALE_SECS = 300.0  # Evict entries not updated in 5 minutes


def clear_force_full_timer(instance_name: str) -> None:
    """Remove the force_full timer entry for an instance (call on dismiss/restart).

    This ensures the next broadcast after a restart gets a force_full immediately
    instead of waiting up to 60s for the stale timer to expire.
    """
    with _last_force_full_lock:
        _last_force_full.pop(instance_name, None)


def _evict_stale_force_full_entries(now_mono: float) -> None:
    """Lazily evict entries older than _FORCE_FULL_STALE_SECS. Called under lock."""
    stale = [k for k, v in _last_force_full.items() if now_mono - v > _FORCE_FULL_STALE_SECS]
    for k in stale:
        del _last_force_full[k]


# Rate-limiter for queue-full warnings (warn at most once every 5s).
# No lock needed: _put_stream_update runs on the event loop thread (single-threaded).
_qf_last_warn: float = 0.0

# Last time stale force_full entries were evicted (monotonic)
_last_force_full_evict_time: float = 0.0


# ────────────────────────────────────────────────────────────────────────────
# STREAMING BACKLOG PROBE — TEMPORARY DIAGNOSTIC (evidence-gathering only)
# Set False / remove after diagnosis. When False, nothing below is logged and
# there is no measurable overhead. See reports/streaming_backend_probe_HOWTO.md
# ────────────────────────────────────────────────────────────────────────────
# Streaming backlog probe — code retained for per-instance "weird mode" diagnosis.
# Enable via env var STREAM_BACKEND_DEBUG=1/true/yes/on (case-insensitive) so it can be
# toggled from launch scripts without editing this file. Defaults to False (no-op, zero
# overhead). See reports/stream_probe_backend_HOWTO.md. Probe state is self-cleaning and a
# no-op when off.
def _env_flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ('1', 'true', 'yes', 'on')


STREAM_BACKEND_DEBUG = _env_flag('STREAM_BACKEND_DEBUG', False)

_PROBE_LOCK = threading.Lock()
_PROBE_STATE: dict = {}
# Wall-clock of the most recent probe record per instance, used to detect
# inter-tick GAPS (a "weird mode" stall shows up as a large gap between two
# broadcast calls for the SAME instance while other instances keep streaming).
_PROBE_LAST_WALL: dict = {}
# Stale-entry eviction so _PROBE_STATE/_PROBE_LAST_WALL don't grow unbounded
# over long runs with many agent instances. An instance not seen for more than
# _PROBE_STALE_SECS is considered dead and removed from BOTH dicts. Cleanup is
# opportunistic (see _probe_record): only when the dict grows past a small
# threshold OR at most once per ~_PROBE_CLEANUP_INTERVAL_SECS wall-clock.
_PROBE_STALE_SECS = 60.0
_PROBE_CLEANUP_INTERVAL_SECS = 30.0
_PROBE_CLEANUP_SIZE_THRESHOLD = 64
_probe_last_cleanup_wall: float = 0.0


def _probe_get_logger():
    """Lazily build a dedicated logger that writes ONLY to the probe file.

    Kept separate from the app's main ``logger`` so probe lines never pollute
    console.log. Safe to call from any thread (idempotent, lock-guarded).
    """
    global _PROBE_LOCK
    if not STREAM_BACKEND_DEBUG:
        return None
    try:
        import logging

        # streaming.py is at <root>/agent_cascade/api_integration_pkg/streaming.py
        project_root = Path(__file__).resolve().parent.parent.parent
        log_dir = project_root / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        # Instance-suffixed filename (matches the app logger's console_{instance_id}.log
        # convention) so concurrent instances with the probe enabled don't collide on one
        # shared file. get_instance_suffix() returns '_<id>' (with underscore) or ''. Lazy
        # import avoids the __init__ → agent → log → instance_id cycle.
        try:
            from agent_cascade.instance_id import get_instance_suffix
            _suffix = get_instance_suffix()
        except Exception:
            _suffix = ''
        probe_filename = f'stream_probe_backend{_suffix}.log'
        probe_logger = logging.getLogger('stream_probe_backend')
        if not probe_logger.handlers:  # idempotent
            probe_logger.setLevel(logging.INFO)
            fh = logging.FileHandler(str(log_dir / probe_filename), encoding='utf-8', delay=True)
            fh.setFormatter(logging.Formatter('%(asctime)s.%(msecs)03d %(message)s', datefmt='%H:%M:%S'))
            probe_logger.addHandler(fh)
            probe_logger.propagate = False  # never leak into the root/main logger
        return probe_logger
    except Exception:
        return None


def _probe_record(instance_name: str, t_yield, t_enqueue: float, resp_len: int, is_streaming_tick: bool,
                  len_changed: bool, qsize) -> None:
    """Record one broadcast timing sample. NON-SPAMMY by design:

      * logs a line only when yield_to_enqueue_ms > 100 (meaningful backend delay),
        OR every 50th broadcast as a heartbeat with running max/avg;
      * logs a single "BACKLOG DETECTED" line on a <50ms -> >500ms jump;
      * hard-caps output at ~1 line/sec per instance so a pathological case
        can never flood the file.

    This function only READS and LOGS — it must never raise into the caller.
    """
    if not STREAM_BACKEND_DEBUG or t_yield is None:
        return
    try:
        delay_ms = (t_enqueue - t_yield) * 1000.0
        now_wall = time.time()
        # Producer thread identity — each instance should have its OWN producer
        # thread; if a "weird" instance shares/loses its thread that's a clue.
        tid = threading.get_ident()
        with _PROBE_LOCK:
            st = _PROBE_STATE.get(instance_name)
            if st is None:
                st = {
                    'count': 0,
                    'sum_ms': 0.0,
                    'max_ms': 0.0,
                    'prev_delay_ms': None,
                    'last_log_wall': 0.0,
                    'max_gap_ms': 0.0,
                    'tid': tid
                }
                _PROBE_STATE[instance_name] = st

            # ── Inter-tick GAP detection (KEY for "weird mode") ──────────────
            # gap_ms = wall-clock since this instance's PREVIOUS broadcast call.
            # A healthy streaming instance ticks every ~100ms; a stalled one
            # shows a multi-second gap while OTHER instances keep ticking.
            prev_wall = _PROBE_LAST_WALL.get(instance_name)
            # First tick: no previous wall-clock to measure a gap against. The
            # -1 sentinel is "not yet measurable" — skip the max update so it
            # can't poison max_gap_ms, and log 0 instead of a negative value.
            if prev_wall is None:
                gap_ms = -1.0
            else:
                gap_ms = (now_wall - prev_wall) * 1000.0
                if gap_ms > st['max_gap_ms']:
                    st['max_gap_ms'] = gap_ms
            # Flag a large inter-tick gap (>1.5s) as a potential stall event.
            gap_stall = (gap_ms >= 1500.0)

            st['count'] += 1
            st['sum_ms'] += delay_ms
            if delay_ms > st['max_ms']:
                st['max_ms'] = delay_ms

            # Backlog detection: a sharp jump from <50ms to >500ms → one line.
            backlog = (st['prev_delay_ms'] is not None and st['prev_delay_ms'] < 50.0 and delay_ms > 500.0)

            # Sampling / threshold gating.
            heartbeat = (st['count'] % 50 == 0)
            over_thresh = (delay_ms > 100.0)
            should_log = backlog or heartbeat or over_thresh or gap_stall

            if should_log:
                avg_ms = st['sum_ms'] / st['count']
                # Rate cap: ~1 line/sec per instance (backlog/gap-stall bypass).
                if not (backlog or gap_stall) and (now_wall - st['last_log_wall']) < 1.0:
                    pass  # suppress this sample to keep output non-spammy
                else:
                    tag = ('BACKLOG ' if backlog else '') + ('GAPSTALL ' if gap_stall else '')
                    _log_probe(f"{tag}inst={instance_name} tid={tid % 100000} "
                               f"yield_to_enqueue_ms={delay_ms:.1f} avg={avg_ms:.1f} max={st['max_ms']:.1f} "
                               f"gap_ms={max(0.0, gap_ms):.0f} max_gap_ms={st['max_gap_ms']:.0f} "
                               f"n={st['count']} resp_len={resp_len} tick={int(is_streaming_tick)} "
                               f"len_chg={int(len_changed)} qsize={qsize}")
                    st['last_log_wall'] = now_wall

            st['prev_delay_ms'] = delay_ms
            _PROBE_LAST_WALL[instance_name] = now_wall

            # Opportunistic stale-entry eviction (see _PROBE_STALE_SECS). Runs
            # here while already holding _PROBE_LOCK; kept cheap — only when the
            # dict has grown past a small threshold OR at most once per ~30s.
            global _probe_last_cleanup_wall
            if (len(_PROBE_STATE) > _PROBE_CLEANUP_SIZE_THRESHOLD or
                (now_wall - _probe_last_cleanup_wall) >= _PROBE_CLEANUP_INTERVAL_SECS):
                _probe_last_cleanup_wall = now_wall
                stale_cutoff = now_wall - _PROBE_STALE_SECS
                # Evict instances whose most recent activity is older than the
                # cutoff. Remove from BOTH dicts to keep them consistent.
                for name in list(_PROBE_STATE.keys()):
                    last_activity = max(
                        _PROBE_LAST_WALL.get(name, 0.0),
                        _PROBE_STATE[name].get('last_log_wall', 0.0),
                    )
                    if last_activity < stale_cutoff:
                        del _PROBE_STATE[name]
                        _PROBE_LAST_WALL.pop(name, None)
    except Exception:
        pass  # probe must never break the broadcast path


# ── LLM SSE chunk-cadence probe (gated on STREAM_BACKEND_DEBUG) ──────────────
# Keyed by a PER-STREAM token (uuid) passed from oai._chat_stream, so concurrent
# streams on the SAME model don't interleave/corrupt state. Tracks the
# inter-arrival gap of real SSE chunks so we can tell "LLM not streaming
# incrementally" (one big burst at the end → huge final gap) from "streaming
# fine but broadcast delayed" (steady small gaps). Non-spammy: logs on a large
# gap (>1.5s, bypasses rate cap), every 20th chunk (rate-capped ~1 line/sec),
# and once at stream end via _probe_llm_flush.
_PROBE_LLM_STATE: dict = {}


def _probe_llm_chunk(stream_id: str, model_name: str) -> None:
    """Record one real SSE chunk arrival for the given stream. No-op when disabled."""
    if not STREAM_BACKEND_DEBUG or not stream_id:
        return
    try:
        now_wall = time.time()
        with _PROBE_LOCK:
            st = _PROBE_LLM_STATE.get(stream_id)
            if st is None:
                st = {
                    'count': 0,
                    'last_wall': None,
                    'max_gap_ms': 0.0,
                    'sum_gap_ms': 0.0,
                    'last_log_wall': 0.0,
                    'model': model_name
                }
                _PROBE_LLM_STATE[stream_id] = st
            gap_ms = (now_wall - st['last_wall']) * 1000.0 if st['last_wall'] is not None else -1.0
            st['last_wall'] = now_wall
            st['count'] += 1
            if gap_ms > 0:
                st['sum_gap_ms'] += gap_ms
                if gap_ms > st['max_gap_ms']:
                    st['max_gap_ms'] = gap_ms

            big_gap = (gap_ms >= 1500.0)
            periodic = (st['count'] % 20 == 0)
            # Big-gap events are critical signal → always log (bypass rate cap).
            # Periodic heartbeats are rate-capped to ~1 line/sec.
            if big_gap or (periodic and (now_wall - st['last_log_wall']) >= 1.0):
                avg_gap = st['sum_gap_ms'] / max(1, st['count'] - 1)
                _log_probe(f"{'LLMGAP ' if big_gap else ''}llm_chunk stream={stream_id} model={model_name} "
                           f"gap_ms={gap_ms:.0f} avg_gap_ms={avg_gap:.0f} max_gap_ms={st['max_gap_ms']:.0f} "
                           f"chunks={st['count']}")
                st['last_log_wall'] = now_wall
    except Exception:
        pass  # probe must never break the LLM stream path


def _probe_llm_flush(stream_id: str, model_name: str) -> None:
    """Log a final summary for one completed LLM stream, then reset its state."""
    if not STREAM_BACKEND_DEBUG or not stream_id:
        return
    try:
        with _PROBE_LOCK:
            st = _PROBE_LLM_STATE.pop(stream_id, None)
            if st is not None and st['count'] > 0:
                avg_gap = st['sum_gap_ms'] / max(1, st['count'] - 1)
                # A healthy stream has small steady gaps; a burst-at-end shows a
                # huge max_gap with low chunk count. This line is the summary.
                _log_probe(f"LLMDONE stream={stream_id} model={model_name} chunks={st['count']} "
                           f"avg_gap_ms={avg_gap:.0f} max_gap_ms={st['max_gap_ms']:.0f}")
    except Exception:
        pass


def _log_probe(msg: str) -> None:
    """Emit one probe line, guarding against a failed logger (returns None)."""
    lg = _probe_get_logger()
    if lg is not None:
        lg.info(msg)


_qf_last_warn: float = 0.0
_hw_last_warn: float = 0.0


def _extract_stream_event_instances(event: Any) -> set:
    """Return instance names affected by a stream_update event.

    Real stream_update frames carry ``agent_instances`` (all serialized instances) and no
    top-level ``instance`` key; legacy/test payloads may carry ``instance``. Both are
    accepted so queue-purge recovery can clear the real force_full timers.
    """
    if not isinstance(event, dict):
        return set()
    names = set()
    inst = event.get('instance')
    if isinstance(inst, str) and inst:
        names.add(inst)
    agent_instances = event.get('agent_instances')
    if isinstance(agent_instances, dict):
        names.update(name for name in agent_instances.keys() if isinstance(name, str) and name)
    return names


async def _put_stream_update(queue: 'asyncio.Queue', event: dict) -> None:
    """Put a stream_update event onto the queue, dropping it if full.

    This helper is used with run_coroutine_threadsafe to push events from
    the agent thread into the async send_queue. It calls put_nowait() directly
    (synchronous) so stale stream_updates are dropped rather than blocking
    the agent thread.

    NOTE: The function is marked 'async' solely so it can be scheduled via
    run_coroutine_threadsafe from worker threads — that API requires a coroutine.
    QueueFull is caught inside the event loop and never propagated to caller.

    Emits a rate-limited warning (max once per 5s) when events are dropped
    due to queue saturation, so operators can diagnose stale-UI issues.
    """
    global _qf_last_warn, _hw_last_warn
    if queue.maxsize > 0:
        if queue.qsize() >= int(queue.maxsize * 0.75):
            now = time.monotonic()
            if now - _hw_last_warn >= 5.0:
                logger.warning(
                    '[STREAM_QUEUE] WS send queue high-watermark reached: %d/%d (>=75%% capacity). Slow client or network backlog suspected.',
                    queue.qsize(),
                    queue.maxsize,
                )
                _hw_last_warn = now

    try:
        queue.put_nowait(event)  # Synchronous, raises QueueFull if full
    except asyncio.QueueFull:
        now = time.monotonic()

        # Self-healing recovery:
        # Purge stale intermediate stream_update deltas to unclog the queue,
        # preserving critical structural events (done, dismissal, state, approvals).
        purged_count = 0
        purged_instances = set()
        non_stream_events = []
        while not queue.empty():
            try:
                item = queue.get_nowait()
                if isinstance(item, dict) and item.get('type') == 'stream_update':
                    purged_count += 1
                    purged_instances.update(_extract_stream_event_instances(item))
                else:
                    non_stream_events.append(item)
            except asyncio.QueueEmpty:
                break

        # Re-insert preserved non-stream events (guaranteeing they fit)
        maxsize = queue.maxsize if hasattr(queue, 'maxsize') and queue.maxsize > 0 else len(non_stream_events) + 1
        room = maxsize - 1  # reserve 1 slot for the current event
        if len(non_stream_events) > room:
            dropped = non_stream_events[:len(non_stream_events) - room]
            logger.error(
                '[STREAM_QUEUE] recovery: dropped %d oldest structural event(s) to fit preserved events. Types: %s',
                len(dropped),
                [e.get('type', '?') if isinstance(e, dict) else type(e).__name__ for e in dropped],
            )
            non_stream_events = non_stream_events[len(dropped):]

        for item in non_stream_events:
            queue.put_nowait(item)

        # Reset force_full timer for any affected instances so the very next broadcast
        # sends a full authoritative snapshot rather than a broken delta.
        purged_instances.update(_extract_stream_event_instances(event))

        for inst in purged_instances:
            clear_force_full_timer(inst)

        if now - _qf_last_warn >= 5.0:
            logger.warning(
                '[STREAM_QUEUE] WS send queue FULL (maxsize=%d) — purged %d stale stream_update delta(s) '
                'and reset force_full sync for instance(s): %s. UI will resync to latest on next frame.',
                queue.maxsize,
                purged_count,
                sorted(purged_instances) or ['none'],
            )
            _qf_last_warn = now

        # Try to put current event into the reclaimed queue space
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            logger.error('[STREAM_QUEUE] recovery failed: could not re-insert current event (type=%s)',
                         event.get('type', '?') if isinstance(event, dict) else type(event).__name__)


def broadcast_stream_update(
    pool: AgentPool,
    instance_name: str,
    turn_output: Optional[List[Message]],
    is_streaming_tick: bool,
    tick_num: int,
    now_sec: float,
    last_send: float,
    last_resp_len: int,
    send_queue=None,  # Explicit queue (preferred) or None to use pool._ws_send_queue
    loop=None,  # Explicit loop (preferred) or None to use pool._ws_loop
    yield_time: Optional[
        float] = None,  # PROBE: time.monotonic() captured at the call site right after engine yielded; ignored when STREAM_BACKEND_DEBUG is False
) -> tuple[float, int]:
    """Build and push a stream_update event for an agent instance.

    This is the single shared broadcast helper used by all three execution paths
    (main agent in run_agent_unified.py, Security in api_server.py, Compressor
    in compression/agent_invoker.py). It encapsulates the throttling algorithm,
    force-full-refresh logic, and queue dispatch — eliminating ~60 lines of
    duplicated code per caller.

    Algorithm:
        1. Detect if response length changed (new committed messages)
        2. Broadcast if any of these conditions are true:
           - len_changed (new message added to conversation — immediate, no throttle)
           - 100ms elapsed since last send (throttle interval for streaming ticks)
        3. Force full state serialization every ~60s (time-based, per-instance)
           to recover from sync gaps where individual stream_update messages
           may have been dropped due to queue-full conditions.

    NOTE on tool events: Tool events (function_call, FUNCTION results) always
    change len(turn_output), so len_changed=True fires and they bypass the
    throttle immediately. No separate is_streaming_tick bypass is needed.

    Args:
        pool: The AgentPool managing all instances.
        instance_name: Name of the active instance (e.g., "Maine", "Security_op_abc").
        turn_output: Current partial response messages from engine.run() yield.
        is_streaming_tick: True if this tick carries streaming content updates or tool events.
            Retained for probe/debug logging (STREAM_BACKEND_DEBUG). No longer gates the
            broadcast decision — the 100ms throttle applies uniformly to all non-structural ticks.
        tick_num: Monotonically increasing tick counter (kept for backward compat;
                  no longer used for force_full scheduling).
        now_sec: Current monotonic time (from time.monotonic()).
        last_send: Monotonic time of the last successful broadcast.
        last_resp_len: Response length from the previous tick (for change detection).
        send_queue: Optional explicit asyncio.Queue. If None, reads pool._ws_send_queue.
        loop: Optional event loop. If None, reads pool._ws_loop.

    Returns:
        Tuple (new_last_send: float, new_resp_len: int) for the caller to update its state.
        The returned last_send is updated only if a broadcast was actually sent.
    """
    import asyncio

    # Detect response length changes (new committed messages)
    resp_len = len(turn_output) if turn_output else 0
    len_changed = (resp_len != last_resp_len)

    # Throttle: structural changes (new committed messages) broadcast immediately;
    # all other events (streaming ticks, periodic heartbeats) are rate-limited to
    # 10fps to prevent WS queue saturation at high LLM throughput (~70+ chunks/sec).
    #
    # Tool events (function_call, FUNCTION results) always change len(turn_output)
    # by +1, so len_changed=True fires and they bypass the throttle immediately.
    # No separate is_streaming_tick bypass is needed.
    #
    # First-token edge case: turn_output goes from [] (len=0) to [Message] (len=1),
    # so len_changed=True on the first chunk of each stream → immediate "streaming
    # started" signal. Subsequent chunks in the same stream have stable len → 10fps.
    should_broadcast = (
        len_changed or (now_sec - last_send > 0.1)  # 100ms throttle for streaming ticks
    )

    if not should_broadcast:
        return (last_send, resp_len)

    # Resolve send_queue and loop: prefer explicit params, fall back to pool attributes
    ws_queue = send_queue or getattr(pool, '_ws_send_queue', None)
    ws_loop = loop or getattr(pool, '_ws_loop', None)

    if not ws_queue or not ws_loop:
        return (last_send, resp_len)

    try:
        if ws_loop.is_closed():
            return (last_send, resp_len)

        # Force full state refresh every ~60s (time-based, per-instance) to recover
        # from sync gaps. During partial streaming some events may be dropped; the
        # periodic full refresh ensures eventual UI consistency even if individual
        # stream_update messages were lost due to queue-full conditions.
        # Frontend can also request an immediate full frame via 'request_state' WS msg.
        global _last_force_full_evict_time
        _now_mono = time.monotonic()
        with _last_force_full_lock:
            # Periodic eviction of stale entries (every ~60s)
            if _now_mono - _last_force_full_evict_time >= 60.0:
                _evict_stale_force_full_entries(_now_mono)
                _last_force_full_evict_time = _now_mono
            force_full = (_now_mono - _last_force_full.get(instance_name, 0.0)) >= _FORCE_FULL_INTERVAL
            if force_full:
                _last_force_full[instance_name] = _now_mono

        stream_update = build_stream_update_from_pool(
            pool=pool,
            instance_name=instance_name,
            responses=turn_output,
            force_full=force_full,
        )

        if stream_update is not None:
            # ── PROBE: capture t_enqueue right before dispatch ──────────────
            # yield_to_enqueue_ms = (t_enqueue - t_yield)*1000 is THE key number.
            # Gated on STREAM_BACKEND_DEBUG; no-op when disabled or yield_time absent.
            if STREAM_BACKEND_DEBUG and yield_time is not None:
                _probe_record(
                    instance_name=instance_name,
                    t_yield=yield_time,
                    t_enqueue=time.monotonic(),
                    resp_len=resp_len,
                    is_streaming_tick=is_streaming_tick,
                    len_changed=len_changed,
                    qsize=(ws_queue.qsize() if hasattr(ws_queue, 'qsize') else -1),
                )

            asyncio.run_coroutine_threadsafe(
                _put_stream_update(
                    ws_queue,
                    {
                        'type': 'stream_update',
                        **stream_update
                    },
                ),
                ws_loop,
            )

        return (now_sec, resp_len)

    except Exception as e:
        # RuntimeError if event loop is closed; catch-all for safety. Logged at WARNING (not debug)
        # so an unresolvable instance name / build failure is visible — the streaming-freeze bug was
        # invisible precisely because this path stayed silent.
        logger.warning(f"[STREAM_BROADCAST] Update failed for {instance_name} "
                       f"(non-critical): {e}")
        return (last_send, resp_len)


def _calc_stream_token_stats(
    pool: AgentPool,
    instance_name: str,
    conv_snapshot: List[Message],
    stream_resp_snapshot: Optional[List[Message]],
    responses: Optional[List[Message]],
    version: tuple,
) -> tuple:
    """Calculate token stats for streaming updates with caching.

    Computes h_stats over conv_snapshot (committed history only) and r_stats over
    stream_resp_snapshot (the true in-flight partial) ONLY — the two sources are never
    combined, so committed messages are not double-counted. Results are cached keyed by
    instance_name for reuse during active generation.

    Args:
        version: The 3-tuple conversation-identity key computed by the caller
            (state_builder.build_stream_update_from_pool). Always stored in the dedicated
            ``stream_token_stats_versions`` store alongside the stats so the next tick
            can compare it against its own freshly computed key and hit the cache.
            Without this write, the reader's comparison is always a miss (the 3-tuple
            was being compared against the serializer's 4-tuple ``stream_versions``).

    Returns:
        (h_stats, r_stats) tuple of dicts with 'tokens' and 'words' keys.
    """
    h_stats, r_stats = _calc_stream_token_stats_uncached(
        pool,
        conv_snapshot,
        stream_resp_snapshot,
        responses,
    )

    # Cache the computed stats for reuse during active generation. The version is
    # stored in the dedicated token-stats store (NOT stream_versions — that one holds
    # the serializer's 4-tuple keys; mixing arities there caused a permanent miss).
    _cache_mgr.evict_if_full('stream_token_stats', _STREAM_TOKEN_STATS_CACHE_MAXSIZE)
    with _cache_mgr._lock:
        _cache_mgr.stream_token_stats[instance_name] = (h_stats, r_stats)
        _cache_mgr.stream_token_stats_versions[instance_name] = version

    return h_stats, r_stats


def _calc_stream_token_stats_uncached(
    pool: AgentPool,
    conv_snapshot: List[Message],
    stream_resp_snapshot: Optional[List[Message]],
    responses: Optional[List[Message]],
) -> tuple:
    """Pure computation of (h_stats, r_stats) WITHOUT touching the cache.

    Fix B: split out from _calc_stream_token_stats so the caller can compute only the
    cheap streaming partial (r_stats = get_history_stats(stream_resp_snapshot)) on a
    per-tick basis while reusing a cached h_stats keyed on stable conversation identity.
    The inputs and computation here are byte-identical to the original monolithic
    function, so results are unchanged — this is a pure refactor of where the cache
    write happens.

    Note: the ``responses`` parameter is retained for signature stability (call sites
    pass it positionally; changing arity would ripple through state_builder) but is
    IGNORED at this site — r_stats always comes from stream_resp_snapshot, the true
    in-flight partial. See the comment on the r_stats line below.

    Returns:
        (h_stats, r_stats) tuple of dicts with 'tokens' and 'words' keys.
    """
    # BUG_0004 fix: compute h_stats over COMMITTED history only, r_stats over the
    # in-flight partial only. The old code combined them into one snapshot for h_stats
    # AND computed r_stats over the same partial — double-counting the streaming tokens.
    active_h = pool.slice_history_for_llm(conv_snapshot) if conv_snapshot else []

    try:
        from agent_cascade.utils.utils import get_history_stats
        h_stats = get_history_stats(active_h)
        # r_stats: ALWAYS over the true in-flight partial. The `responses` argument is
        # the run-scoped accumulator (engine/core.py:1692, :2412) and would both
        # re-tokenize the whole run and double-count already-committed messages.
        r_stats = (
            get_history_stats(stream_resp_snapshot)
            if stream_resp_snapshot
            else {'tokens': 0, 'words': 0}
        )
    except Exception as e:
        logger.debug(f"Token stats calculation failed for stream update (using estimate): {e}")
        h_stats = {'tokens': len(active_h) * 4, 'words': 0}
        r_stats = {'tokens': 0, 'words': 0}

    return h_stats, r_stats
