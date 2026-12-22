"""BUG_0684 — pool-authoritative diagnostics and router lock-order comments.

Coverage:

  * ``describe_pool_holders`` must report the holders of the pool that actually
    owns the caller's permit (via ``EndpointScheduler.find_slot_holder``), even
    when the caller's endpoint cursor resolves elsewhere. When the caller holds
    no permit it falls back to the cursor-aware effective endpoint pool.
  * ``APIRouter._drop_held_permit`` must invoke the pool release callback with
    ``instance._state_lock`` released, and take ``self._lock`` INSIDE
    ``instance._state_lock`` (actual nesting: state -> router lock).
  * The misleading ``self._lock -> instance._state_lock`` comments in
    ``router.py`` must stay corrected.

Harness is real ``EndpointScheduler`` / ``SlotPool`` / ``APIRouter`` methods;
no LLM, no network, no waiting.
"""

import threading
from pathlib import Path
from types import SimpleNamespace

import agent_cascade.api_router_pkg.router as router_module
from agent_cascade.api_router_pkg.normalization import normalize_api_base
from agent_cascade.api_router_pkg.router import APIRouter
from agent_cascade.api_router_pkg.scheduler import EndpointScheduler
from agent_cascade.slot_yield_utils import describe_pool_holders
from agent_cascade.tool_dispatcher import ToolDispatcher

BASE_A = 'http://127.0.0.1:10/v1'
BASE_B = 'http://127.0.0.1:20/v1'
CALLER = 'caller_rotated'
OTHER = 'other_holder'


def _scheduler_two_pools():
    sched = EndpointScheduler()
    pool_a = sched._get_or_create_pool(BASE_A, 1)
    pool_b = sched._get_or_create_pool(BASE_B, 1)
    assert pool_a is not pool_b
    return sched, pool_a, pool_b


class _RouterShim:
    """Minimal router collaborator: scheduler + cursor-resolved effective slot."""

    def __init__(self, scheduler, effective_api_base):
        self.scheduler = scheduler
        self._effective_api_base = effective_api_base

    def get_effective_slot_info(self, agent_class, instance_name=None):
        pool = self.scheduler._get_or_create_pool(self._effective_api_base, 1)
        return {
            'slot_key': pool.key,
            'is_sequential': False,
            'concurrency_limit': 1,
            'api_base': self._effective_api_base,
            'needs_slot': True,
        }


class _Caller:
    def __init__(self, instance_name=CALLER, agent_class='coder'):
        self.instance_name = instance_name
        self.agent_class = agent_class
        self._slot_release = None


def _agent_pool(router, caller):
    return SimpleNamespace(
        api_router=router,
        get_instance=lambda name: caller if name == caller.instance_name else None,
    )


def _holder_label(holder):
    return f"{holder.instance_name} ({holder.agent_name})"


class TestDescribePoolHolders:
    def test_reports_owning_pool_when_cursor_points_elsewhere(self):
        """Caller holds in pool A, cursor resolves to pool B which holds OTHER."""
        sched, pool_a, pool_b = _scheduler_two_pools()
        pool_a.acquire(instance_name=CALLER, agent_class='coder')
        pool_b.acquire(instance_name=OTHER, agent_class='coder')
        caller_holder = pool_a._running[CALLER]
        other_holder = pool_b._running[OTHER]

        shim = _RouterShim(sched, effective_api_base=BASE_B)
        result = describe_pool_holders(_agent_pool(shim, _Caller()), CALLER)

        assert _holder_label(caller_holder) in result
        assert _holder_label(other_holder) not in result
        # Diagnostic only: the owning pool still has its holder.
        assert CALLER in pool_a._running

    def test_falls_back_to_cursor_aware_pool_when_caller_holds_none(self):
        """No permit for the caller -> inspect the cursor-resolved effective pool."""
        sched, _pool_a, pool_b = _scheduler_two_pools()
        pool_b.acquire(instance_name=OTHER, agent_class='coder')
        other_holder = pool_b._running[OTHER]

        shim = _RouterShim(sched, effective_api_base=BASE_B)
        result = describe_pool_holders(_agent_pool(shim, _Caller()), CALLER)

        assert result == _holder_label(other_holder)


