"""BUG_0698 (BUG_0664-F2): inner-loop endpoint switches must reach the agent.

A strong-signal inner-loop detection (MaxTokenExceeded / ContextWindowExceeded /
character-run) advances the instance endpoint cursor so the next retry starts on a
different endpoint/model. BUG_0664's ``call_with_fallback`` failover record can never
cover this path (cursor rotation places the new endpoint at chain head, so the retry
lands at ``cfg_idx == 0``), and before the fix the switch produced only a console
``[INNER_LOOP]`` line.

These tests lock the surfacing added to ``RunLoopMixin._handle_inner_loop_detection``:
  * one ``[ENDPOINT FALLBACK]`` notice per strong-signal advance, addressed to the agent,
    carrying a ``failed:<from> -> active:<to>`` transition (from resolved BEFORE the cursor
    rotates, to AFTER) and the health hint;
  * the canonical Endpoint Health fields (``_endpoint_failover_count`` /
    ``_last_endpoint_failover``) are updated (decision D1 = YES — the agent's own call);
  * weak detections advance no cursor and emit no notice (gating preserved);
  * the surfacing can never raise into the retry loop.

Harness modeled on ``tests/compression/test_compression_llm_failure.py:280-414`` (spy the
lazily-imported ``_queue_tool_warning``; model cursor rotation with a mock router).
"""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_cascade.api_router_pkg.router import (
    ENDPOINT_FAILOVER_ACTIVE_LABEL, ENDPOINT_FAILOVER_FAILED_LABEL,
    ENDPOINT_FAILOVER_HEALTH_HINT, ENDPOINT_FAILOVER_WARNING_PREFIX)
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.exceptions import (
    CharacterRunDetected, ContextWindowExceeded, MaxTokenExceeded)


def _make_engine(router):
    """Minimal RunLoopMixin host: only the attributes _handle_inner_loop_detection touches."""
    engine = ExecutionEngine.__new__(ExecutionEngine)  # skip __init__ (heavy handlers)
    engine.pool = SimpleNamespace(api_router=router, telemetry=None)
    return engine


def _make_instance(**overrides):
    base = dict(instance_name='test-agent', agent_class='coder',
                _endpoint_failover_count=0, _last_endpoint_failover=None)
    base.update(overrides)
    return SimpleNamespace(**base)


def _wire_rotating_chain(router, heads):
    """Model production cursor rotation: ``get_endpoint_chain(instance_name=...)`` returns the
    cursor-indexed head; ``advance_instance_endpoint`` moves the cursor.

    Mirroring this lets a test tell a real ``from -> to`` transition apart from the
    ``to -> to`` artifact of resolving BOTH endpoints after the cursor has already moved.
    """
    cursor = {'pos': 0}

    def _chain(*a, **k):
        return [heads[cursor['pos'] % len(heads)]]

    def _advance(*a, **k):
        cursor['pos'] += 1
        return 1

    router.get_endpoint_chain = MagicMock(side_effect=_chain)
    router.advance_instance_endpoint = MagicMock(side_effect=_advance)


