"""BUG_0549 — a same-turn context banner must not survive a compression that made it moot.

Residual of BUG_0540. BUG_0540 purges banners queued in an EARLIER turn; a banner queued
in the SAME turn as the compression is kept because it is the pre-compression notice
required by BUG_0498. The gap: that kept banner is drained AFTER the compression, so it
still cites the pre-compression percentage. Live sequence (AC 0.52.3): banners fired at
90.7/91.7/93.7/96.1% across consecutive turns, then a forced compression dropped context
to 52.7% — and the same-turn 96.1% banner was surfaced next, contradicting the 52.7%
readout.

Fix (option 1 in the bug): ``_finalize_compression`` measures the post-compression readout
and passes it to ``_purge_stale_compression_warnings``. A same-turn banner is kept only
while the context is still genuinely above the warning threshold; once the compression
dropped usage at/below it, the banner is dropped too.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent_cascade.compression.handler import CompressionHandler
from agent_cascade.engine.compression_exec import CONTEXT_WINDOW_WARNING_PREFIX
from agent_cascade.execution_engine import ExecutionEngine

SAME_TURN_WARNING = (
    f'{CONTEXT_WINDOW_WARNING_PREFIX} 96.1% capacity (112488/117000 tokens). '
    f'Consider saving your progress notes before forced compression kicks in.]'
)
OTHER_WARNING = '[MEMORY HINT] Suggested skill: something'


class _Settings:
    """Production-shaped thresholds; the warning threshold is what gates the purge."""

    compression_force_threshold = 96.0
    compression_warning_threshold = 90.0
    compression_proactive_threshold = 95.0
    compression_context_reserve_tokens = 10_000
    compression_max_attempts = 100
    compression_force_cooldown = 0.0


def _make_handler():
    """Real engine + real handler over a mocked pool writing the real instance queue."""
    instance = SimpleNamespace(
        instance_name='Maine',
        agent_class='Orchestrator',
        _compression_lock=threading.RLock(),
        _tool_warnings=[SAME_TURN_WARNING],
        _current_turn=12,
        # Banner queued THIS turn — the BUG_0498 pre-compression notice.
        _last_compression_warning_turn=12,
    )
    pool = MagicMock()
    pool.settings = _Settings()
    pool.get_instance.side_effect = lambda name: instance
    engine = ExecutionEngine(pool)
    handler = CompressionHandler(pool)
    handler.set_engine(engine)
    return handler, engine, instance


def _finalize(handler, instance, tokens_after, max_tokens, label='forced'):
    """Run the shared success hook with only the token readout stubbed."""
    with patch.object(handler, '_measure_and_format',
                      return_value=('[COMPRESSION] forced compression complete.',
                                    tokens_after, max_tokens)):
        return handler._finalize_compression(instance, None, [], label)


def test_same_turn_banner_dropped_when_compression_drops_below_threshold():
    """RED before the fix: 96.1% banner survives a compression whose readout is 52.7%."""
    handler, engine, inst = _make_handler()
    assert inst._tool_warnings == [SAME_TURN_WARNING]  # precondition

    _finalize(handler, inst, tokens_after=61_638, max_tokens=117_000)  # ~52.7%

    drained = handler._drain_tool_warnings(inst, 'continue')
    assert CONTEXT_WINDOW_WARNING_PREFIX not in drained, (
        f'stale same-turn banner leaked after compression: {drained!r}')
    assert inst._tool_warnings == []


def test_same_turn_banner_kept_while_still_above_threshold():
    """BUG_0498 preserved: a pre-compression notice stays when context is still high."""
    handler, engine, inst = _make_handler()

    _finalize(handler, inst, tokens_after=95_000, max_tokens=100_000)  # 95% > 90%

    assert SAME_TURN_WARNING in inst._tool_warnings


def test_at_threshold_counts_as_moot_and_drops_the_banner():
    """Exactly at the warning threshold is no longer 'above' it — the banner is moot."""
    handler, engine, inst = _make_handler()

    _finalize(handler, inst, tokens_after=90_000, max_tokens=100_000)  # == 90%

    assert inst._tool_warnings == []


def test_unknown_post_compression_usage_keeps_the_banner():
    """Fail-safe: without a denominator we cannot prove the banner stale — keep it."""
    handler, engine, inst = _make_handler()

    _finalize(handler, inst, tokens_after=0, max_tokens=0)

    assert SAME_TURN_WARNING in inst._tool_warnings


def test_dropping_the_banner_leaves_unrelated_warnings_untouched():
    handler, engine, inst = _make_handler()
    inst._tool_warnings = [SAME_TURN_WARNING, OTHER_WARNING]

    _finalize(handler, inst, tokens_after=40_000, max_tokens=100_000)

    assert inst._tool_warnings == [OTHER_WARNING]


def test_earlier_turn_banner_is_purged_regardless_of_post_usage():
    """BUG_0540 behavior unchanged: an earlier-turn banner is always stale."""
    handler, engine, inst = _make_handler()
    inst._last_compression_warning_turn = 11  # queued last turn
    inst._tool_warnings = [SAME_TURN_WARNING, OTHER_WARNING]

    _finalize(handler, inst, tokens_after=98_000, max_tokens=100_000)  # still high

    assert inst._tool_warnings == [OTHER_WARNING]


def test_finalize_returns_feedback_text_from_the_measurement():
    """The tuple refactor must not change the returned notification string."""
    handler, engine, inst = _make_handler()

    text = _finalize(handler, inst, tokens_after=61_638, max_tokens=117_000)

    assert text == '[COMPRESSION] forced compression complete.'
