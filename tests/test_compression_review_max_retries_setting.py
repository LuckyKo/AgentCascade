"""Tests for exposing ``COMPRESSION_REVIEW_MAX_RETRIES`` as a UI setting (BUG_0419).

Covers three seams of the feature (clone of tests/test_auto_skill_min_turns_setting.py):

1. The config handler (``config_handlers._handle_compression_review_max_retries``) — clamp to
   0..5, with the critical BUG_0419 decision-2 case: **0 stays 0** (it is a legit "gate off"
   value, NOT clamped up to 1 like a sibling ``max(1, …)`` handler would do).
2. The ``PoolSettings.compression_review_max_retries`` dataclass field — default matches the
   settings constant + persistence round-trip (auto-persists via asdict/from_dict).
3. The live gate at ``compression/core.py::_validate_and_reconsolidate`` — proves that when the
   live ``pool.settings.compression_review_max_retries`` is 0 the gate is a byte-identical
   no-op (no initial review LLM call, no re-consolidation, no LOSS telemetry), i.e. 0 == the
   reviewer gate being off (decision 1). A non-zero value must still run the gate (guards the
   `== 0` short-circuit against over-firing).

Related: plans/BUG_0419_compression-review-retries-ui-plan.md.
"""

from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.agent_instance import PoolSettings


class TestHandlerCompressionReviewMaxRetries:
    """Validation of the handler clamp (0..5) + 0-tolerant decision."""

    def _run_handler(self, value):
        from agent_cascade.config_handlers import CONFIG_HANDLERS

        pool = MagicMock()
        pool.settings = PoolSettings()
        CONFIG_HANDLERS['compression_review_max_retries']({'compression_review_max_retries': value}, pool, [])
        return pool.settings.compression_review_max_retries

    def test_handler_valid_values(self):
        assert self._run_handler(1) == 1
        assert self._run_handler(2) == 2
        assert self._run_handler(5) == 5

    def test_handler_zero_stays_zero_not_one(self):
        # Decision 2: clamp is max(0, …) NOT max(1, …) — 0 is a valid "gate off" value.
        assert self._run_handler(0) == 0

    def test_handler_clamps_negative_to_zero(self):
        assert self._run_handler(-5) == 0

    def test_handler_clamps_high_to_five(self):
        assert self._run_handler(6) == 5
        assert self._run_handler(9999) == 5


class TestPoolSettingsField:
    """The ``compression_review_max_retries`` dataclass field default + persistence round-trip."""

    def test_default_matches_constant(self):
        from agent_cascade.settings import COMPRESSION_REVIEW_MAX_RETRIES

        assert PoolSettings().compression_review_max_retries == COMPRESSION_REVIEW_MAX_RETRIES

    def test_from_dict_round_trip(self):
        ps = PoolSettings(compression_review_max_retries=0)  # 0 is a legit persisted value
        d = ps.to_dict()
        assert d['compression_review_max_retries'] == 0
        restored = PoolSettings.from_dict(d)
        assert restored.compression_review_max_retries == 0

    def test_from_dict_missing_key_defaults_to_constant(self):
        # Old pool_settings.json files lack the key → from_dict fills it with the default.
        from agent_cascade.settings import COMPRESSION_REVIEW_MAX_RETRIES

        d = PoolSettings().to_dict()
        d.pop('compression_review_max_retries', None)
        ps = PoolSettings.from_dict(d)
        assert ps.compression_review_max_retries == COMPRESSION_REVIEW_MAX_RETRIES


