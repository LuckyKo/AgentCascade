"""Tests for boot reconciliation after a crash mid-job (BUG_0377 Commit 5).

``reconcile_job_boot`` recovers the active-stack pointer when the previous process died
while a throwaway ``job-*`` instance was foregrounded. These tests drive it with a
lightweight fake pool — since BUG_0478 the candidate stacks are the ROOT session files
carrying a non-empty embedded ``stack_state`` (the StackRegistry is gone), seeded into a
temp sessions dir and backdated by mtime so the nearest-main ranking (which reads mtimes)
is exercised. The active pointer lives in ``config/session_state.json`` (isolated per
test by conftest); ``job_driver.save_active_stack_id`` is wrapped (records + forwards) so
the durable write is asserted. ``ENABLE_STACK_SWAP`` is toggled via the module attr.

Inertness is asserted hard: a normal boot must not clear the swap latch, stop a worker,
persist the pointer, or log — so any regression that widens the trigger fails here.

Run serially (pytest.ini pins xdist in addopts):
    python -m pytest tests/test_job_boot_reconciliation.py -v -o addopts="" --timeout=60
"""

import logging
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

# Ensure top-level imports work (mirror tests/test_telegram_bridge.py convention).
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade import job_driver  # noqa: E402
from agent_cascade.job_driver import (  # noqa: E402
    JOB_INSTANCE_PREFIX,
    _is_job_stack_id,
    reconcile_job_boot,
)
from agent_cascade.session_state_store import (  # noqa: E402
    load_active_stack_id,
    save_active_stack_id as _real_save_active_stack_id,
)
from tests._snapshot_fleet_double import (  # noqa: E402
    point_sessions_dir,
    seed_root_manifest,
)


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    """Reconciliation keys on the swap feature being on (the only mode swap state exists in)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)


class _RecordingWorker:
    """Fake job worker: records whether stop() ran (to prove boot hygiene resets it)."""

    def __init__(self):
        self.stopped = False

    def stop(self, timeout=2.0):  # matches _JobWorker.stop signature
        self.stopped = True


def _make_pool():
    """A pool carrying just a fresh swap latch (BUG_0478: no registry is attached)."""
    pool = SimpleNamespace()
    pool._pending_swap_event = threading.Event()
    return pool


def _backdate(path, age_s):
    """Backdate a manifest file by ``age_s`` seconds so mtime ranking is deterministic."""
    now = time.time()
    os.utime(path, (now - age_s, now - age_s))
    return str(path)


_MISSING = object()


def _seed_stacks(monkeypatch, tmp_path, main_sids, job_sid='job-quick_1700000000000',
                 main_age_s=10.0, active=_MISSING):
    """Seed ROOT session manifests for the given main stacks + set the active pointer.

    Each main manifest carries a minimal embedded ``stack_state`` (only ``stack_id`` is
    needed — reconciliation ranks by mtime and never loads the envelope). The job stack
    needs no manifest: ``_nearest_main_stack_id`` skips ``job-*`` by prefix. Returns the
    job stack id.
    """
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    for sid, age in main_sids:
        path = seed_root_manifest(
            sessions_dir, session_id=f'sess_{sid}', instance_name=sid,
            active_log_path=str(tmp_path / f'{sid}.jsonl'),
            stack_state={'stack_id': sid})
        _backdate(path, age)
    if active is not _MISSING:
        _real_save_active_stack_id(active)
    elif job_sid is not None:
        _real_save_active_stack_id(job_sid)
    return job_sid


def _recording_save(monkeypatch, saved):
    """Wrap job_driver.save_active_stack_id: record every durable write AND forward it,
    so load_active_stack_id() reflects the reconciled pointer like production does."""
    def _save(sid):
        saved.append(sid)
        return _real_save_active_stack_id(sid)
    monkeypatch.setattr(job_driver, 'save_active_stack_id', _save)


# ── Crash-mid-job: nearest main snapshot wins ──────────────────────────────────

def test_reconcile_resolves_to_nearest_main(monkeypatch, tmp_path, caplog):
    """active=job-* with a parked main -> repoint active to main and log a WARNING."""
    job_sid = _seed_stacks(monkeypatch, tmp_path, [('Maine', 10.0)])
    pool = _make_pool()
    saved = []
    _recording_save(monkeypatch, saved)
    pool._pending_swap_event.set()          # simulate a latch left set by the crash

    with caplog.at_level(logging.WARNING):
        result = reconcile_job_boot(pool)

    assert result['reconciled'] is True
    assert result['from'] == job_sid
    assert result['to'] == 'Maine'
    assert result['outcome'] == 'restored-main'
    assert load_active_stack_id() == 'Maine'        # pointer corrected for load_boot_stack
    assert saved == ['Maine']                       # durable
    assert not pool._pending_swap_event.is_set()    # latch cleared
    assert 'boot reconciliation' in caplog.text      # operator-visible WARNING


def test_reconcile_picks_newest_main_when_several(monkeypatch, tmp_path):
    """Ranking must pick the most recently parked main, not the first registered one."""
    _seed_stacks(monkeypatch, tmp_path, [('main_old', 20.0), ('main_new', 5.0)])
    pool = _make_pool()
    _recording_save(monkeypatch, [])

    result = reconcile_job_boot(pool)
    assert result['reconciled'] is True
    assert result['to'] == 'main_new'
    assert load_active_stack_id() == 'main_new'


def test_reconcile_no_main_snapshot_clears_to_fresh(monkeypatch, tmp_path, caplog):
    """active=job-* but no main stack manifests -> clear the pointer to start fresh."""
    _seed_stacks(monkeypatch, tmp_path, [])   # only the (unmanifested) job stack is active
    pool = _make_pool()
    saved = []
    _recording_save(monkeypatch, saved)

    with caplog.at_level(logging.WARNING):
        result = reconcile_job_boot(pool)

    assert result['reconciled'] is True
    assert result['to'] is None
    assert result['outcome'] == 'cleared-no-main-snapshot'
    assert load_active_stack_id() == ''  # store normalizes a cleared pointer to ''
    assert saved == [None]
    assert 'boot reconciliation' in caplog.text


def test_reconcile_resets_attached_job_worker(monkeypatch, tmp_path):
    """The crash path explicitly stops + detaches any attached worker (boot hygiene)."""
    _seed_stacks(monkeypatch, tmp_path, [('Maine', 10.0)])
    pool = _make_pool()
    _recording_save(monkeypatch, [])
    worker = _RecordingWorker()
    pool._job_worker = worker

    reconcile_job_boot(pool)

    assert worker.stopped is True
    assert pool._job_worker is None


def test_reset_job_worker_unregisters_atexit_hook(monkeypatch):
    """M4: _reset_job_worker drops the worker's atexit handler so re-inits don't stack them."""
    pool = SimpleNamespace()
    worker = _RecordingWorker()
    pool._job_worker = worker

    unregistered = []
    monkeypatch.setattr(job_driver.atexit, 'unregister', lambda func: unregistered.append(func))

    job_driver._reset_job_worker(pool)

    assert worker.stopped is True          # still stopped
    assert pool._job_worker is None        # still detached
    assert len(unregistered) == 1
    assert unregistered[0].__self__ is worker  # unregistered THIS worker's stop()


def test_reset_job_worker_survives_unregister_failure(monkeypatch):
    """M4: an atexit.unregister fault must not leave a stale worker attached (best-effort)."""
    pool = SimpleNamespace()
    worker = _RecordingWorker()
    pool._job_worker = worker

    def boom(func):
        raise RuntimeError('unregister blew up')
    monkeypatch.setattr(job_driver.atexit, 'unregister', boom)

    job_driver._reset_job_worker(pool)  # must not propagate

    assert worker.stopped is True
    assert pool._job_worker is None


# ── Inertness: a normal boot must be byte-identical (no side effects) ──────────

def test_reconcile_inert_on_normal_active(monkeypatch, tmp_path, caplog):
    """A non-job active stack reconciles nothing: no log, no save, latch and worker untouched."""
    _seed_stacks(monkeypatch, tmp_path, [('Maine', 10.0)], active='Maine')
    pool = _make_pool()
    pool._pending_swap_event.set()           # must STAY set (not a crash)
    worker = _RecordingWorker()
    pool._job_worker = worker                # must NOT be stopped
    saved = []
    _recording_save(monkeypatch, saved)

    with caplog.at_level(logging.WARNING):
        result = reconcile_job_boot(pool)

    assert result == {'reconciled': False}
    assert load_active_stack_id() == 'Maine'         # unchanged
    assert saved == []                               # no persistence
    assert pool._pending_swap_event.is_set()         # latch untouched
    assert worker.stopped is False                   # worker untouched
    assert 'boot reconciliation' not in caplog.text  # silent


def test_reconcile_inert_when_no_active(monkeypatch, tmp_path):
    """No active stack (None) is not a job crash; reconcile nothing."""
    _seed_stacks(monkeypatch, tmp_path, [('Maine', 10.0)], active=None)
    pool = _make_pool()
    saved = []
    _recording_save(monkeypatch, saved)

    assert reconcile_job_boot(pool) == {'reconciled': False}
    assert saved == []


def test_reconcile_inert_when_swap_disabled(monkeypatch, tmp_path):
    """With swap off there is no swap state to reconcile; return early, touch nothing."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    job_sid = _seed_stacks(monkeypatch, tmp_path, [('Maine', 10.0)])
    pool = _make_pool()
    saved = []
    _recording_save(monkeypatch, saved)

    result = reconcile_job_boot(pool)
    assert result['reconciled'] is False
    assert load_active_stack_id().startswith(JOB_INSTANCE_PREFIX)  # left exactly as found
    assert saved == []


