"""BUG_0510 Phase 0 — non-LLM progress-proxy (stuck) signal tests.

Covers the three-layer proof for the ``PROGRESS_SIGNAL_ENABLED`` flag:
  (a) skip-path when OFF — no counter, no event (zero hot-path cost);
  (b) counter-increment wiring + reset at the turn boundary;
  (c) observable ``progress_signal`` JSONL event emission;
  (d) non-vacuity via an opposite-outcome (flag-flip) control arm.
Plus a slots guard proving the new per-instance state is a declared
``AgentInstance`` dataclass field (not a runtime attribute assignment).
"""

from __future__ import annotations

import dataclasses

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.engine import run_loop


# ── helpers ─────────────────────────────────────────────────────────────────

class _Recorder:
    """Minimal telemetry double capturing record_progress_signal calls."""

    def __init__(self):
        self.calls = []

    def record_progress_signal(self, instance_name, low_novelty_streak, turn):
        self.calls.append({
            'instance': instance_name,
            'low_novelty_streak': low_novelty_streak,
            'turn': turn,
        })


class _Inst:
    """Lightweight instance carrying the progress-signal state fields.

    Deliberately NOT slotted: behaviour tests need the mixin to read/write the
    two attrs freely; the slots guarantee is asserted separately against the
    real AgentInstance (see test_*_field_declared)."""

    def __init__(self, name='w1'):
        self.instance_name = name
        self._current_turn = 0
        self._low_novelty_streak = 0
        self._progress_last_tool_fp = None


class _Host(run_loop.RunLoopMixin):
    """Bare RunLoopMixin subclass exposing only _telemetry()."""

    def __init__(self, recorder):
        self._recorder = recorder

    def _telemetry(self):
        return self._recorder


def _reasoning_only_turn():
    return [{'role': 'assistant', 'reasoning_content': 'hmm, still thinking', 'content': ''}]


def _novel_text_turn():
    return [{'role': 'assistant', 'content': 'Here is the completed answer.'}]


def _tool_turn(path):
    return [{'role': 'assistant',
             'function_call': {'name': 'read_file', 'arguments': f'{{"path": "{path}"}}'}}]


def _enable(monkeypatch):
    monkeypatch.setattr(run_loop._ac_settings, 'PROGRESS_SIGNAL_ENABLED', 1)


def _disable(monkeypatch):
    monkeypatch.setattr(run_loop._ac_settings, 'PROGRESS_SIGNAL_ENABLED', 0)


# ── slots guard: state must be a declared dataclass field ───────────────────

def test_progress_state_fields_declared_on_instance():
    names = {f.name: f for f in dataclasses.fields(AgentInstance)}
    assert '_low_novelty_streak' in names, '_low_novelty_streak must be a declared field (slots)'
    assert names['_low_novelty_streak'].default == 0
    assert '_progress_last_tool_fp' in names, '_progress_last_tool_fp must be a declared field (slots)'


# ── (a) skip-path when OFF ──────────────────────────────────────────────────

def test_off_by_default_skips_counter_and_events(monkeypatch):
    _disable(monkeypatch)
    rec = _Recorder()
    host = _Host(rec)
    inst = _Inst()

    host._update_progress_signal(inst, _reasoning_only_turn())
    host._update_progress_signal(inst, _reasoning_only_turn())

    assert inst._low_novelty_streak == 0
    assert rec.calls == []  # no telemetry written on the disabled hot path


# ── (b) counter increments on consecutive low-novelty turns ─────────────────

def test_reasoning_only_turns_increment_streak(monkeypatch):
    _enable(monkeypatch)
    rec = _Recorder()
    host = _Host(rec)
    inst = _Inst()

    for expected in (1, 2, 3):
        host._update_progress_signal(inst, _reasoning_only_turn())
        assert inst._low_novelty_streak == expected
    assert [c['low_novelty_streak'] for c in rec.calls] == [1, 2, 3]


def test_repeated_tool_calls_increment_streak(monkeypatch):
    _enable(monkeypatch)
    rec = _Recorder()
    host = _Host(rec)
    inst = _Inst()

    host._update_progress_signal(inst, _tool_turn('a'))   # first tool turn: no prior fp → novel
    assert inst._low_novelty_streak == 0
    host._update_progress_signal(inst, _tool_turn('a'))   # same fingerprint → low
    assert inst._low_novelty_streak == 1


# ── (b2) a high-novelty turn resets the counter ─────────────────────────────

def test_novel_turn_resets_counter(monkeypatch):
    _enable(monkeypatch)
    rec = _Recorder()
    host = _Host(rec)
    inst = _Inst()

    host._update_progress_signal(inst, _reasoning_only_turn())
    assert inst._low_novelty_streak == 1

    host._update_progress_signal(inst, _novel_text_turn())  # real content → high novelty
    assert inst._low_novelty_streak == 0
    # reset is silent — no event on a high-novelty turn
    assert [c['low_novelty_streak'] for c in rec.calls] == [1]


def test_changed_tool_call_resets_counter(monkeypatch):
    _enable(monkeypatch)
    rec = _Recorder()
    host = _Host(rec)
    inst = _Inst()

    host._update_progress_signal(inst, _tool_turn('a'))
    host._update_progress_signal(inst, _tool_turn('a'))   # low → 1
    host._update_progress_signal(inst, _tool_turn('b'))   # different args → novel → reset
    assert inst._low_novelty_streak == 0


# ── (d) non-vacuity control arm: OFF yields the opposite outcome of ON ──────

def test_flag_flip_control_arm(monkeypatch):
    """Same input sequence yields streak==3 ON vs streak==0 OFF — brackets the gate."""
    seq = [_reasoning_only_turn(), _reasoning_only_turn(), _reasoning_only_turn()]

    _enable(monkeypatch)
    host_on = _Host(_Recorder())
    inst_on = _Inst()
    for m in seq:
        host_on._update_progress_signal(inst_on, m)
    on_streak = inst_on._low_novelty_streak

    _disable(monkeypatch)
    host_off = _Host(_Recorder())
    inst_off = _Inst()
    for m in seq:
        host_off._update_progress_signal(inst_off, m)
    off_streak = inst_off._low_novelty_streak

    assert on_streak == 3
    assert off_streak == 0


# ── (c) record_progress_signal emits the expected JSONL event ───────────────

def test_record_progress_signal_writes_event(monkeypatch):
    from agent_cascade import telemetry

    written = []
    monkeypatch.setattr(telemetry.TelemetryCollector, '_write_event',
                        lambda self, event: written.append(event))

    tel = telemetry.TelemetryCollector.__new__(telemetry.TelemetryCollector)
    tel._session_stats = {'total_progress_signals': 0}
    tel.record_progress_signal('w1', 2, 5)

    assert len(written) == 1
    ev = written[0]
    assert ev['type'] == 'progress_signal'
    assert ev['instance'] == 'w1'
    assert ev['low_novelty_streak'] == 2
    assert ev['turn'] == 5
    assert 'timestamp' in ev
    assert tel._session_stats['total_progress_signals'] == 1
