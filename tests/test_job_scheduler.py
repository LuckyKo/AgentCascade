"""Unit tests for the BUG_0377 scheduled-jobs trigger layer.

Covers: parse_next_fire (cron/interval/once, boundaries, exhausted 'once'), the
JobScheduleStore persistence contract (upsert/load/mark_fire, tolerant readers),
the scheduler tick fire/skip semantics, per-job skip-on-overlap, the
``_in_flight`` leak-safety on every reject path, the double-checked
``_ensure_job_scheduler`` attach, and boot reconcile (no back-fill, 'once'
untouched, inert when empty). No real agent or SOLO run is involved —
``trigger_solo_quick`` is stubbed via monkeypatch.

Run: pytest tests/test_job_scheduler.py -v
"""

import threading
import time

import pytest

from agent_cascade import job_scheduler as js
from agent_cascade.job_driver import JobNotFound, JobStackFull


class FakePool:
    """Minimal pool stand-in: an attribute bag the scheduler attaches state to."""

    def __init__(self):
        self._job_scheduler = None
        self._job_schedule_store = None


@pytest.fixture
def store(tmp_path):
    return js.JobScheduleStore(tmp_path / 'job_schedules.json')


@pytest.fixture
def pool(store):
    p = FakePool()
    p._job_schedule_store = store          # pre-attach so no get_session_log_dir call
    return p


# ---------------------------------------------------------------------------
# parse_next_fire
# ---------------------------------------------------------------------------

def test_parse_interval():
    assert js.parse_next_fire({'type': 'interval', 'interval_seconds': 3600}, now=1000.0) == 4600.0


def test_parse_interval_bad_returns_none():
    # Non-positive / missing / non-numeric interval is inert (None), never fires.
    assert js.parse_next_fire({'type': 'interval', 'interval_seconds': 0}, now=1000.0) is None
    assert js.parse_next_fire({'type': 'interval'}, now=1000.0) is None
    assert js.parse_next_fire({'type': 'interval', 'interval_seconds': 'x'}, now=1000.0) is None


def test_parse_once_future_and_exhausted():
    # Future run_at → that epoch; at-or-past run_at → None (exhausted).
    assert js.parse_next_fire({'type': 'once', 'run_at': 2000.0}, now=1000.0) == 2000.0
    assert js.parse_next_fire({'type': 'once', 'run_at': 1000.0}, now=1000.0) is None
    assert js.parse_next_fire({'type': 'once', 'run_at': 500.0}, now=1000.0) is None


def test_parse_once_iso_string():
    # ISO string run_at resolves to an epoch; an old one is exhausted.
    future = (time.time() + 3600)
    iso = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(future))
    got = js.parse_next_fire({'type': 'once', 'run_at': iso}, now=time.time())
    assert got is not None and got > time.time() - 5
    assert js.parse_next_fire({'type': 'once', 'run_at': '1970-01-01T00:00:00'}, now=time.time()) is None


def test_parse_unknown_type_inert():
    assert js.parse_next_fire({'type': 'bogus'}, now=1000.0) is None
    assert js.parse_next_fire({}, now=1000.0) is None
    assert js.parse_next_fire(None, now=1000.0) is None


def test_parse_cron_lands_on_matching_minute_after_now():
    # "30 2 * * *" — next fire is at 02:30 local, strictly after now.
    now = 1_000_000.0
    nxt = js.parse_next_fire({'type': 'cron', 'cron': '30 2 * * *'}, now=now)
    assert nxt is not None and nxt > now
    import datetime
    d = datetime.datetime.fromtimestamp(nxt)
    assert d.hour == 2 and d.minute == 30 and d.second == 0


def test_parse_cron_wildcard_is_next_minute():
    # "* * * * *" → next minute strictly after now.
    now = 1_000_000.0
    nxt = js.parse_next_fire({'type': 'cron', 'cron': '* * * * *'}, now=now)
    assert nxt is not None
    assert now < nxt <= now + 61


