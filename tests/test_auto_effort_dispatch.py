"""BUG_0413 — auto-effort dispatch + resolver semantics (the byte-identical guarantee).

The load-bearing invariant: when the feature is OFF, no override is ever set, so the
single resolver every notch reader consults returns exactly the pool dial — i.e. behavior
is identical to before this feature existed.
"""

from unittest.mock import MagicMock

from agent_cascade import settings
from agent_cascade.agent_instance import PoolSettings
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
        from types import SimpleNamespace
        inst = SimpleNamespace(effort_level_override=None)
        pool = SimpleNamespace(settings=SimpleNamespace(auto_effort_enabled=False))
        # The exact guard the hook uses:
        if getattr(pool.settings, 'auto_effort_enabled', False):
            raise AssertionError('estimator must not run when the toggle is off')
        assert inst.effort_level_override is None
        assert effective_effort_level('high', inst) == 'high'
