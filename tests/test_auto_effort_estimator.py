"""BUG_0413 — effort_estimator unit tests: heuristic, notch mapping, classifier fallback."""

from agent_cascade import settings
from agent_cascade.effort_estimator import (apply_auto_effort, estimate_task_difficulty,
                                            map_difficulty_to_notch)


class TestHeuristic:
    def test_monotonic_short_vs_long(self):
        short = estimate_task_difficulty(None, 'check X', '', 'coder')
        long = estimate_task_difficulty(
            None,
            'Refactor and migrate every module across the repo; update schema in production '
            'database; delete old files; then deploy the api contract change; rollback if auth breaks.',
            'multiple files; all extensions; security; auth; migration; schema; deploy; production',
            'coder')
        assert short < long, 'a trivial check must score below a multi-file production migration'

    def test_deterministic(self):
        a = estimate_task_difficulty(None, 'fix the bug then test', 'context', 'coder')
        b = estimate_task_difficulty(None, 'fix the bug then test', 'context', 'coder')
        assert a == b, 'heuristic must be deterministic (no randomness/clock)'

    def test_in_unit_range(self):
        for t, c in [('', ''), ('check', ''), ('x' * 5000, 'schema ' * 50)]:
            s = estimate_task_difficulty(None, t, c, 'coder')
            assert 0.0 <= s <= 1.0, f'score out of [0,1]: {s}'


class TestMapNotch:
    def test_table(self):
        assert map_difficulty_to_notch(0.10) == 'low'
        assert map_difficulty_to_notch(0.50) == 'medium'
        assert map_difficulty_to_notch(0.80) == 'high'
        assert map_difficulty_to_notch(0.99) == 'ultra'

    def test_thresholds_strictly_increasing(self):
        assert settings.AUTO_EFFORT_LOW_MAX < settings.AUTO_EFFORT_MEDIUM_MAX < settings.AUTO_EFFORT_HIGH_MAX

    def test_ceiling_clamps(self):
        # score 0.99 -> ultra, but a manual ceiling of 'medium' clamps it down to medium.
        assert map_difficulty_to_notch(0.99, ceiling='medium') == 'medium'
        # ceiling above the natural notch does not raise it.
        assert map_difficulty_to_notch(0.50, ceiling='ultra') == 'medium'

    def test_garbage_score_is_safe(self):
        assert map_difficulty_to_notch(None) == 'low'
        assert map_difficulty_to_notch('not-a-number') == 'low'


class TestApply:
    def test_sets_override_within_ceiling(self):
        pool = _fake_pool(effort_level='ultra')
        inst = _fake_instance()
        notch = apply_auto_effort(pool, inst, 'a task', 'ctx', 'coder')
        assert notch in settings.EFFORT_LEVELS
        assert inst.effort_level_override == notch
        assert 0.0 <= inst.auto_effort_score <= 1.0
        # ultra ceiling never restricts.
        assert settings.EFFORT_LEVELS.index(notch) <= settings.EFFORT_LEVELS.index('ultra')

    def test_override_never_exceeds_ceiling(self):
        pool = _fake_pool(effort_level='low')
        inst = _fake_instance()
        notch = apply_auto_effort(pool, inst,
                                  'migrate all files, drop schema, deploy production, security, auth, delete',
                                  'multiple files every refactor', 'coder')
        assert notch == 'low', 'with a low ceiling the auto notch cannot exceed it'

    def test_heuristic_estimator_mode(self):
        pool = _fake_pool(effort_level='ultra', estimator='heuristic')
        inst = _fake_instance()
        notch = apply_auto_effort(pool, inst, 'a task', 'ctx', 'coder')
        assert notch in settings.EFFORT_LEVELS

    def test_never_raises_on_broken_pool(self):
        class _Boom:
            def __getattr__(self, _):
                raise RuntimeError('boom')
        inst = _fake_instance()
        # apply_auto_effort must swallow any failure and leave the override unset.
        assert apply_auto_effort(_Boom(), inst, 't', 'c', 'coder') is None
        assert inst.effort_level_override is None


class TestClassifierFailureFallback:
    """A failed classifier must NOT be treated as "the task is trivial".

    Pre-fix: classifier None -> heuristic score -> almost always 'low', silently
    down-shifting every dispatch while the endpoint is down. Post-fix: the configurable
    AUTO_EFFORT_FALLBACK_NOTCH (default 'high') is selected, still ceiling-clamped.
    """

    def test_no_classifier_endpoint_uses_the_fallback_notch(self):
        # _fake_pool has no api_router -> resolve_endpoints returns [] -> classifier None.
        pool = _fake_pool(effort_level='ultra', estimator='classifier')
        inst = _fake_instance()
        notch = apply_auto_effort(pool, inst, 'What does slot_lock do?', '', 'coder')
        assert notch == settings.AUTO_EFFORT_FALLBACK_NOTCH == 'high'
        assert inst.effort_level_override == 'high'
        assert inst.auto_effort_score is None, 'no difficulty was actually estimated'

    def test_fallback_notch_is_configurable(self, monkeypatch):
        monkeypatch.setattr(settings, 'AUTO_EFFORT_FALLBACK_NOTCH', 'medium')
        pool = _fake_pool(effort_level='ultra', estimator='classifier')
        assert apply_auto_effort(pool, _fake_instance(), 'x', '', 'coder') == 'medium'

    def test_fallback_is_still_ceiling_clamped(self):
        # The manual dial is a ceiling on EVERY path, including the failure path.
        pool = _fake_pool(effort_level='low', estimator='classifier')
        assert apply_auto_effort(pool, _fake_instance(), 'x', '', 'coder') == 'low'

    def test_invalid_configured_fallback_degrades_to_high(self, monkeypatch):
        monkeypatch.setattr(settings, 'AUTO_EFFORT_FALLBACK_NOTCH', 'banana')
        from agent_cascade.effort_estimator import _fallback_notch
        assert _fallback_notch() == 'high'

    def test_explicit_heuristic_mode_does_not_use_the_fallback(self):
        # 'heuristic' is a deliberate mode: the real heuristic estimate applies, so a
        # trivial task is correctly 'low' even though the fallback notch is 'high'.
        pool = _fake_pool(effort_level='ultra', estimator='heuristic')
        inst = _fake_instance()
        notch = apply_auto_effort(pool, inst, 'What does slot_lock do?', '', 'coder')
        assert notch == 'low'
        assert inst.auto_effort_score is not None


def _fake_pool(effort_level='ultra', estimator='heuristic'):
    from types import SimpleNamespace
    return SimpleNamespace(settings=SimpleNamespace(
        effort_level=effort_level, auto_effort_estimator=estimator, auto_effort_enabled=True))


def _fake_instance():
    from types import SimpleNamespace
    return SimpleNamespace(instance_name='x', effort_level_override=None, auto_effort_score=None)