def test_parse_cron_step_field():
    # "*/15 * * * *" → next 15-minute mark after now.
    now = 1_000_000.0
    nxt = js.parse_next_fire({'type': 'cron', 'cron': '*/15 * * * *'}, now=now)
    import datetime
    d = datetime.datetime.fromtimestamp(nxt)
    assert d.minute % 15 == 0 and nxt > now


def test_parse_cron_bad_shape_returns_none():
    assert js.parse_next_fire({'type': 'cron', 'cron': '0 3 * *'}, now=1000.0) is None      # 4 fields
    assert js.parse_next_fire({'type': 'cron', 'cron': 'nope'}, now=1000.0) is None
    assert js.parse_next_fire({'type': 'cron'}, now=1000.0) is None


def test_parse_cron_dom_dow_or_semantics():
    # Restrict both DOM=1 and DOW=0 (Sunday): match on either. Verify by scanning a
    # few days: at least one Sunday and one 1st-of-month fire before the other.
    import datetime
    now = 1_000_000.0
    seen_dom1 = False
    seen_sunday = False
    cur = now
    for _ in range(30):                      # scan ~30 days of "0 0 1 * 0"
        nxt = js.parse_next_fire({'type': 'cron', 'cron': '0 0 1 * 0'}, now=cur)
        if nxt is None:
            break
        d = datetime.datetime.fromtimestamp(nxt)
        assert d.day == 1 or ((d.weekday() + 1) % 7) == 0   # OR semantics
        if d.day == 1:
            seen_dom1 = True
        if ((d.weekday() + 1) % 7) == 0:
            seen_sunday = True
        cur = nxt
    assert seen_dom1 and seen_sunday


def test_parse_cron_dow_range_with_7():
    """Dow ranges containing 7 (Sunday alias) must expand correctly.

    Vixie-cron: 7 == 0 == Sunday.  A range like 5-7 means Fri(5), Sat(6),
    Sun(7→0) → {5, 6, 0}.  The old code mapped end=7→0 and produced an
    empty or partial set.
    """
    from agent_cascade.job_scheduler import _parse_cron_field
    # 5-7 → Fri, Sat, Sun → {5, 6, 0}
    assert _parse_cron_field('5-7', 0, 6) == frozenset({5, 6, 0})
    # 0-7 → all 7 days → {0, 1, 2, 3, 4, 5, 6}
    assert _parse_cron_field('0-7', 0, 6) == frozenset({0, 1, 2, 3, 4, 5, 6})
    # 6-7 → Sat, Sun → {6, 0}
    assert _parse_cron_field('6-7', 0, 6) == frozenset({6, 0})
    # Single 7 → Sunday → {0}
    assert _parse_cron_field('7', 0, 6) == frozenset({0})
    # 5-7/2 → Fri, Sun (step 2) → {5, 0}
    assert _parse_cron_field('5-7/2', 0, 6) == frozenset({5, 0})
    # 3-7/2 → Wed(3), Fri(5), Sun(7→0) → {3, 5, 0}
    assert _parse_cron_field('3-7/2', 0, 6) == frozenset({3, 5, 0})
    # 1-7/3 → Mon(1), Thu(4), Sun(7→0) → {1, 4, 0}
    assert _parse_cron_field('1-7/3', 0, 6) == frozenset({1, 4, 0})


# ---------------------------------------------------------------------------
# JobScheduleStore
# ---------------------------------------------------------------------------

def test_store_upsert_load_round_trip(store):
    store.upsert('digest', {'type': 'interval', 'interval_seconds': 60,
                            'next_fire_at': 1.0, 'payload': {'text': 'hi'}})
    reloaded = store.load()
    assert reloaded['digest']['interval_seconds'] == 60
    assert reloaded['digest']['payload'] == {'text': 'hi'}


def test_store_loads_empty_on_missing_and_corrupt(tmp_path):
    # Missing file → empty, no raise.
    s1 = js.JobScheduleStore(tmp_path / 'absent.json')
    assert s1.load() == {}
    # Corrupt file → empty, no raise.
    bad = tmp_path / 'bad.json'
    bad.write_text('{ not valid json')
    s2 = js.JobScheduleStore(bad)
    assert s2.load() == {}


