"""Cursor-rotation leak-recovery coverage (slot-workstream review finding #2).

The workstream's headline problem: leak recovery and effective-slot resolution break
when the caller's **endpoint cursor has rotated** — a chain-head/endpoint resolver
inspects the wrong pool, so a leaked permit in the *owning* pool is missed and the
shared slot is pinned forever. These tests exercise the real fix on real infrastructure:

  * ``EndpointScheduler.find_slot_holder`` — the authoritative cross-pool scan
    (scheduler.py:374) that finds a holder regardless of the caller's cursor.
  * ``slot_yield_utils._resolve_leaked_holder`` — pool-authoritative-first holder
    resolution that must return the OWNING pool, not the cursor's pool.
  * ``slot_yield_utils.yield_caller_slot`` Path 2 — force-release the leaked permit
    from its owning pool under cursor rotation.
  * ``slot_yield_utils.resolve_effective_slot_info`` — cursor-aware dict vs minimal
    router fallback vs ``None``.

Harness is REAL: ``EndpointScheduler`` + two ``SlotPool``s with distinct keys, and
holders minted by the real ``SlotPool.acquire``/``_grant``. The router is a minimal
shim (a collaborator, never the unit under test) whose effective endpoint points at the
FALLBACK pool to model a rotated cursor; the units under test never run against it.

No LLM, no network, no threads (each pool is uncontended → fast-path grant).
"""

from types import SimpleNamespace

import pytest

from agent_cascade.api_router_pkg.scheduler import EndpointScheduler
from agent_cascade.slot_yield_utils import (
    _resolve_leaked_holder,
    resolve_effective_slot_info,
    yield_caller_slot,
)

BASE_A = 'http://127.0.0.1:10/v1'   # the endpoint the holder ACTUALLY lives under
BASE_B = 'http://127.0.0.1:20/v1'   # the endpoint the caller's cursor ROTATED to
HOLDER = 'caller_under_rotation'


# ── Real scheduler + two distinct pools ────────────────────────────────────────

def _real_scheduler_two_pools():
    """A real EndpointScheduler with two conc=1 pools under distinct api_bases.

    ``_get_or_create_pool`` is the production pool-mint path; conc=1 keeps the two
    pools under distinct normalized api_base keys (pool A and pool B are distinct
    objects), which is what makes "find the holder in pool A while the cursor points
    at pool B" a meaningful discriminator.
    """
    sched = EndpointScheduler()
    pool_a = sched._get_or_create_pool(BASE_A, 1)
    pool_b = sched._get_or_create_pool(BASE_B, 1)
    assert pool_a is not pool_b, 'sanity: the two endpoints must map to distinct pools'
    assert pool_a.key != pool_b.key
    return sched, pool_a, pool_b


class _RouterShim:
    """Minimal router exposing only what the resolve/yield helpers read: ``scheduler``
    and ``get_effective_slot_info``.

    ``effective_api_base`` models the endpoint the caller's cursor has rotated to. It
    is deliberately the WRONG pool (the holder lives elsewhere) so that any resolver
    relying on endpoint resolution — instead of the scheduler's authoritative scan —
    inspects an empty pool and misses the leaked holder.
    """

    def __init__(self, scheduler, effective_api_base, concurrency_limit=1):
        self.scheduler = scheduler
        self._effective_api_base = effective_api_base
        self._concurrency_limit = concurrency_limit

    def get_effective_slot_info(self, agent_class, instance_name=None):
        # Same shape as router.get_effective_slot_info: carries 'needs_slot'.
        pool = self.scheduler._get_or_create_pool(
            self._effective_api_base, self._concurrency_limit
        )
        return {
            'slot_key': pool.key,
            'is_sequential': self._concurrency_limit == 0,
            'concurrency_limit': self._concurrency_limit,
            'api_base': self._effective_api_base,
            'needs_slot': True,
        }


class _Caller:
    """Plain (non-MagicMock) caller instance with exactly the fields the helpers read.

    ``slot_release=None`` models the leak precondition itself: the release callback was
    cleared WITHOUT the permit being released, so the pool still lists the holder. The
    RELEASE in these tests is driven by production code, never hand-forced.
    """

    def __init__(self, instance_name, agent_class='coder', slot_release=None):
        self.instance_name = instance_name
        self.agent_class = agent_class
        self._slot_release = slot_release
        self._state_lock = __import__('threading').RLock()


