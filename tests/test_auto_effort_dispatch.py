"""BUG_0413 — auto-effort dispatch + resolver semantics (the byte-identical guarantee).

The load-bearing invariant: when the feature is OFF, no override is ever set, so the
single resolver every notch reader consults returns exactly the pool dial — i.e. behavior
is identical to before this feature existed.
"""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent_cascade import settings
from agent_cascade.agent_instance import AgentInstance, PoolSettings
from agent_cascade.lifecycle_manager import AgentLifecycleManager
from agent_cascade.settings import effective_effort_level


class TestFeatureOffIsByteIdentical:
    def test_master_switch_defaults_off(self):
        assert settings.AUTO_EFFORT_ENABLED is False, 'auto effort must default OFF'

    def test_pool_setting_defaults_off(self):
        assert PoolSettings().auto_effort_enabled is False

    def test_estimator_default_is_classifier(self):
        assert PoolSettings().auto_effort_estimator == 'classifier'

    def test_no_override_returns_pool_notch(self):
        # The whole "byte-identical when off" claim rests here: with the default (None)
        # override, the resolver returns the normalized pool dial, unchanged.
        class _Inst:
            effort_level_override = None
        for lvl in settings.EFFORT_LEVELS:
            assert effective_effort_level(lvl, _Inst()) == settings.normalize_effort_level(lvl)

    def test_instance_without_field_returns_pool_notch(self):
        # Legacy doubles with no effort_level_override attribute behave as before.
        assert effective_effort_level('high', object()) == 'high'

    def test_none_instance_returns_pool_notch(self):
        # Pool-level previews (no instance) still normalize.
        assert effective_effort_level('medium', None) == 'medium'


class TestResolverHonorOverride:
    def test_valid_override_wins(self):
        class _Inst:
            effort_level_override = 'low'
        assert effective_effort_level('ultra', _Inst()) == 'low'

    def test_override_is_case_insensitive_and_trimmed(self):
        class _Inst:
            effort_level_override = ' High '
        assert effective_effort_level('ultra', _Inst()) == 'high'

    def test_magicmock_override_is_ignored(self):
        # A MagicMock auto-attribute (not a real notch string) must NOT be honored:
        # the pool dial is returned, so existing effort tests that use MagicMock doubles
        # remain valid and the override contract is strictly string-in-EFFORT_LEVELS.
        inst = MagicMock()
        inst.effort_level_override = MagicMock()
        assert effective_effort_level('ultra', inst) == 'ultra'

    def test_unknown_override_string_is_ignored(self):
        class _Inst:
            effort_level_override = 'banana'
        assert effective_effort_level('medium', _Inst()) == 'medium'


class TestDispatchSetsOverrideWhenOn:
    def test_on_sets_override_and_reader_uses_it(self):
        from agent_cascade.effort_estimator import apply_auto_effort
        from types import SimpleNamespace
        pool = SimpleNamespace(settings=SimpleNamespace(
            effort_level='ultra', auto_effort_enabled=True, auto_effort_estimator='heuristic'))
        inst = SimpleNamespace(instance_name='c', effort_level_override=None, auto_effort_score=None)
        assert inst.effort_level_override is None  # before
        apply_auto_effort(pool, inst, 'a focused task', '', 'coder')
        assert inst.effort_level_override in settings.EFFORT_LEVELS
        assert effective_effort_level('ultra', inst) == inst.effort_level_override

    def test_off_path_leaves_override_none(self):
        # Mirrors the lifecycle hook condition: with auto_effort_enabled False the estimator
        # is never invoked, so the instance keeps its None override (pool dial wins).
        inst = SimpleNamespace(effort_level_override=None)
        pool = SimpleNamespace(settings=SimpleNamespace(auto_effort_enabled=False))
        # The exact guard the hook uses:
        if getattr(pool.settings, 'auto_effort_enabled', False):
            raise AssertionError('estimator must not run when the toggle is off')
        assert inst.effort_level_override is None
        assert effective_effort_level('high', inst) == 'high'


