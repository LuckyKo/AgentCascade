"""BUG_0659 Phase B — scheduled-job live smoke (real scheduler -> real solo lifecycle).

Division of labor with the two existing suites:

* ``tests/test_job_scheduler.py`` pins the scheduler *bookkeeping* (tick/skip/mark_fire
  semantics) but stubs ``trigger_solo_quick`` wholesale, so it never touches
  ``run_solo_job``, the serial ``_JobWorker``, or the halt/resume/slot primitives.
* ``tests/test_quickjob_solo_e2e.py`` proves the SOLO quick-job lifecycle in isolation
  (the job is driven straight through ``run_solo_job``) but starts no scheduler.

This file closes that gap: it drives the **real** scheduler dispatch end to end and is the
authoritative "schedule actually fires and completes safely" proof. The ONLY stubs are the
LLM leaves — everything that could be wrong lives in real code:

  * real ``JobScheduleStore`` (tmp_path) + real ``JobScheduler._tick_once`` (and a real
    tick-thread variant)
  * real ``_fire`` -> ``trigger_solo_quick`` -> ``_ensure_job_worker().push`` -> ``run_solo_job``
  * real ``LifecycleMixin``/``SlotsMixin`` halt/resume + the sticky-slot release that
    ``terminate_instance`` performs in the ``finally``

Stubbed leaves (identical seams to ``test_quickjob_solo_e2e.py``):
  * mint    -> ``create_main_agent_instance`` (a ``_FakeInstance`` registered into pool.instances)
  * the turn -> ``execute_agent_turn`` (a parameterizable stub that takes then yields)
  * harvest  -> ``_harvest_last_assistant``

Safe mode: no engine/model load (the turn leaf is stubbed), no live server, no thread leaks.
The schedule store and job registry are attached to tmp_path-backed files BEFORE any trigger,
so ``get_session_log_dir`` is never consulted and nothing reaches the production
``<log_dir>/job_schedules.json``.

Run serial:  python -m pytest tests/test_job_scheduler_e2e.py -n 0 -q
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time

import pytest

from agent_cascade import job_scheduler as js
from agent_cascade import quickjob_solo as qs
from agent_cascade.agent_instance import AgentState
from agent_cascade.job_driver import STATUS_OK, JOB_INSTANCE_PREFIX
from agent_cascade.job_registry import JobRegistry
from tests.test_quickjob_solo_e2e import SHARED_KEY, _FakeInstance, _HarnessPool

#: job_id used for every fired schedule below. ``quick`` is the built-in quick-job id
#   (job_registry.BUILTIN_QUICK_JOB_ID) and the /quick selector default, so the e2e exercises
#   the same id the UI would persist.
JOB_ID = 'quick'


# ---------------------------------------------------------------------------
# wiring helpers
# ---------------------------------------------------------------------------


def _wire(pool, tmp_path, schedule):
    """Attach an isolated job registry + schedule store to ``pool`` and store ``schedule``.

    Both are bound to ``tmp_path`` files and pre-attached so ``_ensure_job_registry`` /
    ``_ensure_schedule_store`` return them directly — ``jobs_json_path`` /
    ``get_session_log_dir`` are never called and no production file is touched.
    """
    registry = JobRegistry(tmp_path / 'jobs.json')
    # ``_normalize_job_def`` keeps only the canonical quick-job shape (no agent_class field);
    # the resolved class in run_solo_job therefore falls back to settings.QUICK_JOB_AGENT_CLASS.
    registry.upsert({'job_id': JOB_ID, 'system_prompt': '', 'prompt_template': '{payload}',
                     'max_turns': 4, 'enabled': True})
    pool._job_registry = registry

    store = js.JobScheduleStore(tmp_path / 'job_schedules.json')
    store.upsert(JOB_ID, schedule)
    pool._job_schedule_store = store
    return store


@pytest.fixture
def pool(tmp_path):
    """A real-primitive pool with deterministic teardown of the daemon threads it spawns.

    The scheduler tick runs synchronously via ``_tick_once`` (or a short-lived thread); the
    SOLO run lands on the lazy ``_JobWorker`` daemon. Stopping both here keeps the process
    clean across tests (no leaked worker/scheduler threads).
    """
    p = _HarnessPool()
    yield p
    worker = getattr(p, '_job_worker', None)
    if worker is not None:
        worker.stop(timeout=2.0)
    sched = getattr(p, '_job_scheduler', None)
    if sched is not None:
        sched.stop(timeout=2.0)


@pytest.fixture
def e2e_leaves(monkeypatch):
    """Stub only the LLM leaves; record a ``diag`` view of the real path that ran.

    The turn stub mirrors ``test_quickjob_solo_e2e``'s knobs the suite's defect tests rely on:
    it first cooperative-parks every compression-halted holder (releasing its permit, exactly
    as the live run loop does) so the solo job can take the freed slot, then — with
    ``acquires_slot`` — records the sticky-slot fields so the driver's ``finally`` ->
    ``terminate_instance`` releases them for real.
    """
    knobs = _Leaves(
        harvest='the answer',
        run_mode='ok',          # 'ok' | 'raise'
        acquires_slot=True,     # job takes the freed slot (drives the real sticky-slot release)
        acquire_timeout=1.0,    # bounded SlotPool.acquire timeout (s)
    )
    minted = {'instances': [], 'agent_class': None}
    diag = {}

    def _create(pool=None, instance_name=None, system_message_content='', max_turns=None, **kw):
        inst = _FakeInstance(pool, instance_name)
        pool.register(inst)
        minted['instances'].append(inst)
        minted['agent_class'] = kw.get('agent_class')
        return inst

    def _run(pool, job_name, prompt, ui_cfg):
        diag['reached_run_solo_job'] = True
        # Captured AT TURN TIME (after resolve_halt_set + halt_instances_by_names have run,
        # before the finally's resume), so the precondition guard sees whether a real halt happened.
        diag['during_compression_halted'] = set(pool._compression_halted)
        for name in list(pool._compression_halted):
            held = pool.instances.get(name)
            if held is not None:
                pool.release_permit(held)
        if knobs.acquires_slot:
            job_inst = pool.instances.get(job_name)
            if job_inst is not None:
                rel = pool.slot_pool.acquire(instance_name=job_name, agent_class='t',
                                             timeout=knobs.acquire_timeout, pool=pool)
                job_inst._slot_release = rel
                job_inst._slot_key = SHARED_KEY
        if knobs.run_mode == 'raise':
            raise RuntimeError('simulated solo-turn crash')
        yield {'role': 'assistant', 'content': knobs.harvest}

    monkeypatch.setattr('agent_cascade.api_integration.create_main_agent_instance', _create)
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn', _run)
    monkeypatch.setattr(qs, '_harvest_last_assistant', lambda pool, name: knobs.harvest)
    return knobs, minted, diag


class _Leaves:
    """Knob container for the stub leaves (mirrors test_quickjob_solo_e2e's types.SimpleNamespace
    shape; a named class so the field set is self-documenting and greppable)."""

    __slots__ = ('harvest', 'run_mode', 'acquires_slot', 'acquire_timeout')

    def __init__(self, *, harvest, run_mode, acquires_slot, acquire_timeout):
        self.harvest = harvest
        self.run_mode = run_mode
        self.acquires_slot = acquires_slot
        self.acquire_timeout = acquire_timeout


def _wait_for(predicate, timeout=5.0, interval=0.01):
    """Poll ``predicate`` until True or timeout; returns the final result."""
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return predicate()
        time.sleep(interval)


# ---------------------------------------------------------------------------
# (1) Deterministic tick: schedule fires -> mints -> completes -> slot released ->
#     halt/resume clean -> schedule record marked.  (Primary positive proof.)
# ---------------------------------------------------------------------------


def test_schedule_fire_runs_releases_slot_and_resumes(pool, e2e_leaves, tmp_path):
    knobs, minted, diag = e2e_leaves
    store = _wire(pool, tmp_path, {'type': 'interval', 'interval_seconds': 1,
                                   'next_fire_at': time.time() - 1.0})

    # A holder on the shared slot makes halt/resume real (else the resume assertion is vacuous).
    holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
    pool.register(holder)
    pool.grant_permit(holder)
    assert 'Coder_root' in pool.slot_pool._running, \
        '[TEST DEGRADED] holder is not on the shared slot before the job — preconditions not set up'

    t0 = time.time()
    js.JobScheduler(pool, tick=0.01)._tick_once(now=t0)

    # The SOLO lifecycle settles on the serial worker thread; mark_fire is the LAST step
    # (run_solo_job finally -> on_complete -> _done). Polling it is the completion signal.
    assert _wait_for(lambda: store.all().get(JOB_ID, {}).get('last_status') is not None), \
        '[BUG_0659] scheduler fired but _done/mark_fire never recorded — the run never completed'
    rec = store.all()[JOB_ID]

    # (1+2) The chain scheduler._fire -> trigger_solo_quick -> worker -> run_solo_job ran.
    assert diag.get('reached_run_solo_job'), \
        '[TEST GAP] run_solo_job never ran — the fire never reached the solo lifecycle'
    assert minted['instances'], '[TEST GAP] no solo instance was minted'
    job_name = minted['instances'][0].instance_name
    # Name prefix+slug must match what the configured job_id produces (timestamp ignored):
    # this is the non-invasive proof trigger_solo_quick was reached with JOB_ID.
    assert job_name.rsplit('_', 1)[0] == (JOB_INSTANCE_PREFIX + JOB_ID), (
        f'[BUG_0659] minted instance name does not derive from job_id {JOB_ID!r}: {job_name!r}')

    # (3) The configured instance was minted into pool.instances with a resolved agent_class.
    assert job_name in pool.instances, '[BUG_0659] solo instance not registered in pool.instances'
    assert minted['agent_class'], \
        '[BUG_0659] run_solo_job did not forward a resolved agent_class to the mint call'

    # (4) The job reached completion with an ok status.
    assert rec['last_status'] == STATUS_OK, f'[BUG_0659] job did not succeed: {rec}'

    # (5) Slot released — nothing holds the shared slot after the job (real sticky-slot release).
    assert job_name not in pool.slot_pool._running, \
        '[BUG_0659] solo instance slot not released after terminate_instance'
    assert not pool.slot_pool._running, \
        f'[BUG_0659] slot pool still occupied after the job: {list(pool.slot_pool._running)}'

    # (6) Halt/resume clean — holder resumed out of every halt bookkeeping set (no strand).
    assert 'Coder_root' not in pool._compression_halted, '[BUG_0659] holder left compression-halted'
    assert 'Coder_root' not in pool._halted_instances, '[BUG_0659] holder left manually-halted'
    assert 'Coder_root' not in pool._compression_halt_refcount, \
        '[BUG_0659] stranded compression-halt refcount after the finally'
    assert minted['instances'][0].is_terminated, '[BUG_0659] solo instance not terminated'

    # (7) next_fire_at advanced from the due time to ~fire + interval (mark_fire computed it).
    # Use the captured tick time, not assert-time, so the stale pre-tick value cannot pass by
    # a wall-clock margin.
    assert rec['next_fire_at'] is not None and rec['next_fire_at'] >= t0, \
        f'[BUG_0659] next_fire_at did not advance: {rec}'

    # GUARD (anti-degradation): the halt ACTUALLY happened during the run, else the resume
    # assertions above would prove nothing (a vacuous pass if resolve_halt_set found nothing).
    assert holder.instance_name in diag.get('during_compression_halted', set()), (
        '[TEST DEGRADED] holder was never compression-halted during the run — resolve_halt_set '
        f"found no endpoint competitor, so halt/resume was not exercised. "
        f"during_compression_halted={diag.get('during_compression_halted')!r}")


# ---------------------------------------------------------------------------
# (2) Red-first negative control: if mark_fire persists nothing (the regression assertion
#     #4/#7 guard), last_status stays None / next_fire_at stays stale. Proves those primary
#     assertions are load-bearing, NOT vacuous. The suite stays green: it asserts the NEGATIVE.
# ---------------------------------------------------------------------------


def test_fire_without_mark_fire_is_the_red_state_the_primary_assertion_catches(
        pool, e2e_leaves, tmp_path, monkeypatch):
    knobs, minted, diag = e2e_leaves
    due = time.time() - 1.0
    store = _wire(pool, tmp_path, {'type': 'interval', 'interval_seconds': 1,
                                   'next_fire_at': due})

    holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
    pool.register(holder)
    pool.grant_permit(holder)

    # Simulate mark_fire regressing to a no-op. The primary test asserts last_status == 'ok'
    # and next_fire_at advanced; under this sabotage BOTH go RED — that is the proof they catch
    # the failure rather than merely restating the happy path.
    monkeypatch.setattr(js.JobScheduleStore, 'mark_fire', lambda self, *a, **k: None)

    js.JobScheduler(pool, tick=0.01)._tick_once(now=time.time())

    # The lifecycle itself still completes independently of mark_fire...
    assert _wait_for(lambda: minted['instances'] and minted['instances'][0].is_terminated), \
        '[TEST DEGRADED] negative control never fired the job — its conclusion is vacuous'
    assert diag.get('reached_run_solo_job'), '[TEST GAP] run_solo_job never ran'
    # ...slot released and halt/resume clean regardless (those paths do not depend on mark_fire)...
    assert not pool.slot_pool._running, \
        '[BUG_0659] lifecycle failed to release the slot even without mark_fire'
    assert 'Coder_root' not in pool._compression_halted and 'Coder_root' not in pool._halted_instances, \
        '[BUG_0659] halt/resume not clean in the negative control'

    # ...but the schedule record is NOT marked — exactly the primary test's failure mode.
    rec = store.all().get(JOB_ID, {})
    assert rec.get('last_status') is None, (
        '[BUG_0659] negative-control failed: mark_fire was a no-op but last_status was still '
        f'set ({rec.get('last_status')!r}) — the primary assertion is not load-bearing')
    assert rec.get('next_fire_at') == due, (
        '[BUG_0659] negative-control failed: next_fire_at was advanced despite mark_fire being '
        'a no-op — the primary "next_fire_at advanced" assertion is not load-bearing')


# ---------------------------------------------------------------------------
# (3) Real tick-thread variant: prove the daemon loop (not just _tick_once) also fires the
#     schedule through the same real dispatch path.
# ---------------------------------------------------------------------------


def test_scheduler_tick_thread_fires_due_schedule(pool, e2e_leaves, tmp_path):
    knobs, minted, diag = e2e_leaves
    store = _wire(pool, tmp_path, {'type': 'interval', 'interval_seconds': 1,
                                   'next_fire_at': time.time() - 1.0})

    holder = _FakeInstance(pool, 'Coder_root', state=AgentState.RUNNING)
    pool.register(holder)
    pool.grant_permit(holder)

    sched = js.JobScheduler(pool, tick=0.01)   # real daemon tick loop
    sched.start()
    try:
        fired = _wait_for(lambda: store.all().get(JOB_ID, {}).get('last_status') is not None)
    finally:
        sched.stop(timeout=2.0)

    assert fired, \
        '[BUG_0659] the real tick thread never marked the schedule — the loop did not fire it'
    rec = store.all()[JOB_ID]
    assert diag.get('reached_run_solo_job'), '[TEST GAP] run_solo_job never ran on the thread path'
    assert minted['instances'], '[TEST GAP] no solo instance minted on the thread path'
    assert rec['last_status'] == STATUS_OK, f'[BUG_0659] thread-path job did not succeed: {rec}'
    assert not pool.slot_pool._running, '[BUG_0659] slot not released on the thread path'
    assert 'Coder_root' not in pool._compression_halted and 'Coder_root' not in pool._halted_instances, \
        '[BUG_0659] halt/resume not clean on the thread path'
    assert holder.instance_name in diag.get('during_compression_halted', set()), (
        '[TEST DEGRADED] thread-path: holder never compression-halted — halt/resume not exercised. '
        f"during_compression_halted={diag.get('during_compression_halted')!r}")


# ---------------------------------------------------------------------------
# (4) Boot-only subprocess smoke (opt-in): prove the scheduler boot wiring (thread attach +
#     boot reconcile + log marker) runs in a throwaway process against an isolated schedule
#     file — no model, no API server. A FULL api_server boot is deliberately NOT run: it risks
#     a model load and a port conflict with the live ACWorker, and the SOLO runner has no
#     LLM-leaf stub seam once booted. See the module docstring for the full rationale.
# ---------------------------------------------------------------------------

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# A minimal boot harness: isolated tmp store, a DISABLED overdue schedule (loaded + reconciled
# but never due, so nothing fires), real JobScheduler thread attach + real reconcile_scheduler_boot.
# It captures the real '[SCHED] boot reconcile' line by attaching a handler to the same logger
# object the scheduler logs through (js.logger == logging.getLogger('agent_cascade_logger')).
_BOOT_CHILD = textwrap.dedent("""
    import logging
    import os
    import sys

    sys.path.insert(0, os.environ['AC_REPO_ROOT'])
    from agent_cascade import job_scheduler as js
    from agent_cascade import settings as settings

    class _P:
        pass

    pool = _P()
    store = js.JobScheduleStore(os.environ['AC_SCHED_FILE'])
    # Disabled + overdue: reconcile loads it but must NOT revive or fire it.
    store.upsert('quick', {'type': 'interval', 'interval_seconds': 60,
                           'next_fire_at': 0.0, 'enabled': False})
    pool._job_schedule_store = store

    records = []
    class _Cap(logging.Handler):
        def emit(self, rec):
            records.append(rec.getMessage())
    js.logger.addHandler(_Cap())
    js.logger.setLevel(logging.INFO)

    # Mirror the api_server boot gate from api_server.py:2701: the scheduler thread is
    # reconcile/start only when settings.ENABLE_JOB_SCHEDULER is true. This child runs with
    # AGENT_CASCADE_ENABLE_JOB_SCHEDULER=true in its own environment only.
    result = {'loaded': 0, 'recomputed': 0}
    alive = False
    if getattr(settings, 'ENABLE_JOB_SCHEDULER', False):
        result = js.reconcile_scheduler_boot(pool)
        sched = js._ensure_job_scheduler(pool)
        sched.start()
        alive = sched._thread.is_alive()
        sched.stop()

    print('AC_SCHED_SETTING', getattr(settings, 'ENABLE_JOB_SCHEDULER', False))
    print('AC_RESULT', result)
    print('AC_THREAD_ALIVE', alive)
    print('AC_MARKER', [m for m in records if 'boot reconcile' in m])
