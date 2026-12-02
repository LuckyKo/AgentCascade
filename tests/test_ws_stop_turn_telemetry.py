"""BUG_0287: the WS Stop path must close the in-flight telemetry turn.

Pressing Stop transitions active agents to IDLE directly in the WS handler
(``ws_handlers.WsMessageHandler.do_stop``) and never runs the engine's
``_run_finalize`` — the only other ``record_turn_end`` call site
(``engine/run_loop.py``). Before the fix, the stopped turn stayed open in
``TelemetryCollector._active_turns`` and the NEXT ``record_turn_start`` warned
and silently discarded it (losing its duration and LLM/tool attribution).

These tests drive the real ``do_stop`` against a minimal pool double (same
shape as ``test_api_endpoints._FakePool``) carrying a real ``TelemetryCollector``
as ``pool.telemetry``, mirroring ``test_telemetry_turn_lifecycle``.

The "no discard warning" assertion is made by monkeypatching the telemetry
module's ``_logger`` rather than ``caplog``: ``_logger`` is an ``_AppLoggerProxy``
that may not propagate to the root logger, and a silent ``caplog`` would make a
"warning was not emitted" check pass vacuously.
"""

import logging
import threading
from unittest.mock import MagicMock

import pytest

from agent_cascade.agent_instance import ACTIVE_STATES, AgentState, InvalidStateTransition
from agent_cascade.ws_handlers import WsMessageHandler
from agent_cascade.telemetry import TelemetryCollector
import agent_cascade.telemetry as telemetry_mod


class _FakeInstance:
    """Minimal AgentInstance double exposing the state attrs do_stop touches."""

    def __init__(self, state, parent_instance=None):
        self.state = state
        self.parent_instance = parent_instance  # None == root orchestrator
        self.is_terminated = False
        self._state_lock = threading.RLock()
        self._compression_lock = threading.RLock()
        self._continue_saved_msg = None

    def _transition(self, new_state):
        # Faithful to the real transition: legal only from an active state.
        if self.state not in ACTIVE_STATES:
            raise InvalidStateTransition(self.state, new_state)
        self.state = new_state

    def terminate(self):
        # Mirrors dismiss_instance's non-active branch -> inst.terminate() (lifecycle.py:457):
        # IDLE -> TERMINATED is legal/idempotent. Records the fact so tests can assert survival.
        self.state = AgentState.TERMINATED
        self.is_terminated = True


class _FakePool:
    """Minimal AgentPool double for the Stop handler, with telemetry attached."""

    def __init__(self, instances=None, telemetry=None):
        self.instances = dict(instances or {})
        self.telemetry = telemetry
        self._run_generation = 0
        self.terminated_instances = set()
        self.stopped = False
        self.stop_session_calls = 0

    def _mark_activity(self, name):
        pass

    def stop_session(self, release_slots=True, *, dismiss_sub_agents=True):
        self.stop_session_calls += 1
        if not dismiss_sub_agents:
            # Stop path (BUG_0438): generation-only — skip Step 6, preserve idle sub-agents.
            return
        # Models stop_session Step 6 (session_io.py:429) -> clear_sub_agents -> dismiss_instance
        # terminate branch (lifecycle.py:457): every non-active sub-agent gets terminated.
        for name, inst in self.instances.items():
            if inst.parent_instance is not None and inst.state not in ACTIVE_STATES:
                inst.terminate()
                self.terminated_instances.add(name)

    def has_active_agent(self) -> bool:
        """Mirror AgentPool.has_active_agent (pool/core.py:464) — a real bool, not a mock."""
        return any(inst.state in ACTIVE_STATES for inst in self.instances.values())


def _session():
    return {'stop_requested': False, 'generating': True, 'generation_id': 5}


def _turn_end_events(collector, instance_name):
    return [e for e in collector.events
            if e.get('type') == 'turn_end' and e.get('instance') == instance_name]


