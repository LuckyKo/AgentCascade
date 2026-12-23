"""BUG_0710: run-end skill rebalance trigger.

Pure/pool-method level (no full engine boot): truth table for _rebalance_due,
atomic single-fire claim, early_exit / master-switch gates, live interval read,
and a thin run()-finally wiring check via stubs.
"""
import threading

from agent_cascade.pool.core import AgentPool, _rebalance_due


class _RecorderManager:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def rebalance_active_skills(self, **kwargs):
        with self.lock:
            self.calls.append(kwargs)
        return {}


def _make_pool(llm_cfg=None):
    pool = AgentPool.__new__(AgentPool)
    pool.llm_cfg = dict(llm_cfg or {})
    pool.skill_manager = _RecorderManager()
    pool._init_skill_rebalance_cooldown()
    return pool


class TestRebalanceDue:
    def test_never_fired_is_due(self):
        assert _rebalance_due(0.0, 0.0, 300.0) is True
        assert _rebalance_due(0.0, 1000.0, 300.0) is True

    def test_below_interval_not_due(self):
        assert _rebalance_due(100.0, 399.9, 300.0) is False

    def test_above_interval_due(self):
        assert _rebalance_due(100.0, 400.1, 300.0) is True

    def test_boundary_inclusive(self):
        assert _rebalance_due(100.0, 400.0, 300.0) is True

    def test_zero_interval_always_due(self):
        assert _rebalance_due(100.0, 100.0, 0.0) is True


