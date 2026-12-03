"""End-to-end wiring test for the BUG_0377 v1 event-job system (Commit 6).

This proves the one seam the unit tests leave open: that ``trigger_job`` actually
hands a validated job to the serial ``_JobWorker``, which dequeues it and invokes
``run_job`` exactly once with the resolved ``job_def`` and the caller's payload,
then drains the in-memory LIFO stack. ``run_job`` itself is mocked — its park →
mint → run → restore sequence is already covered by ``tests/test_job_driver.py``;
re-testing it here would be duplication. This test is about the WIRING only, so it
stays deterministic: a real worker thread + a ``threading.Event`` the fake ``run_job``
sets, with a bounded wait (no sleeps, no real LLM, no network).

Run serially (pytest.ini pins xdist in addopts):
    python -m pytest tests/test_job_system_e2e.py -v -o addopts="" --timeout=60
"""

import sys
import threading
from pathlib import Path

import pytest

# Ensure top-level imports work (mirror tests/test_telegram_bridge.py convention).
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade import job_driver  # noqa: E402
from agent_cascade.job_driver import trigger_job  # noqa: E402


class _FakeRegistry:
    """Minimal disk-free stand-in for JobRegistry: ``trigger_job``/``_run`` use only ``.get``."""

    def __init__(self, jobs):
        self._jobs = jobs

    def get(self, job_id):
        return self._jobs.get(job_id)


def _pool_with_quick():
    """A pool carrying a pre-seeded 'quick' job registry (no disk, no builtin seeding)."""
    from types import SimpleNamespace
    pool = SimpleNamespace()
    pool._job_registry = _FakeRegistry({
        'quick': {'job_id': 'quick', 'enabled': True,
                  'system_prompt': 'answer briefly', 'prompt_template': '{payload}',
                  'max_turns': 2},
    })
    return pool


def test_trigger_runs_job_once_and_drains_stack(monkeypatch):
    """trigger_job -> worker pops -> run_job called once with (job_def, payload) -> stack empty."""
    pool = _pool_with_quick()
    ran = threading.Event()
    calls = []

    def fake_run_job(pool_arg, job_def, payload, ui_cfg=None, effort=None, on_complete=None, **kw):
        calls.append((pool_arg, job_def, payload, ui_cfg))
        ran.set()
        return {'status': 'ok'}

    monkeypatch.setattr(job_driver, 'run_job', fake_run_job)

    depth = trigger_job(pool, 'quick', {'text': 'hello world'})
    assert depth == 1                      # validated and queued

    worker = pool._job_worker
    assert ran.wait(timeout=5.0), 'worker did not invoke run_job within timeout'

    assert len(calls) == 1
    got_pool, job_def, payload, ui_cfg = calls[0]
    assert got_pool is pool
    assert job_def['job_id'] == 'quick'    # the resolved registry entry, not the raw id
    assert payload == {'text': 'hello world'}   # the /quick contract reaches the driver
    assert ui_cfg is None

    # LIFO stack must be drained after the single job is processed.
    assert len(worker._stack) == 0
    assert worker._thread.is_alive()       # daemon persists for subsequent triggers

    worker.stop(timeout=5.0)
    assert not worker._thread.is_alive()


def test_trigger_rejects_unknown_job_before_queueing(monkeypatch):
    """An unknown job raises JobNotFound and never touches the worker (no phantom thread)."""
    from agent_cascade.job_driver import JobNotFound
    pool = _pool_with_quick()

    def boom(*_a, **_k):
        raise AssertionError('run_job must not run for an unknown job')

    monkeypatch.setattr(job_driver, 'run_job', boom)

    with pytest.raises(JobNotFound):
        trigger_job(pool, 'nope', {'text': 'x'})
    assert not hasattr(pool, '_job_worker')     # worker is lazily created; none was built


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-v', '-o', 'addopts=', '--timeout=60']))