class TestPropagateSettingsHook:
    """Drive the REAL ``propagate_settings`` seam (create + reuse) instead of re-stating
    the guard, so a hook regression (wrong branch, missing reset, no override write) fails.
    """

    @staticmethod
    def _pool(effort_level='high', auto_on=False, estimator='heuristic'):
        pool = MagicMock()
        pool.api_router = MagicMock()
        pool.settings = MagicMock(
            effort_level=effort_level,
            auto_effort_enabled=auto_on,
            auto_effort_estimator=estimator,
            enable_agent_budgeting=True,
            tail_sync_check_enabled=False,
        )
        pool._state_lock = threading.RLock()
        caller = SimpleNamespace(agent_class='caller_cls', _generate_cfg_override=None,
                                 max_turns=50, token_budget=0)
        template = SimpleNamespace(name='Caller', agent_type='coder',
                                   llm=SimpleNamespace(generate_cfg=None))
        pool.get_instance = lambda name: caller if name == 'main' else None
        pool.get_template = lambda agent_class: template
        pool.get_ui_disabled_tools_for_agent = lambda *a, **k: set()
        return pool

    @staticmethod
    def _child(override=None, score=None):
        child = AgentInstance(
            instance_name='worker1',
            agent_class='child_cls',
            conversation=[],
            max_turns=None,
            parent_instance='main',
            created_at=0.0,
            last_activity=0.0,
            compression_summary=None,
            latest_marker_index=-1,
        )
        child.effort_level_override = override
        child.auto_effort_score = score
        return child

    def test_toggle_off_clears_previous_dispatch_override(self):
        # A warm instance reused after the user turns auto-effort OFF must not keep the
        # notch its PREVIOUS dispatch got — otherwise the dial would silently lie.
        pool = self._pool(auto_on=False)
        child = self._child(override='low', score=0.20)
        with patch('agent_cascade.effort_estimator.apply_auto_effort') as est:
            AgentLifecycleManager(pool).propagate_settings(
                child, 'main', 'child_cls', call_agent_args={'task': 'do a thing'})
        est.assert_not_called()
        assert child.effort_level_override is None
        assert child.auto_effort_score is None
        assert effective_effort_level('high', child) == 'high'

    def test_toggle_on_sets_override_through_the_real_estimator(self):
        pool = self._pool(effort_level='ultra', auto_on=True, estimator='heuristic')
        child = self._child()
        AgentLifecycleManager(pool).propagate_settings(
            child, 'main', 'child_cls',
            call_agent_args={'task': 'Refactor every module across multiple files; migrate '
                                     'the schema and then deploy to production',
                             'context': ''})
        assert child.effort_level_override in settings.EFFORT_LEVELS
        assert isinstance(child.auto_effort_score, float)
        assert effective_effort_level('ultra', child) == child.effort_level_override

    def test_manual_dial_caps_the_auto_notch(self):
        # Ceiling semantics: a maximally hard task on a 'low' dial stays 'low'.
        pool = self._pool(effort_level='low', auto_on=True)
        child = self._child()
        with patch('agent_cascade.effort_estimator._estimate_with_source',
                   return_value=(0.99, 'heuristic')):
            AgentLifecycleManager(pool).propagate_settings(
                child, 'main', 'child_cls', call_agent_args={'task': 'huge job'})
        assert child.effort_level_override == 'low'
        assert child.auto_effort_score == 0.99

    def test_system_agent_path_never_invokes_the_estimator(self):
        # System agents call propagate_settings WITHOUT call_agent_args (Security /
        # Compressor / restores): no estimation, no override write.
        pool = self._pool(auto_on=True)
        child = self._child(override='medium', score=0.5)   # e.g. restored snapshot value
        with patch('agent_cascade.effort_estimator.apply_auto_effort') as est:
            AgentLifecycleManager(pool).propagate_settings(child, 'main', 'child_cls')
        est.assert_not_called()
        assert child.effort_level_override == 'medium'       # untouched