def test_store_upsert_rejects_bad_input(store):
    assert store.upsert('', {'type': 'interval'}) is None          # unusable job_id
    assert store.upsert('ok', 'not-a-dict') is None                # non-dict schedule
    assert store.all() == {}


def test_store_mark_fire_updates_in_place(store):
    store.upsert('j', {'type': 'interval', 'interval_seconds': 60,
                       'next_fire_at': 0.0, 'cron': 'ignored',
                       'skip_on_overlap': True})
    store.mark_fire('j', fired_at=50.0, next_fire_at=110.0, status='ok')
    sch = store.all()['j']
    assert sch['next_fire_at'] == 110.0
    assert sch['last_fire_at'] == 50.0
    assert sch['last_status'] == 'ok'
    assert sch['skip_on_overlap'] is True          # other fields preserved


def test_store_mark_fire_exhausted_disables(store):
    store.upsert('once', {'type': 'once', 'run_at': 1.0, 'next_fire_at': 1.0})
    store.mark_fire('once', fired_at=2.0, next_fire_at=None, status='ok')
    sch = store.all()['once']
    assert sch['next_fire_at'] is None
    assert sch['enabled'] is False                 # exhausted → stop firing


def test_store_mark_fire_unknown_noop(store):
    # mark_fire on a removed/unknown job does not resurrect it.
    store.mark_fire('ghost', fired_at=1.0, next_fire_at=2.0, status='ok')
    assert 'ghost' not in store.all()


def test_store_remove(store):
    store.upsert('j', {'type': 'interval', 'interval_seconds': 10})
    assert store.remove('j') is True
    assert store.remove('j') is False
    assert store.all() == {}


def test_ensure_schedule_store_attaches_once(pool):
    # _ensure_schedule_store must attach once and return the SAME store thereafter.
    s1 = js._ensure_schedule_store(pool)
    s2 = js._ensure_schedule_store(pool)
    assert s1 is s2


# ---------------------------------------------------------------------------
# _tick_once fire / skip semantics
# ---------------------------------------------------------------------------

@pytest.fixture
def capture(monkeypatch):
    """Stub trigger_solo_quick: record calls, optionally invoke or raise."""
    calls = []
    holder = {'raise': None}

    def fake_trigger(pool, job_id, payload, ui_cfg=None, effort=None, *,
                     agent_class=None, on_complete=None, on_start=None,
                     send_queue=None, loop=None):
        calls.append({'job_id': job_id, 'payload': payload, 'effort': effort,
                      'agent_class': agent_class,
                      'on_complete': on_complete,
                      'send_queue': send_queue, 'loop': loop})
        if holder['raise'] is not None:
            raise holder['raise']
        return 1

    monkeypatch.setattr('agent_cascade.quickjob_solo.trigger_solo_quick', fake_trigger)
    return calls, holder


def test_tick_fires_only_due(pool, capture, store):
    calls, _ = capture
    store.upsert('due', {'type': 'interval', 'interval_seconds': 3600,
                         'next_fire_at': 500.0})
    store.upsert('later', {'type': 'interval', 'interval_seconds': 3600,
                           'next_fire_at': 9999.0})
    sched = js.JobScheduler(pool, tick=0.01)
    sched._tick_once(now=1000.0)                 # only 'due' (<=1000) fires
    fired = [c['job_id'] for c in calls]
    assert fired == ['due']
    # headless: the scheduler passes send_queue=loop=None (AC2).
    assert calls[0]['send_queue'] is None and calls[0]['loop'] is None


def test_tick_respects_disabled(pool, capture, store):
    calls, _ = capture
    store.upsert('off', {'type': 'interval', 'interval_seconds': 3600,
                         'next_fire_at': 0.0, 'enabled': False})
    js.JobScheduler(pool, tick=0.01)._tick_once(now=1000.0)
    assert calls == []


