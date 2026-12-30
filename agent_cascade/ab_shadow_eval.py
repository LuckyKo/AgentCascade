"""Active A/B shadow-eval: execute both arms on a bounded task subset,
score paired task success, and reduce to a verdict mirroring the
promotion-gate shape (INCONCLUSIVE / HOLD / SHIP / SHIP-CANARY).

Reuse contract (no parallel APIs invented here):
- Verdict shape and min-N discipline mirror ``dna_cohort.run_gate`` /
  ``_evaluate_gates``: below the poolable floor the only honest verdict
  is INCONCLUSIVE, and every delta is always paired with its N.
- The canary guard reuses ``dna_cohort.CANARY_ROLLBACK_TRIGGERS`` verbatim.
- Open-ended pairwise verdicts are warn-only until the judge guard
  reports HEALTHY via ``judge_guard.judge_trust``; warn-only evidence
  can never yield SHIP or SHIP-CANARY.
- ``telemetry`` has no generic JSONL row emitter that fits a per-arm
  aggregate (its recorders are turn/LLM/tool-scoped), so
  :class:`ShadowEvalRow` is kept serializable (``dataclasses.asdict`` /
  JSON) and emitted by the caller, mirroring ``judge_guard.append_row``.
  This module itself writes nothing unless ``cache_path`` is given.

Pure stdlib; no LLM calls at analysis time. Both arms are executed at
``temperature=0`` through an injected ``executor`` callable, so the
module is fully unit-testable with stubs. Production wiring of the
executor/judge is out of scope here.
"""
from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, replace
from pathlib import Path

from .dna_cohort import CANARY_ROLLBACK_TRIGGERS, GATE_THRESHOLDS
from .judge_guard import HEALTHY

# ---------------------------------------------------------------------------
# Verdicts and thresholds. min-N reuses the dna_cohort poolable floor;
# the regression floor reuses the dna_cohort quality-floor magnitude.
# ---------------------------------------------------------------------------
INCONCLUSIVE = 'INCONCLUSIVE'
HOLD = 'HOLD'
SHIP = 'SHIP'
SHIP_CANARY = 'SHIP-CANARY'
DISABLED = 'DISABLED'

DEFAULT_MAX_TASKS = 50  # bounded regression-critical subset per change

SHADOW_THRESHOLDS: dict[str, float] = {
    'min_n': float(GATE_THRESHOLDS['P1_min_N']),
    'regression_pts': -abs(GATE_THRESHOLDS['GH2_tool_acc_floor_pts']),
    'ship_delta_pts': 5.0,     # paired pass-rate delta needed for a full SHIP
    'canary_cost_cap_pct': 25.0,  # mirrors the canary cost rollback trigger
    'canary_tool_acc_floor_pts': -abs(GATE_THRESHOLDS['GH2_tool_acc_floor_pts']),
}


# ---------------------------------------------------------------------------
# Typed result dataclasses (pure, comparable -> unit-testable).
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ShadowEvalRow:
    """One arm's aggregate over the bounded subset. Serializable."""
    arm: str
    suite_id: str
    n_tasks: int
    task_success: float        # pass rate over decisive tasks only, 0.0-1.0
    task_inconclusive: int     # low-confidence tasks, excluded from denominators
    tool_acc: float            # mean per-response tool accuracy, fraction 0.0-1.0 (0.0 when unreported)
    cost_per_task: float
    latency_p50_ms: float
    warn_only: bool = False    # True when pairwise-judge evidence is untrusted


@dataclass(frozen=True)
class ShadowEvalDecision:
    """Outcome of :func:`decide_verdict`, mirroring ``dna_cohort.GateDecision``."""
    status: str
    failing: tuple[str, ...]
    reasoning: str
    deltas: dict[str, tuple[float, float]]  # metric -> (candidate, control)
    warn_only: bool = False
    canary_triggers: tuple[str, ...] = ()  # verbatim CANARY_ROLLBACK_TRIGGERS met


@dataclass(frozen=True)
class ShadowEvalResult:
    """Outcome of :func:`run_shadow_eval`."""
    status: str
    rows: tuple[ShadowEvalRow, ...]  # (control, candidate); empty when disabled
    decision: ShadowEvalDecision | None
    n_paired: int
    delta_pts: float
    warn_only: bool = False
    disabled: bool = False


# ---------------------------------------------------------------------------
# Grading
# ---------------------------------------------------------------------------
def _field(task, name, default=None):
    if isinstance(task, dict):
        return task.get(name, default)
    return getattr(task, name, default)