def _agent_pool(router):
    """Minimal AgentPool collaborator: only ``api_router`` is read by Path 2."""
    return SimpleNamespace(api_router=router, get_instance=lambda name: None)


# ── find_slot_holder: authoritative scan, cursor-agnostic ──────────────────────

class TestFindSlotHolder:
    def test_finds_holder_in_owning_pool_across_pools(self):
        """A holder minted in pool A is found there even though pool B exists.

        ``find_slot_holder`` scans every pool, so it is correct by construction
        independent of any caller cursor — this pins the scan + return shape.
        """
        sched, pool_a, pool_b = _real_scheduler_two_pools()
        pool_a.acquire(instance_name=HOLDER, agent_class='coder')  # real _grant

        # Mint proof: the holder really lives in pool A, not B.
        minted = pool_a._running.get(HOLDER)
        assert minted is not None and minted.instance_name == HOLDER
        assert HOLDER not in pool_b._running

        found = sched.find_slot_holder(HOLDER)
        assert found is not None, 'authoritative scan must locate the holder'
        slot_key, found_pool, holder = found
        assert found_pool is pool_a, 'must return the OWNING pool object, not a substitute'
        assert slot_key == pool_a.key
        assert holder is minted, 'must return the same live SlotHolder'

    def test_none_for_unknown_or_empty_name(self):
        sched, _pool_a, _pool_b = _real_scheduler_two_pools()
        assert sched.find_slot_holder('no_such_instance') is None
        assert sched.find_slot_holder('') is None
        assert sched.find_slot_holder(None) is None


# ── _resolve_leaked_holder: owning pool wins over the rotated cursor ───────────

class TestResolveLeakedHolderUnderRotation:
    def test_owning_pool_beats_rotated_cursor(self):
        """Holder minted in pool A; router's effective endpoint points at pool B.

        ``_resolve_leaked_holder`` must return pool A (the owner) via the scheduler's
        authoritative scan — NOT pool B that endpoint resolution would have chosen. If
        the scan were dropped and the code fell back to the cursor's pool, it would
        inspect the empty pool B and miss the holder.
        """
        sched, pool_a, pool_b = _real_scheduler_two_pools()
        pool_a.acquire(instance_name=HOLDER, agent_class='coder')

        # Non-vacuity: the cursor resolves to pool B, which holds nothing.
        shim = _RouterShim(sched, effective_api_base=BASE_B)
        cursor_pool = sched._get_or_create_pool(BASE_B, shim._concurrency_limit)
        assert cursor_pool is pool_b and pool_b._running == {}

        caller = _Caller(HOLDER, agent_class='coder', slot_release=None)
        resolved_pool, holder = _resolve_leaked_holder(_agent_pool(shim), caller, HOLDER)

        assert resolved_pool is pool_a, "must resolve to the OWNING pool, not the cursor's"
        assert holder is pool_a._running[HOLDER]

    def test_none_when_holder_absent_everywhere(self):
        """Authoritative scan definitively reports absence → (None, None), no guess."""
        sched, _pool_a, _pool_b = _real_scheduler_two_pools()
        shim = _RouterShim(sched, effective_api_base=BASE_B)
        caller = _Caller(HOLDER, agent_class='coder', slot_release=None)
        assert _resolve_leaked_holder(_agent_pool(shim), caller, HOLDER) == (None, None)


# ── yield_caller_slot Path 2: force-release from the OWNING pool ───────────────