def test_fire_forwards_agent_class(pool, capture, store):
    """_fire must thread the schedule's agent_class verbatim to trigger_solo_quick.

    Non-vacuous: a stored case-preserved name reaches the trigger. The control arm
    (no agent_class on the schedule) forwards None so the downstream fallback chain,
    not an empty string, governs the class.
    """
    calls, _ = capture
    store.upsert('with', {'type': 'interval', 'interval_seconds': 3600,
                          'next_fire_at': 0.0, 'agent_class': 'Orchestrator'})
    store.upsert('plain', {'type': 'interval', 'interval_seconds': 3600,
                           'next_fire_at': 0.0})
    js.JobScheduler(pool, tick=0.01)._tick_once(now=1000.0)
    by_job = {c['job_id']: c for c in calls}
    assert set(by_job) == {'with', 'plain'}
    assert by_job['with']['agent_class'] == 'Orchestrator'   # verbatim, case preserved
    assert by_job['plain']['agent_class'] is None            # absent -> None sentinel


# ---------------------------------------------------------------------------
# skip_on_overlap (with mutation-guard semantics)
# ---------------------------------------------------------------------------

def test_skip_on_overlap_drops_second_fire(pool, capture, store):
    calls, _ = capture
    # Huge interval so a completed fire wouldn't re-due; we re-arm manually.
    store.upsert('j', {'type': 'interval', 'interval_seconds': 10**9,
                       'next_fire_at': 0.0, 'skip_on_overlap': True})
    sched = js.JobScheduler(pool, tick=0.01)

    # 1) First fire: in-flight set, on_complete captured (NOT called yet).
    sched._tick_once(now=1000.0)
    assert len(calls) == 1
    on_complete = calls[0]['on_complete']
    assert sched._in_flight.get('j') == 1000.0

    # 2) Second tick while still in flight → DROPPED (skip_on_overlap).
    #    Mutation: delete the `if skip and started is not None ...: return`
    #    guard in _fire and this second fire proceeds → len(calls) == 2 → FAIL.
    sched._tick_once(now=1001.0)
    assert len(calls) == 1
    assert 'j' in sched._in_flight

    # 3) on_complete clears in-flight.
    on_complete({'status': 'ok'})
    assert 'j' not in sched._in_flight

    # 4) With in-flight cleared and re-armed due, the next fire proceeds.
    store.upsert('j', {'type': 'interval', 'interval_seconds': 10**9,
                       'next_fire_at': 1002.0, 'skip_on_overlap': True})
    sched._tick_once(now=1002.0)
    assert len(calls) == 2


def test_skip_on_overlap_false_allows_second(pool, capture, store):
    calls, _ = capture
    # skip_on_overlap=False → an in-flight job does NOT block a re-fire.
    store.upsert('j', {'type': 'interval', 'interval_seconds': 10**9,
                       'next_fire_at': 0.0, 'skip_on_overlap': False})
    sched = js.JobScheduler(pool, tick=0.01)
    sched._tick_once(now=1000.0)
    sched._tick_once(now=1001.0)
    assert len(calls) == 2


def test_stale_inflight_reclaimed(pool, capture, store, monkeypatch):
    calls, _ = capture
    # An entry older than the ceiling is treated as stale → re-fire allowed.
    monkeypatch.setattr(js.settings, 'JOB_SCHEDULER_INFLIGHT_CEILING_SECONDS', 100.0)
    store.upsert('j', {'type': 'interval', 'interval_seconds': 10**9,
                       'next_fire_at': 0.0, 'skip_on_overlap': True})
    sched = js.JobScheduler(pool, tick=0.01)
    sched._tick_once(now=1000.0)                 # in-flight at 1000
    assert sched._in_flight.get('j') == 1000.0
    # 500s later (> ceiling 100) → reclaimed, fires again.
    sched._tick_once(now=1500.0)
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# _in_flight leak-safety on reject paths
# ---------------------------------------------------------------------------