# ── Prefix coupling guard: the producer and the reconciler share one prefix ────

def test_is_job_stack_id_shape_discriminator():
    """Identification keys on the producer shape, not the bare prefix, so a job-prefixed
    MAIN is never misread as a crashed job persona (the reviewer's MAJOR finding)."""
    assert _is_job_stack_id('job-quick_1700000000000') is True          # a real job persona
    assert _is_job_stack_id('job-v1-build-3') is False                  # orchestrator-style main
    assert _is_job_stack_id('job-v1') is False                          # bare job- prefix main
    assert _is_job_stack_id('Maine') is False
    assert _is_job_stack_id('') is False
    assert _is_job_stack_id(None) is False
    assert _is_job_stack_id(job_driver._job_instance_name('quick')) is True   # producer shape


def test_instance_name_matches_reconcile_discriminator():
    """_job_instance_name's output MUST satisfy _is_job_stack_id, else reconciliation misses jobs."""
    assert _is_job_stack_id(job_driver._job_instance_name('quick'))


# ── job-prefixed MAIN regression: must NOT be diverted/cleared (must-fix) ──────

def test_reconcile_inert_when_main_name_starts_with_job_prefix(monkeypatch, tmp_path, caplog):
    """A legit main stack id 'job-v1-build-3' active at boot is NOT a crashed job persona."""
    _seed_stacks(monkeypatch, tmp_path, [('job-v1-build-3', 10.0)],
                 active='job-v1-build-3')
    pool = _make_pool()
    pool._pending_swap_event.set()           # must STAY set
    worker = _RecordingWorker()
    pool._job_worker = worker                # must NOT be stopped
    saved = []
    _recording_save(monkeypatch, saved)

    with caplog.at_level(logging.WARNING):
        result = reconcile_job_boot(pool)

    assert result == {'reconciled': False}   # inert — not treated as a job crash
    assert load_active_stack_id() == 'job-v1-build-3'   # pointer left alone (NOT cleared)
    assert saved == []
    assert pool._pending_swap_event.is_set()
    assert worker.stopped is False
    assert 'boot reconciliation' not in caplog.text


def test_reconcile_restores_to_job_prefixed_main_not_clear(monkeypatch, tmp_path):
    """With a job persona active and a job-prefixed main parked, restore to that main (don't clear)."""
    job_sid = _seed_stacks(monkeypatch, tmp_path, [('job-v1-build-3', 10.0)])  # main is job-prefixed
    pool = _make_pool()
    _recording_save(monkeypatch, [])

    result = reconcile_job_boot(pool)
    assert result['reconciled'] is True
    assert result['to'] == 'job-v1-build-3'            # restored to the job-prefixed MAIN
    assert load_active_stack_id() == 'job-v1-build-3'
    assert job_sid == 'job-quick_1700000000000'


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-v', '-o', 'addopts=', '--timeout=60']))