def test_ws_stop_closes_open_turn_and_next_start_does_not_discard(tmp_path, monkeypatch):
    """Stop must record_turn_end for stopped instances so the next turn is clean."""
    collector = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
    # Open a turn for the instance that will be stopped (mirrors the Maine 288 s case).
    collector.record_turn_start('Maine', config_fingerprint='fp1', agent_class='orchestrator')
    assert 'Maine' in collector._active_turns

    pool = _FakePool(
        instances={'Maine': _FakeInstance(AgentState.RUNNING),
                   'idle': _FakeInstance(AgentState.IDLE)},
        telemetry=collector,
    )

    # Capture every WARNING the telemetry module would emit.
    mock_logger = MagicMock()
    monkeypatch.setattr(telemetry_mod, '_logger', mock_logger)

    WsMessageHandler.do_stop(_session(), threading.Lock(), pool)

    # The turn was closed by the handler (not left open), so it is no longer active.
    assert 'Maine' not in collector._active_turns
    # ...and it was recorded, not discarded: exactly one turn_end advanced the count.
    summary = collector.get_session_summary()
    assert summary['total_runs'] == 1
    assert len(_turn_end_events(collector, 'Maine')) == 1
    # The IDLE instance had no turn; it must not have been counted.
    assert 'idle' not in collector._active_turns

    mock_logger.reset_mock()
    # The next turn must NOT find a stale open turn → no discard warning.
    collector.record_turn_start('Maine', config_fingerprint='fp2', agent_class='orchestrator')
    warn_text = [' '.join(str(a) for a in c.args) for c in mock_logger.warning.call_args_list]
    assert not any('still open' in m or 'will not be recorded' in m for m in warn_text), (
        f"expected no discard warning after Stop, got {warn_text}")


def test_ws_stop_turn_close_is_idempotent_with_engine_finalize(tmp_path):
    """Handler close + engine finalize both run: the turn is recorded exactly once."""
    collector = TelemetryCollector(log_dir=str(tmp_path), instance_id='unit_test')
    collector.record_turn_start('Maine', config_fingerprint='fp1', agent_class='coder')

    pool = _FakePool(instances={'Maine': _FakeInstance(AgentState.RUNNING)}, telemetry=collector)
    WsMessageHandler.do_stop(_session(), threading.Lock(), pool)

    # Simulate the engine's _run_finalize also running afterwards: record_turn_end
    # pops, so a second call is a no-op and does NOT double-count the turn.
    collector.record_turn_end('Maine')

    assert collector.get_session_summary()['total_runs'] == 1
    assert len(_turn_end_events(collector, 'Maine')) == 1


def test_ws_stop_with_none_telemetry_is_noop(tmp_path):
    """pool.telemetry may be None (pool/core.py); the Stop path must not crash."""
    pool = _FakePool(instances={'Maine': _FakeInstance(AgentState.RUNNING)}, telemetry=None)
    session = _session()

    WsMessageHandler.do_stop(session, threading.Lock(), pool)

    # Stop still did its core work despite the missing telemetry handle.
    assert session['stop_requested'] is True
    assert session['generating'] is False
    assert pool.instances['Maine'].state == AgentState.IDLE


def test_do_stop_idle_is_noop_leaves_instances_alive():
    """BUG_0438: Stop on a fully-idle session must NOT tear down idle sub-agents.

    With ``generating=False`` and an idle-only pool (``has_active_agent()`` False), there is
    no generation in flight to stop, so today's ``do_stop`` fast-path returns before
    ``stop_session()`` is ever called — hence ``stop_session_calls == 0`` and the flags and
    instances are untouched.

    Idle survival has TWO independent guards, and the survival assertions below are
    load-bearing for both:
      1. The fast-path gate returns before ``stop_session()`` at all (so no Step 6 runs).
      2. Even if that gate were later simplified/removed (it is documented as an
         optimization, NOT the safety guard), the post-fix Stop path calls
         ``stop_session(dismiss_sub_agents=False)``, so Step 6 is skipped and idle1/idle2
         still survive. The fake below honours that flag so it models both guards instead of
         TypeError-ing on the kwarg if the gate is removed.
    """
    pool = _FakePool(instances={
        'idle1': _FakeInstance(AgentState.IDLE),
        'idle2': _FakeInstance(AgentState.IDLE),
    }, telemetry=None)
    session = {'stop_requested': False, 'generating': False, 'generation_id': 7}
    assert pool.has_active_agent() is False  # precondition: genuinely idle (a real bool)

    # Model the real Step 6 cascade, honouring the dismiss_sub_agents flag: terminate IDLE
    # instances only when dismissal is requested (so the test stays valid if the fast-path
    # gate is removed and do_stop instead calls stop_session(dismiss_sub_agents=False)).
    def _stop_session(release_slots=True, *, dismiss_sub_agents=True):
        pool.stop_session_calls += 1
        if not dismiss_sub_agents:
            return
        for name, inst in pool.instances.items():
            if inst.state is AgentState.IDLE:
                inst.state = AgentState.TERMINATED
                pool.terminated_instances.add(name)
    pool.stop_session = _stop_session

    WsMessageHandler.do_stop(session, threading.Lock(), pool)

    # No generation in flight -> stop_session must not have been called at all.
    assert pool.stop_session_calls == 0
    # Session state untouched: no flag flip, no generation bump.
    assert session['stop_requested'] is False
    assert session['generating'] is False
    assert session['generation_id'] == 7
    # Idle instances survive: still present, still IDLE, none terminated.
    assert set(pool.instances) == {'idle1', 'idle2'}
    assert all(inst.state is AgentState.IDLE for inst in pool.instances.values())
    assert pool.terminated_instances == set()