def test_on_complete_clears_inflight_and_persists(pool, capture, store):
    calls, _ = capture
    store.upsert('j', {'type': 'interval', 'interval_seconds': 60, 'next_fire_at': 0.0})
    sched = js.JobScheduler(pool, tick=0.01)
    sched._tick_once(now=1000.0)
    assert 'j' in sched._in_flight
    calls[0]['on_complete']({'status': 'ok'})
    assert 'j' not in sched._in_flight
    sch = store.all()['j']
    assert sch['next_fire_at'] == 1060.0         # now + interval, anchored at fire time
    assert sch['last_status'] == 'ok'


def test_job_stack_full_clears_inflight_keeps_next(pool, capture, store):
    calls, holder = capture
    holder['raise'] = JobStackFull('full')
    store.upsert('j', {'type': 'interval', 'interval_seconds': 60, 'next_fire_at': 0.0})
    sched = js.JobScheduler(pool, tick=0.01)
    sched._tick_once(now=1000.0)
    assert 'j' not in sched._in_flight           # cleared, transient
    # next_fire_at UNCHANGED (0.0) so the next tick retries (not exhausted).
    assert store.all()['j']['next_fire_at'] == 0.0
    assert 'j' not in sched._in_flight


def test_job_not_found_disables_schedule(pool, capture, store):
    calls, holder = capture
    holder['raise'] = JobNotFound('gone')
    store.upsert('j', {'type': 'interval', 'interval_seconds': 60, 'next_fire_at': 0.0})
    sched = js.JobScheduler(pool, tick=0.01)
    sched._tick_once(now=1000.0)
    assert 'j' not in sched._in_flight           # cleared
    sch = store.all()['j']
    assert sch['next_fire_at'] is None           # terminal
    assert sch['enabled'] is False               # never re-fires


def test_generic_error_clears_inflight(pool, capture, store):
    calls, holder = capture
    holder['raise'] = RuntimeError('boom')
    store.upsert('j', {'type': 'interval', 'interval_seconds': 60, 'next_fire_at': 0.0})
    sched = js.JobScheduler(pool, tick=0.01)
    sched._tick_once(now=1000.0)
    assert 'j' not in sched._in_flight           # cleared (run never started)


# ---------------------------------------------------------------------------
# _ensure_job_scheduler — double-checked lock (AC5, mutation guard)
# ---------------------------------------------------------------------------

def test_ensure_job_scheduler_single_instance_concurrent(pool, monkeypatch):
    """N concurrent first-callers must yield exactly ONE JobScheduler (AC5).

    We swap in a construction-counting JobScheduler that sleeps in __init__ to
    widen the race window, then fire many threads at _ensure_job_scheduler.
    Mutation: delete the re-check-under-lock in _ensure_job_scheduler and >1
    instance is constructed → assertion fails.
    """
    constructed = {'n': 0}
    real_cls = js.JobScheduler

    class SlowScheduler(real_cls):
        def __init__(self, pool, *, tick=None):
            super().__init__(pool, tick=tick)
            # sleep AFTER the (already-created) thread object but BEFORE the
            # lock releases, so a racy attach would build several.
            constructed['n'] += 1
            time.sleep(0.05)

    monkeypatch.setattr(js, 'JobScheduler', SlowScheduler)
    monkeypatch.setattr(js, '_scheduler_init_lock', threading.Lock())
    pool._job_scheduler = None

    results = []
    barrier = threading.Barrier(16)

    def worker():
        barrier.wait()
        results.append(js._ensure_job_scheduler(pool))

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert constructed['n'] == 1
    assert len(results) == 16
    assert all(r is results[0] for r in results)     # everyone got the same instance


def test_scheduler_start_is_idempotent_and_stops(pool):
    sched = js.JobScheduler(pool, tick=0.01)
    sched.start()
    sched.start()                                  # no crash / no 2nd thread
    assert sched._thread.is_alive()
    sched.stop()
    assert not sched._thread.is_alive()


