"""BUG_0464: the two L2-consolidation triggers, each with an editable value + enable toggle.

Four independently-tested requirements:
1. ``compression_size_trigger_enabled`` (default OFF) gates the marker-pile SIZE branch of
   ``_should_consolidate`` — OFF/ON arms bracket the gate so neither assertion is vacuous.
2. ``compression_consolidation_threshold`` (N) is read live from ``pool.settings``: a value
   diverging from the module constant proves the live read.
3. ``compression_count_trigger_enabled`` (default ON) gates the marker-COUNT branch — a
   count-above-threshold pile is consolidated with the toggle ON and never with it OFF
   (same fixture, only the toggle differs, so the OFF arm fails if the gate is dropped).
4. A bare/mock pool leaves the count branch ON (``isinstance`` guard), i.e. the default
   behavior is preserved for pools that never set the toggle.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agent_cascade.compression import core as compression_core  # noqa: E402
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message  # noqa: E402
from agent_cascade.settings import COMPRESSION_CONSOLIDATION_THRESHOLD  # noqa: E402


def _pool(size_trigger_enabled=False, threshold=None, count_trigger_enabled=True):
    """Minimal pool double: a real ``settings`` namespace the gate live-reads.

    ``count_trigger_enabled`` defaults True so the size/N tests exercise production default
    behavior; pass False to arm the count-branch gate OFF.
    """
    return SimpleNamespace(
        settings=SimpleNamespace(
            compression_size_trigger_enabled=size_trigger_enabled,
            compression_consolidation_threshold=(threshold
                                                 if threshold is not None
                                                 else COMPRESSION_CONSOLIDATION_THRESHOLD),
            compression_count_trigger_enabled=count_trigger_enabled))


def _history(n_markers):
    """[SYS][U0][m1..mn][tail] — marker_indices point at the middle n entries."""
    h = [Message(role=SYSTEM, content='sys'), Message(role=USER, content='u0')]
    h.extend(Message(role=USER, content=f'summary marker {i}') for i in range(n_markers))
    h.extend([Message(role=ASSISTANT, content='tail a'), Message(role=USER, content='tail u')])
    return h


def _indices(n_markers):
    return list(range(2, 2 + n_markers))


class TestSizeTriggerToggle:
    """OFF = count-only (size never fires); ON = oversize pile fires below the count threshold."""

    # Pile below the production count threshold but above a pinned tiny budget.
    MARKERS = 4

    def _gate(self, pool, tokens=200_000, effective_limit=10_000):
        hist = _history(self.MARKERS)
        with patch.object(compression_core, '_count_message_tokens', return_value=tokens):
            return compression_core._should_consolidate(
                pool, 'agent', hist, _indices(self.MARKERS), effective_limit=effective_limit)

    def test_off_default_oversized_pile_does_not_consolidate(self):
        assert self.MARKERS < COMPRESSION_CONSOLIDATION_THRESHOLD, \
            'fixture must sit strictly below the count branch so only the size branch can fire'
        should_run, reason = self._gate(_pool(size_trigger_enabled=False))
        assert should_run is False, f'size branch fired with toggle OFF: {reason!r}'
        assert reason == ''

    def test_on_oversized_pile_consolidates(self):
        """Non-vacuity twin: same fixture as the OFF arm, only the toggle differs."""
        should_run, reason = self._gate(_pool(size_trigger_enabled=True))
        assert should_run is True, 'size branch did not fire with the toggle ON'
        assert 'pile' in reason


class TestConsolidationThresholdPoolBacked:
    """N is live-read from pool.settings; a value diverging from the module constant proves it."""

    N = 5  # strictly below the production threshold (8) so a pool value diverging is provable

    def test_lower_n_in_pool_settings_fires_count_branch_earlier(self):
        assert COMPRESSION_CONSOLIDATION_THRESHOLD > self.N, 'module constant must exceed N'
        hist = _history(self.N)
        with patch.object(compression_core, '_count_message_tokens', return_value=10):
            # Module constant (8) would NOT fire at 5 markers; the pool value (4) must.
            pool = _pool(threshold=self.N - 1)
            should_run, reason = compression_core._should_consolidate(
                pool, 'agent', hist, _indices(self.N), effective_limit=100_000)
            assert should_run is True and 'count' in reason, (
                f'pool-settings N not honored: {should_run}, {reason!r}')
            assert f'>= {self.N - 1}' in reason, f'reason must carry the pool N: {reason!r}'

    def test_mock_pool_falls_back_to_module_constant(self):
        """A pool double without real settings keeps the module-constant fallback (MagicMock guard)."""
        hist = _history(self.N)
        with patch.object(compression_core, '_count_message_tokens', return_value=10):
            should_run, _ = compression_core._should_consolidate(
                MagicMock(), 'agent', hist, _indices(self.N), effective_limit=100_000)
        # 5 markers < module threshold: a MagicMock auto-attribute would have made ``>=`` truthy.
        assert should_run is False


class TestCountTriggerToggle:
    """ON (default) = consolidate on marker count; OFF = the count branch never fires.

    Non-vacuity: both arms use the SAME fixture (a pile at/above the count threshold, size
    trigger off), only ``compression_count_trigger_enabled`` differs. Drop the
    ``count_enabled and`` gate and the OFF arm flips to True and fails.
    """

    THRESHOLD = 3  # 4 markers is at/above it, so only the toggle can keep the gate closed
    MARKERS = 4

    def _gate(self, pool):
        hist = _history(self.MARKERS)
        # Tokens kept tiny so the (size-trigger-off) budget path can never fire either; the
        # count branch is the ONLY thing that could make should_run True on this fixture.
        with patch.object(compression_core, '_count_message_tokens', return_value=10):
            return compression_core._should_consolidate(
                pool, 'agent', hist, _indices(self.MARKERS), effective_limit=100_000)

    def test_on_default_fires_count_branch(self):
        pool = _pool(threshold=self.THRESHOLD, count_trigger_enabled=True, size_trigger_enabled=False)
        should_run, reason = self._gate(pool)
        assert should_run is True and 'count' in reason, (
            f'count branch did not fire with the toggle ON: {should_run}, {reason!r}')

    def test_off_never_fires_count_branch(self):
        """Same fixture, only the toggle OFF: the count branch must be silenced."""
        pool = _pool(threshold=self.THRESHOLD, count_trigger_enabled=False, size_trigger_enabled=False)
        should_run, reason = self._gate(pool)
        assert should_run is False, f'count branch fired with the toggle OFF: {reason!r}'
        assert reason == ''

    def test_bare_pool_defaults_count_branch_on(self):
        """A settings namespace that never sets the toggle still leaves the count branch ON."""
        pool = SimpleNamespace(settings=SimpleNamespace(compression_consolidation_threshold=self.THRESHOLD))
        should_run, reason = self._gate(pool)
        assert should_run is True and 'count' in reason, (
            f'bare pool should default the count branch ON: {should_run}, {reason!r}')
