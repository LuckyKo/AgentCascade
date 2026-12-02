"""Marker-stacking preservation + size-triggered L2 consolidation tests.

``slice_history_for_llm`` must preserve all un-subsumed, un-archived compression markers
(``[SYS][U0][COMP1..COMPn][tail]``) because L1 summaries are incremental, not cumulative.
To prevent a large marker pile from causing a compression avalanche on smaller context
windows, L2 consolidation triggers on EITHER marker count (>= threshold) OR marker-pile
token budget (> COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT% of effective_limit, with at
least 3 markers).
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agent_cascade.compression import core as compression_core  # noqa: E402
from agent_cascade.compression.helpers import (build_consolidation_marker_message,  # noqa: E402
                                                build_marker_message)
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message  # noqa: E402
from agent_cascade.pool.conversation import ConversationMixin  # noqa: E402
from agent_cascade.prompts.dna import COMPRESSION_MARKER  # noqa: E402
from agent_cascade.settings import (COMPRESSION_CONSOLIDATION_THRESHOLD,  # noqa: E402
                                    COMPRESSION_MARKER_PILE_MIN_TOKENS,
                                    COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT)


class SlicePool(ConversationMixin):
    """Minimal harness: slice_history_for_llm only needs _msg_field (+ spine helpers)."""

    @staticmethod
    def _msg_field(msg, field, default=''):
        return msg.get(field, default) if isinstance(msg, dict) else getattr(msg, field, default)

    def get_logger(self, name, agent_class):
        raise RuntimeError('unused')


def _marker(i, extra=''):
    """A compression-marker USER message with unique sentinel ``i``."""
    return build_marker_message(f'--- summary {i} {extra} ---', first_ts=1000.0 + i,
                                last_ts=1500.0 + i, n_messages=4)


def _tail():
    return [Message(role=USER, content='tail user'),
            Message(role=ASSISTANT, content='tail assistant')]


def _contents(msgs):
    return [(m.role, m.content) for m in msgs]


def _markers_in(msgs):
    return [m.content for m in msgs if isinstance(m.content, str)
            and m.content.startswith(COMPRESSION_MARKER)]


def _unculled_history(n_markers):
    """[SYS][U0][raw][M1][raw][M2]...[raw][Mn][tail] — markers separated by raw segments."""
    h = [Message(role=SYSTEM, content='sys prefix'), Message(role=USER, content='u0 first task')]
    for i in range(1, n_markers + 1):
        h.append(Message(role=ASSISTANT, content=f'raw before marker {i}'))
        h.append(_marker(i))
    h.extend(_tail())
    return h


def _stacked_history(n_markers):
    """[SYS][U0][M1][M2]...[Mn][tail] — consecutive markers."""
    h = [Message(role=SYSTEM, content='sys prefix'), Message(role=USER, content='u0 first task')]
    for i in range(1, n_markers + 1):
        h.append(_marker(i))
    h.extend(_tail())
    return h


def _pile_budget(effective_limit, min_tokens=None):
    """Marker-pile token budget: max(floor, pct%% of the effective limit). Mirrors
    ``_should_consolidate``'s budget so the fixtures cannot drift from production.

    ``min_tokens`` pins the floor; when omitted it falls back to the global
    ``COMPRESSION_MARKER_PILE_MIN_TOKENS`` (unchanged behaviour for callers that want the
    production default). Tests that exercise the *mechanism* pass a controlled floor so they
    stay meaningful even when the global default is retuned (e.g. the BUG_0464 65k stopgap).
    """
    if min_tokens is None:
        min_tokens = COMPRESSION_MARKER_PILE_MIN_TOKENS
    return max(
        min_tokens,
        int(effective_limit * COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT / 100),
    )


def _pool(size_trigger_enabled=False, pile_min_tokens=None):
    """SlicePool harness + a pool.settings namespace the gate live-reads (BUG_0464).

    The size branch is opt-in: size-trigger tests must pass ``_pool(True)``.
    ``pile_min_tokens`` pins the marker-pile token-budget floor on ``pool.settings`` so the
    gate's live-read picks it up; omit it (None) and the gate falls back to the module
    constant, exercising the no-pool-value path.
    """
    p = SlicePool()
    p.settings = SimpleNamespace(
        compression_size_trigger_enabled=size_trigger_enabled,
        compression_consolidation_threshold=COMPRESSION_CONSOLIDATION_THRESHOLD,
        compression_marker_pile_min_tokens=pile_min_tokens)
    return p


class TestNoSilentL1Loss:
    """All un-subsumed markers survive in slice_history_for_llm."""

    @pytest.mark.parametrize('n', [1, 2, 3, 5])
    def test_unculled_keeps_all_markers_and_drops_raw_gaps(self, n):
        out = SlicePool().slice_history_for_llm(_unculled_history(n))
        assert len(out) == 2 + n + 2
        assert _markers_in(out) == [_marker(i).content for i in range(1, n + 1)]

    @pytest.mark.parametrize('n', [1, 2, 3, 5])
    def test_stacked_keeps_all_markers(self, n):
        out = SlicePool().slice_history_for_llm(_stacked_history(n))
        assert len(out) == 2 + n + 2
        assert _markers_in(out) == [_marker(i).content for i in range(1, n + 1)]

    def test_zero_marker_history_unchanged(self):
        hist = [Message(role=SYSTEM, content='sys'), Message(role=USER, content='u0'),
                Message(role=ASSISTANT, content='reply')]
        assert _contents(SlicePool().slice_history_for_llm(hist)) == _contents(hist)


class TestSpineTocOffsetStable:
    """The transient spine ToC keeps a constant KV-cache-safe offset after [SYS][U0]."""

    @pytest.mark.parametrize('n', [1, 5])
    def test_toc_inserted_after_u0_before_first_marker(self, n):
        toc = 'SESSION SPINE (archived L2 segments):'
        out = SlicePool().slice_history_for_llm(_unculled_history(n), spine_toc=toc)
        assert _contents(out)[:3] == [(SYSTEM, 'sys prefix'), (USER, 'u0 first task'), (USER, toc)]
        assert out[3].content == _marker(1).content
        assert out[2 + n].content == _marker(n).content


class TestSizeTriggeredConsolidation:
    """_should_consolidate fires on marker-pile token budget even when count < threshold."""

    def test_fires_below_count_threshold_when_pile_exceeds_budget(self):
        assert COMPRESSION_CONSOLIDATION_THRESHOLD > 3
        hist = _stacked_history(3)
        marker_indices = [2, 3, 4]
        effective_limit = 50_000
        pile_budget = _pile_budget(effective_limit)
        # Simulate a marker pile strictly above pile_budget tokens
        with patch.object(compression_core, '_count_message_tokens', return_value=pile_budget + 500):
            should_run, reason = compression_core._should_consolidate(
                _pool(True), 'agent', hist, marker_indices, effective_limit=effective_limit)
        assert should_run is True
        assert 'pile' in reason

    def test_does_not_fire_below_three_markers_even_if_oversized(self):
        hist = _stacked_history(2)
        with patch.object(compression_core, '_count_message_tokens', return_value=999_999):
            should_run, _ = compression_core._should_consolidate(
                SlicePool(), 'agent', hist, [2, 3], effective_limit=20_000)
        assert should_run is False

    def test_disabled_when_budget_pct_zero(self):
        # Toggle ON so the size branch is entered and the PCT<=0 guard is actually
        # evaluated; a bare pool defaults the toggle OFF and would short-circuit
        # before PCT is read (making this test vacuous).
        hist = _stacked_history(3)
        with patch.object(compression_core, 'COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT', 0.0), \
             patch.object(compression_core, '_count_message_tokens', return_value=999_999):
            should_run, _ = compression_core._should_consolidate(
                _pool(True), 'agent', hist, [2, 3, 4], effective_limit=20_000)
        assert should_run is False

    def test_count_threshold_still_triggers_regardless_of_size(self):
        n = COMPRESSION_CONSOLIDATION_THRESHOLD
        hist = _stacked_history(n)
        indices = list(range(2, 2 + n))
        with patch.object(compression_core, '_count_message_tokens', return_value=10):
            should_run, reason = compression_core._should_consolidate(
                SlicePool(), 'agent', hist, indices, effective_limit=100_000)
        assert should_run is True
        assert 'count' in reason


class TestBigSessionBounded:
    """§6.4 avalanche bound: a long session's resident L1 pile stays within the size budget.

    Simulates many L1 compressions on a ~117k-token window. The load-bearing production
    function is ``_should_consolidate`` (count OR size), driven directly at each
    post-compression check with the pile floor pinned to ``PILE_MIN_TOKENS`` so the outcome
    depends only on the size-vs-count mechanism, not on the global
    ``COMPRESSION_MARKER_PILE_MIN_TOKENS`` default (which BUG_0464 retunes); on fire the
    pile is collapsed N->2 (modelled as one L2 roll-up + the newest marker, the documented
    shrink). The resident pile is exactly what, unbounded, raised the working-set floor toward
    the 96% force-threshold and produced the ~113-compression avalanche, so bounding it bounds
    the floor. The non-vacuity control (size trigger OFF) shows the pile ratchets up to the
    count threshold — i.e. the test fails if the size branch is removed.
    """

    WINDOW = 117_000           # mimics the observed avalanche session
    PER_MARKER_TOKENS = 2_500  # ~1-3k-token L1 summaries
    TURNS = 40
    # Pin the pile floor to 0 (supplied via the pool-settings live-read, not the module
    # constant) so budget = 10% of WINDOW = 11_700: the original intended size trigger. This
    # isolates the mechanism from the module-global default (65k), which would otherwise let
    # the count branch fire before size and defeat the point of the test — and it makes the
    # test exercise the gate's live-read (the floor flows from pool.settings).
    PILE_MIN_TOKENS = 0

    def _drive(self, size_trigger_enabled):
        """Run the simulated session; return (max_pile_tokens, max_resident_markers,
        consolidations)."""
        resident = []           # marker Messages currently in the working-set pile
        max_pile = 0
        max_resident = 0
        consolidations = 0
        pct = COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT if size_trigger_enabled else 0.0

        for _ in range(self.TURNS):
            resident.append(_marker(len(resident) + 1))
            max_resident = max(max_resident, len(resident))
            max_pile = max(max_pile, len(resident) * self.PER_MARKER_TOKENS)
            # Post-compression check history: [SYS][U0][markers][tail]
            hist = [Message(role=SYSTEM, content='sys'), Message(role=USER, content='u0')]
            hist.extend(resident)
            hist.extend(_tail())
            indices = list(range(2, 2 + len(resident)))
            with patch.object(compression_core, 'COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT', pct), \
                 patch.object(compression_core, '_count_message_tokens',
                              lambda msgs: len(msgs) * self.PER_MARKER_TOKENS):
                should_run, _reason = compression_core._should_consolidate(
                    _pool(size_trigger_enabled, pile_min_tokens=self.PILE_MIN_TOKENS),
                    'agent', hist, indices, effective_limit=self.WINDOW)
            if should_run:
                consolidations += 1
                # Modelled N->2 shrink: one L2 roll-up (covers the oldest windows) + newest.
                newest = resident[-1]
                l2 = build_consolidation_marker_message(
                    'roll-up', first_ts=1000.0, last_ts=1500.0)
                resident = [l2, newest]

        return max_pile, max_resident, consolidations

    def test_pile_stays_within_budget_and_below_count_threshold(self):
        budget = _pile_budget(self.WINDOW, min_tokens=self.PILE_MIN_TOKENS)
        max_pile, max_resident, consolidations = self._drive(size_trigger_enabled=True)
        # (a) Resident pile never drifts above budget by more than one marker's worth
        #     (we collapse the instant the check sees it exceed budget).
        assert max_pile <= budget + self.PER_MARKER_TOKENS, (
            f'resident pile {max_pile} exceeded budget {budget} by more than one marker')
        # (b) Size fired before the count threshold on this window, so the pile never
        #     accumulated to COMPRESSION_CONSOLIDATION_THRESHOLD markers.
        assert max_resident < COMPRESSION_CONSOLIDATION_THRESHOLD, (
            f'resident markers {max_resident} reached the count threshold; the size trigger '
            f'failed to bound the pile (budget={budget}, per-marker={self.PER_MARKER_TOKENS})')
        assert consolidations > 0, 'no consolidation fired despite a growing pile'

    def test_disabled_size_trigger_grows_pile_past_budget(self):
        """Non-vacuity control: without the size trigger the pile ratchets up to the count
        threshold, inflating well past the token budget — the pre-fix avalanche signature."""
        budget = _pile_budget(self.WINDOW, min_tokens=self.PILE_MIN_TOKENS)
        max_pile, max_resident, _ = self._drive(size_trigger_enabled=False)
        assert max_pile > budget, (
            f'pile only reached {max_pile} <= budget {budget} without the size trigger; '
            'the fixture does not reproduce the unbounded growth the trigger prevents')
        assert max_resident >= COMPRESSION_CONSOLIDATION_THRESHOLD, (
            f'pile stopped at {max_resident} markers without the size trigger')


class TestAbsentMarkerRepresentation:
    """§6.2 marker-preservation invariant (the marker-leaving invariant).

    ``slice_history_for_llm`` drops NO marker for un-subsumed, un-archived logs, so the set of
    absent markers is empty — nothing leaves the working set without representation. RED on the
    cull, GREEN after the revert.
    """

    def test_slice_drops_no_unarchived_marker(self):
        # (1) enforcement half: output markers are a superset of input markers for every
        #     constructed history, so nothing is dropped (the absent set is empty).
        for hist in (_stacked_history(4), _unculled_history(4),
                     _stacked_history(1), _unculled_history(1)):
            present = set(_markers_in(SlicePool().slice_history_for_llm(hist)))
            for content in _markers_in(hist):
                assert content in present, (
                    f'marker dropped without representation: {content[:40]!r}')
