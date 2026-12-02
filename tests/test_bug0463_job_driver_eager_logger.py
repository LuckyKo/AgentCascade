"""BUG_0463 — ``job_driver`` must emit through the live per-instance app logger.

``job_driver`` historically did an eager ``from agent_cascade.log import logger``,
which binds the *value* of ``log.logger`` at import time — the pre-init,
handler-less base parent ``agent_cascade_logger``. When ``init_logging()`` later
rebinds the global to the per-instance child ``agent_cascade_logger.<id>`` that
actually carries the handlers, the eager binding does not follow, so its
INFO/DEBUG records fall to ``logging.lastResort`` (WARNING-only) and vanish from
``console_<id>.log``. The fix routes ``job_driver`` through the late-bound
:class:`~agent_cascade.log._AppLoggerProxy`, which re-reads the live ``log.logger``
on every attribute access.

Two independent, non-vacuous guards (each demonstrably fails when the production
swap is reverted to ``from agent_cascade.log import logger``):

* **Guard 1 — type pin:** ``job_driver.logger`` must be the proxy, not a captured
  ``logging.Logger``.
* **Guard 2 — per-instance routing:** a DEBUG record from ``jd.logger`` must reach
  the *per-instance child handler* (``child.propagate=False``; base parent made
  handler-less, mirroring the real per-instance config). Root-level ``caplog`` is
  deliberately NOT used here: the buggy base parent also propagates to root, so a
  root capture would pass on both versions (vacuous). The divergence is only
  observable at the child handler.

Run serially (pytest.ini pins xdist in addopts):
    python -m pytest tests/test_bug0463_job_driver_eager_logger.py -v -o addopts="" --timeout=60
"""

import logging
import sys
from pathlib import Path

# Ensure top-level imports work (mirror tests/test_job_boot_reconciliation.py convention).
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

import agent_cascade.job_driver as jd  # noqa: E402
from agent_cascade.log import _AppLoggerProxy  # noqa: E402
import agent_cascade.log as aclog  # noqa: E402


def test_job_driver_logger_is_late_bound_proxy():
    """Guard 1 — type pin. Fails if the eager ``from ... import logger`` form is restored.

    Pre-fix ``jd.logger`` is a captured ``logging.Logger`` → assert FAILS.
    Post-fix it is the late-bound proxy → assert PASSES.
    """
    assert isinstance(jd.logger, _AppLoggerProxy), \
        'job_driver.logger must be the late-bound proxy, not a captured Logger'


def test_job_driver_emits_through_live_per_instance_logger(monkeypatch):
    """Guard 2 — per-instance routing. Proves ``jd.logger`` follows the init_logging rebind.

    Mirrors the real per-instance config: the handler-bearing sink is the child,
    the base parent is handler-less, and the child does not propagate. Only a
    late-bound proxy routes the record into the child handler; an eagerly-captured
    base parent propagates past the child to root and the capture stays empty.
    """
    monkeypatch.setenv('AGENT_CASCADE_INSTANCE_ID', 'bug463')

    base = logging.getLogger('agent_cascade_logger')
    child = logging.getLogger('agent_cascade_logger.bug463')

    # Save + restore base/child state so we never leak into sibling tests.
    base_handlers = list(base.handlers)
    base_level = base.level
    child_handlers = list(child.handlers)
    child_level = child.level
    child_prop = child.propagate
    records = []

    class _Cap(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    try:
        # Make the per-instance child the ONLY sink, exactly what init_logging produces.
        for h in list(child.handlers):
            child.removeHandler(h)
        for h in list(base.handlers):
            base.removeHandler(h)   # base parent must be handler-less (child mode)
        cap = _Cap()
        cap.setLevel(logging.DEBUG)
        child.addHandler(cap)
        child.setLevel(logging.DEBUG)
        child.propagate = False                                     # force the sole path to be the child handler
        base.setLevel(logging.NOTSET)
        monkeypatch.setattr(aclog, 'logger', child)                 # simulate init_logging()'s rebind

        jd.logger.debug('[JOB] bug463 sentinel')
        assert any('bug463 sentinel' in m for m in records)
    finally:
        # Restore child to its saved handler set/level/propagate.
        for h in list(child.handlers):
            child.removeHandler(h)
        for h in child_handlers:
            child.addHandler(h)
        child.setLevel(child_level)
        child.propagate = child_prop
        # Restore base to its saved handler set/level.
        for h in list(base.handlers):
            base.removeHandler(h)
        for h in base_handlers:
            base.addHandler(h)
        base.setLevel(base_level)
