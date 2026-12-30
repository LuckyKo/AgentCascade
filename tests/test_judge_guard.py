"""Judge guard tests: no LLM, stubbed classify_completion / ask_decision_model.

Run: pytest tests/test_judge_guard.py -n 2
"""

import json
import sys
import threading
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from agent_cascade import judge_guard  # noqa: E402
from agent_cascade.judge_guard import (  # noqa: E402
    DRIFTED, HEALTHY, JUDGE_GUARD_THRESHOLDS, JUDGE_ID, JudgeHealthRow,
    RECALIBRATE, evaluate_health, judge_trust, latest_row, load_golden_set,
    measure_judge, rubric_fingerprint, run_judge_guard,
)
from agent_cascade.skills import selector as _selector  # noqa: E402

TH = dict(JUDGE_GUARD_THRESHOLDS)
# n_gold >= MIN_GOLD so the state machine engages.
CASES = [{'state_text': f'text {i}', 'expected_verdict': 'completed' if i % 2 == 0 else 'incomplete'}
         for i in range(20)]


def _row(status, agreement, model='m1', rubric='r1'):
    return JudgeHealthRow(judge_id=JUDGE_ID, model=model, rubric_hash=rubric,
                          n_gold=20, agreement_rate=agreement,
                          self_consistency_mean=None, measured_at='2026-12-30T00:00:00+00:00',
                          status=status)


def _meas(agreement, n=20, **kw):
    return {'n_gold': n, 'agreement_rate': agreement, 'self_consistency_mean': None, **kw}


@pytest.fixture(autouse=True)
def _restore_selector():
    original = _selector.ask_decision_model
    yield
    _selector.ask_decision_model = original


# ── load_golden_set ────────────────────────────────────────────────────────

def test_load_golden_set_hash_and_freeze(tmp_path, monkeypatch):
    path = tmp_path / 'golden.jsonl'
    path.write_text(json.dumps({'id': 'cg-001', 'state_text': 'x', 'expected_verdict': 'completed'}) + '\n',
                    encoding='utf-8')
    import hashlib
    expected = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    monkeypatch.setattr(judge_guard, 'GOLDEN_SET_HASH', expected)
    cases, digest = load_golden_set(path)
    assert digest == expected and len(cases) == 1
    monkeypatch.setattr(judge_guard, 'GOLDEN_SET_HASH', '0' * 16)
    with pytest.raises(ValueError, match='hash mismatch'):
        load_golden_set(path)


def test_shipped_fixture_loads_and_balances():
    cases, digest = load_golden_set()
    assert digest == judge_guard.GOLDEN_SET_HASH
    assert len(cases) == 20
    assert sum(1 for c in cases if c['expected_verdict'] == 'completed') == 12
    assert sum(1 for c in cases if c['expected_verdict'] == 'incomplete') == 8
    assert all(c['state_text'] and c['source'].startswith('session_log:') for c in cases)
    assert all('DRAFT' in c['notes'] and 'pending human confirmation' in c['notes'] for c in cases)


# ── measure_judge (stubbed) ────────────────────────────────────────────────

def test_measure_all_correct_and_all_wrong(monkeypatch):
    monkeypatch.setattr(judge_guard, 'classify_completion',
                        lambda pool, text: 'completed' if int(text.split()[-1]) % 2 == 0 else 'incomplete')
    meas = measure_judge(None, CASES)
    assert meas['agreement_rate'] == 1.0 and meas['n_gold'] == 20
    assert meas['self_consistency_mean'] is None
    monkeypatch.setattr(judge_guard, 'classify_completion', lambda pool, text: 'completed')
    meas = measure_judge(None, CASES)
    assert meas['agreement_rate'] == pytest.approx(0.5)
    monkeypatch.setattr(judge_guard, 'classify_completion', lambda pool, text: None)
    meas = measure_judge(None, CASES)
    assert meas['agreement_rate'] == 0.0 and meas['abstentions'] == 20


# ── evaluate_health state machine ──────────────────────────────────────────

