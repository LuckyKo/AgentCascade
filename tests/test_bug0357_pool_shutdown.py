"""``AgentPool.shutdown()``: deterministic ordered stop+join of every pool background
thread + ZMQ-client teardown, before interpreter/GC teardown.

Ordering and the bounded / null-safe / swallow-raises contract are pinned through
observable effects: recorder events from the stop/join collaborators, joined fake
threads, the ZMQ cleanup seam, and post-shutdown pool state (instances/templates
cleared, sub-manager references nulled) — never private done-flags.
"""

import threading
from contextlib import contextmanager

import agent_cascade.pool.core as core
from agent_cascade.pool.core import AgentPool


class _FakeThread(threading.Thread):
    """A real ``threading.Thread`` (so the ``isinstance`` guards in ``shutdown()``
    pass) that reports ``is_alive() == True`` and records ``join()`` calls, without
    ever being started. ``order`` records each join into a shared event list."""

    def __init__(self, *args, order=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.joined = False
        self._order = order

    def is_alive(self):
        return True

    def join(self, timeout=None):
        self.joined = True
        if self._order is not None:
            self._order.append(self.name)


def _make_pool(order=None):
    """Build an ``AgentPool`` WITHOUT running the heavy ``__init__``, then attach the
    exact attributes ``shutdown()`` operates on (all fakes/mocks)."""
    from unittest.mock import MagicMock
    pool = object.__new__(AgentPool)
    pool._idle = MagicMock(name='idle')
    pool._candidate_eval_stop = MagicMock(name='stop_event')
    pool._candidate_eval_thread = _FakeThread(name='skill-candidate-eval', order=order)
    mhm = MagicMock(name='memory_hint_manager')
    mhm._worker = _FakeThread(name='memory-hint-worker', order=order)
    pool.memory_hint_manager = mhm
    registry = MagicMock(name='async_registry')
    registry._executor = MagicMock(name='executor')
    registry._executor._threads = {_FakeThread(name='async_tool', order=order)}
    pool._async_registry = registry
    pool.instances = {'Maine': object()}
    pool.templates = {'Maine': object()}
    return pool


@contextmanager
def _zmq_recorder(events):
    """Seam at the ZMQ/kernel-cleanup boundary: record each drained session name."""
    orig = core.cleanup_kernels_for_session
    core.cleanup_kernels_for_session = lambda name: events.append(('zmq', name))
    try:
        yield
    finally:
        core.cleanup_kernels_for_session = orig


def test_shutdown_stops_joins_all_threads_and_terms_zmq_last():
    """Every work thread is stop+joined, the ZMQ context is drained+termed LAST, and the
    whole sequence is ordered (work threads FIRST, ZMQ LAST)."""
    order = []
    pool = _make_pool(order)
    idle_kwargs, async_kwargs = [], []
    pool._idle.stop_and_join.side_effect = lambda **k: (order.append('idle'), idle_kwargs.append(k))
    pool._candidate_eval_stop.set.side_effect = lambda: order.append('cand_signal')
    pool.memory_hint_manager.stop.side_effect = lambda: order.append('hint_stop')
    pool._async_registry.shutdown.side_effect = lambda **k: (order.append('async_shutdown'), async_kwargs.append(k))
    mhm = pool.memory_hint_manager
    cand_thread = pool._candidate_eval_thread

    with _zmq_recorder(order):
        assert pool.shutdown() is None

    assert idle_kwargs == [{'timeout': 2.0}]
    assert 'cand_signal' in order and cand_thread.joined is True
    assert 'hint_stop' in order and mhm._worker.joined is True
    assert async_kwargs == [{'wait': False, 'cancel_futures': True}]
    async_worker = next(iter(pool._async_registry._executor._threads))
    assert async_worker.joined is True
    assert order[-1] == ('zmq', 'Maine')
    assert order.index('skill-candidate-eval') < order.index('memory-hint-worker') \
        < order.index('async_tool') < order.index(('zmq', 'Maine'))
    assert order.index('idle') < order.index('cand_signal')
    # Post-shutdown pool state: references released for GC.
    assert pool.instances == {} and pool.templates == {}
    assert pool.memory_hint_manager is None


def test_shutdown_is_idempotent():
    """A second ``shutdown()`` call is a no-op: no repeated stops/joins/cleanups."""
    order = []
    pool = _make_pool(order)
    with _zmq_recorder(order):
        pool.shutdown()
        first_events = list(order)
        assert first_events, 'first shutdown must do observable work'
        pool.shutdown()  # second call — must be a no-op
    assert order == first_events
    assert pool.instances == {} and pool.memory_hint_manager is None


def test_shutdown_swallows_raising_stop_and_continues():
    """A stop/join that raises is swallowed; remaining steps still run, ZMQ last."""
    order = []
    pool = _make_pool(order)
    pool._idle.stop_and_join.side_effect = RuntimeError('idle boom')
    pool.memory_hint_manager.stop.side_effect = RuntimeError('hint boom')
    pool._async_registry.shutdown.side_effect = RuntimeError('async boom')
    cand_thread = pool._candidate_eval_thread

    with _zmq_recorder(order):
        pool.shutdown()  # must NOT raise

    assert cand_thread.joined is True
    assert ('zmq', 'Maine') in order
    assert pool.instances == {} and pool.memory_hint_manager is None
