"""Integration tests for call_agent sync vs async path selection using real infrastructure.

Tests the decision logic in ToolDispatcher.handle_call_agent that chooses between
sync and async execution paths based on endpoint concurrency settings and slot states.

Uses real APIRouter, EndpointScheduler, SlotPool, and ToolDispatcher — not mocks —
to verify that sync/async selection actually produces correct execution behavior.

No LLM or network connections required. Uses isolated APIRouter instances.
"""

import os
from unittest.mock import patch

import pytest

from agent_cascade.api_router import APIEndpoint, APIRouter

from tests.slot_test_helpers import create_dispatcher, make_mock_instance, make_mock_pool

# ============================================================================
# Fixtures and helpers
# ============================================================================


@pytest.fixture
def router_with_endpoints(tmp_path_factory):
    """APIRouter with multiple endpoints for testing various sync/async scenarios."""
    test_config_dir = str(tmp_path_factory.mktemp('call_agent_test'))

    with patch.dict(os.environ, {'AGENT_CASCADE_TEST_CONFIG_DIR': test_config_dir}):
        r = APIRouter(default_llm_cfg={
            'api_base': 'http://default-api',
            'model': 'default-model',
            'max_tokens': 2048,
        })

        # Sequential endpoint (concurrency=1) — default for most agents
        seq_ep = APIEndpoint(
            id='ep_sequential',
            name='Sequential',
            api_base='http://sequential-api',
            model='seq-model',
            enabled=True,
            concurrency_limit=1,
        )
        r.add_endpoint(seq_ep)

        # Parallel endpoint (concurrency=3) — for high-concurrency agents
        parallel_ep = APIEndpoint(
            id='ep_parallel',
            name='Parallel',
            api_base='http://parallel-api',
            model='par-model',
            enabled=True,
            concurrency_limit=3,
        )
        r.add_endpoint(parallel_ep)

        # Unlimited endpoint (concurrency=-1) — no slot management needed
        unlimited_ep = APIEndpoint(
            id='ep_unlimited',
            name='Unlimited',
            api_base='http://unlimited-api',
            model='unlim-model',
            enabled=True,
            concurrency_limit=-1,
        )
        r.add_endpoint(unlimited_ep)

        # Zero-concurrency endpoint (concurrency=0) — shared sequential slot
        zero_ep = APIEndpoint(
            id='ep_zero',
            name='ZeroConcurrency',
            api_base='http://zero-api',
            model='zero-model',
            enabled=True,
            concurrency_limit=0,
        )
        r.add_endpoint(zero_ep)

        yield r


# ============================================================================
# Test 1: Sequential child (concurrency=0) forces SYNC path
# ============================================================================