def _output_of(response):
    if isinstance(response, dict) and 'output' in response:
        return response['output']
    return response


def grade_deterministic(task, response) -> bool | None:
    """Deterministic grade: ``True``/``False``, or ``None`` when inconclusive.

    A ``grader`` callable on the task wins (called ``grader(task, response)``;
    a non-bool / raising grader is inconclusive, never a pass). Without one,
    an ``expected`` field means exact-match on the response output. Tasks
    with neither are open-ended: ``None`` here, pairwise-judged upstream.
    """
    grader = _field(task, 'grader')
    if callable(grader):
        try:
            result = grader(task, response)
        except Exception:  # noqa: BLE001 — a broken grader is inconclusive
            return None
        return result if isinstance(result, bool) else None
    expected = _field(task, 'expected', _MISSING)
    if expected is not _MISSING:
        return _output_of(response) == expected
    return None


class _Missing:
    pass


_MISSING = _Missing()


# ---------------------------------------------------------------------------
# Execution (both arms, temp=0, cached)
# ---------------------------------------------------------------------------
def _task_key(task) -> str:
    tid = _field(task, 'id')
    if tid is not None:
        return str(tid)
    parts = []
    if isinstance(task, dict):
        for key in sorted(task):
            value = task[key]
            if callable(value):
                continue
            try:
                parts.append(f'{key}={json.dumps(value, sort_keys=True, default=str)}')
            except Exception:  # noqa: BLE001
                parts.append(f'{key}={value!r}')
    else:
        parts.append(repr(task))
    return '|'.join(parts) or repr(id(task))


def _cache_get(cache, key):
    if cache is None:
        return _MISSING
    try:
        return cache[key]
    except Exception:  # noqa: BLE001 — a malformed cache is a miss
        return _MISSING


def _cache_put(cache, key, value) -> None:
    if cache is not None:
        cache[key] = value


def _load_cache(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cache(path, cache) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(cache, ensure_ascii=False), encoding='utf-8')


def _normalize_response(raw) -> dict:
    """Coerce an executor return (plain output or dict) to a uniform record."""
    if isinstance(raw, dict):
        out = dict(raw)
        out.setdefault('output', raw.get('response', raw.get('text', '')))
        return out
    return {'output': raw}


def execute_arms(tasks, arms, executor, *, judge_trust_fn=None,
                 pairwise_judge=None, cache=None, cache_path=None,
                 models=None, suite_id='') -> dict:
    """Run every task through every arm at ``temperature=0``.

    ``executor`` is called as ``executor(task, arm, temperature=0)``.
    ``models`` maps arm -> model name for the cache key (default: arm name).
    ``cache`` is an in-memory dict keyed by ``(task, arm, model)``; a hit
    skips the executor call. ``cache_path`` additionally loads/saves that
    dict as JSON (only when given). Returns ``{arm: [response records]}``
    aligned with ``tasks``; each record carries ``grade`` (bool|None) and,
    for open-ended tasks, ``pairwise`` (``'a'``/``'b'``/``'tie'``/``None``).
    """
    if len(arms) != 2:
        raise ValueError('shadow-eval needs exactly two arms (control, candidate)')
    if cache_path:
        cache = _load_cache(cache_path)
    models = models or {}
    if judge_trust_fn is None:
        from .judge_guard import judge_trust as _default_trust
        judge_trust_fn = _default_trust
    judge_used = False
    per_arm: dict[str, list[dict]] = {arm: [] for arm in arms}

    for task in tasks:
        records = []
        for arm in arms:
            key = (_task_key(task), arm, str(models.get(arm, arm)))
            cached = _cache_get(cache, key)
            if cached is not _MISSING:
                record = _normalize_response(cached)
            else:
                record = _normalize_response(executor(task, arm, temperature=0))
                # Cache only executor output; grade/pairwise are derived
                # per run and must be recomputed on every hit.
                _cache_put(cache, key, {k: v for k, v in record.items()
                                        if k not in ('grade', 'pairwise')})
            record['grade'] = grade_deterministic(task, record)
            records.append(record)
            per_arm[arm].append(record)
        if pairwise_judge is not None and any(r['grade'] is None for r in records):
            judge_used = True
            verdict = pairwise_judge(records[0], records[1])
            per_arm[arms[0]][-1]['pairwise'] = verdict
            per_arm[arms[1]][-1]['pairwise'] = verdict
    if cache_path:
        _save_cache(cache_path, cache)
    return {'arms': per_arm, 'judge_used': judge_used,
            'trust': judge_trust_fn(), 'suite_id': suite_id}


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def _p50(values) -> float:
    return float(statistics.median(values)) if values else 0.0