class TestInnerLoopEndpointSwitchSurfacing:

    # ── core: strong signals surface exactly one notice to the agent ──

    @pytest.mark.parametrize('exc', [
        pytest.param(MaxTokenExceeded('max token exceeded'), id='max_token'),
        pytest.param(ContextWindowExceeded('context window exceeded'), id='context_window'),
        pytest.param(CharacterRunDetected('boom', detection_reason="character run ' ' (142)"),
                     id='character_run'),
    ])
    def test_strong_signal_emits_one_switch_notice(self, spy_tool_warning, exc):
        spy = spy_tool_warning
        router = MagicMock()
        _wire_rotating_chain(router, [
            {'model': 'm1', 'api_base': 'http://a'},
            {'model': 'm2', 'api_base': 'http://b'},
        ])
        engine = _make_engine(router)
        instance = _make_instance()

        engine._handle_inner_loop_detection(instance, exc, retry_count=0,
                                             loop_retry_count=0, _max_attempts=5)

        assert router.advance_instance_endpoint.call_count == 1
        assert spy.call_count == 1
        # Recipient is the agent itself.
        assert spy.call_args.args[1] == 'test-agent'
        notice = spy.call_args.args[2]
        # from resolved BEFORE the cursor rotates (m1), to AFTER it (m2) — not the to->to artifact.
        assert (f'{ENDPOINT_FAILOVER_FAILED_LABEL} m1@http://a -> '
                f'{ENDPOINT_FAILOVER_ACTIVE_LABEL} m2@http://b') in notice
        assert ENDPOINT_FAILOVER_WARNING_PREFIX in notice
        # Unlike the compressor switch, the health hint IS present (Endpoint Health shows this).
        assert ENDPOINT_FAILOVER_HEALTH_HINT in notice
        assert '(failovers this run: 1)' in notice

    def test_preferred_memo_names_from_endpoint(self, spy_tool_warning):
        """BUG_0743 residual wiring: the decide memo must reach _from_ep, so a
        pinned preferred endpoint (cursor 0) is named, not the rotated head."""
        router = MagicMock()
        router._lock = threading.Lock()
        router._instance_endpoint_position = {}
        router.get_endpoint = MagicMock(return_value=SimpleNamespace(
            to_llm_cfg=lambda: {'model': 'pe-model', 'api_base': 'http://pe'}))
        _wire_rotating_chain(router, [
            {'model': 'm1', 'api_base': 'http://a'},
            {'model': 'm2', 'api_base': 'http://b'},
        ])

        # Wrap the chain-rotating advance so the real cursor dict also moves
        # (the helper's cursor>0 gate), keeping _to on the rotated head.
        _orig_advance = router.advance_instance_endpoint

        def _advance(*a, **k):
            router._instance_endpoint_position['test-agent'] = 1
            return _orig_advance(*a, **k)

        router.advance_instance_endpoint = MagicMock(side_effect=_advance)
        engine = _make_engine(router)
        instance = _make_instance(_preferred_endpoint_id='ep_pe')

        engine._handle_inner_loop_detection(instance, MaxTokenExceeded('max'),
                                            retry_count=0, loop_retry_count=0, _max_attempts=5)

        notice = spy_tool_warning.call_args.args[2]
        assert (f'{ENDPOINT_FAILOVER_FAILED_LABEL} pe-model@http://pe -> '
                f'{ENDPOINT_FAILOVER_ACTIVE_LABEL} m2@http://b') in notice

    def test_character_run_carries_detection_reason(self, spy_tool_warning):
        """The detection reason is surfaced in the notice (self-documents the switch)."""
        spy = spy_tool_warning
        router = MagicMock()
        _wire_rotating_chain(router, [
            {'model': 'm1', 'api_base': 'http://a'},
            {'model': 'm2', 'api_base': 'http://b'},
        ])
        engine = _make_engine(router)
        instance = _make_instance()
        exc = CharacterRunDetected('boom', detection_reason="character run 'x' (199)")

        engine._handle_inner_loop_detection(instance, exc, retry_count=0,
                                             loop_retry_count=0, _max_attempts=5)

        assert "character run 'x' (199)" in spy.call_args.args[2]

    # ── D1 = YES: the agent's Endpoint Health fields are updated on a strong-signal switch ──

    def test_failover_fields_updated_on_strong_switch(self, spy_tool_warning):
        router = MagicMock()
        _wire_rotating_chain(router, [
            {'model': 'm1', 'api_base': 'http://a'},
            {'model': 'm2', 'api_base': 'http://b'},
        ])
        engine = _make_engine(router)
        instance = _make_instance()
        exc = MaxTokenExceeded('max token exceeded')

        engine._handle_inner_loop_detection(instance, exc, retry_count=0,
                                             loop_retry_count=0, _max_attempts=5)

        assert instance._endpoint_failover_count == 1
        last = instance._last_endpoint_failover
        assert last is not None
        assert 'm1@http://a -> m2@http://b' in last
        # Pins the reason slot: MaxTokenExceeded has no detection_reason, so the notice must
        # fall back to str(e). Using the gating `_reason` (empty default) would leave an empty slot.
        assert 'max token exceeded' in last

    # ── gating preserved: weak detections advance no cursor and emit no notice ──

    def test_weak_signal_emits_no_notice(self, spy_tool_warning):
        """A weak detection (not max-token/context-window, reason not starting with
        'character run') retries the SAME endpoint — no cursor advance, no notice."""
        spy = spy_tool_warning
        router = MagicMock()
        _wire_rotating_chain(router, [
            {'model': 'm1', 'api_base': 'http://a'},
            {'model': 'm2', 'api_base': 'http://b'},
        ])
        engine = _make_engine(router)
        instance = _make_instance()
        exc = CharacterRunDetected('weak', detection_reason='repeated sentence')

        engine._handle_inner_loop_detection(instance, exc, retry_count=0,
                                             loop_retry_count=0, _max_attempts=5)

        router.advance_instance_endpoint.assert_not_called()
        spy.assert_not_called()
        # D1 field-write must NOT happen on the weak path either.
        assert instance._endpoint_failover_count == 0
        assert instance._last_endpoint_failover is None

    # ── console log is additive, not replaced ──

    def test_console_log_still_fires(self, monkeypatch, spy_tool_warning):
        import agent_cascade.engine.run_loop as run_loop_mod

        fake_log = MagicMock()
        monkeypatch.setattr(run_loop_mod, 'logger', fake_log)
        router = MagicMock()
        _wire_rotating_chain(router, [
            {'model': 'm1', 'api_base': 'http://a'},
            {'model': 'm2', 'api_base': 'http://b'},
        ])
        engine = _make_engine(router)
        instance = _make_instance()
        exc = MaxTokenExceeded('max token exceeded')

        engine._handle_inner_loop_detection(instance, exc, retry_count=0,
                                             loop_retry_count=0, _max_attempts=5)

        logged = ' '.join(str(c.args[0]) for c in fake_log.warning.call_args_list)
        assert "[INNER_LOOP] Endpoint cursor advanced for 'test-agent'" in logged

    # ── never-break-the-loop posture ──

    def test_surfacing_never_breaks_loop(self, spy_tool_warning):
        """Even if queueing raises, the cursor advances and the handler returns cleanly."""
        spy_tool_warning.side_effect = RuntimeError('queue boom')
        router = MagicMock()
        _wire_rotating_chain(router, [
            {'model': 'm1', 'api_base': 'http://a'},
            {'model': 'm2', 'api_base': 'http://b'},
        ])
        engine = _make_engine(router)
        instance = _make_instance()
        exc = MaxTokenExceeded('max token exceeded')

        # Must not raise into the retry loop.
        engine._handle_inner_loop_detection(instance, exc, retry_count=0,
                                             loop_retry_count=0, _max_attempts=5)
        # Cursor advance is unaffected by the surfacing failure.
        assert router.advance_instance_endpoint.call_count == 1

    def test_endpoint_head_unresolved_degrades_gracefully(self, spy_tool_warning):
        """Chain resolution failure still emits a (generic) notice and never raises."""
        spy = spy_tool_warning
        router = MagicMock()
        router.get_endpoint_chain = MagicMock(side_effect=RuntimeError('endpoint config unavailable'))
        router.advance_instance_endpoint = MagicMock(return_value=1)
        engine = _make_engine(router)
        instance = _make_instance()
        exc = MaxTokenExceeded('max token exceeded')

        engine._handle_inner_loop_detection(instance, exc, retry_count=0,
                                             loop_retry_count=0, _max_attempts=5)

        assert spy.call_count == 1
        notice = spy.call_args.args[2]
        assert ENDPOINT_FAILOVER_WARNING_PREFIX in notice
        assert 'advanced to the next endpoint' in notice