class TestSequentialChildForcesSync:
    """When child agent has concurrency=0, the call takes SYNC path regardless of caller state."""

    def test_sync_when_child_concurrency_zero_no_caller_slot(self, router_with_endpoints):
        """Child with concurrency=0 forces SYNC even when caller holds no slot.

        This is the key Sequential Endpoint Guard behavior: conc=0 means only one agent
        can use the shared sequential slot at a time, so we must run inline to avoid
        blocking the entire pool.
        """
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='researcher',
            slot_release=None,  # No slot held
        )

        router_with_endpoints.set_agent_priorities('researcher', ['ep_unlimited'])
        router_with_endpoints.set_agent_priorities('security', ['ep_zero'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'security',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        # SYNC path: register_async_call should NOT be called
        pool.register_async_call.assert_not_called()
        assert 'launched asynchronously' not in result.lower(), \
            f"Expected sync for conc=0 child but got async: {result}"

    def test_sync_when_child_concurrency_zero_with_caller_slot(self, router_with_endpoints):
        """Child with concurrency=0 forces SYNC even when caller holds a slot."""
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='coder',
            slot_release=lambda: None,  # Holds a slot
        )

        router_with_endpoints.set_agent_priorities('coder', ['ep_sequential'])
        router_with_endpoints.set_agent_priorities('security', ['ep_zero'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'security',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        pool.register_async_call.assert_not_called()
        assert 'launched asynchronously' not in result.lower(), \
            f"Expected sync for conc=0 child but got async: {result}"


# ============================================================================
# Test 2: Unlimited child always takes ASYNC path (no slot conflict possible)
# ============================================================================


class TestUnlimitedChildAlwaysAsync:
    """When child uses concurrency=-1 endpoint, ASYNC is safe regardless of caller's slot."""

    def test_async_when_child_unlimited_caller_holds_slot(self, router_with_endpoints):
        """Caller holds a slot but child on unlimited endpoint → ASYNC (no collision)."""
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='coder',
            slot_release=lambda: None,  # Holds a slot
        )

        router_with_endpoints.set_agent_priorities('coder', ['ep_sequential'])
        router_with_endpoints.set_agent_priorities('researcher', ['ep_unlimited'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'researcher',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        pool.register_async_call.assert_called()
        assert 'launched asynchronously' in result.lower(), \
            f"Expected async for unlimited child but got sync: {result}"

    def test_async_when_child_unlimited_caller_no_slot(self, router_with_endpoints):
        """Caller has no slot, child on unlimited → ASYNC."""
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='researcher',
            slot_release=None,
        )

        router_with_endpoints.set_agent_priorities('researcher', ['ep_unlimited'])
        router_with_endpoints.set_agent_priorities('coder', ['ep_unlimited'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        dispatcher, _ = create_dispatcher(pool)

        dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'coder',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        pool.register_async_call.assert_called()


# ============================================================================
# Test 3: Different slot pools → ASYNC is safe (no collision)
# ============================================================================


class TestDifferentSlotPoolsAsync:
    """When caller and child use different slot pools, ASYNC avoids deadlock."""

    def test_async_when_different_endpoints_caller_holds_slot(self, router_with_endpoints):
        """Caller holds sequential slot, child uses parallel endpoint → ASYNC (different pools).

        The sync/async decision depends only on the DIRECT caller's held permit vs. the child's
        target pool (COLL-2 chain-walk was reverted — see plans/slot-revert-and-leakfix_PLAN.md
        step 9). The grandparent below holds a disjoint third pool and is registered so the
        mock resolver finds it; since the caller's own sequential pool is disjoint from the
        child's parallel pool, the decision stays ASYNC.
        """
        # Grandparent holds the unlimited pool; caller (its child) holds the sequential pool.
        grandparent = make_mock_instance(
            instance_name='grandparent1',
            agent_class='researcher',
            slot_release=lambda: None,
            slot_key='http://unlimited-api',
            parent_instance=None,
        )
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='coder',
            slot_release=lambda: None,
            slot_key='http://sequential-api',
            parent_instance='grandparent1',
        )

        router_with_endpoints.set_agent_priorities('researcher', ['ep_unlimited'])
        router_with_endpoints.set_agent_priorities('coder', ['ep_sequential'])
        router_with_endpoints.set_agent_priorities('reviewer', ['ep_parallel'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        # The chain walk resolves ancestors via pool.get_instance(name); register the
        # grandparent explicitly so it is found (the default mock returns the caller for all).
        pool.instances[grandparent.instance_name] = grandparent
        pool.get_instance.side_effect = lambda name: pool.instances.get(name)

        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'reviewer',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        pool.register_async_call.assert_called(), \
            f"Expected async (different pools) but took sync. Result: {result}"


# ============================================================================
# Test 4: Same slot pool collision → SYNC required to avoid deadlock
# ============================================================================


class TestSamePoolCollisionSync:
    """When caller and child share the same limited endpoint, SYNC avoids deadlock."""

    def test_sync_when_same_sequential_endpoint(self, router_with_endpoints):
        """Caller holds sequential slot, child uses same endpoint → SYNC (collision).

        The caller's held permit must carry the REAL pool key of its endpoint: the COLL-2
        check intersects the child's resolved slot_key against the chain's HELD keys
        (instance._slot_key), so a bare `slot_release` without `_slot_key` would not be seen
        as a collision source (plan §5.2 — explicit slot state, no auto-Mocked truthy stubs).
        """
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='coder',
            slot_release=lambda: None,
            slot_key='http://sequential-api',  # the real pool key of ep_sequential
        )

        # Both use the same sequential endpoint
        router_with_endpoints.set_agent_priorities('coder', ['ep_sequential'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'coder',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        pool.register_async_call.assert_not_called()
        assert 'launched asynchronously' not in result.lower(), \
            f"Expected sync for same-pool collision but got async: {result}"


# ============================================================================
# Test 5: Decision uses child's effective concurrency (not just caller state)
# ============================================================================


class TestEffectiveConcurrencyDecision:
    """Verify the decision logic queries and respects the child's effective concurrency."""

    def test_queries_child_effective_slot_info(self, router_with_endpoints):
        """The decision logic queries the child class through the cursor-aware effective-slot resolver.

        The sync/async decision resolves the CHILD's endpoint via
        ``router.get_effective_slot_info`` (cursor-aware) and only falls back to
        ``get_agent_slot_info`` for minimal routers. The old HEAD path reached
        ``get_effective_concurrency`` indirectly through that chain-head accessor; the
        rework bypasses it. This probe pins the load-bearing call that actually drives
        the sync/async outcome: the child class must reach the cursor-aware resolver
        (with its instance_name, proving cursor-awareness rather than chain-head).
        """
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='coder',
            slot_release=lambda: None,
        )

        router_with_endpoints.set_agent_priorities('coder', ['ep_sequential'])
        router_with_endpoints.set_agent_priorities('reviewer', ['ep_parallel'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        dispatcher, _ = create_dispatcher(pool)

        original_get_eff = router_with_endpoints.get_effective_slot_info
        child_queries = []

        def tracking_get_eff(agent_type, instance_name=None):
            result = original_get_eff(agent_type, instance_name=instance_name)
            child_queries.append((agent_type, instance_name))
            return result

        with patch.object(router_with_endpoints, 'get_effective_slot_info', side_effect=tracking_get_eff):
            dispatcher.handle_call_agent(
                args={
                    'instance_name': 'child1',
                    'agent_class': 'reviewer',
                    'task': 'test'
                },
                messages=[],
                instance=caller,
            )

        queried_classes = [name for name, _ in child_queries]
        assert 'reviewer' in queried_classes, \
            f"Expected cursor-aware slot query for child class 'reviewer'. Queries: {child_queries}"
        # Cursor-aware, not chain-head: the child's instance_name must be forwarded.
        assert any(name == 'reviewer' and inst == 'child1' for name, inst in child_queries), \
            f"Expected child instance_name forwarded to the cursor-aware resolver. Queries: {child_queries}"

    def test_guard_only_triggers_for_concurrency_zero(self, router_with_endpoints):
        """Sequential Endpoint Guard only forces sync for conc=0, not conc=1 or higher."""
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='researcher',
            slot_release=None,  # No slot held
        )

        router_with_endpoints.set_agent_priorities('researcher', ['ep_unlimited'])
        # Child uses conc=1 endpoint (sequential but NOT zero)
        router_with_endpoints.set_agent_priorities('coder', ['ep_sequential'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'coder',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        # conc=1 is NOT zero → guard does not trigger → ASYNC (caller has no slot)
        pool.register_async_call.assert_called(), \
            f"Expected async for conc=1 child but took sync. Result: {result}"


# ============================================================================
# Test 6: allow_parallel_agents toggle forces SYNC when off
# ============================================================================


class TestAllowParallelAgentsToggleOff:
    """PoolSettings.allow_parallel_agents=False forces every call_agent dispatch onto the
    SYNC path regardless of slot-collision analysis (tool_dispatcher.py gate).

    TRAP: make_mock_pool() sets pool.settings = MagicMock(), whose attributes are truthy by
    default — so the gate is invisible unless each test sets allow_parallel_agents EXPLICITLY.
    """

    def test_off_forces_sync_when_caller_holds_no_slot(self, router_with_endpoints):
        """Case 1 (child on unlimited conc=-1 endpoint, caller holds no slot) is ASYNC today;
        with the toggle off it must take SYNC. This is the hazard-lock test: a slotless caller
        forced through _run_child_sync must return cleanly (no exception, no hang) — see plan
        §8.1 (reacquire_for discards the stale permit for needs_slot=False callers)."""
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='researcher',
            slot_release=None,  # No slot held
        )

        router_with_endpoints.set_agent_priorities('researcher', ['ep_unlimited'])
        router_with_endpoints.set_agent_priorities('coder', ['ep_unlimited'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        pool.settings.allow_parallel_agents = False  # MUST set explicitly (MagicMock trap, plan §7)
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'coder',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        # SYNC path: register_async_call must NOT be called
        pool.register_async_call.assert_not_called()
        assert 'launched asynchronously' not in result.lower(), \
            f"Expected sync (toggle off) for unlimited child but got async: {result}"
        # Hazard lock: a slotless caller forced through the sync path returns cleanly.
        assert isinstance(result, str) and result, f"Sync path returned empty/None result: {result!r}"

    def test_off_forces_sync_when_slots_do_not_collide(self, router_with_endpoints):
        """Case 4 (caller holds a slot, child on a DIFFERENT pool with conc=3) is ASYNC today;
        with the toggle off it must take SYNC."""
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='coder',
            slot_release=lambda: None,  # Holds a slot
        )

        router_with_endpoints.set_agent_priorities('coder', ['ep_sequential'])
        router_with_endpoints.set_agent_priorities('reviewer', ['ep_parallel'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        pool.settings.allow_parallel_agents = False  # MUST set explicitly (MagicMock trap, plan §7)
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'reviewer',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        pool.register_async_call.assert_not_called()
        assert 'launched asynchronously' not in result.lower(), \
            f"Expected sync (toggle off) for non-colliding child but got async: {result}"

    def test_on_preserves_async_for_non_colliding_child(self, router_with_endpoints):
        """Same setup as the Case 4 test above but toggle ON — guards against over-broad
        forcing: the pre-existing async behavior must NOT regress."""
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='coder',
            slot_release=lambda: None,  # Holds a slot
        )

        router_with_endpoints.set_agent_priorities('coder', ['ep_sequential'])
        router_with_endpoints.set_agent_priorities('reviewer', ['ep_parallel'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        pool.settings.allow_parallel_agents = True  # MUST set explicitly (MagicMock trap, plan §7)
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'reviewer',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        pool.register_async_call.assert_called(), \
            f"Expected async (toggle on, different pools) but took sync. Result: {result}"

    def test_off_still_sync_for_sequential_child(self, router_with_endpoints):
        """Case 2 (child on conc=0 shared sequential pool) is already SYNC; the toggle off must
        leave that unchanged."""
        caller = make_mock_instance(
            instance_name='caller1',
            agent_class='researcher',
            slot_release=None,  # No slot held
        )

        router_with_endpoints.set_agent_priorities('researcher', ['ep_unlimited'])
        router_with_endpoints.set_agent_priorities('security', ['ep_zero'])

        pool = make_mock_pool(router_with_endpoints, [caller])
        pool.settings.allow_parallel_agents = False  # MUST set explicitly (MagicMock trap, plan §7)
        dispatcher, _ = create_dispatcher(pool)

        result = dispatcher.handle_call_agent(
            args={
                'instance_name': 'child1',
                'agent_class': 'security',
                'task': 'test'
            },
            messages=[],
            instance=caller,
        )

        pool.register_async_call.assert_not_called()
        assert 'launched asynchronously' not in result.lower(), \
            f"Expected sync for conc=0 child (toggle off) but got async: {result}"
