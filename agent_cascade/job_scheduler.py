"""Time-trigger layer over SOLO quick jobs (BUG_0377).

A thin **scheduler** that, on cron / interval / one-shot schedules, calls the
existing :func:`agent_cascade.quickjob_solo.trigger_solo_quick` to fire a
parent-less SOLO agent run. It adds no new run machinery — it is purely a new
*caller* of the already-live quick path (SOLO runner + serial worker + JSON job
store). The SOLO run and the serial ``_JobWorker`` are what make fires serial;
this module only decides *when* to push, and skips a fire when the previous run
of that job has not finished (overlap).

Design boundaries (see plans/BUG_0377_scheduled_jobs_PLAN.md §2.6):

- Run paths are NOT touched: ``run_solo_job`` / ``run_job`` / ``_JobWorker`` /
  ``trigger_solo_quick`` / ``trigger_job`` / halt-resume / ``jobs.json`` and its
  normalizer are all untouched. The scheduler keeps its OWN schedule file.
- Schedules persist in ``<log_dir>/job_schedules.json`` (Option B), separate
  from the high-churn quick-job ledger, so ``jobs.json`` is byte-identical and
  the ``/quick`` path is inert with respect to this feature.
- The tick loop runs when ``settings.ENABLE_JOB_SCHEDULER`` is on OR the
  schedule store contains an enabled schedule (a saved job implies a running
  scheduler). With the flag off and no enabled schedule it is never created.
  The flag therefore only forces a start when there is no enabled work.

The one hazard the scheduler introduces over a plain reader is its own
**thread-holding lazy-singleton attach** (``_ensure_job_scheduler``): it owns a
daemon thread, so it MUST be double-checked-locked exactly like
``_ensure_job_worker`` (``job_driver.py``), NOT lock-free like
``_ensure_job_registry`` (a disk-backed store where a lost write is harmless).
A bare read-check-write there would let two tickers drive two scheduler threads
and corrupt the skip-on-overlap bookkeeping.

The scheduler calls ``trigger_solo_quick`` with ``send_queue=None, loop=None``
(headless) from its timer thread; that path is confirmed SOUND — the trigger is
synchronous, acquires no concurrency slot, holds no turn, and the SOLO runner
takes the headless ``execute_agent_turn`` branch when both are None.
"""

from __future__ import annotations

import atexit
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Optional

from agent_cascade import settings
from agent_cascade.log import logger
from agent_cascade.job_driver import JobNotFound, JobStackFull
from agent_cascade.job_registry import jobs_json_path
from agent_cascade.session_state_store import _read_existing
from agent_cascade.utils.atomic_json import atomic_write_json


# ---------------------------------------------------------------------------
# schedule model — next-fire computation (no third-party cron dep)
# ---------------------------------------------------------------------------

#: Allowed schedule ``type`` values. Anything else makes a schedule inert.
SCHEDULE_TYPES = ('cron', 'interval', 'once')


def _parse_cron_field(raw: str, low: int, high: int) -> frozenset:
    """Parse one 5-field cron field into a frozenset of allowed integer values.

    Supports ``*``, ``*/N``, ``A``, ``A-B`` and ``A-B/N`` (and comma lists of
    those). Values are clamped into ``[low, high]``; out-of-range or malformed
    segments are ignored rather than raising, so a bad cron never crashes the
    tick loop (the caller turns an empty result into an inert schedule).
    """
    values = set()
    raw = raw.strip()
    if raw == '':
        return frozenset()
    for part in raw.split(','):
        part = part.strip()
        if part == '':
            continue
        step = 1
        base = part
        if '/' in part:
            base, step_str = part.split('/', 1)
            base = base.strip()
            try:
                step = int(step_str)
            except ValueError:
                continue
            if step <= 0:
                continue
        if base == '*':
            start, end = low, high
        elif '-' in base:
            lo_s, hi_s = base.split('-', 1)
            try:
                start, end = int(lo_s), int(hi_s)
            except ValueError:
                continue
        else:
            try:
                start = int(base)
            except ValueError:
                continue
            # A single value only carries a step when it was ``A/N`` (rare);
            # expand it to A..high stepping, else keep just the one value.
            end = high if '/' in part else start
        # Wrap day-of-week: cron accepts 7 == Sunday (0). Only for a 0-based field.
        if low == 0 and end == 7:
            # Range extends to 7 (Sunday alias): add start..high with step,
            # plus 0 if 7 is in the stepped sequence.
            v = start
            while v <= high:
                values.add(v)
                v += step
            if (7 - start) % step == 0:
                values.add(0)
            continue
        if low == 0 and start == 7:
            start = 0
        start = max(low, min(start, high))
        end = max(low, min(end, high))
        v = start
        while v <= end:
            values.add(v)
            v += step
    return frozenset(values)