def test_do_stop_mix_generation_preserves_idle_subagents():
    """BUG_0438 live repro: Stop during a generation (active root + idle subs) must
    halt the generation but PRESERVE the idle sub-agents (not terminate them).

    With ``generating=True`` and a RUNNING root, ``has_active_agent()`` is True, so the
    do_stop fast-path does NOT no-op and ``stop_session()`` runs. Pre-fix its Step 6
    (clear_sub_agents -> dismiss_instance) terminated the IDLE subs; post-fix Stop is
    generation-only (``dismiss_sub_agents=False``) so they survive. Non-inert: the fake's
    ``stop_session`` models that Step 6, so without the fix these subs are terminated.
    """
    pool = _FakePool(instances={
        'root': _FakeInstance(AgentState.RUNNING),
        'sub1': _FakeInstance(AgentState.IDLE, parent_instance='root'),
        'sub2': _FakeInstance(AgentState.IDLE, parent_instance='root'),
    }, telemetry=None)
    session = {'stop_requested': False, 'generating': True, 'generation_id': 9}
    assert pool.has_active_agent() is True  # precondition: generation in flight

    WsMessageHandler.do_stop(session, threading.Lock(), pool)

    # Generation halted: root ACTIVE -> IDLE, flag cleared, non-destructive steps ran once.
    assert pool.instances['root'].state is AgentState.IDLE
    assert session['generating'] is False
    assert session['stop_requested'] is True
    assert pool.stop_session_calls == 1
    # Sub-agents SURVIVE: still present, still IDLE, none terminated.
    assert 'sub1' in pool.instances and 'sub2' in pool.instances
    for name in ('sub1', 'sub2'):
        assert pool.instances[name].state is AgentState.IDLE
        assert pool.instances[name].is_terminated is False
    assert pool.terminated_instances == set()


def test_do_stop_stale_generating_flag_preserves_idle_subagents():
    """BUG_0438 axis (b): a stale ``generating=True`` with an ALL-idle pool still proceeds
    past the fast-path (was_generating True), so Stop must still preserve idle sub-agents.

    Same Step-6 root cause as the MIX case; neutralized by the same fix. Non-inert: pre-fix
    the gate proceeds and Step 6 terminates the subs.
    """
    pool = _FakePool(instances={
        'root': _FakeInstance(AgentState.IDLE),
        'sub1': _FakeInstance(AgentState.IDLE, parent_instance='root'),
        'sub2': _FakeInstance(AgentState.IDLE, parent_instance='root'),
    }, telemetry=None)
    # Stale flag: every instance is IDLE, yet generating=True (e.g. crashed generation).
    session = {'stop_requested': False, 'generating': True, 'generation_id': 11}
    assert pool.has_active_agent() is False  # genuinely idle, but the flag is stale-True

    WsMessageHandler.do_stop(session, threading.Lock(), pool)

    # Stale flag -> proceeds past the fast-path -> stop_session still runs (once).
    assert pool.stop_session_calls == 1
    # Sub-agents survive regardless of the stale flag.
    for name in ('sub1', 'sub2'):
        assert pool.instances[name].state is AgentState.IDLE
        assert pool.instances[name].is_terminated is False
    assert pool.terminated_instances == set()
