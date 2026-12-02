"""Tests for the additive hint→load conversion metric (tier7 top-1).

Purely observability: a per-skill hint→load conversion rate is recorded in a module-level
ledger (gated behind ``SKILL_CONVERSION_METRIC``, default OFF) and summarized on demand.
These tests exercise the ledger/summary logic directly and pin the "within N turns"
conversion rule + cross-instance aggregation. No change to hinting/thresholds/emission.
"""

from unittest.mock import MagicMock

import pytest

from agent_cascade.memory_hint import manager as _mh_manager
from agent_cascade.memory_hint.manager import MemoryHintManager


@pytest.fixture(autouse=True)
def _isolate_ledger(monkeypatch):
    """Snapshot + restore the module-level conversion ledger so tests don't leak state."""
    monkeypatch.setattr(_mh_manager, '_CONVERSION_LEDGER', {})
    monkeypatch.setattr(_mh_manager, '_CONVERSION_EVENTS', 0)
    yield


def _make():
    return MemoryHintManager(MagicMock())


def test_summarize_empty_ledger_returns_empty():
    assert _make().summarize_skill_conversion() == {}


def test_record_updates_total_hints_and_first_turn():
    m = _make()
    m._record_skill_conversion('w', 5, ['Docker-Best-Practices'], {}, set())
    rec = _mh_manager._CONVERSION_LEDGER['w']['docker-best-practices']
    assert rec['total_hints'] == 1
    assert rec['first_hint_turn'] == 5
    assert rec['load_turn'] is None and rec['loaded'] is False


def test_record_marks_load_within_window_as_converted():
    m = _make()
    # hinted at turn 5, first-observed-loaded at turn 6 (within the 3-turn window) → converted
    m._record_skill_conversion('w', 5, ['docker-best-practices'], {}, set())
    m._record_skill_conversion('w', 6, ['docker-best-practices'], {}, {'docker-best-practices'})
    summary = m.summarize_skill_conversion(window=3)
    assert summary['docker-best-practices']['converted_instances'] == 1
    assert summary['docker-best-practices']['conversion_rate'] == 1.0


def test_record_load_beyond_window_is_not_converted():
    m = _make()
    # hinted at turn 5, loaded at turn 20 (well beyond the 3-turn window) → not converted
    m._record_skill_conversion('w', 5, ['docker-best-practices'], {}, set())
    m._record_skill_conversion('w', 20, ['docker-best-practices'], {}, {'docker-best-practices'})
    summary = m.summarize_skill_conversion(window=3)
    assert summary['docker-best-practices']['converted_instances'] == 0
    assert summary['docker-best-practices']['conversion_rate'] == 0.0


def test_aggregation_across_instances():
    m = _make()
    # two instances hint the same skill; 'a' converts (loaded 1 turn after its first hint),
    # 'b' never loads → 1 of 2 instances converted.
    m._record_skill_conversion('a', 1, ['x'], {}, set())
    m._record_skill_conversion('a', 2, ['x'], {}, {'x'})
    m._record_skill_conversion('b', 1, ['x'], {}, set())
    a = m.summarize_skill_conversion(window=3)['x']
    assert a['instances_hinting'] == 2
    assert a['total_hints'] == 3            # a:2 (turns 1,2) + b:1
    assert a['converted_instances'] == 1
    assert a['conversion_rate'] == 0.5


def test_record_ignores_non_positive_turn():
    m = _make()
    # turn is not a positive int → total_hints still increments, but first_hint_turn stays None
    m._record_skill_conversion('w', None, ['x'], {}, set())
    rec = _mh_manager._CONVERSION_LEDGER['w']['x']
    assert rec['total_hints'] == 1
    assert rec['first_hint_turn'] is None
