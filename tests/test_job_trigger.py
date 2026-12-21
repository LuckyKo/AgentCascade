"""Tests for the event-job trigger layer (BUG_0377 Commit 3).

Two layers:

  * ``trigger_job`` + the LIFO worker (unit): a trigger is validated and queued, the
    daemon worker pops it and runs it via ``run_job`` (mocked); an unknown/disabled id
    raises ``JobNotFound`` and an at-capacity stack raises ``JobStackFull``; two rapid
    triggers run most-recent-first; runs are strictly serial; ``stop()`` joins the thread.
  * ``/api/jobs`` REST surfaces (status-code mapping): upsert + list, and the trigger
    codes 202 queued / 404 unknown / 503 full, plus the swap-off 501 gate.

Run: pytest tests/test_job_trigger.py -v
"""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_cascade import job_driver
from agent_cascade.api_server import build_jobs_router
from agent_cascade.job_driver import JobNotFound, JobStackFull, trigger_job
from agent_cascade import job_scheduler
from agent_cascade.job_registry import JobRegistry
from agent_cascade.job_scheduler import JobScheduleStore


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    """Jobs run a stack swap, so every path is gated on ENABLE_STACK_SWAP (on here)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)


def _registry(tmp_path, job_ids=('quick',)):
    """A real JobRegistry seeded with the requested enabled job ids."""
    reg = JobRegistry(tmp_path / 'jobs.json')
    for jid in job_ids:
        reg.upsert({'job_id': jid, 'system_prompt': f'You are {jid}.'})
    return reg


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        time.sleep(0.005)
    return predicate()


def test_trigger_queues_and_worker_runs_job(monkeypatch, tmp_path):
    """A successful trigger is queued, then the daemon worker pops and runs it."""
    reg = _registry(tmp_path, ('quick',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)
    ran = []
    monkeypatch.setattr(job_driver, 'run_job',
                        lambda pool, jd, payload, ui_cfg=None, effort=None, on_complete=None, **kw: ran.append((jd['job_id'], payload)))

    pool = SimpleNamespace()
    depth = trigger_job(pool, 'quick', 'hello')
    assert depth == 1
    assert _wait_until(lambda: ran == [('quick', 'hello')]), f'worker did not run job: {ran}'
    job_driver._ensure_job_worker(pool).stop()


def test_trigger_threads_effort_to_run_job(monkeypatch, tmp_path):
    """A per-trigger effort override is carried through the worker to run_job."""
    reg = _registry(tmp_path, ('quick',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)
    seen = []
    monkeypatch.setattr(job_driver, 'run_job',
                        lambda pool, jd, payload, ui_cfg=None, effort=None, on_complete=None, **kw: seen.append(effort))
    pool = SimpleNamespace()
    trigger_job(pool, 'quick', 'hi', effort='high')
    assert _wait_until(lambda: seen == ['high']), f'worker did not pass effort: {seen}'
    job_driver._ensure_job_worker(pool).stop()


def test_trigger_without_effort_passes_none(monkeypatch, tmp_path):
    """No override -> run_job sees effort=None, so the job's own default applies."""
    reg = _registry(tmp_path, ('quick',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)
    seen = []
    monkeypatch.setattr(job_driver, 'run_job',
                        lambda pool, jd, payload, ui_cfg=None, effort=None, on_complete=None, **kw: seen.append(effort))
    pool = SimpleNamespace()
    trigger_job(pool, 'quick', 'hi')
    assert _wait_until(lambda: seen == [None]), f'worker passed {seen}'
    job_driver._ensure_job_worker(pool).stop()


def test_trigger_unknown_job_raises_not_found(monkeypatch, tmp_path):
    """An unknown job id is rejected before any worker is created."""
    reg = _registry(tmp_path, ('quick',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)

    with pytest.raises(JobNotFound):
        trigger_job(SimpleNamespace(), 'nope', 'x')


def test_trigger_disabled_job_raises_not_found(monkeypatch, tmp_path):
    """A registered-but-disabled job is also rejected as not found."""
    reg = _registry(tmp_path, ('quick',))
    reg.upsert({'job_id': 'off', 'system_prompt': 'x', 'enabled': False})
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)

    with pytest.raises(JobNotFound):
        trigger_job(SimpleNamespace(), 'off', 'x')


def test_trigger_overflow_raises_stack_full(monkeypatch, tmp_path):
    """Pushing past JOB_STACK_DEPTH raises JobStackFull (worker blocked on a job)."""
    monkeypatch.setattr(job_driver.settings, 'JOB_STACK_DEPTH', 2)
    reg = _registry(tmp_path, ('j',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)
    gate = threading.Event()
    entered = threading.Event()

    def fake_run_job(pool, jd, payload, ui_cfg=None, effort=None, on_complete=None, **kw):
        if payload == 'block':
            entered.set()
            gate.wait(5)
        return {'status': 'ok'}

    monkeypatch.setattr(job_driver, 'run_job', fake_run_job)
    pool = SimpleNamespace()
    trigger_job(pool, 'j', 'block')      # worker pops it and blocks (off the stack)
    assert entered.wait(5), 'worker never entered run_job'
    assert trigger_job(pool, 'j', 'p1') == 1
    assert trigger_job(pool, 'j', 'p2') == 2
    with pytest.raises(JobStackFull):
        trigger_job(pool, 'j', 'p3')
    gate.set()
    job_driver._ensure_job_worker(pool).stop()


def test_two_triggers_run_lifo_second_first(monkeypatch, tmp_path):
    """Two triggers queued while a blocker runs are executed most-recent-first."""
    reg = _registry(tmp_path, ('block', 'a', 'c'))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)
    order = []
    gate = threading.Event()
    entered = threading.Event()

    def fake_run_job(pool, jd, payload, ui_cfg=None, effort=None, on_complete=None, **kw):
        jid = jd['job_id']
        if jid == 'block':
            entered.set()
            gate.wait(5)
        else:
            order.append(jid)
        return {'status': 'ok'}

    monkeypatch.setattr(job_driver, 'run_job', fake_run_job)
    pool = SimpleNamespace()
    trigger_job(pool, 'block', 'block')   # occupy the worker
    assert entered.wait(5)
    trigger_job(pool, 'a', 'a')           # stack: [a]
    trigger_job(pool, 'c', 'c')           # stack: [a, c]  (c pushed last)
    gate.set()                            # release; worker drains LIFO -> c then a
    assert _wait_until(lambda: order == ['c', 'a']), f'expected LIFO [c,a], got {order}'
    job_driver._ensure_job_worker(pool).stop()


def test_worker_runs_jobs_serially(monkeypatch, tmp_path):
    """The single worker never runs two jobs concurrently."""
    reg = _registry(tmp_path, ('j',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)
    lock = threading.Lock()
    state = {'running': 0, 'max': 0}

    def fake_run_job(pool, jd, payload, ui_cfg=None, effort=None, on_complete=None, **kw):
        with lock:
            state['running'] += 1
            state['max'] = max(state['max'], state['running'])
        time.sleep(0.02)
        with lock:
            state['running'] -= 1

    monkeypatch.setattr(job_driver, 'run_job', fake_run_job)
    pool = SimpleNamespace()
    for _ in range(3):
        trigger_job(pool, 'j', 'x')
    w = job_driver._ensure_job_worker(pool)
    assert _wait_until(lambda: state['max'] >= 1)  # at least one ran
    # Poll drain to completion by stopping (join) — stop() waits up to its timeout.
    w.stop(timeout=3.0)
    assert state['max'] == 1, f'jobs ran concurrently (max={state['max']})'


def test_concurrent_triggers_spawn_single_worker(monkeypatch, tmp_path):
    """M1: N racing first-use triggers create exactly ONE worker thread and run all N jobs.

    The lazy pool._job_worker singleton is guarded by _worker_init_lock. Without it two
    concurrent triggers (e.g. REST requests via asyncio.to_thread) can both read None and
    each spawn a daemon thread sharing one LIFO stack -> two concurrent run_job swaps,
    breaking seriality. The test forces the race window open (barrier + construction sleep)
    so it deterministically fails against the unlocked version.
    """
    monkeypatch.setattr(job_driver.settings, 'JOB_STACK_DEPTH', 64)  # > N: no JobStackFull
    reg = _registry(tmp_path, ('quick',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)

    processed = []
    rec_lock = threading.Lock()

    def fake_run_job(pool, jd, payload, ui_cfg=None, effort=None, on_complete=None, **kw):
        with rec_lock:
            processed.append(payload)
        return {'status': 'ok'}
    monkeypatch.setattr(job_driver, 'run_job', fake_run_job)

    # Widen the create window: delay AFTER the real __init__ (which already started the
    # daemon thread) but before it returns/assigns, so a pre-lock second caller still
    # sees pool._job_worker is None and builds its own worker+thread.
    RealWorker = job_driver._JobWorker

    class _SlowWorker(RealWorker):
        def __init__(self, pool):
            super().__init__(pool)
            time.sleep(0.1)
    monkeypatch.setattr(job_driver, '_JobWorker', _SlowWorker)

    pool = SimpleNamespace()
    n = 10
    # Baseline JobWorker threads (other tests' workers should be stopped/joined, but
    # snapshot so environmental noise can't affect the count we assert on).
    before = [t for t in threading.enumerate() if t.name == 'JobWorker']

    barrier = threading.Barrier(n)

    def fire(i):
        barrier.wait()  # release all n threads into trigger_job simultaneously -> race create
        trigger_job(pool, 'quick', f'p{i}')

    threads = [threading.Thread(target=fire, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # The fix guarantees one worker -> exactly one NEW JobWorker daemon thread.
    now_workers = [t for t in threading.enumerate() if t.name == 'JobWorker']
    assert len(now_workers) == len(before) + 1, (
        f'expected exactly one new JobWorker thread; before={len(before)}, '
        f'after={len(now_workers)} (a duplicate worker means the init race won)')

    # That one LIFO worker drained every queued job exactly once (no job lost or doubled).
    assert _wait_until(lambda: len(processed) == n, timeout=5.0), f'processed={sorted(processed)}'
    assert sorted(processed) == sorted(f'p{i}' for i in range(n))
    assert len(set(processed)) == n  # each run exactly once

    job_driver._ensure_job_worker(pool).stop(timeout=3.0)


def test_stop_shuts_down_worker_thread(monkeypatch, tmp_path):
    """stop() signals shutdown and joins the worker thread."""
    reg = _registry(tmp_path, ('quick',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)
    monkeypatch.setattr(job_driver, 'run_job', lambda *a, **k: None)
    pool = SimpleNamespace()
    trigger_job(pool, 'quick', 'x')
    worker = job_driver._ensure_job_worker(pool)
    worker.stop(timeout=3.0)
    assert not worker._thread.is_alive()


def test_worker_forwards_on_complete_to_run_job(monkeypatch, tmp_path):
    """The worker must forward trigger_job's on_complete through to run_job.

    This pins the one new link the WS /quick completion-push depends on that no other test
    covers: trigger_job(on_complete=cb) -> queue -> run_job(..., on_complete=cb). A worker that
    dropped the kwarg would silently break the UI notification with no other symptom, so it's
    asserted by identity (the exact callable threaded through), not mere presence.
    """
    reg = _registry(tmp_path, ('quick',))
    monkeypatch.setattr(job_driver, '_ensure_job_registry', lambda pool: reg)
    seen = {}

    def fake_run_job(pool, jd, payload, ui_cfg=None, effort=None, on_complete=None, **kw):
        seen['job'] = jd['job_id']
        seen['payload'] = payload
        seen['on_complete'] = on_complete

    monkeypatch.setattr(job_driver, 'run_job', fake_run_job)
    pool = SimpleNamespace()

    def cb(result):
        return None
    trigger_job(pool, 'quick', 'hi', on_complete=cb)

    assert _wait_until(lambda: 'job' in seen), f'worker never ran job: {seen}'
    assert seen['on_complete'] is cb  # the exact callback, threaded end-to-end


# ── REST surfaces (status-code mapping) ────────────────────────────────────────

def _make_app(pool):
    app = FastAPI()
    app.include_router(build_jobs_router(pool))
    return TestClient(app, raise_server_exceptions=False)


def _pool_with_registry(monkeypatch, reg):
    """A dummy pool plus a patched _ensure_job_registry returning reg (no disk per call)."""
    monkeypatch.setattr('agent_cascade.job_registry._ensure_job_registry', lambda pool: reg)
    return SimpleNamespace()


def test_rest_upsert_and_list(monkeypatch, tmp_path):
    reg = JobRegistry(tmp_path / 'jobs.json')
    pool = _pool_with_registry(monkeypatch, reg)
    client = _make_app(pool)

    r = client.post('/api/jobs', json={'job_id': 'npc', 'system_prompt': 'shop', 'max_turns': 3})
    assert r.status_code == 200, r.text
    assert r.json()['job']['job_id'] == 'npc'

    r = client.get('/api/jobs')
    assert r.status_code == 200, r.text
    assert 'npc' in r.json()

    # No usable job_id -> 400, nothing stored.
    r = client.post('/api/jobs', json={'system_prompt': 'no id'})
    assert r.status_code == 400
    assert 'npc' in client.get('/api/jobs').json()


def test_rest_trigger_queued_returns_202(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    monkeypatch.setattr(job_driver, 'trigger_job', lambda pool, jid, payload, ui_cfg=None, effort=None: 1)
    client = _make_app(pool)

    r = client.post('/api/jobs/trigger', json={'job_id': 'quick', 'payload': 'hi'})
    assert r.status_code == 202, r.text
    assert r.json()['status'] == 'queued'


def test_rest_trigger_unknown_returns_404(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)

    def boom(pool, jid, payload, ui_cfg=None, effort=None):
        raise JobNotFound(f'job {jid!r} not found or disabled')

    monkeypatch.setattr(job_driver, 'trigger_job', boom)
    client = _make_app(pool)

    r = client.post('/api/jobs/trigger', json={'job_id': 'ghost', 'payload': 'hi'})
    assert r.status_code == 404, r.text


def test_rest_trigger_full_returns_503(monkeypatch, tmp_path):
    # 'quick' now dispatches via the SOLO path (quickjob_solo.trigger_solo_quick),
    # bypassing job_driver.trigger_job; use a park-path job id so the patched
    # trigger_job and its JobStackFull are what the router actually calls.
    reg = _registry(tmp_path, ('parked',))
    pool = _pool_with_registry(monkeypatch, reg)

    def boom(pool, jid, payload, ui_cfg=None, effort=None):
        raise JobStackFull('job stack full')

    monkeypatch.setattr(job_driver, 'trigger_job', boom)
    client = _make_app(pool)

    r = client.post('/api/jobs/trigger', json={'job_id': 'parked', 'payload': 'hi'})
    assert r.status_code == 503, r.text


def test_rest_trigger_requires_job_id(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    client = _make_app(pool)
    r = client.post('/api/jobs/trigger', json={'payload': 'hi'})
    assert r.status_code == 400


def test_rest_trigger_threads_effort(monkeypatch, tmp_path):
    """An effort field in the trigger body is forwarded to trigger_job as an override.

    Uses a park-path job id: 'quick' dispatches via the SOLO path, which would
    bypass the patched ``job_driver.trigger_job`` this test observes.
    """
    reg = _registry(tmp_path, ('parked',))
    pool = _pool_with_registry(monkeypatch, reg)
    seen = {}

    def rec(pool, jid, payload, ui_cfg=None, effort=None):
        seen.update(jid=jid, effort=effort)
        return 1

    monkeypatch.setattr(job_driver, 'trigger_job', rec)
    client = _make_app(pool)
    r = client.post('/api/jobs/trigger', json={'job_id': 'parked', 'payload': 'hi', 'effort': 'high'})
    assert r.status_code == 202, r.text
    assert seen == {'jid': 'parked', 'effort': 'high'}


def test_rest_trigger_rejects_bad_effort(monkeypatch, tmp_path):
    """A non-notch effort value is rejected with 400 before any trigger is queued."""
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    monkeypatch.setattr(job_driver, 'trigger_job',
                        lambda pool, jid, payload, ui_cfg=None, effort=None: 1)
    client = _make_app(pool)
    r = client.post('/api/jobs/trigger', json={'job_id': 'quick', 'payload': 'hi', 'effort': 'banana'})
    assert r.status_code == 400, r.text


def test_rest_jobs_gated_off_returns_501(monkeypatch, tmp_path):
    """Swap-independent job registry writes succeed with swap off; only park-path firing 501s.

    Defining a job swaps nothing — a job definition is just a registry record — so
    POST /api/jobs (upsert) and GET /api/jobs (a read-only list) gate only on a live
    pool and work with ENABLE_STACK_SWAP off (the panel names new jobs through this
    route, then attaches a schedule). Only *firing* a non-built-in park-path job swaps
    the live stack, so POST /api/jobs/trigger still answers 501 without swap.
    """
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    client = _make_app(pool)
    r = client.get('/api/jobs')
    assert r.status_code == 200, r.text
    assert 'quick' in r.json(), r.text
    # Upsert is pool-only: a new job stores and reads back with swap off.
    assert client.post('/api/jobs', json={'job_id': 'x'}).status_code == 200
    assert 'x' in client.get('/api/jobs').json()
    # Firing a park-path job is still swap-gated.
    assert client.post('/api/jobs/trigger', json={'job_id': 'parked'}).status_code == 501


# ── Schedule CRUD REST surfaces (BUG_0659) ────────────────────────────────────
# Routes use the SHARED pool store and the registry check; swap-independent.
# We patch _ensure_schedule_store to a temp store so no production
# job_schedules.json is ever touched.

def _schedule_store(monkeypatch, tmp_path):
    """Route _ensure_schedule_store -> a temp store (isolated from prod log dir)."""
    store = JobScheduleStore(tmp_path / 'job_schedules.json')
    store.load()
    monkeypatch.setattr(job_scheduler, '_ensure_schedule_store', lambda pool: store)
    return store


def test_rest_schedule_upsert_valid_returns_200(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick', 'schedule': {'type': 'cron', 'cron': '0 9 * * 1'}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['status'] == 'ok'
    assert body['job_id'] == 'quick'
    assert body['schedule']['next_fire_at'] is not None   # regression: computed on create
    assert body['schedule']['enabled'] is True
    assert 'quick' in store.all()                         # persisted to the shared store


def test_rest_schedule_upsert_unknown_job_returns_404(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'ghost', 'schedule': {'type': 'cron', 'cron': '0 9 * * 1'}})
    assert r.status_code == 404, r.text
    assert 'ghost' not in store.all()


def test_rest_schedule_upsert_invalid_effort_returns_400(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick',
                          'schedule': {'type': 'cron', 'cron': '0 9 * * 1', 'effort': 'mega'}})
    assert r.status_code == 400, r.text
    assert "effort' must be one of" in r.json()['message']   # same wording as trigger route
    assert 'quick' not in store.all()


def _pool_with_agents(monkeypatch, reg, agents):
    """Registry-backed pool that also exposes list_agents (the validator's source of truth)."""
    monkeypatch.setattr('agent_cascade.job_registry._ensure_job_registry', lambda pool: reg)
    return SimpleNamespace(list_agents=lambda: list(agents))


def test_rest_schedule_upsert_stores_agent_class_verbatim(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_agents(monkeypatch, reg, ['generalist', 'orchestrator', 'coder'])
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick',
                          'schedule': {'type': 'cron', 'cron': '0 9 * * 1', 'agent_class': 'coder'}})
    assert r.status_code == 200, r.text
    assert store.all()['quick']['agent_class'] == 'coder'   # preserved, not lower-cased


def test_rest_schedule_upsert_agent_class_is_case_sensitive(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_agents(monkeypatch, reg, ['generalist', 'orchestrator'])
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    # 'Orchestrator' differs only by case from the registered 'orchestrator' -> reject.
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick',
                          'schedule': {'type': 'cron', 'cron': '0 9 * * 1', 'agent_class': 'Orchestrator'}})
    assert r.status_code == 400, r.text
    assert 'agent_class' in r.json()['message']
    assert 'quick' not in store.all()


def test_rest_schedule_upsert_rejects_unknown_agent_class(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_agents(monkeypatch, reg, ['generalist', 'orchestrator'])
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick',
                          'schedule': {'type': 'cron', 'cron': '0 9 * * 1', 'agent_class': 'ghost'}})
    assert r.status_code == 400, r.text
    assert 'agent_class' in r.json()['message']   # the message must name the rejected field
    assert 'quick' not in store.all()


def test_rest_schedule_rejects_empty_string_agent_class(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_agents(monkeypatch, reg, ['generalist', 'orchestrator'])
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick',
                          'schedule': {'type': 'cron', 'cron': '0 9 * * 1', 'agent_class': ''}})
    assert r.status_code == 400, r.text   # present-but-empty is invalid; omit is the sentinel


def test_rest_schedule_fails_closed_when_no_agents_registered(monkeypatch, tmp_path):
    """An empty/failing agent registry must reject a named class rather than silently accept."""
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_agents(monkeypatch, reg, [])   # empty list_agents
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick',
                          'schedule': {'type': 'cron', 'cron': '0 9 * * 1', 'agent_class': 'coder'}})
    assert r.status_code == 400, r.text   # no silent accept against an empty registry


def test_rest_job_upsert_rejects_bad_agent_class(monkeypatch, tmp_path):
    reg = JobRegistry(tmp_path / 'jobs.json')
    pool = _pool_with_agents(monkeypatch, reg, ['generalist', 'orchestrator'])
    client = _make_app(pool)
    r = client.post('/api/jobs', json={'job_id': 'npc', 'system_prompt': 'x', 'agent_class': 'ghost'})
    assert r.status_code == 400, r.text
    assert reg.get('npc') is None   # rejected before persisting


def test_rest_job_upsert_stores_valid_agent_class(monkeypatch, tmp_path):
    reg = JobRegistry(tmp_path / 'jobs.json')
    pool = _pool_with_agents(monkeypatch, reg, ['generalist', 'orchestrator'])
    client = _make_app(pool)
    r = client.post('/api/jobs', json={'job_id': 'npc', 'system_prompt': 'x', 'agent_class': 'orchestrator'})
    assert r.status_code == 200, r.text
    assert r.json()['job']['agent_class'] == 'orchestrator'   # normalized carries the field


def test_rest_schedule_upsert_invalid_schedule_not_stored(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    # malformed cron (6 fields) -> 400, nothing stored
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick', 'schedule': {'type': 'cron', 'cron': '0 9 * * 1 5'}})
    assert r.status_code == 400, r.text
    # 'once' with a past run_at -> 400, nothing stored
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick', 'schedule': {'type': 'once', 'run_at': time.time() - 3600}})
    assert r.status_code == 400, r.text
    assert 'quick' not in store.all()


def test_rest_schedule_reenable_past_once_without_new_run_at_not_revived(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    past = time.time() - 3600
    # Simulate an exhausted once already persisted (enabled flipped off by mark_fire).
    store.upsert('quick', {'type': 'once', 'run_at': past, 'enabled': False})
    # Re-enable with the SAME past run_at -> rejected, NOT revived (full replacement).
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick', 'schedule': {'type': 'once', 'run_at': past, 'enabled': True}})
    assert r.status_code == 400, r.text
    rec = store.all()['quick']
    assert rec['enabled'] is False                        # not flipped, original record intact


def test_rest_schedule_list_shows_stored(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    client.post('/api/jobs/schedule',
                json={'job_id': 'quick', 'schedule': {'type': 'cron', 'cron': '0 9 * * 1'}})
    r = client.get('/api/jobs/schedule')
    assert r.status_code == 200, r.text
    sch = r.json()['quick']
    assert sch['next_fire_at'] is not None
    assert sch['enabled'] is True


def test_rest_schedule_delete_existing_and_absent(monkeypatch, tmp_path):
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    store = _schedule_store(monkeypatch, tmp_path)
    client = _make_app(pool)
    client.post('/api/jobs/schedule',
                json={'job_id': 'quick', 'schedule': {'type': 'cron', 'cron': '0 9 * * 1'}})
    r = client.delete('/api/jobs/schedule/quick')
    assert r.status_code == 200, r.text
    assert r.json()['existed'] is True
    assert 'quick' not in store.all()
    r = client.delete('/api/jobs/schedule/quick')
    assert r.status_code == 404, r.text


def _sched_double(monkeypatch):
    """Patch ``_ensure_job_scheduler`` to a MagicMock stand-in (no real tick thread).

    The REST upsert path calls ``_ensure_job_scheduler(pool).start()``; the delete
    path may call ``pool._job_scheduler.stop()``. Seeding the SAME mock onto the
    pool backs both, so start/stop order is observable. The pool stays a real
    SimpleNamespace, so ``getattr(pool, '_job_scheduler', None)`` is genuinely
    None when not seeded — the negative controls are meaningful.
    """
    sched = MagicMock()
    monkeypatch.setattr(job_scheduler, '_ensure_job_scheduler', lambda pool, *a, **k: sched)
    return sched


def test_rest_schedule_upsert_enabled_starts_scheduler(monkeypatch, tmp_path):
    """Writing an enabled schedule starts the scheduler (a saved job implies one)."""
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)   # SimpleNamespace, no scheduler attrs
    _schedule_store(monkeypatch, tmp_path)
    sched = _sched_double(monkeypatch)
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick', 'schedule': {'type': 'cron', 'cron': '0 9 * * 1'}})
    assert r.status_code == 200, r.text
    assert r.json()['schedule'].get('enabled', True) is True
    assert sched.start.call_count == 1
    assert sched.stop.call_count == 0


def test_rest_schedule_upsert_disabled_does_not_start_scheduler(monkeypatch, tmp_path):
    """Disabling a schedule on an otherwise-empty store must not start or attach it."""
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    _schedule_store(monkeypatch, tmp_path)
    sched = _sched_double(monkeypatch)
    client = _make_app(pool)
    r = client.post('/api/jobs/schedule',
                    json={'job_id': 'quick',
                          'schedule': {'type': 'cron', 'cron': '0 9 * * 1', 'enabled': False}})
    assert r.status_code == 200, r.text
    assert r.json()['schedule'].get('enabled') is False
    assert sched.start.call_count == 0
    assert '_job_scheduler' not in vars(pool)     # no real scheduler attached


def test_rest_schedule_delete_last_enabled_stops_scheduler(monkeypatch, tmp_path):
    """Removing the last enabled schedule stops an already-running scheduler."""
    reg = _registry(tmp_path, ('quick',))
    pool = _pool_with_registry(monkeypatch, reg)
    store = _schedule_store(monkeypatch, tmp_path)
    sched = _sched_double(monkeypatch)
    pool._job_scheduler = sched                    # simulate scheduler already running
    store.upsert('quick', {'type': 'interval', 'interval_seconds': 3600,
                           'next_fire_at': time.time() + 3600})
    client = _make_app(pool)
    r = client.delete('/api/jobs/schedule/quick')
    assert r.status_code == 200, r.text
    assert sched.stop.call_count == 1
    assert sched.start.call_count == 0


def test_rest_schedule_delete_keeps_others_enabled_running(monkeypatch, tmp_path):
    """Deleting one of two enabled schedules must not stop the running scheduler."""
    reg = _registry(tmp_path, ('quick', 'other'))
    pool = _pool_with_registry(monkeypatch, reg)
    store = _schedule_store(monkeypatch, tmp_path)
    sched = _sched_double(monkeypatch)
    pool._job_scheduler = sched
    store.upsert('quick', {'type': 'interval', 'interval_seconds': 3600,
                           'next_fire_at': time.time() + 3600})
    store.upsert('other', {'type': 'interval', 'interval_seconds': 600,
                           'next_fire_at': time.time() + 600})
    client = _make_app(pool)
    r = client.delete('/api/jobs/schedule/quick')
    assert r.status_code == 200, r.text
    assert sched.stop.call_count == 0              # another enabled schedule remains
    assert sched.start.call_count == 1             # idempotent start, never a stop