def score_arm(arm: str, records, suite_id: str, *, warn_only: bool) -> ShadowEvalRow:
    decisive = [r for r in records if r.get('grade') is not None]
    success = (sum(1 for r in decisive if r['grade'] is True) / len(decisive)
               if decisive else 0.0)
    tool_vals = [float(r['tool_acc']) for r in records if isinstance(r.get('tool_acc'), (int, float))]
    return ShadowEvalRow(
        arm=arm, suite_id=suite_id, n_tasks=len(records),
        task_success=success,
        task_inconclusive=len(records) - len(decisive),
        tool_acc=(sum(tool_vals) / len(tool_vals)) if tool_vals else 0.0,
        cost_per_task=(sum(float(r.get('cost', 0.0) or 0.0) for r in records) / len(records)
                       if records else 0.0),
        latency_p50_ms=_p50([float(r['latency_ms']) for r in records
                             if isinstance(r.get('latency_ms'), (int, float))]),
        warn_only=warn_only,
    )


def score(executed: dict, arms, *, suite_id: str = '') -> tuple[ShadowEvalRow, ShadowEvalRow, int, float | None]:
    """Score both arms; returns ``(control_row, candidate_row, n_paired, win_rate)``.

    ``n_paired`` counts tasks decisive in BOTH arms (the delta's N).
    Inconclusive tasks are excluded from pass-rate denominators but counted
    in each row's ``task_inconclusive``. ``win_rate`` is the candidate's
    share of decisive pairwise verdicts, or ``None`` when no pairwise
    verdict was rendered.
    """
    warn_only = bool(executed.get('judge_used')) and executed.get('trust') != HEALTHY
    rows = tuple(score_arm(arm, executed['arms'][arm], suite_id, warn_only=warn_only)
                 for arm in arms)
    # Paired denominators: task_success is computed over tasks decisive in
    # BOTH arms, so the delta's N is exactly the denominator of both rates.
    paired_idx = [i for i in range(len(executed['arms'][arms[0]]))
                  if executed['arms'][arms[0]][i].get('grade') is not None
                  and executed['arms'][arms[1]][i].get('grade') is not None]
    n_paired = len(paired_idx)
    if paired_idx:
        rows = tuple(replace(row, task_success=(
            sum(1 for i in paired_idx if executed['arms'][arm][i]['grade'] is True)
            / n_paired)) for arm, row in zip(arms, rows))
    pairwise = [r.get('pairwise') for r in executed['arms'][arms[0]]
                if r.get('pairwise') in ('a', 'b')]
    win_rate = (sum(1 for v in pairwise if v == 'b') / len(pairwise)
                if pairwise else None)
    return rows[0], rows[1], n_paired, win_rate


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------
def canary_triggers_met(control: ShadowEvalRow, candidate: ShadowEvalRow,
                        thresholds: dict | None = None) -> tuple[str, ...]:
    """Which verbatim ``CANARY_ROLLBACK_TRIGGERS`` entries the rows evidence.

    Numerics come from ``SHADOW_THRESHOLDS`` (single dict, mirroring
    dna_cohort). The cost trigger's "unoffset" qualifier is dropped:
    ``ShadowEvalRow`` carries no count metrics to compute an efficiency
    release, so >= cap always flags (HOLD-safe direction).
    """
    th = dict(SHADOW_THRESHOLDS) if thresholds is None else dict(thresholds)
    met = []
    if (candidate.tool_acc - control.tool_acc) * 100.0 <= th['canary_tool_acc_floor_pts']:
        met.append(CANARY_ROLLBACK_TRIGGERS[0])
    if control.cost_per_task and (candidate.cost_per_task - control.cost_per_task) / control.cost_per_task * 100 >= th['canary_cost_cap_pct']:
        met.append(CANARY_ROLLBACK_TRIGGERS[2])
    return tuple(met)


