"""BUG_0605 — the context-window warning must dedup once per escalation BAND, not once per turn.

The 90%-threshold banner (``_inject_compression_warning`` → ``_tool_warnings`` → the fenced
``<system-notification>`` drain) used to re-fire on every turn the context stayed over the
threshold, because each banner cites a fresh percentage so the exact-string queue dedup never
collapses them. The fix (producer-local, no queue-contract change) gates the warning by an
escalation band — ``int(usage_pct // 10) * 10`` (90, 100, …): within one band the banner fires
at most once across turns/cycles; crossing to a HIGHER band re-fires to preserve escalation
urgency. The first banner shown to an instance carries the full advisory clause; later ones are
terse. Both forms keep ``CONTEXT_WINDOW_WARNING_PREFIX`` so the stale-banner purge/replace filters
keep matching, and the block is only ever drained to a tool-result / SYSTEM note, never USER.

These drive the real ``_inject_compression_warning`` producer and surface it through the real
end-of-run SYSTEM-note drain, so the assertions measure actual cross-cycle behavior — not a
patched helper.
"""

import threading

from types import SimpleNamespace

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.compression.handler import CompressionHandler
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.engine.compression_exec import CONTEXT_WINDOW_WARNING_PREFIX
from agent_cascade.llm.schema import SYSTEM, USER


def _inst():
    """Minimal instance carrying exactly the state the producer + SYSTEM-note drain touch.

    The two new dedup fields are seeded explicitly (mirrors a fresh real AgentInstance); the
    production code also reads them via ``getattr(..., default)`` so a fixture that omits them
    would not crash, but this keeps the shape honest."""
    return SimpleNamespace(
        instance_name='ctx0605',
        conversation=[],
        _tool_warnings=[],
        _compression_lock=threading.RLock(),
        _cached_messages=[],
        _cached_llm_messages=[],
        _current_turn=0,
        _last_compression_warning_turn=-1,
        _last_compression_warning_bucket=None,
        _context_warning_full_shown=False,
    )


def _engine_and_inst():
    """Bare engine with only ``.pool`` bound; ``_inject_compression_warning`` uses nothing else.

    ``pool.get_instance`` hands back the SAME instance so the real ``_queue_tool_warning`` path
    appends to ``inst._tool_warnings`` — the queue we then drain via ``CompressionHandler``.
    """
    inst = _inst()
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.pool = SimpleNamespace(get_instance=lambda name: inst)
    return engine, inst


def _inject_and_surface(engine, inst, pct, turn):
    """Inject a context warning at ``turn``/``pct``, then surface it via the end-of-run
    SYSTEM-note drain. Returns the surfaced ``Message`` (or ``None`` if the warning was
    suppressed by the band gate and nothing reached the queue)."""
    inst._current_turn = turn
    engine._inject_compression_warning(inst, pct, int(pct * 1000), 120000)
    handler = CompressionHandler.__new__(CompressionHandler)
    handler.pool = engine.pool
    if not handler._drain_tool_warnings_into_system_note(inst):
        return None
    return inst.conversation[-1]


class TestContextWarningBucketDedup:
    """Once-per-band (not once-per-turn) suppression of the context-window banner."""

    def test_same_band_surfaces_once_across_ten_turns(self):
        """Ten over-threshold turns inside one band must surface the banner exactly once.

        Fails pre-fix: each turn re-queued a differently-numbered banner → 10 surfaces."""
        engine, inst = _engine_and_inst()
        surfaced = []
        for turn in range(1, 11):
            msg = _inject_and_surface(engine, inst, 92.0 + turn * 0.05, turn)
            if msg is not None:
                surfaced.append(msg)

        assert len(surfaced) == 1, (
            f'ten same-band turns must surface the context banner exactly once, got {len(surfaced)}: '
            f'{[m.content for m in surfaced]!r}')
        assert 'Consider saving' in surfaced[0].content, (
            'the FIRST banner shown to the instance must carry the full advisory clause')
        assert surfaced[0].role == SYSTEM

    def test_band_change_fires_a_new_banner(self):
        """Crossing to a higher escalation band (90 → 100) re-fires, and the re-fire is terse."""
        engine, inst = _engine_and_inst()
        first = _inject_and_surface(engine, inst, 92.0, 1)    # band 90 — first, full text
        escalation = _inject_and_surface(engine, inst, 101.0, 2)  # band 100 — new banner, terse

        assert first is not None and escalation is not None, (
            'a band change must surface a new banner alongside the first')
        assert 'Consider saving' in first.content, 'first banner (per instance) is the full form'
        assert 'Consider saving' not in escalation.content, (
            'later banners (terse) must not repeat the advisory clause')
        assert first.content != escalation.content

    def test_every_surfaced_banner_keeps_the_prefix(self):
        """Every drained banner must still begin with CONTEXT_WINDOW_WARNING_PREFIX so the
        stale-banner purge/replace filters keep matching (purge-safety guard)."""
        engine, inst = _engine_and_inst()
        # Distinct bands so each reading surfaces (a same-band reading is intentionally suppressed).
        for turn, pct in [(1, 92.0), (2, 101.0), (3, 112.0), (4, 125.0)]:
            msg = _inject_and_surface(engine, inst, pct, turn)
            assert msg is not None, f'band change at pct={pct} must surface a banner'
            lines = msg.content.splitlines()
            # Fenced note: open tag / banner / close tag — banner is the inner first line.
            banner = lines[1]
            assert banner.startswith(CONTEXT_WINDOW_WARNING_PREFIX), (
                f'surfaced banner must keep the {CONTEXT_WINDOW_WARNING_PREFIX!r} prefix '
                f'for purge matching, got {banner!r}')

    def test_no_surfaced_note_is_user_role(self):
        """BUG_0604 invariant: the system-notification channel must never surface a USER message."""
        engine, inst = _engine_and_inst()
        for turn, pct in [(1, 92.0), (2, 101.0), (3, 112.0)]:
            _inject_and_surface(engine, inst, pct, turn)

        assert inst.conversation, 'at least one SYSTEM note must have surfaced'
        for msg in inst.conversation:
            assert msg.role != USER, 'a system notification must never land as a USER message'
            assert msg.role == SYSTEM, 'the BUG_0604 surface is SYSTEM-role only'


class TestDeclaredSlotsFields:
    """The two new dedup fields must be DECLARED slots on the @dataclass(slots=True) AgentInstance;
    writing an undeclared attribute on a slots instance raises AttributeError."""

    def test_new_dedup_fields_are_declared_slots(self):
        inst = AgentInstance.__new__(AgentInstance)
        # These writes must succeed (declared slots); an undeclared attr would raise AttributeError.
        inst._last_compression_warning_bucket = 90
        inst._context_warning_full_shown = True
        assert inst._last_compression_warning_bucket == 90
        assert inst._context_warning_full_shown is True
