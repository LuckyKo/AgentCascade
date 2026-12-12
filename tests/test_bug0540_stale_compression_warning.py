"""BUG_0540 — a queued context-limit banner must not survive the compression it predates.

Live sequence (orchestrator_Maine, 2026-12-11 10:24–10:25): the async-drain proactive check
queued a 94.1% banner (110097/117000 tokens) at turn N. On turn N+1 the user's ``/compress``
cut context to 48.7% (56931/117000). On turn N+2 the next inbound user message was drained
WITH the stale 94.1% banner — a percentage contradicting the just-reported 48.7%.

The banner rides ``instance._tool_warnings`` and is drained into the next tool result or
injected USER message. ``_finalize_compression`` (shared by the forced, tool and ``/compress``
success paths) drops a banner queued in an EARLIER turn — its cited count is pre-compression.
A banner queued in the SAME turn as the compression is kept: that is the pre-compression
notice required before forced compression (BUG_0498).
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent_cascade.compression.handler import CompressionHandler
from agent_cascade.engine.compression_exec import CONTEXT_WINDOW_WARNING_PREFIX
from agent_cascade.execution_engine import ExecutionEngine

STALE_WARNING = (
    f'{CONTEXT_WINDOW_WARNING_PREFIX} 94.1% capacity (110097/117000 tokens). '
    f'Consider saving your progress notes before forced compression kicks in.]'
)


class _Settings:
    """Production-shaped thresholds: 94.1% warns but does not trigger compression."""

    compression_force_threshold = 96.0
    compression_warning_threshold = 90.0
    compression_proactive_threshold = 95.0
    compression_context_reserve_tokens = 10_000
    compression_max_attempts = 100
    compression_force_cooldown = 0.0


def _make_handler():
    """Real engine + real handler over a mocked pool.

    ``pool.get_instance`` returns the same instance so the real ``_queue_tool_warning`` path
    writes ``instance._tool_warnings`` — the observable the next drain consumes.
    """
    instance = SimpleNamespace(
        instance_name='Maine',
        agent_class='Orchestrator',
        _compression_lock=threading.RLock(),
        _tool_warnings=[],
        _current_turn=0,
        _last_compression_warning_turn=-1,
    )
    pool = MagicMock()
    pool.settings = _Settings()
    pool.get_instance.side_effect = lambda name: instance
    engine = ExecutionEngine(pool)
    handler = CompressionHandler(pool)
    handler.set_engine(engine)
    return handler, engine, instance


def _finalize(handler, instance, label, tokens_after=0, max_tokens=0):
    """Run the shared post-compression success hook with the token readout stubbed out.

    The readout text is irrelevant here; the hook's ordering (measurement → purge) is what
    matters and the real purge must run. ``tokens_after``/``max_tokens`` model the
    post-compression readout used to re-evaluate a same-turn banner (BUG_0549).
    """
    with patch.object(handler, '_measure_and_format',
                      return_value=('[COMPRESSION] done.', tokens_after, max_tokens)):
        return handler._finalize_compression(instance, None, [], label)


def test_stale_banner_from_earlier_turn_is_not_delivered_after_compression():
    handler, engine, inst = _make_handler()

    # Turn N: the async-drain proactive check queues the 94.1% banner.
    inst._current_turn = 7
    with patch.object(engine, '_get_max_tokens', return_value=117000), \
         patch.object(engine, '_measure_usage', return_value=(110097, 117000, 94.1)):
        engine._proactive_compression_check(inst, [], [], None, check_label='async-drain')
    assert any(w.startswith(CONTEXT_WINDOW_WARNING_PREFIX) for w in inst._tool_warnings), (
        'precondition: the 94.1% banner must be queued at turn N')

    # Turn N+1: /compress succeeds and the shared finalizer runs.
    inst._current_turn = 8
    _finalize(handler, inst, 'manual')

    # Turn N+2: the next inbound message is drained — it must not carry the stale banner.
    drained = handler._drain_tool_warnings(inst, 'do 536 next')
    assert CONTEXT_WINDOW_WARNING_PREFIX not in drained, (
        f'stale pre-compression banner leaked into the next user message: {drained!r}')
    assert inst._tool_warnings == []


def test_same_turn_banner_before_forced_compression_is_kept():
    """BUG_0498 guard: warn-then-compress in one turn must still deliver the banner while
    the post-compression context is still above the warning threshold (BUG_0549 only drops
    the far-below-threshold case)."""
    handler, engine, inst = _make_handler()
    inst._current_turn = 9
    inst._last_compression_warning_turn = 9
    inst._tool_warnings = [STALE_WARNING]

    # 95% post-compression is still above the 90% warning threshold → banner stays truthful.
    _finalize(handler, inst, 'forced', tokens_after=95_000, max_tokens=100_000)
    assert STALE_WARNING in inst._tool_warnings, (
        'a banner queued in the same turn as the compression is the pre-compression notice '
        'and must survive the finalizer while the context is still above the threshold')


def test_control_unrelated_warnings_are_never_purged():
    handler, engine, inst = _make_handler()
    other = '[MEMORY HINT] Suggested skill: something'
    inst._current_turn = 4
    inst._last_compression_warning_turn = 3
    inst._tool_warnings = [STALE_WARNING, other]

    _finalize(handler, inst, 'manual')
    assert inst._tool_warnings == [other], (
        'only context-limit banners are purged; unrelated tool warnings pass through')
