"""Tests for the behavioral anomaly monitor sidecar (tests/test_behavioral_monitor.py).

Each test constructs a fresh BehavioralMonitor with explicit thresholds so the cases
stay hermetic and do not leak state between one another.
"""

from agent_cascade.monitor import AnomalyType, BehavioralMonitor, InterventionTier
from agent_cascade.monitor.behavioral import _MAX_TURNS_PER_INSTANCE


# Shared default thresholds, made explicit here so the detector windows are obvious
# and independent of any future default changes.
_DEFAULT_THRESHOLDS = {
    'loop_window': 5,
    'loop_touch_count': 3,
    'drift_window': 3,
    'drift_jaccard_min': 0.2,
    'stuck_window': 6,
    'stuck_count': 3,
    'hallucination_lookback': 5,
}


def _turn(turn_index, tool_calls=None, file_touches=None, exceptions=None, final_message=''):
    return {
        'turn_index': turn_index,
        'tool_calls': tool_calls or [],
        'file_touches': file_touches or [],
        'exceptions': exceptions or [],
        'final_message': final_message,
    }


def _anomaly_types(signals):
    return {s.anomaly for s in signals}


# --- Semantic loop ---

def test_semantic_loop_fires():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    # Same file touched 3x across 5 turns -> net-zero re-editing.
    turns = [
        _turn(0, file_touches=['app.py']),
        _turn(1, file_touches=['app.py']),
        _turn(2, file_touches=['app.py']),
        _turn(3),
        _turn(4),
    ]
    fired = False
    for t in turns:
        if AnomalyType.SEMANTIC_LOOP in _anomaly_types(mon.on_turn('inst', t)):
            fired = True
    assert fired


def test_semantic_loop_negative_distinct_files():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    turns = [
        _turn(0, file_touches=['a.py']),
        _turn(1, file_touches=['b.py']),
        _turn(2, file_touches=['c.py']),
        _turn(3, file_touches=['d.py']),
        _turn(4, file_touches=['e.py']),
    ]
    for t in turns:
        assert AnomalyType.SEMANTIC_LOOP not in _anomaly_types(mon.on_turn('inst', t))


# --- Goal drift ---

def test_goal_drift_fires():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    mon.set_task_keywords('inst', 'fix login bug')
    # Tool-call targets unrelated to {fix, login, bug}.
    turns = [
        _turn(0, tool_calls=[{'name': 'read_file', 'args': {'path': 'payments/stripe_refund.py'}}]),
        _turn(1, tool_calls=[{'name': 'read_file', 'args': {'path': 'billing/invoice_queue.py'}}]),
        _turn(2, tool_calls=[{'name': 'read_file', 'args': {'path': 'notifications/emailer.py'}}]),
    ]
    result = []
    for t in turns:
        result = mon.on_turn('inst', t)
    assert AnomalyType.GOAL_DRIFT in _anomaly_types(result)


def test_goal_drift_negative_related_files():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    mon.set_task_keywords('inst', 'fix login bug')
    # Every turn's targets overlap the task keywords -> no drift.
    turns = [
        _turn(0, tool_calls=[{'name': 'edit_file', 'args': {'path': 'login.py'}}]),
        _turn(1, tool_calls=[{'name': 'edit_file', 'args': {'path': 'bug.py'}}]),
        _turn(2, tool_calls=[{'name': 'edit_file', 'args': {'path': 'fix.py'}}]),
    ]
    result = []
    for t in turns:
        result = mon.on_turn('inst', t)
    assert AnomalyType.GOAL_DRIFT not in _anomaly_types(result)


# --- Hallucination ---

def test_hallucination_fires():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    result = mon.on_turn('inst', _turn(0, final_message='All done, tests pass.'))
    assert AnomalyType.HALLUCINATION in _anomaly_types(result)


def test_hallucination_negative_with_evidence():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    # A pytest run in the lookback window backs up the success claim.
    turns = [
        _turn(0, tool_calls=[{'name': 'shell_cmd', 'args': {'command': 'pytest -q'}}]),
        _turn(1, final_message='tests pass'),
    ]
    result = []
    for t in turns:
        result = mon.on_turn('inst', t)
    assert AnomalyType.HALLUCINATION not in _anomaly_types(result)


# --- Stuck ---

def test_stuck_fires():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    exc = ('TypeError', 'NoneType has no attribute')
    turns = [
        _turn(0, exceptions=[exc]),
        _turn(1, exceptions=[exc]),
        _turn(2, exceptions=[exc]),
    ]
    fired = False
    for t in turns:
        if AnomalyType.STUCK in _anomaly_types(mon.on_turn('inst', t)):
            fired = True
    assert fired


def test_stuck_negative_distinct_exceptions():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    turns = [
        _turn(0, exceptions=[('TypeError', 'NoneType has no attribute')]),
        _turn(1, exceptions=[('ValueError', 'invalid literal')]),
        _turn(2, exceptions=[('KeyError', 'missing key')]),
    ]
    for t in turns:
        assert AnomalyType.STUCK not in _anomaly_types(mon.on_turn('inst', t))


# --- Tier selection ---

def test_tier_selection():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    # 0.9 -> terminate_and_escalate, 0.7 -> pause_and_redirect, 0.5 -> warn.
    assert mon._make_signal('inst', AnomalyType.STUCK, 0.9, 'x').suggested_action == InterventionTier.TERMINATE_AND_ESCALATE.value
    # 0.8 is NOT > 0.8, so it stays at PAUSE_AND_REDIRECT (locks the > boundary).
    assert mon._make_signal('inst', AnomalyType.STUCK, 0.8, 'x').suggested_action == InterventionTier.PAUSE_AND_REDIRECT.value
    assert mon._make_signal('inst', AnomalyType.STUCK, 0.7, 'x').suggested_action == InterventionTier.PAUSE_AND_REDIRECT.value
    assert mon._make_signal('inst', AnomalyType.STUCK, 0.5, 'x').suggested_action == InterventionTier.WARN.value


# --- Reset ---

def test_reset_clears_history():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    turns = [
        _turn(0, file_touches=['app.py']),
        _turn(1, file_touches=['app.py']),
        _turn(2, file_touches=['app.py']),
    ]
    for t in turns:
        mon.on_turn('inst', t)
    mon.reset('inst')
    # After reset a single benign turn leaves a one-record history and no loop signal.
    result = mon.on_turn('inst', _turn(10))
    assert len(mon._turns['inst']) == 1
    assert AnomalyType.SEMANTIC_LOOP not in _anomaly_types(result)


# --- Bounded memory ---

def test_bounded_memory():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    for i in range(25):
        mon.on_turn('inst', _turn(i))
    assert len(mon._turns['inst']) == _MAX_TURNS_PER_INSTANCE


# --- set_task_keywords ---

def test_set_task_keywords_filters_stopwords():
    mon = BehavioralMonitor(_DEFAULT_THRESHOLDS)
    mon.set_task_keywords('inst', 'Fix the login bug using the new API')
    kw = mon._task_keywords['inst']
    assert {'fix', 'login', 'bug', 'api'} <= kw
    assert not ({'the', 'using', 'new'} & kw)
