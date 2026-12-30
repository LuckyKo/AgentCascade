"""Active A/B shadow-eval tests: stubbed executor and pairwise judge, no
LLM calls. Run: pytest tests/test_ab_shadow_eval.py -n 2"""
import os

import pytest

from agent_cascade import settings
from agent_cascade.ab_shadow_eval import (
    DISABLED, HOLD, INCONCLUSIVE, SHIP, SHIP_CANARY, ShadowEvalRow,
    decide_verdict, execute_arms, grade_deterministic, run_shadow_eval,
    score,
)
from agent_cascade.dna_cohort import CANARY_ROLLBACK_TRIGGERS


def make_tasks(n, open_ended=0):
    tasks = [{'id': f't{i}', 'expected': f'ok-{i}'} for i in range(n)]
    tasks += [{'id': f'open-{i}'} for i in range(open_ended)]
    return tasks


def stub_executor(pass_ids, calls=None, tool_acc=None):
    def executor(task, arm, temperature=None):
        if calls is not None:
            calls.append((task['id'], arm, temperature))
        ok = (task['id'], arm) in pass_ids
        return {'output': task.get('expected', 'open') if ok else 'wrong',
                'cost': 1.0, 'latency_ms': 10,
                'tool_acc': (tool_acc or {}).get(arm, 0.9)}
    return executor


def pass_set(arms, counts, n):
    """counts[arm] = number of the first `n` tasks that arm passes."""
    return {(f't{i}', arm) for arm in arms for i in range(counts[arm])}


ARMS = ('control', 'candidate')


def test_ship_on_positive_delta():
    tasks = make_tasks(12)
    result = run_shadow_eval(tasks, ARMS, stub_executor(pass_set(ARMS, {'control': 6, 'candidate': 11}, 12)),
                             enabled=True, suite_id='s1')
    assert result.status == SHIP and result.decision.status == SHIP
    assert result.n_paired == 12
    assert result.rows[0].task_success == pytest.approx(0.5)
    assert result.rows[1].task_success == pytest.approx(11 / 12)


def test_hold_on_regression():
    tasks = make_tasks(12)
    result = run_shadow_eval(tasks, ARMS, stub_executor(pass_set(ARMS, {'control': 11, 'candidate': 6}, 12)),
                             enabled=True)
    assert result.status == HOLD and result.decision.status == HOLD


def test_ship_canary_on_marginal_delta():
    tasks = make_tasks(30)
    result = run_shadow_eval(tasks, ARMS, stub_executor(pass_set(ARMS, {'control': 15, 'candidate': 16}, 30)),
                             enabled=True)
    assert result.status == SHIP_CANARY
    assert result.decision.canary_triggers == CANARY_ROLLBACK_TRIGGERS


def test_ship_canary_blocked_by_canary_trigger():
    tasks = make_tasks(30)
    ex = stub_executor(pass_set(ARMS, {'control': 15, 'candidate': 16}, 30),
                       tool_acc={'control': 0.90, 'candidate': 0.84})
    result = run_shadow_eval(tasks, ARMS, ex, enabled=True)
    assert result.status == HOLD
    assert CANARY_ROLLBACK_TRIGGERS[0] in result.decision.canary_triggers


def test_inconclusive_below_min_n():
    tasks = make_tasks(5)
    result = run_shadow_eval(tasks, ARMS, stub_executor(pass_set(ARMS, {'control': 1, 'candidate': 5}, 5)),
                             enabled=True)
    assert result.status == INCONCLUSIVE and result.n_paired == 5


def test_temp_zero_passed_to_executor():
    calls = []
    run_shadow_eval(make_tasks(3), ARMS,
                    stub_executor(set(), calls), enabled=True, max_tasks=3)
    assert calls and all(temp == 0 for _tid, _arm, temp in calls)


def test_cache_hit_skips_executor():
    cache, calls = {}, []
    ex = stub_executor(pass_set(ARMS, {'control': 1, 'candidate': 1}, 2), calls)
    execute_arms(make_tasks(2), ARMS, ex, cache=cache)
    first = len(calls)
    execute_arms(make_tasks(2), ARMS, ex, cache=cache)
    assert first == 4 and len(calls) == first  # second run: zero executor calls


def test_deterministic_grader_wins_over_judge():
    seen = []
    run_shadow_eval(make_tasks(12), ARMS,
                    stub_executor(pass_set(ARMS, {'control': 6, 'candidate': 11}, 12)),
                    enabled=True, pairwise_judge=lambda a, b: seen.append(1) or 'b')
    assert seen == []


def test_warn_only_when_judge_not_healthy():
    tasks = make_tasks(12, open_ended=3)
    ex = stub_executor(pass_set(ARMS, {'control': 6, 'candidate': 12}, 12))
    result = run_shadow_eval(tasks, ARMS, ex, enabled=True,
                             judge_trust_fn=lambda: 'DRIFTED',
                             pairwise_judge=lambda a, b: 'b')
    assert result.warn_only is True
    assert result.status == INCONCLUSIVE and result.decision.warn_only is True


def test_healthy_judge_allows_ship():
    tasks = make_tasks(12, open_ended=3)
    ex = stub_executor(pass_set(ARMS, {'control': 6, 'candidate': 12}, 12))
    result = run_shadow_eval(tasks, ARMS, ex, enabled=True,
                             judge_trust_fn=lambda: 'HEALTHY',
                             pairwise_judge=lambda a, b: 'b')
    assert result.status == SHIP and result.warn_only is False


def test_inconclusive_excluded_from_denominators():
    tasks = make_tasks(12, open_ended=3)
    ex = stub_executor(pass_set(ARMS, {'control': 6, 'candidate': 12}, 12))
    result = run_shadow_eval(tasks, ARMS, ex, enabled=True)
    for row in result.rows:
        assert row.task_inconclusive == 3
        assert row.n_tasks == 15
    assert result.rows[0].task_success == pytest.approx(0.5)  # 6/12, not 6/15
    assert result.n_paired == 12


def test_default_off_no_op(monkeypatch):
    monkeypatch.setattr(settings, 'AB_SHADOW_EVAL_ENABLED', False)
    calls = []
    result = run_shadow_eval(make_tasks(4), ARMS, stub_executor(set(), calls), enabled=None)
    assert result.status == DISABLED and result.disabled is True
    assert result.rows == () and calls == []


def test_flag_default_off():
    if os.getenv('AGENT_CASCADE_AB_SHADOW_EVAL_ENABLED') is not None:
        pytest.skip('env override set')
    assert settings.AB_SHADOW_EVAL_ENABLED is False


def test_grade_deterministic_variants():
    assert grade_deterministic({'expected': 'x'}, {'output': 'x'}) is True
    assert grade_deterministic({'expected': 'x'}, 'y') is False
    assert grade_deterministic({'id': 'o'}, 'anything') is None
    assert grade_deterministic({'grader': lambda t, r: r == 'ok'}, 'ok') is True
    assert grade_deterministic({'grader': lambda t, r: None}, 'ok') is None


def test_subset_cap_bounds_tasks():
    result = run_shadow_eval(make_tasks(20), ARMS, stub_executor(set()),
                             enabled=True, max_tasks=5)
    assert all(row.n_tasks == 5 for row in result.rows)


def test_decide_verdict_warn_only_never_canary():
    row = lambda ok: ShadowEvalRow('a', 's', 20, ok, 0, 0.9, 1.0, 10.0)
    decision = decide_verdict(row(0.5), row(0.52), n_paired=20, warn_only=True)
    assert decision.status in (HOLD, INCONCLUSIVE)