class TestLiveGateZeroIsNoOp:
    """Prove the gate is byte-identical when COMPRESSION_REVIEW_MAX_RETRIES == 0 (decision 1)."""

    _KW = dict(
        target_agent_name='Target',
        summaries_to_consolidate=['S1', 'S2'],
        summary_spans=[(None, None), (None, None)],
        initial_summary='INITIAL',
    )

    def _run_gate(self, retries, *, enabled=True):
        from agent_cascade.compression.core import _validate_and_reconsolidate

        pool = MagicMock(stopped=False)
        pool.settings.compression_review_max_retries = retries
        # Reviewer always returns LOSS: without the 0 short-circuit this would force a retry.
        with patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', enabled), \
                patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent',
                      return_value=('CONSOLIDATED', '')) as mc, \
                patch('agent_cascade.compression.agent_invoker.invoke_compaction_reviewer',
                      return_value=(False, ['BUG_0419'])) as mr:
            result, _ = _validate_and_reconsolidate(agent_pool=pool, **self._KW)
        return result, mc, mr

    def test_zero_retries_is_byte_identical_noop(self):
        # Enabled gate + retries=0 → early return. No initial review, no re-consolidation.
        result, mc, mr = self._run_gate(0, enabled=True)
        assert result == 'INITIAL'
        assert mr.call_count == 0  # even the FIRST review is skipped
        assert mc.call_count == 0  # no re-consolidation

    def test_nonzero_retries_still_runs_the_gate(self):
        # Sanity guard against the `== 0` check over-firing: a non-zero value still reviews
        # and re-consolidates on a LOSS verdict.
        result, mc, mr = self._run_gate(2, enabled=True)
        assert mr.call_count >= 2  # initial review + at least one retry review
        assert mc.call_count >= 1  # at least one re-consolidation was attempted

    def test_gate_disabled_path_unchanged(self):
        # COMPRESSION_REVIEWER_ENABLED False → identical no-op regardless of retries (regression
        # guard: the extended `or` must not break the existing master-toggle path).
        result, mc, mr = self._run_gate(2, enabled=False)
        assert result == 'INITIAL'
        assert mr.call_count == 0 and mc.call_count == 0


class TestLiveSourceReadSites:
    _KW = dict(
        target_agent_name='Target',
        summaries_to_consolidate=['S1', 'S2'],
        summary_spans=[(None, None), (None, None)],
        initial_summary='INITIAL',
    )

    @pytest.mark.parametrize('setting,expected', [(1, 0), (3, 2)])
    def test_gate_runs_exactly_live_setting_retries(self, setting, expected):
        """(a) Read sites honor the LIVE pool setting: setting=N => exactly N-1 re-consolidations
        (N total review rounds, per BUG_0487: total rounds == the configured value).
        Parametrized over [1,3] (both != the production default 2) so a hardcoded bound cannot pass."""
        from agent_cascade.compression.core import _validate_and_reconsolidate

        pool = MagicMock(stopped=False)
        pool.settings.compression_review_max_retries = setting   # live source
        with patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', True), \
             patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent',
                   return_value=('C', '')) as mc, \
             patch('agent_cascade.compression.agent_invoker.invoke_compaction_reviewer',
                   return_value=(False, ['x'])) as mr:
            _validate_and_reconsolidate(agent_pool=pool, **self._KW)
        assert mc.call_count == expected   # N-1 re-consolidations, bounded by the LIVE setting (not the constant 2)
        assert mr.call_count == expected + 1   # (setting-1) retries + 1 initial = setting total rounds (BUG_0487)

    def test_old_consumer_global_is_absent(self):
        """(b) Mirror truly dead (delete-imports): core and agent_invoker no longer even carry a
        COMPRESSION_REVIEW_MAX_RETRIES global, so there is nothing left to mirror into — and no consumer
        reads it, so resurrecting it with a bare assignment has no effect on the retry bound."""
        import agent_cascade.compression.agent_invoker as ai
        import agent_cascade.compression.core as core

        assert not hasattr(core, 'COMPRESSION_REVIEW_MAX_RETRIES'), \
            'core still imports COMPRESSION_REVIEW_MAX_RETRIES — mirror must stay retired (Option C)'
        assert not hasattr(ai, 'COMPRESSION_REVIEW_MAX_RETRIES'), \
            'agent_invoker still imports COMPRESSION_REVIEW_MAX_RETRIES — mirror must stay retired'