def test_evaluate_small_n_keeps_prior():
    decision = evaluate_health(_meas(0.0, n=5), [_row(DRIFTED, 0.9)], TH)
    assert decision.status == DRIFTED and 'small_n' in decision.failing
    assert evaluate_health(_meas(1.0, n=5), [], TH).status == HEALTHY


def test_evaluate_floor_and_drift_pair_n():
    assert evaluate_health(_meas(0.7), [], TH).status == DRIFTED
    decision = evaluate_health(_meas(0.85), [_row(HEALTHY, 1.0)], TH)
    assert decision.status == DRIFTED and 'drift' in decision.failing
    assert '(n=20)' in decision.reasoning
    assert evaluate_health(_meas(0.95), [_row(HEALTHY, 1.0)], TH).status == HEALTHY
    assert evaluate_health(_meas(0.9), [], TH).status == HEALTHY  # first measurement anchors


def test_evaluate_model_change_reanchors_then_two_confirmations():
    decision = evaluate_health(_meas(0.9, model='m2', rubric_hash='r2'), [_row(HEALTHY, 1.0)], TH)
    assert decision.status == RECALIBRATE  # drift vs old baseline must not fire
    # First passing recalibration measurement: still RECALIBRATE (1/2).
    decision = evaluate_health(_meas(0.9, model='m2', rubric_hash='r2'),
                               [_row(RECALIBRATE, 0.9, model='m2', rubric='r2')], TH)
    assert decision.status == RECALIBRATE
    # Second consecutive passing measurement: exits to HEALTHY.
    decision = evaluate_health(_meas(0.9, model='m2', rubric_hash='r2'),
                               [_row(RECALIBRATE, 0.9, model='m2', rubric='r2'),
                                _row(RECALIBRATE, 0.9, model='m2', rubric='r2')], TH)
    assert decision.status == HEALTHY
    # A failing measurement during recalibration is DRIFTED, not sticky.
    assert evaluate_health(_meas(0.7, model='m2', rubric_hash='r2'),
                           [_row(RECALIBRATE, 0.9, model='m2', rubric='r2')], TH).status == DRIFTED


# ── rubric_fingerprint (thread-local spy) ──────────────────────────────────

def _fake_ask_factory(seen):
    def fake(endpoint, model, state, question_key, instructions, criteria, **kw):
        seen.append((threading.get_ident(), question_key, instructions, criteria))
        return 'completed'
    return fake


def test_rubric_fingerprint_captures_verdict_rubric():
    seen = []
    _selector.ask_decision_model = _fake_ask_factory(seen)
    fp = rubric_fingerprint(object())  # real classify_completion, no endpoints -> ''
    assert fp == '' and seen == []


def test_rubric_fingerprint_thread_local():
    # A stubbed pool with one usable endpoint so classify_completion calls ask.
    class Ep:
        id = 'ep1'; api_base = 'http://x'; api_key = 'k'; model = 'm1'
    class Router:
        agent_priorities = {'skill_selector': ['ep1']}
        def get_endpoint(self, eid): return Ep()
    class Pool:
        api_router = Router()

    seen = []
    _selector.ask_decision_model = _fake_ask_factory(seen)
    fp1 = rubric_fingerprint(Pool())
    assert fp1 and len(seen) == 1 and seen[0][1] == 'verdict'

    # A concurrent call from another thread, landing INSIDE the live spy
    # window, must not contaminate the fingerprint. The main-thread ask
    # blocks until the foreign-thread ask has fired through the same spy.
    main_entered = threading.Event()
    other_done = threading.Event()
    def blocking_fake(endpoint, model, state, question_key, instructions, criteria, **kw):
        seen.append((threading.get_ident(), question_key, instructions, criteria))
        if instructions == 'OTHER':
            other_done.set()
        else:
            main_entered.set()
            assert other_done.wait(timeout=5), 'foreign-thread ask never landed'
        return 'completed'
    _selector.ask_decision_model = blocking_fake
    def from_thread():
        assert main_entered.wait(timeout=5), 'spy never entered on main thread'
        _selector.ask_decision_model(Pool().api_router.get_endpoint('ep1'), 'm2', 's',
                                     'verdict', 'OTHER', {'completed': 'x'}, timeout=1)
    t = threading.Thread(target=from_thread)
    t.start()
    try:
        fp2 = rubric_fingerprint(Pool())
    finally:
        t.join(timeout=5)
    assert fp2 == fp1  # foreign 'OTHER' rubric ignored by the get_ident filter