class TestPath2ForceReleaseUnderRotation:
    def test_force_release_comes_from_owning_pool_not_cursor_pool(self):
        """Leaked permit (callback cleared, pool still lists holder) in pool A while the
        cursor points at pool B. Path 2 must force-release from pool A.

        End-state contract the fix guarantees: yield_caller_slot reports a yield, the
        holder is gone from the owning pool, and the cursor's (empty) pool is untouched.
        """
        sched, pool_a, pool_b = _real_scheduler_two_pools()
        pool_a.acquire(instance_name=HOLDER, agent_class='coder')
        assert HOLDER in pool_a._running and pool_b._running == {}  # mint + non-vacuity

        shim = _RouterShim(sched, effective_api_base=BASE_B)
        caller = _Caller(HOLDER, agent_class='coder', slot_release=None)

        yielded = yield_caller_slot(
            agent_pool=_agent_pool(shim),
            engine=SimpleNamespace(_release_slot=lambda *a, **k: None),
            caller_inst=caller,
            caller_name=HOLDER,
            log_prefix='TEST_ROTATION_YIELD',
            release_reason='test_under_rotation',
            before_action='test rotation',
        )

        assert yielded is True, 'a leaked permit must be reported as yielded (Path 2)'
        assert HOLDER not in pool_a._running, 'must be force-released from the OWNING pool'
        assert pool_b._running == {}, "the cursor's pool must stay untouched"

    def test_release_identity_verified(self):
        """Path 2 releases the holder the scan actually found (acquisition-id match)."""
        sched, pool_a, _pool_b = _real_scheduler_two_pools()
        pool_a.acquire(instance_name=HOLDER, agent_class='coder')
        holder = pool_a._running[HOLDER]

        shim = _RouterShim(sched, effective_api_base=BASE_B)
        caller = _Caller(HOLDER, agent_class='coder', slot_release=None)
        yielded = yield_caller_slot(
            agent_pool=_agent_pool(shim),
            engine=SimpleNamespace(_release_slot=lambda *a, **k: None),
            caller_inst=caller,
            caller_name=HOLDER,
            log_prefix='TEST_ROTATION_YIELD',
            release_reason='test_identity',
            before_action='test rotation',
        )

        assert yielded is True
        assert pool_a._running.get(HOLDER) is None
        # The callback path (Path 1) was NOT taken: no live callback existed.
        assert caller._slot_release is None


# ── resolve_effective_slot_info: cursor-aware / minimal fallback / None ─────────

class TestResolveEffectiveSlotInfo:
    def test_prefers_cursor_aware_resolver(self):
        """When get_effective_slot_info returns a dict carrying needs_slot, it wins and
        instance_name is forwarded (cursor-aware), not the chain-head accessor."""
        calls = []

        class _Router:
            def get_effective_slot_info(self, agent_class, instance_name=None):
                calls.append((agent_class, instance_name))
                return {'slot_key': 'sk', 'is_sequential': False, 'concurrency_limit': 2,
                        'api_base': 'http://x', 'needs_slot': True, 'source': 'cursor'}

            def get_agent_slot_info(self, agent_class):
                return {'slot_key': 'sk', 'is_sequential': True, 'concurrency_limit': 0,
                        'api_base': 'http://x', 'needs_slot': True, 'source': 'head'}

        info = resolve_effective_slot_info(_Router(), 'coder', instance_name='c1')
        assert info['source'] == 'cursor'
        assert ('coder', 'c1') in calls

    def test_falls_back_to_chain_head_when_cursor_lacks_shape(self):
        """A cursor resolver returning a dict WITHOUT needs_slot is rejected; the
        chain-head accessor's dict is returned instead."""
        class _Router:
            def get_effective_slot_info(self, agent_class, instance_name=None):
                return {'api_base': 'http://x', 'concurrency_limit': 2}  # no needs_slot

            def get_agent_slot_info(self, agent_class):
                return {'slot_key': 'sk', 'is_sequential': True, 'concurrency_limit': 0,
                        'api_base': 'http://x', 'needs_slot': True, 'source': 'head'}

        info = resolve_effective_slot_info(_Router(), 'coder')
        assert info['source'] == 'head'

    def test_falls_back_when_cursor_resolver_raises(self):
        """A raising cursor resolver is swallowed and the chain-head accessor is used."""
        class _Router:
            def get_effective_slot_info(self, agent_class, instance_name=None):
                raise RuntimeError('boom')

            def get_agent_slot_info(self, agent_class):
                return {'slot_key': 'sk', 'is_sequential': True, 'concurrency_limit': 0,
                        'api_base': 'http://x', 'needs_slot': True, 'source': 'head'}

        info = resolve_effective_slot_info(_Router(), 'coder')
        assert info['source'] == 'head'

    def test_returns_none_when_no_resolver_produces_a_dict(self):
        class _CursorOnlyNoShape:
            def get_effective_slot_info(self, agent_class, instance_name=None):
                return {'api_base': 'http://x', 'concurrency_limit': 2}  # no needs_slot

        assert resolve_effective_slot_info(_CursorOnlyNoShape(), 'coder') is None
        assert resolve_effective_slot_info(None, 'coder') is None
