"""BUG_0498 — the context-limit warning must appear before forced compression.

Two gaps let the ``[SYSTEM WARNING: Context window at X% ...]`` banner go missing:

1. Force path short-circuits the warning (``_check_and_trigger_compression``): a single
   tool result that jumps context past BOTH the warning (90%) and force (96%) thresholds
   returned via ``_force_compression`` before the warning check could run — so the user saw
   ``--- CONTEXT COMPRESSED ---`` with no preceding warning.

2. The proactive check (``_proactive_compression_check``, run after every tool-result
   append) only triggered compression at the proactive threshold (95%) and never injected
   the 90% warning — so a result pushing context to 91% got no warning until the next
   pre-LLM check, by which time the agent had already continued.

These tests assert the OBSERVABLE effect (the banner landing in ``instance._tool_warnings``,
the shared system-notification queue) by letting the real ``_inject_compression_warning`` /
``_queue_tool_warning`` pair run — a patched helper would only prove call order, not delivery.

Deterministic token stub: each message counts as TOKENS_PER_MSG, and the effective limit is
MAX_TOKENS - RESERVE, so one message == exactly 1% usage and the threshold math is exact.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent_cascade.llm.schema import USER, Message

TOKENS_PER_MSG = 900
MAX_TOKENS = 100_000
RESERVE = 10_000
EFFECTIVE = MAX_TOKENS - RESERVE  # 90_000 → 900 tokens == exactly 1% usage

FORCE_THRESHOLD = 96.0
WARNING_THRESHOLD = 90.0
PROACTIVE_THRESHOLD = 95.0

WARNING_PREFIX = '[SYSTEM WARNING: Context window at'


def _make_engine():
    """Real ExecutionEngine over a mocked pool/instance with production thresholds.

    ``pool.get_instance`` hands back the SAME instance so the real ``_queue_tool_warning``
    path appends to ``instance._tool_warnings`` (a real list) — that list is the observable
    we assert on, exactly what rides into the next tool result as a SYSTEM NOTIFICATIONS block.
    """
    from agent_cascade.execution_engine import ExecutionEngine

    instance = SimpleNamespace(
        instance_name='test-agent',
        agent_class='Coder',
        _compression_lock=threading.RLock(),
        _tool_warnings=[],
        # Turn state: run_loop sets _current_turn once per turn; the warning dedup gate reads it.
        _current_turn=0,
        _last_compression_warning_turn=-1,
        # First-turn cache state → the guard takes the full-recount path (_measure_usage).
        _last_actual_token_count=0,
        _allocated_max_input_tokens=0,
        _last_token_count_conversation_length=-1,
        _cached_token_count=0,
        _force_compress_count=0,
        _last_force_compress_time=0.0,
    )

    pool = MagicMock()
    pool.get_instance.side_effect = lambda name: instance

    class Settings:
        compression_force_threshold = FORCE_THRESHOLD
        compression_warning_threshold = WARNING_THRESHOLD
        compression_proactive_threshold = PROACTIVE_THRESHOLD
        compression_context_reserve_tokens = RESERVE
        compression_max_attempts = 100
        compression_force_cooldown = 0.0
        compression_warning_band_dedup = True  # BUG_0605: once-per-band limiter ON so the dedup tests exercise the band path
        compression_warning_band_size = 10

    pool.settings = Settings()
    engine = ExecutionEngine(pool)

    # Patch only token measurement / limit resolution — the threshold decision and the real
    # warning-queueing path stay intact so the assertion measures actual delivery. These are
    # set on the INSTANCE via patch.multiple, so they are NOT bound: signatures match the
    # call sites (self is already excluded), e.g. self._count_history_tokens(llm, inst, functions=...).
    patcher = {
        '_count_history_tokens': lambda msgs, instance=None, functions=None: len(msgs) * TOKENS_PER_MSG,
        '_get_max_tokens': lambda instance: MAX_TOKENS,
        '_get_active_functions_for_counting': lambda instance: [],
    }
    return engine, pool, instance, patcher


def _msgs_at(pct):
    """Messages that put usage at exactly ``pct``% (1% per message given the fixtures)."""
    return [Message(role=USER, content=f'm{i}') for i in range(int(round(pct)))]


def _has_warning(instance, pct):
    """True iff a SYSTEM WARNING banner for ~``pct``% is in the instance's tool-warning queue."""
    for w in instance._tool_warnings:
        if WARNING_PREFIX in w and f"{pct:.1f}%" in w:
            return True
    return False


class TestProactiveCheckInjectsWarning:
    """Gap 2: _proactive_compression_check must inject the warning, not just force at 95%."""

    def test_crossing_warning_threshold_injects_banner(self):
        """A tool result pushing context to 94% (over 90% warning, under 95% proactive) must
        queue the warning after the append. Pre-fix, the proactive path injected nothing."""
        engine, pool, instance, patcher = _make_engine()

        with patch.multiple(engine, **patcher), \
             patch.object(engine, '_force_compression') as force:
            engine._proactive_compression_check(
                instance, _msgs_at(94), _msgs_at(94), None, check_label='post-tool')

        assert _has_warning(instance, 94), (
            'Context at 94% (above the 90% warning threshold) must queue the warning banner '
            'on the proactive (post-tool) check, not wait for the next pre-LLM check')
        # 94% is below the 95% proactive threshold → no compression should fire here.
        force.assert_not_called()

    def test_below_warning_threshold_injects_nothing(self):
        """Control twin: context at 85% (below the 90% warning threshold) must NOT inject a
        warning. Brackets the guard so the above test isn't passing for an unrelated reason."""
        engine, pool, instance, patcher = _make_engine()

        with patch.multiple(engine, **patcher), \
             patch.object(engine, '_force_compression') as force:
            engine._proactive_compression_check(
                instance, _msgs_at(85), _msgs_at(85), None, check_label='post-tool')

        assert instance._tool_warnings == [], (
            'Context below the 90% warning threshold must not queue any warning banner')
        force.assert_not_called()