class _TrackingLock:
    """Non-reentrant lock tracking the active lock stack on enter/exit."""

    def __init__(self, name, events, active):
        self._raw = threading.Lock()
        self._name = name
        self._events = events
        self._active = active

    def __enter__(self):
        self._raw.acquire()
        self._active.append(self._name)
        self._events.append(('acquire', self._name, tuple(self._active)))
        return self

    def __exit__(self, exc_type, exc, tb):
        self._events.append(('release', self._name, tuple(self._active)))
        assert self._active[-1] == self._name
        self._active.pop()
        self._raw.release()


class TestDropHeldPermitLockOrder:
    def test_callback_runs_unlocked_and_router_lock_nested_inside_state_lock(self):
        events = []
        active = []
        state_lock = _TrackingLock('state', events, active)
        router_lock = _TrackingLock('router', events, active)
        release_cb = lambda: events.append(('callback', tuple(active)))

        instance = SimpleNamespace(
            _state_lock=state_lock,
            _slot_release=release_cb,
            _slot_key='old-pool-key',
        )
        fake_router = SimpleNamespace(
            _lock=router_lock,
            _instance_committed_endpoint={CALLER: 'committed-marker'},
            _instance_held_endpoint={CALLER: 'held-marker'},
        )
        fake_router._pool_waiter_count = lambda slot_key: 0

        APIRouter._drop_held_permit(
            fake_router, instance, CALLER, 'old-pool-key', release_cb, 'sticky'
        )

        callbacks = [e for e in events if e[0] == 'callback']
        assert callbacks == [('callback', ())], (
            f"release callback must run outside both locks, events={events}"
        )
        assert ('acquire', 'router', ('state', 'router')) in events, (
            f"self._lock must be acquired while holding instance._state_lock: {events}"
        )
        assert all(
            ev[-1][:2] != ('router', 'state')
            for ev in events
        ), f"router lock must never wrap the state lock: {events}"
        assert instance._slot_release is None and instance._slot_key is None
        assert CALLER not in fake_router._instance_committed_endpoint
        assert CALLER not in fake_router._instance_held_endpoint


class TestComputeSlotKey:
    def test_cursor_aware_and_normalized(self):
        class _Router:
            def get_effective_slot_info(self, agent_class, instance_name=None):
                assert instance_name == 'cursor_inst'
                return {
                    'slot_key': None,
                    'is_sequential': False,
                    'concurrency_limit': 2,
                    'api_base': 'http://LOCALHOST:4321/v1/',
                    'needs_slot': True,
                }

            def get_effective_concurrency(self, agent_class):
                raise AssertionError('legacy concurrency resolver must not be used')

            def get_llm_config(self, agent_class):
                raise AssertionError('legacy llm config resolver must not be used')

        dispatcher = ToolDispatcher(SimpleNamespace(api_router=_Router()))
        key = dispatcher._compute_slot_key('coder', instance_name='cursor_inst')
        assert key == normalize_api_base('http://LOCALHOST:4321/v1/')

    def test_unlimited_effective_endpoint_has_no_slot_key(self):
        class _Router:
            def get_effective_slot_info(self, agent_class, instance_name=None):
                return {'needs_slot': False, 'slot_key': None}

        dispatcher = ToolDispatcher(SimpleNamespace(api_router=_Router()))
        assert dispatcher._compute_slot_key('coder', instance_name='cursor_inst') is None


class TestRouterLockOrderComments:
    def test_no_false_global_lock_order_claim(self):
        src = Path(router_module.__file__).read_text(encoding='utf-8')
        assert 'self._lock → instance._state_lock' not in src
        assert 'global self._lock' not in src
        assert 'pre_validate / success paths' not in src
        assert 'instance._state_lock → self._lock' in src
