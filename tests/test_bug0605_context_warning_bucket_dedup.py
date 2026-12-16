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


def _engine_and_inst(band_dedup=True, band_size=1):
    """Bare engine with only ``.pool`` bound; ``_inject_compression_warning`` uses nothing else.

    ``pool.get_instance`` hands back the SAME instance so the real ``_queue_tool_warning`` path
    appends to ``inst._tool_warnings`` — the queue we then drain via ``CompressionHandler``.
    ``pool.settings`` carries the band-dedup knobs the gate live-reads; the defaults mirror the
    production defaults (dedup ON, band width 1), and tests that need a different knob value
    override it explicitly.
    """
    inst = _inst()
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.pool = SimpleNamespace(
        get_instance=lambda name: inst,
        settings=SimpleNamespace(
            compression_warning_band_dedup=band_dedup,
            compression_warning_band_size=band_size,
        ),
    )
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


class TestBandDedupKnob:
    """The band-dedup limiter is gated by pool.settings.compression_warning_band_dedup, with the
    band width read from pool.settings.compression_warning_band_size. Both are live reads."""

    def test_knob_off_surfaces_every_turn(self):
        """Knob OFF (explicitly set): a long stretch pinned in one band re-fires the banner every
        turn — the pre-BUG_0605 'keep popping' behavior. The production default is now ON, so this
        must disable the limiter explicitly to exercise the off path."""
        engine, inst = _engine_and_inst(band_dedup=False)
        surfaced = []
        for turn in range(1, 11):
            msg = _inject_and_surface(engine, inst, 92.0 + turn * 0.05, turn)  # all inside band 90
            if msg is not None:
                surfaced.append(msg)
        assert len(surfaced) == 10, (
            f'band dedup OFF must surface the banner every turn, got {len(surfaced)}')
        assert 'Consider saving' in surfaced[0].content, 'first banner shown is the full advisory form'
        assert all('Consider saving' not in m.content for m in surfaced[1:]), (
            'later banners are terse even with the limiter off')

    def test_band_size_controls_the_dedup_band(self):
        """Band width is honored: two readings in one 10%-band collapse to one banner, but the same
        pair straddles two 4%-bands and must re-fire — proving compression_warning_band_size is live-read."""
        # band_size 10: 101 (band 100) and 109 (band 100) are one band -> one banner.
        engine, inst = _engine_and_inst(band_dedup=True, band_size=10)
        narrow = sum(1 for t, p in [(1, 101.0), (2, 109.0)]
                     if _inject_and_surface(engine, inst, p, t) is not None)
        assert narrow == 1, f'size=10 bands 100/100 must dedup to one banner, got {narrow}'

        # band_size 4: 101 (band 100) and 109 (band 108) are different bands -> two banners.
        engine, inst = _engine_and_inst(band_dedup=True, band_size=4)
        wide = sum(1 for t, p in [(1, 101.0), (2, 109.0)]
                   if _inject_and_surface(engine, inst, p, t) is not None)
        assert wide == 2, f'size=4 bands 100/108 must fire twice, got {wide}'

    def test_band_size_min_one_is_defensive(self):
        """A degenerate band size (0) is clamped to 1 so the band modulo never raises ZeroDivisionError.
        The producer reads pool.settings.compression_warning_band_size; band_size=0 seeds it directly."""
        engine, inst = _engine_and_inst(band_dedup=True, band_size=0)
        assert _inject_and_surface(engine, inst, 91.0, 1) is not None, 'a zero band size must not crash the producer'

    def test_size_one_dedups_within_a_whole_percent(self):
        """The production default (dedup ON, band width 1): a banner fires once per whole-percent
        step. Readings within one percent (across turns) collapse to one banner; crossing a percent
        boundary re-fires it."""
        engine, inst = _engine_and_inst()  # defaults: band_dedup=True, band_size=1
        in_band = sum(1 for turn, p in [(1, 92.1), (2, 92.5), (3, 92.9)]
                      if _inject_and_surface(engine, inst, p, turn) is not None)
        assert in_band == 1, f'readings inside the 92% band must dedup to one banner, got {in_band}'
        crossed = _inject_and_surface(engine, inst, 93.0, 4)  # 93.0 is a new band
        assert crossed is not None, 'crossing to the 93% band must re-fire the banner'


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