def decide_verdict(control: ShadowEvalRow, candidate: ShadowEvalRow, *,
                   n_paired: int, warn_only: bool = False,
                   thresholds: dict | None = None) -> ShadowEvalDecision:
    """INCONCLUSIVE below min-N; HOLD on regression or on a marginal
    positive that trips a canary trigger; SHIP on a positive delta
    clearing the ship bar (triggers recorded as post-ship watch rules);
    SHIP-CANARY on a marginal positive. Warn-only judge evidence caps
    at HOLD/INCONCLUSIVE. Regression uses <= (one point stricter than
    dna_cohort's G-H2 strict <; HOLD-safe direction).
    """
    th = dict(SHADOW_THRESHOLDS) if thresholds is None else dict(thresholds)
    delta_pts = (candidate.task_success - control.task_success) * 100.0
    deltas = {m: (getattr(candidate, m), getattr(control, m))
              for m in ('task_success', 'tool_acc', 'cost_per_task', 'latency_p50_ms')}
    triggers = canary_triggers_met(control, candidate, th)
    if n_paired < th['min_n']:
        return ShadowEvalDecision(
            INCONCLUSIVE, (f'N<{int(th['min_n'])}',),
            f'{n_paired} paired decisive tasks < min-N {int(th['min_n'])}; '
            f'delta {delta_pts:+.1f}pts is not evidence yet (N paired with delta).',
            deltas, warn_only=warn_only)
    if delta_pts <= th['regression_pts']:
        return ShadowEvalDecision(
            HOLD, ('regression',),
            f'candidate task_success {delta_pts:+.1f}pts vs control (n={n_paired}); regression.',
            deltas, warn_only=warn_only, canary_triggers=triggers)
    if warn_only:
        return ShadowEvalDecision(
            INCONCLUSIVE, ('warn-only-judge',),
            f'delta {delta_pts:+.1f}pts (n={n_paired}) rests on untrusted judge evidence; '
            'warn-only until the judge reports HEALTHY.',
            deltas, warn_only=True)
    if delta_pts >= th['ship_delta_pts']:
        return ShadowEvalDecision(
            SHIP, (),
            f'candidate task_success {delta_pts:+.1f}pts vs control (n={n_paired}).',
            deltas, warn_only=False, canary_triggers=triggers)
    if delta_pts > 0 and triggers:
        return ShadowEvalDecision(
            HOLD, tuple(f'canary:{t}' for t in triggers),
            f'marginal delta {delta_pts:+.1f}pts (n={n_paired}) but canary trigger(s): '
            + '; '.join(triggers) + '.',
            deltas, warn_only=False, canary_triggers=triggers)
    if delta_pts > 0:
        return ShadowEvalDecision(
            SHIP_CANARY, (),
            f'marginal positive delta {delta_pts:+.1f}pts (n={n_paired}); '
            'ship as canary under the rollback triggers.',
            deltas, warn_only=False, canary_triggers=CANARY_ROLLBACK_TRIGGERS)
    return ShadowEvalDecision(
        HOLD, ('no-improvement',),
        f'candidate task_success {delta_pts:+.1f}pts vs control (n={n_paired}); no improvement.',
        deltas, warn_only=warn_only, canary_triggers=triggers)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def _enabled(enabled) -> bool:
    if enabled is not None:
        return bool(enabled)
    try:
        from . import settings
        return bool(getattr(settings, 'AB_SHADOW_EVAL_ENABLED', False))
    except Exception:  # noqa: BLE001 — settings absent = default off
        return False


def run_shadow_eval(tasks, arms, executor, *, enabled=None, judge_trust_fn=None,
                    pairwise_judge=None, cache=None, cache_path=None,
                    suite_id='', max_tasks: int = DEFAULT_MAX_TASKS,
                    thresholds: dict | None = None, models=None) -> ShadowEvalResult:
    """Execute -> score -> verdict over ``tasks[:max_tasks]`` (the bounded
    regression-critical subset). Default-off: when the
    ``AB_SHADOW_EVAL_ENABLED`` setting is off (and ``enabled`` is not
    explicitly truthy) returns the DISABLED sentinel with no executor calls.
    """
    if not _enabled(enabled):
        return ShadowEvalResult(DISABLED, (), None, 0, 0.0, disabled=True)
    subset = list(tasks)[:max_tasks] if max_tasks is not None else list(tasks)
    executed = execute_arms(subset, arms, executor, judge_trust_fn=judge_trust_fn,
                            pairwise_judge=pairwise_judge, cache=cache,
                            cache_path=cache_path, models=models, suite_id=suite_id)
    control, candidate, n_paired, _win_rate = score(executed, arms, suite_id=suite_id)
    warn_only = control.warn_only or candidate.warn_only
    decision = decide_verdict(control, candidate, n_paired=n_paired,
                              warn_only=warn_only, thresholds=thresholds)
    return ShadowEvalResult(
        decision.status, (control, candidate), decision, n_paired,
        (candidate.task_success - control.task_success) * 100.0,
        warn_only=warn_only, disabled=False)