class TestForcePathInjectsWarningBeforeCompression:
    """Gap 1: when force fires at >96%, the warning must be queued first, in the same pass."""

    def test_warning_present_before_force_fires_on_threshold_jump(self):
        """A single result jumping context to 97% crosses BOTH the warning (90%) and force
        (96%) thresholds. The warning must be in the queue BEFORE _force_compression runs —
        snapshot the queue at call time to prove ordering, not just presence. Pre-fix the
        warning check was skipped entirely on the force path."""
        engine, pool, instance, patcher = _make_engine()

        # Snapshot the tool-warning queue the instant _force_compression is invoked.
        warnings_at_force_call = []

        def _record_and_skip(*args, **kwargs):
            warnings_at_force_call.append(list(instance._tool_warnings))
            return True  # mimic "compression triggered, skip LLM" without running compression

        with patch.multiple(engine, **patcher), \
             patch.object(engine, '_force_compression', side_effect=_record_and_skip) as force:
            triggered = engine._check_and_trigger_compression(
                instance, _msgs_at(97), _msgs_at(97), None)

        assert triggered is True, '97% > force threshold must trigger compression'
        force.assert_called_once()
        # The decisive assertion: the warning banner was already queued at the moment force
        # was entered — i.e. injected before, not skipped as in the pre-fix force path.
        assert warnings_at_force_call, '_force_compression should have been entered'
        assert any(WARNING_PREFIX in w for w in warnings_at_force_call[-1]), (
            'The warning banner must be queued BEFORE force compression fires when a single '
            'result jumps context past both the 90% and 96% thresholds')


def _warning_count(instance):
    """Number of SYSTEM WARNING context-window banners currently in the tool-warning queue."""
    return sum(1 for w in instance._tool_warnings if WARNING_PREFIX in w)


class TestWarningDedupPerTurn:
    """BUG_0522: at most one context-window warning per turn.

    The proactive (post-tool) check and the pre-LLM guard each inject a banner, each measuring
    a slightly different token count, so the exact-string dedup in ``_queue_tool_warning`` does
    not collapse them — the live double-insert was ``95.0%`` followed by ``95.1%``. These tests
    reproduce that with two near-identical-but-unequal banner values in one turn.
    """

    def test_two_checks_same_turn_inject_only_one_warning(self):
        """Proactive check at 94% then the pre-LLM guard at 95% (same turn): the second must be
        suppressed. The two banner strings differ (94.0% vs 95.0%), so the queue's exact-string
        dedup alone would let both through — this is the reported bug."""
        engine, pool, instance, patcher = _make_engine()

        with patch.multiple(engine, **patcher), \
             patch.object(engine, '_force_compression') as force:
            engine._proactive_compression_check(
                instance, _msgs_at(94), _msgs_at(94), None, check_label='post-tool')
            # Both checks are below force (96) and proactive (95) triggers except 95 == proactive;
            # keep it at 95 for the guard so it only does the warning injection path (line 190).
            engine._check_and_trigger_compression(
                instance, _msgs_at(95), _msgs_at(95), None)

        assert _warning_count(instance) == 1, (
            f'Exactly one context-window warning must be queued per turn, got '
            f'{instance._tool_warnings!r}')
        # The first-injected banner wins (the proactive one at 94%); the guard's 95% is suppressed.
        assert _has_warning(instance, 94), (
            'The first warning of the turn must be retained; the duplicate is dropped, not '
            'the original')

    def test_warning_reinjects_on_band_change_not_within_band(self):
        """BUG_0605: the dedup gate is escalation-band-scoped, not turn-scoped. A still-over-
        threshold reading in the SAME band must NOT re-inject on a new turn; crossing to a HIGHER
        band must re-inject, replacing the prior banner so only the latest survives (no pile-up)."""
        engine, pool, instance, patcher = _make_engine()

        # Turn 0: 94% -> band 90. First banner shown to the instance: full advisory text, queued.
        instance._current_turn = 0
        engine._inject_compression_warning(instance, 94.0, 94000, 100000)
        assert _warning_count(instance) == 1
        assert _has_warning(instance, 94)

        # New turn, SAME band (95% still floors to 90): suppressed by the once-per-band gate.
        # (The per-turn gate alone would have let this through, since the turn advanced.)
        instance._current_turn += 1
        engine._inject_compression_warning(instance, 95.0, 95000, 100000)
        assert _warning_count(instance) == 1, (
            'A same-band reading on a new turn must NOT re-inject the banner (once per band)')
        assert _has_warning(instance, 94), (
            'The original banner must survive; the same-band duplicate is dropped, not replaced')

        # Band change (101% -> band 100): re-injects, replacing the prior banner (no pile-up).
        instance._current_turn += 1
        engine._inject_compression_warning(instance, 101.0, 101000, 100000)
        assert _warning_count(instance) == 1, (
            'Crossing to a higher band re-injects, replacing the prior banner (no cross-band pile-up)')
        assert _has_warning(instance, 101), (
            'The escalation banner for the new band must be the one that survives')
