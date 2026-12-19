"""Tests for the capture-only compression-phase marker (BUG_0353 §6.1).

Covers ``agent_cascade.compression.forensics``: the ``current_compress_phase`` /
``set_compress_phase`` getter+setter, the ``@compress_phase`` decorator (phase
reported during the call, previous phase restored in ``finally`` — including on
exception and nested phases), and the guarded, never-raises contract. Mirrors the
graceful-degrade / idempotency patterns in ``test_crash_forensics.py``.
"""

import threading

import pytest

import agent_cascade.compression.forensics as forensics
import agent_cascade.crash_forensics as cf


@pytest.fixture(autouse=True)
def _reset_marker_state():
    """Leave no phase/sampler state behind, before and after each test."""
    forensics.set_compress_phase(None)
    cf._reset_state()
    yield
    forensics.set_compress_phase(None)
    cf._reset_state()


class TestPhaseMarkerGetterSetter:

    def test_initial_phase_is_none(self):
        """A fresh (teardown-cleaned) marker reports no phase in flight."""
        assert forensics.current_compress_phase() is None

    def test_set_and_clear_round_trip(self):
        """set_compress_phase('llm_call') is reported; None clears it again."""
        forensics.set_compress_phase('llm_call')
        assert forensics.current_compress_phase() == 'llm_call'
        forensics.set_compress_phase(None)
        assert forensics.current_compress_phase() is None

    def test_setter_coerces_nonstring_and_is_guarded(self):
        """A non-string phase is coerced (never a crash); garbage input never raises
        and leaves a usable marker. This is the never-raises capture-only contract."""
        # Non-string but stringifiable -> coerced to its str form.
        forensics.set_compress_phase(0)
        assert forensics.current_compress_phase() == '0'
        forensics.set_compress_phase(None)
        # Un-stringifiable object: setter swallows it; marker is still queryable,
        # getter never raises.
        class Boom:
            def __str__(self):
                raise RuntimeError('unstringifiable')

        forensics.set_compress_phase(Boom())        # must not raise
        assert forensics.current_compress_phase() is None
        assert forensics.current_compress_phase() is None  # getter still safe

    def test_getter_never_raises(self):
        """Even with an exotic marker value the getter returns without raising."""
        forensics._CURRENT_COMPRESS_PHASE = 'rebuild_enter'
        assert forensics.current_compress_phase() == 'rebuild_enter'
        forensics.set_compress_phase(None)


class TestCompressPhaseDecorator:

    def test_phase_reported_during_call_and_restored_after(self):
        """During a @compress_phase('llm_call') call the marker is 'llm_call'; it is
        restored to None (the prior value) once the decorated function returns."""
        seen = {}

        @forensics.compress_phase('llm_call')
        def op(x):
            seen['during'] = forensics.current_compress_phase()
            return x * 2

        assert op(3) == 6
        assert seen['during'] == 'llm_call'
        assert forensics.current_compress_phase() is None

    def test_phase_restored_on_exception(self):
        """If the wrapped function raises, the exception propagates unchanged and the
        marker is still cleared in finally (capture-only must never swallow)."""
        @forensics.compress_phase('llm_call')
        def boom():
            raise ValueError('boom')

        with pytest.raises(ValueError, match='boom'):
            boom()
        assert forensics.current_compress_phase() is None

    def test_nested_phases_restore_previous_not_none(self):
        """An inner llm_call inside an outer compress_enter returns the heartbeat to
        compress_enter on inner exit, and to None only on outer exit."""
        after_inner = {}
        after_outer = {}

        @forensics.compress_phase('llm_call')
        def inner():
            return forensics.current_compress_phase()

        @forensics.compress_phase('compress_enter')
        def outer():
            inner()
            after_inner['phase'] = forensics.current_compress_phase()
            return 'done'

        assert outer() == 'done'
        assert after_inner['phase'] == 'compress_enter'   # back to the OUTER phase
        after_outer['phase'] = forensics.current_compress_phase()
        assert after_outer['phase'] is None               # cleared only at outermost exit

    def test_decorator_preserves_identity_and_doc(self):
        """functools.wraps keeps the wrapped function's name/doc/__wrapped__ so any
        module-level monkeypatch/patch target still resolves as before."""
        @forensics.compress_phase('rebuild_enter')
        def documented(a, b):
            """docstring here"""
            return a + b

        assert documented.__name__ == 'documented'
        assert documented.__doc__ == 'docstring here'
        assert documented.__wrapped__.__name__ == 'documented'
        assert documented(2, 3) == 5

    def test_decorator_recovers_when_crash_forensics_import_fails(self):
        """A forensics-side failure (bracket emission raising) must not break the
        wrapped call or leave the phase marker set."""
        orig = cf.compress_rss_bracket
        try:
            def _raise(tag):
                raise RuntimeError('forensics down')
            cf.compress_rss_bracket = _raise

            @forensics.compress_phase('swap_enter')
            def ok():
                return 'ran'

            assert ok() == 'ran'                       # wrapped call still runs
            assert forensics.current_compress_phase() is None
        finally:
            cf.compress_rss_bracket = orig