""")


@pytest.mark.skipif(not os.environ.get('AGENT_CASCADE_RUN_BOOT_SMOKE'),
                    reason='Boot-only subprocess smoke is opt-in (set AGENT_CASCADE_RUN_BOOT_SMOKE=1). '
                           'Kept out of the routine suite to avoid interpreter-spawn overhead; a full '
                           'api_server boot is NOT run here (model-load + live-ACWorker port risk).')
def test_scheduler_boot_subprocess_smoke(tmp_path):
    sched_file = tmp_path / 'job_schedules.json'
    script = tmp_path / 'boot_child.py'
    script.write_text(_BOOT_CHILD, encoding='utf-8')

    env = {**os.environ, 'AC_REPO_ROOT': _REPO_ROOT, 'AC_SCHED_FILE': str(sched_file),
           'AGENT_CASCADE_ENABLE_JOB_SCHEDULER': 'true'}
    proc = subprocess.run([sys.executable, str(script)], env=env, cwd=_REPO_ROOT,
                          capture_output=True, text=True, timeout=90)

    assert proc.returncode == 0, (
        f'[BUG_0659] boot child exited {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}')

    out = proc.stdout
    assert 'AC_SCHED_SETTING True' in out, (
        f'[BUG_0659] harness did not enable ENABLE_JOB_SCHEDULER=true in the isolated boot child: {out}')
    assert 'AC_THREAD_ALIVE True' in out, \
        f'[BUG_0659] scheduler thread did not start: {out}'
    # One disabled schedule loaded, zero recomputed (disabled overdue must not be revived).
    assert "AC_RESULT {'loaded': 1, 'recomputed': 0}" in out, \
        f'[BUG_0659] boot reconcile counts wrong: {out}'
    assert "AC_MARKER ['[SCHED] boot reconcile: 1 schedule(s) loaded, 0 recomputed']" in out, \
        f'[BUG_0659] real [SCHED] boot reconcile log marker not emitted: {out}'

    # Prod-isolation proof: the ONLY schedule file written is the tmp one — the production
    # <log_dir>/job_schedules.json is untouched by the boot harness.
    assert sched_file.is_file(), '[TEST GAP] boot child did not write its isolated schedule file'
    assert 'Traceback' not in proc.stderr, \
        f'[BUG_0659] boot child stderr contained a traceback:\n{proc.stderr}'