class TestMaybeRebalanceAfterRun:
    def test_fires_once_then_cooldown_blocks(self):
        pool = _make_pool({'skill_rebalance_min_interval': 300.0})
        assert pool.maybe_rebalance_after_run(now=1000.0) is True
        assert pool.maybe_rebalance_after_run(now=1100.0) is False
        assert len(pool.skill_manager.calls) == 1
        assert pool._skill_rebalance_last_at == 1000.0

    def test_fires_again_after_interval(self):
        pool = _make_pool({'skill_rebalance_min_interval': 300.0})
        assert pool.maybe_rebalance_after_run(now=1000.0) is True
        assert pool.maybe_rebalance_after_run(now=1300.0) is True
        assert len(pool.skill_manager.calls) == 2

    def test_concurrent_claims_fire_exactly_once(self):
        pool = _make_pool({'skill_rebalance_min_interval': 300.0})
        barrier = threading.Barrier(8)
        results = []

        def claim():
            barrier.wait()
            results.append(pool.maybe_rebalance_after_run(now=1000.0))

        threads = [threading.Thread(target=claim) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count(True) == 1
        assert len(pool.skill_manager.calls) == 1

    def test_early_exit_consumes_no_cooldown(self):
        pool = _make_pool({'skill_rebalance_min_interval': 300.0})
        assert pool.maybe_rebalance_after_run(early_exit=True, now=1000.0) is False
        assert pool.skill_manager.calls == []
        assert pool._skill_rebalance_last_at == 0.0

    def test_master_switch_off(self):
        pool = _make_pool({'skill_auto_invalidate_enabled': False})
        assert pool.maybe_rebalance_after_run(now=1000.0) is False
        assert pool.skill_manager.calls == []
        assert pool._skill_rebalance_last_at == 0.0

    def test_interval_read_live_not_cached(self):
        pool = _make_pool({'skill_rebalance_min_interval': 300.0})
        assert pool.maybe_rebalance_after_run(now=1000.0) is True
        # Still inside the 300s window at now=1010...
        assert pool.maybe_rebalance_after_run(now=1010.0) is False
        # ...but shrinking the live llm_cfg value makes the same instant due.
        pool.llm_cfg['skill_rebalance_min_interval'] = 5.0
        assert pool.maybe_rebalance_after_run(now=1010.0) is True
        assert len(pool.skill_manager.calls) == 2

    def test_default_interval_is_300(self):
        pool = _make_pool()
        assert pool._skill_rebalance_min_interval() == 300.0
        assert pool.maybe_rebalance_after_run(now=1000.0) is True
        assert pool.maybe_rebalance_after_run(now=1299.0) is False


class TestMinIntervalClamp:
    def test_clamped_to_bounds(self):
        assert _make_pool({'skill_rebalance_min_interval': -5.0})._skill_rebalance_min_interval() == 0.0
        assert _make_pool({'skill_rebalance_min_interval': 99999.0})._skill_rebalance_min_interval() == 3600.0

    def test_unparseable_falls_back_to_default(self):
        assert _make_pool({'skill_rebalance_min_interval': 'junk'})._skill_rebalance_min_interval() == 300.0
        assert _make_pool({'skill_rebalance_min_interval': None})._skill_rebalance_min_interval() == 300.0


class TestRebalanceKwargsParity:
    def test_defaults_and_clamping(self):
        kwargs = _make_pool()._skill_rebalance_kwargs()
        assert kwargs['k'] == 1.0
        assert kwargs['min_cap'] == 20
        assert kwargs['max_cap'] == 200
        # Score defaults come from the clamp SSOT, not literals here.
        from agent_cascade.settings import SKILL_SCORE_SETTINGS, clamp_skill_setting
        assert kwargs['q0'] == clamp_skill_setting('skill_score_q0', None)
        assert kwargs['max_evictions_per_pass'] == SKILL_SCORE_SETTINGS['skill_max_evictions_per_pass']['default']
        clamped = _make_pool({'skill_score_q0': 999.0, 'skill_max_evictions_per_pass': 99999})._skill_rebalance_kwargs()
        assert clamped['q0'] == SKILL_SCORE_SETTINGS['skill_score_q0']['hi']
        assert clamped['max_evictions_per_pass'] == 1000


class _Inst:
    instance_name = 'test-inst'
    max_turns = 1


class _FakePool:
    """Records finalize/hook order into one shared event list."""

    def __init__(self, events, raise_on_hook=False):
        self.events = events
        self.raise_on_hook = raise_on_hook

    def maybe_rebalance_after_run(self, instance, early_exit=False):
        self.events.append(('hook', instance, early_exit))
        if self.raise_on_hook:
            raise RuntimeError('boom')


def _make_engine(pool, events):
    from agent_cascade.engine.run_loop import RunLoopMixin

    engine = RunLoopMixin.__new__(RunLoopMixin)
    engine.pool = pool
    engine._run_preflight = lambda instance: None
    engine._run_finalize = lambda instance, early_exit: events.append(('finalize', instance, early_exit))
    return engine


def _prime_turn_loop(engine):
    """Stub the pre-loop setup so run() enters the turn loop (max_turns=0 or 1)."""
    engine._run_acquire_initial_slot = lambda instance: True
    engine._run_turn_setup = lambda instance: ([object()], [], [])
    engine._effort_max_turns = lambda max_turns, instance: 0
    engine._get_pool_setting = lambda key, default: default
    engine._effort_level = lambda instance: 'ultra'


class TestRunFinallyWiring:
    def test_hook_after_finalize_on_slot_failure_return(self):
        events = []
        engine = _make_engine(_FakePool(events), events)
        engine._run_acquire_initial_slot = lambda instance: False
        sentinel = object()
        assert list(engine.run(sentinel)) == []
        assert events == [('finalize', sentinel, False), ('hook', sentinel, False)]

    def test_hook_after_finalize_on_normal_exhaustion(self):
        events = []
        engine = _make_engine(_FakePool(events), events)
        _prime_turn_loop(engine)  # max_turns=0: while loop skipped, generator exhausts
        assert list(engine.run(_Inst())) == []
        assert [e[0] for e in events] == ['finalize', 'hook']
        assert events[1][2] is False

    def test_hook_after_finalize_on_generator_exit(self):
        from agent_cascade.agent_instance import AgentState
        from agent_cascade.engine.helpers import SleepAction

        events = []
        engine = _make_engine(_FakePool(events), events)
        _prime_turn_loop(engine)
        engine._effort_max_turns = lambda max_turns, instance: 1
        engine._handle_sleeping_state = (
            lambda instance, messages, llm_messages, response: (SleepAction.CONTINUE_LOOP, ['yielded'])
        )
        inst = _Inst()
        inst.state = AgentState.SLEEPING
        engine.pool.instances = {inst.instance_name: inst}  # identity gate (stack-swap)
        gen = engine.run(inst)
        assert next(gen) == ['yielded']  # suspended inside the try
        gen.close()  # GeneratorExit -> finally
        assert [e[0] for e in events] == ['finalize', 'hook']

    def test_hook_on_exception_path_and_hook_error_swallowed(self):
        events = []
        engine = _make_engine(_FakePool(events, raise_on_hook=True), events)
        engine._run_acquire_initial_slot = lambda instance: True

        def boom(instance):
            raise RuntimeError('turn setup failed')

        engine._run_turn_setup = boom
        out = list(engine.run(_Inst()))
        assert out and 'turn setup failed' in out[0][0].content
        assert [e[0] for e in events] == ['finalize', 'hook']