def _is_restricted(raw: str) -> bool:
    """True when a cron field is explicitly restricted (not a bare ``*``).

    Vixie-cron day-of-month / day-of-week semantics: when BOTH are restricted a
    date matches if EITHER matches; when at most one is restricted the present
    one(s) must match. A ``*/1`` counts as restricted, matching standard cron.
    """
    return raw.strip() != '*'


def _next_cron(now: float, minute_set, hour_set, dom_set, month_set, dow_set,
              dom_restricted: bool, dow_restricted: bool) -> Optional[datetime]:
    """Return the next datetime strictly after ``now`` matching the cron fields.

    Scans forward at minute resolution but jumps whole months/days/hours when a
    higher field does not match, so it terminates quickly for any valid cron.
    Search is bounded to ~5 years so even ``0 0 29 2 *`` (Feb 29) is found
    without looping forever on an unsatisfiable pattern.
    """
    dt = datetime.fromtimestamp(now).replace(second=0, microsecond=0)
    dt = dt + timedelta(minutes=1)          # strictly after `now`
    limit = dt + timedelta(days=366 * 5)
    while dt <= limit:
        if dt.month not in month_set:
            if dt.month == 12:
                dt = dt.replace(year=dt.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                dt = dt.replace(month=dt.month + 1, day=1, hour=0, minute=0)
            continue
        dom_ok = dt.day in dom_set
        # Cron day-of-week: Sunday=0..Saturday=6; Python weekday(): Mon=0..Sun=6.
        dow_ok = ((dt.weekday() + 1) % 7) in dow_set
        if dom_restricted and dow_restricted:
            day_ok = dom_ok or dow_ok
        else:
            day_ok = dom_ok and dow_ok
        if not day_ok:
            dt = (dt.replace(hour=0, minute=0) + timedelta(days=1))
            continue
        if dt.hour not in hour_set:
            dt = (dt.replace(minute=0) + timedelta(hours=1))
            continue
        if dt.minute not in minute_set:
            dt = dt + timedelta(minutes=1)
            continue
        return dt
    return None


def _parse_run_at_epoch(run_at) -> Optional[float]:
    """Coerce a ``once`` ``run_at`` into a local epoch.

    Accepts an epoch number or an ISO-8601 string (``YYYY-MM-DDTHH:MM:SS``, with
    an optional trailing ``Z``). Returns None when unusable.
    """
    if run_at is None:
        return None
    if isinstance(run_at, (int, float)):
        return float(run_at)
    if not isinstance(run_at, str):
        return None
    s = run_at.strip()
    if not s:
        return None
    if s.endswith('Z') or s.endswith('z'):
        s = s[:-1] + '+00:00'
    try:
        return datetime.fromisoformat(s).timestamp()
    except (ValueError, TypeError, OSError):
        # OSError on Windows for out-of-range epochs (e.g. dates before 1970) —
        # treat as unusable rather than crashing the tick loop.
        return None


def parse_next_fire(schedule: dict, *, now: float) -> Optional[float]:
    """Compute the next fire epoch strictly after ``now`` for a schedule.

    Dispatches on ``schedule['type']``:

    - ``interval``: ``now + interval_seconds`` (None when interval is missing or
      non-positive — an inert schedule).
    - ``cron``: the next 5-field cron match (``min hour dom mon dow``) strictly
      after ``now``, in local time. None when the cron is malformed or has no
      future match.
    - ``once``: ``run_at`` if still in the future, else None (exhausted — after a
      ``once`` fires, ``now`` is at/after ``run_at`` so it never re-fires).

    Unknown/missing ``type`` returns None (inert). Callers treat None as
    "no further fires".
    """
    if not isinstance(schedule, dict):
        return None
    stype = schedule.get('type')
    if stype == 'interval':
        raw = schedule.get('interval_seconds')
        try:
            interval = float(raw)
        except (TypeError, ValueError):
            return None
        return (now + interval) if interval > 0 else None
    if stype == 'once':
        epoch = _parse_run_at_epoch(schedule.get('run_at'))
        return epoch if (epoch is not None and epoch > now) else None
    if stype == 'cron':
        cron = schedule.get('cron')
        if not isinstance(cron, str):
            return None
        fields = cron.split()
        if len(fields) != 5:
            logger.warning('[SCHED] cron %r must have 5 fields (got %d)', cron, len(fields))
            return None
        minute_set = _parse_cron_field(fields[0], 0, 59)
        hour_set = _parse_cron_field(fields[1], 0, 23)
        dom_set = _parse_cron_field(fields[2], 1, 31)
        month_set = _parse_cron_field(fields[3], 1, 12)
        dow_set = _parse_cron_field(fields[4], 0, 6)
        if not (minute_set and hour_set and dom_set and month_set and dow_set):
            logger.warning('[SCHED] cron %r has an empty/unparseable field', cron)
            return None
        nxt = _next_cron(now, minute_set, hour_set, dom_set, month_set, dow_set,
                         _is_restricted(fields[2]), _is_restricted(fields[4]))
        return nxt.timestamp() if nxt is not None else None
    return None


def normalize_new_schedule(schedule: dict, *, now: float) -> Optional[dict]:
    """Prepare a client-supplied schedule for storage (compute-only, BUG_0659).

    Returns a **copy** of ``schedule`` with ``enabled`` defaulted to ``True``
    (only when absent — an explicit ``False`` is preserved) and ``next_fire_at``
    computed by :func:`parse_next_fire`. The caller persists the result.

    This performs NO type/cron/interval/once validation of its own — it delegates
    all of that to :func:`parse_next_fire`. It returns ``None`` when the input is
    not a dict or when ``parse_next_fire`` finds no future fire (unknown/malformed
    ``type``, inert ``interval``, malformed ``cron``, exhausted/past ``once``), so
    the REST layer can reject the body without storing an inert record.

    Pass ``now=time.time()`` on create/upsert; the engine's ``mark_fire`` stores the
    *next* fire (computed via :func:`parse_next_fire`), so this helper exists only
    for initial insert.
    """
    if not isinstance(schedule, dict):
        return None
    next_fire_at = parse_next_fire(schedule, now=now)
    if next_fire_at is None:
        return None
    normalized = dict(schedule)
    normalized.setdefault('enabled', True)
    normalized['next_fire_at'] = next_fire_at
    return normalized


# ---------------------------------------------------------------------------
# persistence (Option B) — own file, same idiom as JobRegistry
# ---------------------------------------------------------------------------

def job_schedules_path(pool) -> Path:
    """Resolve the instance-scoped schedule file (``<log_dir>/job_schedules.json``).

    Co-located with ``jobs.json`` (same ``get_session_log_dir``), but a separate
    file so the frequent ``next_fire_at``/``last_*`` writes the scheduler makes
    never touch the shared quick-job ledger.
    """
    return jobs_json_path(pool).parent / 'job_schedules.json'


class JobScheduleStore:
    """Persisted ``job_id -> schedule`` store backed by a single JSON file.

    Mirrors :class:`agent_cascade.job_registry.JobRegistry`: an ``RLock`` guards
    every read-modify-write, writes go through ``atomic_write_json`` and reads
    through the tolerant ``_read_existing`` reader, so a missing/corrupt file
    degrades to an empty store rather than raising at startup.
    """

    def __init__(self, path: 'Path | str') -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._schedules: Dict[str, dict] = {}

    @property
    def path(self) -> Path:
        """Location of the backing JSON file."""
        return self._path

    def load(self) -> Dict[str, dict]:
        """(Re)read the schedule file into memory and return a snapshot copy.

        Never raises: a missing or corrupt file yields an empty store.
        """
        with self._lock:
            self._schedules = _read_existing(self._path)
            return {jid: dict(s) for jid, s in self._schedules.items() if isinstance(s, dict)}

    def all(self) -> Dict[str, dict]:
        """Return all schedules as a ``job_id -> copy`` snapshot."""
        with self._lock:
            return {jid: dict(s) for jid, s in self._schedules.items() if isinstance(s, dict)}

    def upsert(self, job_id: str, schedule: dict) -> Optional[dict]:
        """Insert or replace ``job_id``'s schedule and persist. Returns a copy or None.

        Rejects (returns None) a non-dict schedule or an unusable ``job_id``. The
        stored record is validated: ``type`` must be one of ``SCHEDULE_TYPES``,
        else the schedule is stored but flagged inert downstream.
        """
        if not isinstance(job_id, str) or not job_id.strip():
            logger.debug('[SCHED] upsert rejected: unusable job_id %r', job_id)
            return None
        if not isinstance(schedule, dict):
            logger.debug('[SCHED] upsert rejected: schedule for %r is not a dict', job_id)
            return None
        with self._lock:
            self._schedules[job_id.strip()] = dict(schedule)
            self._persist_locked()
            return dict(schedule)

    def remove(self, job_id: str) -> bool:
        """Delete ``job_id``'s schedule and persist. Returns True when it existed."""
        with self._lock:
            existed = self._schedules.pop(job_id, None) is not None
            if existed:
                self._persist_locked()
            return existed

    def mark_fire(self, job_id: str, *, fired_at: float,
                  next_fire_at: Optional[float], status: str) -> None:
        """Record a fire: set ``last_fire_at``/``last_status`` and the next fire.

        Keeps every other schedule field (payload, cron, skip_on_overlap, …).
        ``next_fire_at=None`` marks the schedule exhausted/disabled. A no-op with
        a warning when the job id is unknown, so ``_done`` for a removed job does
        not resurrect it.
        """
        with self._lock:
            sch = self._schedules.get(job_id)
            if not isinstance(sch, dict):
                logger.debug('[SCHED] mark_fire for unknown job %r — ignored', job_id)
                return
            sch['last_fire_at'] = fired_at
            sch['last_status'] = status
            sch['next_fire_at'] = next_fire_at
            if next_fire_at is None:
                sch['enabled'] = False   # exhausted / terminal — stop firing it
            self._persist_locked()

    def _persist_locked(self) -> None:
        """Write the current map to disk. Caller must hold ``self._lock``."""
        try:
            atomic_write_json(self._path, self._schedules)
        except OSError as exc:
            # A failed write must not corrupt the in-memory view; log and keep
            # serving from memory — disk catches up on the next successful write.
            logger.warning('[SCHED] failed to persist %s: %s', self._path, exc)


def _ensure_schedule_store(pool) -> JobScheduleStore:
    """Return the pool's schedule store, attaching it on first use.

    Lock-free is SAFE here (contrast ``_ensure_job_scheduler``): a lost write
    only re-reads an idempotent, disk-backed store, so two concurrent callers
    end up with independent-but-equivalent readers of the same file. This mirrors
    ``_ensure_job_registry``, not the thread-owning worker.
    """
    store = getattr(pool, '_job_schedule_store', None)
    if store is None:
        store = JobScheduleStore(job_schedules_path(pool))
        store.load()
        pool._job_schedule_store = store
    return store


# ---------------------------------------------------------------------------
# scheduler — daemon tick loop
# ---------------------------------------------------------------------------

def _inflight_ceiling() -> float:
    """Max seconds an in-flight fire is trusted before it is treated as stale."""
    return float(getattr(settings, 'JOB_SCHEDULER_INFLIGHT_CEILING_SECONDS', 900.0))


def _is_enabled(sch) -> bool:
    """Whether a schedule dict counts as enabled — shared by tick/reconcile/gating.

    An absent ``enabled`` key defaults to True (matching ``normalize_new_schedule``);
    only an explicit falsy ``enabled`` turns a schedule off, and a blank/None dict
    is never enabled.
    """
    return bool(sch) and bool(sch.get('enabled', True))


class JobScheduler:
    """A daemon tick loop that fires due schedules via ``trigger_solo_quick``.

    Concurrency: the SOLO runs are serialised by the shared ``_JobWorker`` (every
    fire is a push onto it), so the scheduler never runs two jobs concurrently.
    *Per-job* overlap is skipped here with an ``_in_flight`` set: while a job's
    ``on_complete`` has not fired, its next scheduled fire is dropped (subject to
    ``skip_on_overlap`` and a staleness ceiling that reclaims a leaked entry).
    """

    def __init__(self, pool, *, tick: Optional[float] = None) -> None:
        self._pool = pool
        self._tick = float(tick or getattr(settings, 'JOB_SCHEDULER_TICK_SECONDS', 5.0))
        self._stop = threading.Event()
        self._in_flight: Dict[str, float] = {}          # job_id -> fire_start_ts
        self._lock = threading.RLock()
        self._thread = threading.Thread(target=self._loop, name='JobScheduler', daemon=True)
        self._started = False

    def start(self) -> None:
        """Start or re-arm the tick loop; idempotent while running.

        A scheduler that was stopped is re-armed here, not silently skipped:
        a terminated ``Thread`` cannot be restarted, so a non-live start clears
        any pending stop request and builds a fresh daemon thread. Calling
        ``start()`` on a loop that is already ticking is a no-op.
        """
        with self._lock:
            if self._started and self._thread.is_alive():
                return                      # already ticking — nothing to do
            self._stop.clear()              # drop any stop request from a prior stop()
            self._thread = threading.Thread(  # a dead Thread cannot be .start()ed
                target=self._loop, name='JobScheduler', daemon=True)
            self._started = True
            self._thread.start()  # inside the lock: a constructed-but-unstarted
            # Thread is not is_alive(), so releasing first would let a second
            # start() build a duplicate loop thread.

    def stop(self, timeout: float = 2.0) -> None:
        """Request shutdown and join the tick thread. Idempotent and join-safe."""
        self._stop.set()
        if self._thread.is_alive():
            try:
                self._thread.join(timeout)
            except RuntimeError:
                # Joining the current thread (called from within the scheduler
                # thread itself via atexit/stop chain) — never deadlock; just let
                # it wind down on its own.
                pass

    def _loop(self) -> None:
        # ``_stop.wait`` gives an interruptible, bounded sleep so shutdown is
        # prompt without busy-spinning.
        while not self._stop.wait(self._tick):
            try:
                self._tick_once()
            except Exception:
                logger.exception('[SCHED] tick failed')

    def _tick_once(self, now: Optional[float] = None) -> None:
        """Fire every enabled, due schedule. ``now`` injectable for tests."""
        if now is None:
            now = time.time()
        for jid, sch in _ensure_schedule_store(self._pool).all().items():
            if not _is_enabled(sch):
                continue
            nfa = sch.get('next_fire_at')
            if nfa is None or now < nfa:
                continue
            self._fire(jid, sch, now)

    def _fire(self, jid: str, sch: dict, now: float) -> None:
        """Attempt to fire one due schedule, respecting skip-on-overlap.

        ``skip_on_overlap`` (default True) drops the fire when this job already
        has a live in-flight entry younger than the staleness ceiling. The
        ``_in_flight[jid]`` entry is set BEFORE the push and cleared in the
        ``on_complete`` callback, on a rejected/terminal push, and by the staleness
        ceiling — so it cannot leak.
        """
        skip = bool(sch.get('skip_on_overlap', True))
        with self._lock:
            started = self._in_flight.get(jid)
            if skip and started is not None and (now - started) < _inflight_ceiling():
                logger.debug('[SCHED] skip %r: previous run still in flight', jid)
                return
            self._in_flight[jid] = now

        def _done(result):                          # runs on the worker thread
            # ``result`` is the ``run_solo_job`` dict (or whatever the SOLO runner
            # hands back); be tolerant of a non-dict and never let a bookkeeping
            # error propagate into the worker.
            try:
                status = str(result.get('status', 'error')) if isinstance(result, dict) else 'error'
            except Exception:
                status = 'error'
            with self._lock:
                self._in_flight.pop(jid, None)
            try:
                _ensure_schedule_store(self._pool).mark_fire(
                    jid, fired_at=now,
                    next_fire_at=parse_next_fire(sch, now=now), status=status)
            except Exception:
                logger.exception('[SCHED] mark_fire after %r failed', jid)

        try:
            from agent_cascade.quickjob_solo import trigger_solo_quick
            # Headless: NO send_queue/loop — the timer thread has neither, and the
            # SOLO runner takes the headless execute_agent_turn branch (see module
            # docstring §SOUND). ``send_queue``/``loop`` default to None.
            trigger_solo_quick(
                self._pool, jid, sch.get('payload') or {},
                effort=sch.get('effort'), on_complete=_done,
                agent_class=sch.get('agent_class'),
            )
        except JobNotFound as exc:
            # Terminal: the job vanished/disabled — disable THIS schedule so it
            # never re-fires/logs again (do NOT leave next_fire_at for a retry:
            # that would loop forever on a missing job).
            with self._lock:
                self._in_flight.pop(jid, None)
            _ensure_schedule_store(self._pool).mark_fire(
                jid, fired_at=now, next_fire_at=None, status='disabled')
            logger.warning('[SCHED] fire %r: job gone/disabled -> schedule disabled', jid)
        except JobStackFull as exc:
            # Transient backpressure: the worker LIFO stack is full. Keep
            # next_fire_at so the next tick retries — clear only the in-flight entry.
            with self._lock:
                self._in_flight.pop(jid, None)
            logger.warning('[SCHED] fire %r deferred (stack full): %s', jid, exc)
        except Exception:
            # Any other push-side error: clear in-flight (the run never started,
            # so ``_done`` will not fire) and leave next_fire_at for the next tick.
            with self._lock:
                self._in_flight.pop(jid, None)
            logger.exception('[SCHED] fire %r failed', jid)


# ---------------------------------------------------------------------------
# lifecycle attach — MUST mirror _ensure_job_worker's double-checked lock
# ---------------------------------------------------------------------------

#: Guards lazy creation of ``pool._job_scheduler`` so two concurrent boot paths
#: (or any two first-callers) cannot both observe a ``None`` scheduler and each
#: spawn its own daemon tick thread. Two schedulers would double-drive the tick
#: and corrupt the skip-on-overlap ``_in_flight`` bookkeeping — the same failure
#: class as two workers sharing one LIFO stack (see ``job_driver._worker_init_lock``).
#: A bare read-check-write is NOT enough: the check must be repeated under the lock.
_scheduler_init_lock = threading.Lock()


def _ensure_job_scheduler(pool) -> JobScheduler:
    """Return the pool's scheduler, attaching a daemon tick thread on first use.

    Double-checked under :data:`_scheduler_init_lock` so a race between two
    first-callers yields exactly one ``JobScheduler`` (and one thread). An
    ``atexit`` hook requests a clean shutdown so the tick thread is joined before
    the interpreter tears down.
    """
    sch = getattr(pool, '_job_scheduler', None)
    if sch is None:
        with _scheduler_init_lock:
            sch = getattr(pool, '_job_scheduler', None)   # re-check under lock
            if sch is None:
                sch = JobScheduler(pool)
                pool._job_scheduler = sch
                atexit.register(sch.stop)
    return sch


def reconcile_scheduler_boot(pool) -> Dict[str, int]:
    """On boot: normalise ``next_fire_at`` so no missed fires thunder all at once.

    For every enabled ``interval``/``cron`` schedule whose ``next_fire_at`` is
    missing or already in the past (overdue — the process was down), recompute it
    to the SINGLE next future fire. Missed interval/cron fires during downtime
    are deliberately NOT back-filled (one catch-up at most, no stampede). A
    ``once`` schedule is left untouched: an already-run once (next_fire_at None)
    stays disabled, and a future once is left for its normal fire.

    Inert when there is no schedule file (the store loads empty). Returns
    ``{'loaded': n, 'recomputed': m}``.
    """
    store = _ensure_schedule_store(pool)
    now = time.time()
    all_schedules = store.all()
    recomputed = 0
    for jid, sch in all_schedules.items():
        if not _is_enabled(sch):
            continue                     # blank or disabled: never revive
        stype = sch.get('type')
        if stype not in ('interval', 'cron'):
            continue                     # 'once' and anything odd: leave alone
        nfa = sch.get('next_fire_at')
        if nfa is not None and nfa > now:
            continue                     # already scheduled in the future
        nxt = parse_next_fire(sch, now=now)
        store.mark_fire(jid, fired_at=sch.get('last_fire_at'),
                        next_fire_at=nxt, status=sch.get('last_status'))
        recomputed += 1
    logger.info('[SCHED] boot reconcile: %d schedule(s) loaded, %d recomputed',
                len(all_schedules), recomputed)
    return {'loaded': len(all_schedules), 'recomputed': recomputed}


def _has_enabled_schedules(pool) -> bool:
    """True when the schedule store holds at least one enabled schedule.

    "Enabled" is the shared :func:`_is_enabled` (also used by
    :meth:`JobScheduler._tick_once` and :func:`reconcile_scheduler_boot`):
    a truthy schedule dict whose ``enabled`` field is absent-or-truthy (an
    explicit ``False`` is the only off state). Reads the shared store, so it
    reflects the latest write.
    """
    for sch in _ensure_schedule_store(pool).all().values():
        if _is_enabled(sch):
            return True
    return False


def should_start_scheduler(pool, flag: bool) -> bool:
    """Boot predicate: whether the scheduler tick loop should run at startup.

    Start iff the feature is force-enabled by ``flag``
    (``settings.ENABLE_JOB_SCHEDULER``) OR the store already contains an enabled
    schedule. A saved enabled schedule implies a running scheduler regardless of
    the flag. Because that env var is a plain bool defaulting to ``False``, it
    has no state distinct from "unset", so it cannot veto an existing enabled
    schedule — it only forces a start when the store holds no enabled work. With
    no enabled schedules and the flag off, nothing starts.
    """
    return bool(flag) or _has_enabled_schedules(pool)


def apply_scheduler_runtime_state(pool) -> None:
    """Best-effort sync of the tick loop with the schedule store after a mutation.

    Used by the schedule CRUD handlers so a stored enabled schedule implies a
    running scheduler even when the (boot-time only) feature flag was off. Start
    when any enabled schedule exists; otherwise stop an already attached
    scheduler, never constructing one just to stop it. Best-effort by contract: a
    scheduler error is logged, not raised, so it can never turn a successful
    schedule write into a failed API response.
    """
    try:
        if _has_enabled_schedules(pool):
            _ensure_job_scheduler(pool).start()
        else:
            existing = getattr(pool, '_job_scheduler', None)
            if existing is not None:
                existing.stop()
    except Exception:
        logger.exception('[SCHED] scheduler sync after schedule change failed (non-fatal)')
