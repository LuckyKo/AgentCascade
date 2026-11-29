"""Compression-avalanche — the LLM working set must carry only the LATEST marker.

``slice_history_for_llm`` derives the working set that (a) is summed as the numerator for
the context-usage trigger / min-usage guard, (b) backs the post-compression usage readout,
and (c) is the real prompt shipped to the LLM. When it kept every compression marker from a
consolidation cycle, those quantities were inflated by up to
``COMPRESSION_CONSOLIDATION_THRESHOLD - 1`` redundant summaries, triggering extra
compressions before consolidation could collapse them.

Fix: cull the working set to ``[SYS][U0][latest marker][tail]`` in BOTH branches (stacked
and un-culled). The newest summary is cumulative, so older ones are redundant; the spine ToC
already exposes even older archived content. These tests prove the bound (size independent
of marker count), no 0/1-marker regression, and the stable spine-ToC insertion offset. No LLM.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from agent_cascade.compression.helpers import build_marker_message  # noqa: E402
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message  # noqa: E402
from agent_cascade.pool.conversation import ConversationMixin  # noqa: E402
from agent_cascade.prompts.dna import COMPRESSION_MARKER  # noqa: E402


class SlicePool(ConversationMixin):
    """Minimal harness: slice_history_for_llm only needs _msg_field (+ spine helpers)."""

    @staticmethod
    def _msg_field(msg, field, default=''):
        return msg.get(field, default) if isinstance(msg, dict) else getattr(msg, field, default)

    def get_logger(self, name, agent_class):
        raise RuntimeError('unused')  # spine_toC path is driven directly via the spine_toc arg


def _marker(i):
    """A compression-marker USER message with content unique to ``i`` (so dedup never merges them)."""
    return build_marker_message(f'--- summary {i} ---', first_ts=1000.0 + i,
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
    """[SYS][U0][raw][M1][raw][M2]...[raw][Mn][tail] — markers separated by raw segments.

    The gaps force the un-culled cull branch. Latest marker is at the end of the marker run.
    """
    h = [Message(role=SYSTEM, content='sys prefix'), Message(role=USER, content='u0 first task')]
    for i in range(1, n_markers + 1):
        h.append(Message(role=ASSISTANT, content=f'raw before marker {i}'))
        h.append(_marker(i))
    h.extend(_tail())
    return h


def _stacked_history(n_markers):
    """[SYS][U0][M1][M2]...[Mn][tail] — consecutive markers, forces the stacked branch."""
    h = [Message(role=SYSTEM, content='sys prefix'), Message(role=USER, content='u0 first task')]
    for i in range(1, n_markers + 1):
        h.append(_marker(i))
    h.extend(_tail())
    return h


class TestWorkingSetIsBoundedByLatestMarker:
    """The working set must not grow with the number of in-memory markers."""

    @pytest.mark.parametrize('n', [1, 2, 3, 5])
    def test_unculled_size_independent_of_marker_count(self, n):
        out = SlicePool().slice_history_for_llm(_unculled_history(n))
        # [SYS][U0][latest marker][tail x2] == 5, regardless of N. With the pre-fix
        # keep-all behaviour this grew to 1+1+N+2, so N=5 would fail here.
        assert len(out) == 5, f'N={n} working-set size grew with marker count: {len(out)}'
        assert _markers_in(out) == [_marker(n).content], \
            f'N={n} working set kept more than the latest marker: {_markers_in(out)!r}'

    @pytest.mark.parametrize('n', [1, 2, 3, 5])
    def test_stacked_size_independent_of_marker_count(self, n):
        out = SlicePool().slice_history_for_llm(_stacked_history(n))
        assert len(out) == 5, f'N={n} working-set size grew with marker count: {len(out)}'
        assert _markers_in(out) == [_marker(n).content], \
            f'N={n} working set kept more than the latest marker: {_markers_in(out)!r}'

    def test_unculled_exact_shape(self):
        # The N=5 un-culled working set is exactly [SYS][U0][M5][tail].
        out = SlicePool().slice_history_for_llm(_unculled_history(5))
        want = [(SYSTEM, 'sys prefix'), (USER, 'u0 first task'),
                (USER, _marker(5).content)] + _contents(_tail())
        assert _contents(out) == want

    def test_stacked_exact_shape(self):
        out = SlicePool().slice_history_for_llm(_stacked_history(5))
        want = [(SYSTEM, 'sys prefix'), (USER, 'u0 first task'),
                (USER, _marker(5).content)] + _contents(_tail())
        assert _contents(out) == want


class TestNoRegressionFewMarkers:
    """Sessions with no or one compression must be byte-identical to the pre-fix slice."""

    def test_zero_marker_history_unchanged(self):
        hist = [Message(role=SYSTEM, content='sys'), Message(role=USER, content='u0'),
                Message(role=ASSISTANT, content='reply')]
        assert _contents(SlicePool().slice_history_for_llm(hist)) == _contents(hist)

    def test_one_marker_stacked_unchanged(self):
        # [SYS][U0][M1][tail] is its own latest marker — returned as-is.
        hist = _stacked_history(1)
        assert _contents(SlicePool().slice_history_for_llm(hist)) == _contents(hist)

    def test_one_marker_unculled_drops_raw_before_marker(self):
        # A single marker with a raw gap before it: [SYS][U0][raw][M1][tail] -> [SYS][U0][M1][tail].
        hist = _unculled_history(1)
        want = [(SYSTEM, 'sys prefix'), (USER, 'u0 first task'),
                (USER, _marker(1).content)] + _contents(_tail())
        assert _contents(SlicePool().slice_history_for_llm(hist)) == want


class TestSpineTocOffsetStable:
    """The transient spine ToC keeps a constant KV-cache-safe offset after [SYS][U0]."""

    @pytest.mark.parametrize('n', [1, 5])
    def test_toc_inserted_after_u0_before_marker(self, n):
        toc = 'SESSION SPINE (archived L2 segments):'
        out = SlicePool().slice_history_for_llm(_unculled_history(n), spine_toc=toc)
        # ToC sits immediately after [SYS][U0] and just before the (latest) marker; the offset
        # is identical for any marker count, so the stable prompt prefix is not re-invalidated.
        assert _contents(out)[:3] == [(SYSTEM, 'sys prefix'), (USER, 'u0 first task'), (USER, toc)]
        assert out[3].content.startswith(COMPRESSION_MARKER)
        assert out[3].content == _marker(n).content