# ── loop-OFF default (mirrors the dna_cohort default-off guard) ────────────

def test_loop_settings_default_off():
    import os
    if os.getenv('AGENT_CASCADE_JUDGE_GUARD_LOOP_ENABLED') is not None:
        pytest.skip('ambient env overrides the default')
    from agent_cascade import settings
    assert settings.JUDGE_GUARD_LOOP_ENABLED is False
    assert settings.JUDGE_GUARD_INTERVAL_SECS == 86400


# ── store / trust / run ────────────────────────────────────────────────────

def test_store_append_latest_and_trust(tmp_path):
    store = tmp_path / 'telemetry'
    assert judge_trust(store=store) == HEALTHY  # no row yet
    judge_guard.append_row(_row(DRIFTED, 0.7), store)
    assert latest_row(store).status == DRIFTED
    assert judge_trust(store=store) == DRIFTED
    assert judge_guard.recent_rows(store, limit=2)[0].model == 'm1'
    assert (store / 'judge_health.jsonl').exists()


def test_run_judge_guard_no_pool_and_no_endpoints(tmp_path, monkeypatch):
    assert run_judge_guard(tmp_path, pool=None) == 'judge guard: no pool; skipped'
    assert not (tmp_path / 'judge_health.jsonl').exists()
    class Pool: api_router = None
    assert 'no usable' in run_judge_guard(tmp_path, pool=Pool())
    assert not (tmp_path / 'judge_health.jsonl').exists()


def test_run_judge_guard_stubbed_measurement(tmp_path, monkeypatch):
    class Ep:
        id = 'ep1'; api_base = 'http://x'; api_key = 'k'; model = 'm1'
    class Router:
        agent_priorities = {'skill_selector': ['ep1']}
        def get_endpoint(self, eid): return Ep()
    class Pool: api_router = Router()

    seen = []
    _selector.ask_decision_model = _fake_ask_factory(seen)
    monkeypatch.setattr(judge_guard, 'classify_completion',
                        lambda pool, text: 'completed' if int(text.split()[-1]) % 2 == 0 else 'incomplete')
    status = run_judge_guard(tmp_path, pool=Pool(), cases=CASES)
    assert status == HEALTHY
    row = latest_row(tmp_path)
    assert row is not None and row.model == 'm1' and row.agreement_rate == 1.0
    assert row.rubric_hash == ''  # stubbed classify never calls ask_decision_model
    # Dry run appends nothing.
    assert run_judge_guard(tmp_path, pool=Pool(), cases=CASES, dry_run=True) == HEALTHY
    assert len(judge_guard.recent_rows(tmp_path, limit=10)) == 1


# ── seeder (synthetic log in tmp, no production files) ─────────────────────

def test_seeder_draft_labels(tmp_path):
    from tools.seed_completion_golden import draft_label, harvest
    records = [
        {'role': 'assistant', 'content': 'Let me read the file.', 'function_call': None},
        {'role': 'assistant', 'content': '', 'function_call': {'name': 'read_file'}},
        {'role': 'assistant', 'content': 'Done. ' + 'Evidence summary. ' * 20, 'function_call': None},
        {'role': 'user', 'content': 'next'},
    ]
    assert draft_label(records, 0)[0] == 'incomplete'
    assert draft_label(records, 2)[0] == 'completed'
    log = tmp_path / 'synth_A_20261230.jsonl'
    log.write_text('\n'.join(json.dumps(r) for r in records) + '\n', encoding='utf-8')
    cases = harvest(str(tmp_path), target_completed=1, target_incomplete=1)
    assert {c['expected_verdict'] for c in cases} == {'completed', 'incomplete'}
    assert all('DRAFT' in c['notes'] for c in cases)