def test_scheduler_loop_survives_tick_exception(pool, monkeypatch):
    # A tick that raises must not kill the daemon loop.
    seen = {'n': 0}

    def boom(self, now=None):
        seen['n'] += 1
        raise RuntimeError('tick blew up')

    monkeypatch.setattr(js.JobScheduler, '_tick_once', boom)
    sched = js.JobScheduler(pool, tick=0.01)
    sched.start()
    time.sleep(0.15)
    sched.stop()
    assert seen['n'] >= 2                          # loop kept ticking past exceptions


# ---------------------------------------------------------------------------
# reconcile_scheduler_boot
# ---------------------------------------------------------------------------

def test_reconcile_overdue_interval_not_backfilled(pool, store):
    # An overdue interval (next_fire_at in the past) is set to the SINGLE next
    # future fire — no back-fill of the many missed ticks during downtime.
    now = time.time()
    store.upsert('j', {'type': 'interval', 'interval_seconds': 3600,
                       'next_fire_at': now - 100000})   # very overdue
    out = js.reconcile_scheduler_boot(pool)
    assert out['loaded'] == 1
    sch = store.all()['j']
    # Exactly one future fire, roughly one interval ahead of boot — not dozens.
    assert sch['next_fire_at'] > now
    assert sch['next_fire_at'] <= now + 3600 + 1


def test_reconcile_future_schedule_left_alone(pool, store):
    now = time.time()
    future = now + 100000
    store.upsert('j', {'type': 'interval', 'interval_seconds': 3600, 'next_fire_at': future})
    js.reconcile_scheduler_boot(pool)
    assert store.all()['j']['next_fire_at'] == future   # untouched


def test_reconcile_once_left_alone(pool, store):
    now = time.time()
    # A future 'once' and an exhausted 'once' are both left untouched by reconcile.
    store.upsert('future', {'type': 'once', 'run_at': now + 5000, 'next_fire_at': now + 5000})
    store.upsert('done', {'type': 'once', 'run_at': now - 5, 'next_fire_at': None})
    out = js.reconcile_scheduler_boot(pool)
    assert out['loaded'] == 2
    assert store.all()['future']['next_fire_at'] == now + 5000
    assert store.all()['done']['next_fire_at'] is None
    assert store.all()['done'].get('enabled', True) is not False   # not re-disabled


def test_reconcile_disabled_overdue_not_revived(pool, store):
    # A disabled overdue interval is not revived (left as-is).
    now = time.time()
    store.upsert('off', {'type': 'interval', 'interval_seconds': 3600,
                         'next_fire_at': now - 1000, 'enabled': False})
    js.reconcile_scheduler_boot(pool)
    assert store.all()['off']['next_fire_at'] == now - 1000   # not advanced


def test_reconcile_inert_without_file(tmp_path):
    # No schedule file → store loads empty; reconcile returns zeros, no raise.
    p = FakePool()
    p._job_schedule_store = js.JobScheduleStore(tmp_path / 'nope.json')
    out = js.reconcile_scheduler_boot(p)
    assert out == {'loaded': 0, 'recomputed': 0}


# ── normalize_new_schedule (BUG_0659) ─────────────────────────────────────────
# Compute-only helper the REST upsert uses to give a freshly created schedule a
# valid next_fire_at; returns None on any no-fire schedule so the route rejects.

def test_normalize_new_schedule_valid_cron_sets_enabled_and_next_fire():
    now = time.time()
    sched = {'type': 'cron', 'cron': '0 9 * * 1', 'payload': {'x': 1}}
    out = js.normalize_new_schedule(sched, now=now)
    assert out is not None
    assert out['enabled'] is True                      # defaulted
    assert out['next_fire_at'] is not None and out['next_fire_at'] > now
    assert out['payload'] == {'x': 1}                  # copied verbatim
    assert 'next_fire_at' not in sched                 # input not mutated (copy)


def test_normalize_new_schedule_invalid_cron_returns_none():
    assert js.normalize_new_schedule({'type': 'cron', 'cron': '0 9 * * 1 5'}, now=time.time()) is None


def test_normalize_new_schedule_bad_interval_returns_none():
    now = time.time()
    assert js.normalize_new_schedule({'type': 'interval', 'interval_seconds': 0}, now=now) is None
    assert js.normalize_new_schedule({'type': 'interval', 'interval_seconds': -5}, now=now) is None
    assert js.normalize_new_schedule({'type': 'interval', 'interval_seconds': 'abc'}, now=now) is None


def test_normalize_new_schedule_past_once_returns_none():
    assert js.normalize_new_schedule({'type': 'once', 'run_at': time.time() - 3600}, now=time.time()) is None


# ---------------------------------------------------------------------------
# should_start_scheduler — boot predicate (flag force-start OR jobs imply it)
# ---------------------------------------------------------------------------


def test_should_start_flag_on_no_jobs_starts(pool):
    """Force-flag with an empty store still starts (flag = force-start-with-zero-jobs)."""
    assert pool._job_schedule_store.all() == {}
    assert js.should_start_scheduler(pool, True) is True


def test_should_start_flag_off_enabled_job_starts(pool):
    """With the flag off, a saved enabled schedule still implies a running scheduler."""
    pool._job_schedule_store.upsert('a', {'type': 'interval', 'interval_seconds': 3600,
                                          'next_fire_at': time.time() + 3600})
    assert js.should_start_scheduler(pool, False) is True


def test_should_start_flag_off_disabled_only_does_not(pool):
    """A single explicitly-disabled schedule does not imply a scheduler."""
    pool._job_schedule_store.upsert('a', {'type': 'interval', 'interval_seconds': 3600,
                                          'enabled': False, 'next_fire_at': time.time() + 3600})
    assert js.should_start_scheduler(pool, False) is False


def test_should_start_empty_store_flag_off_does_not(pool):
    """Nothing saved and the flag off: inert, no scheduler."""
    assert js.should_start_scheduler(pool, False) is False


def test_should_start_mixed_store_starts_for_the_enabled_one(pool):
    """One enabled among disabled ones is enough to imply a running scheduler."""
    store = pool._job_schedule_store
    store.upsert('off', {'type': 'once', 'run_at': time.time() - 10, 'enabled': False})
    store.upsert('on', {'type': 'interval', 'interval_seconds': 60,
                        'next_fire_at': time.time() + 60})
    assert js.should_start_scheduler(pool, False) is True


def test_has_enabled_schedules_treats_blank_dict_as_off(pool):
    """An empty schedule dict mirrors _tick_once's `not sch` skip and never counts."""
    pool._job_schedule_store.upsert('blank', {})
    assert js._has_enabled_schedules(pool) is False
    assert js.should_start_scheduler(pool, False) is False


# ---------------------------------------------------------------------------
# start()/stop() lifecycle — a stopped scheduler must re-arm
# ---------------------------------------------------------------------------

def test_start_rearms_after_stop_and_resumes_ticking(pool):
    """stop() then start() must resume ticking (a dead Thread cannot restart).

    Drives the REAL daemon thread with ``_tick_once`` stubbed to a counter, so no
    schedule or SOLO run is exercised. This guards the re-arm fix: with the old
    ``start()`` (``if self._started: return``) the second ``start()`` would no-op
    against the dead thread and ``ticks`` would never climb past its post-stop
    value.
    """
    ticks = []
    sched = js.JobScheduler(pool, tick=0.02)
    sched._tick_once = lambda: ticks.append(time.monotonic())

    def _wait_for(n, deadline=3.0):
        end = time.monotonic() + deadline
        while time.monotonic() < end and len(ticks) < n:
            time.sleep(0.01)
        return len(ticks)

    try:
        sched.start()
        assert _wait_for(2) >= 2, 'first start never ticked'
        sched.stop()
        assert not sched._thread.is_alive(), 'thread still alive after stop()'
        after_stop = len(ticks)
        time.sleep(0.08)                      # ~4 tick periods: a zombie would land
        assert len(ticks) == after_stop, 'kept ticking after stop()'

        sched.start()                         # the re-arm path
        assert _wait_for(after_stop + 2), 'start() after stop() did not resume ticking'
        assert sched._thread.is_alive(), 're-armed scheduler did not come back alive'
    finally:
        sched.stop()
