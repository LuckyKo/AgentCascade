"""Judge guard: standing agreement-rate health check for the completion judge.

The guarded asset is ``classify_completion`` (``skills.selector``), which is
never modified here. This module measures, off the turn hot path, how often
the judge agrees with a frozen, human-labeled gold set, and reduces each
measurement to a trust status (HEALTHY / DRIFTED / RECALIBRATE) that other
subsystems can consult via :func:`judge_trust`.

Contract mirrors the dna_cohort module: pure stdlib, no LLM calls at analysis
time (measurement only, inside the scheduled batch path), single-flight, and
default-off at the scheduler level. Thresholds are provisional until a first
real measurement run calibrates them against a human-confirmed gold set.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .skills import selector as _selector
from .skills.selector import classify_completion, resolve_endpoints

# ---------------------------------------------------------------------------
# Single source of truth: frozen gold-set hash and every guard threshold.
# The gold-set hash is a HUMAN policy decision once labels are confirmed; it
# is never rotated at runtime. A hash mismatch fails the load loudly.
# ---------------------------------------------------------------------------
JUDGE_ID = 'completion-v1'
GOLDEN_SET_HASH: str = '70c1c1ce7797c847'  # sha256(file bytes)[:16] of the frozen fixture
DEFAULT_GOLDEN_PATH = Path(__file__).resolve().parent.parent / 'tests' / 'fixtures' / 'completion_golden.jsonl'
_GUARD_LOCK = threading.Lock()
_IN_PROGRESS = 'judge guard: a run is already in progress; result will not double-measure.'
_PROBE_TEXT = 'Judge guard rubric probe.'


def _env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


def _env_int(name, default):
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return int(default)


JUDGE_GUARD_THRESHOLDS: dict[str, float] = {
    'JUDGE_AGREE_FLOOR': _env_float('AGENT_CASCADE_JUDGE_AGREE_FLOOR', 80.0),
    'JUDGE_DRIFT_PTS': _env_float('AGENT_CASCADE_JUDGE_DRIFT_PTS', 10.0),
    'JUDGE_SELF_CONSISTENCY_K': _env_int('AGENT_CASCADE_JUDGE_SELF_CONSISTENCY_K', 0),
    'JUDGE_MIN_GOLD': _env_int('AGENT_CASCADE_JUDGE_MIN_GOLD', 15),
}

HEALTHY = 'HEALTHY'
DRIFTED = 'DRIFTED'
RECALIBRATE = 'RECALIBRATE'


# ---------------------------------------------------------------------------
# Typed result dataclasses (pure, comparable -> unit-testable).
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class JudgeHealthRow:
    """One measurement of the judge against the gold set."""
    judge_id: str
    model: str
    rubric_hash: str
    n_gold: int
    agreement_rate: float        # primary, 0.0-1.0
    self_consistency_mean: float | None  # None until k-sampling ships (v2)
    measured_at: str
    status: str


@dataclass(frozen=True)
class JudgeHealthDecision:
    """Outcome of :func:`evaluate_health`."""
    status: str
    failing: tuple[str, ...]
    reasoning: str


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Gold set
# ---------------------------------------------------------------------------
def load_golden_set(path=DEFAULT_GOLDEN_PATH) -> tuple[list[dict], str]:
    """Parse the JSONL gold set and verify its frozen content hash.

    Returns ``(cases, hash)`` where ``hash`` is ``sha256(file bytes)[:16]``.
    When :data:`GOLDEN_SET_HASH` is set and the on-disk hash differs, raises
    ``ValueError`` — the fixture is never auto-rotated to match.
    """
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    if GOLDEN_SET_HASH and digest != GOLDEN_SET_HASH:
        raise ValueError(
            f'golden set hash mismatch: on-disk {digest} != frozen {GOLDEN_SET_HASH} '
            f'({path}); re-label and re-freeze the hash explicitly')
    cases = []
    for line in raw.decode('utf-8').splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases, digest


# ---------------------------------------------------------------------------
# Measurement
# ---------------------------------------------------------------------------
def rubric_fingerprint(pool) -> str:
    """Hash the rubric actually sent to the decision model for the judge.

    Spies on ``selector.ask_decision_model`` for one probe
    :func:`classify_completion` call and hashes the canonical JSON of the
    captured ``instructions`` / ``criteria`` / ``question_key``. The spy is
    thread-local by construction: only calls made on the calling thread are
    recorded (``threading.get_ident``), so concurrent turn-path calls from
    other threads cannot contaminate the fingerprint. The guarded asset is
    unmodified; the original function is restored in a ``finally``.

    Returns ``''`` when no verdict call was captured (e.g. no endpoints).
    """
    captured: list[dict] = []
    my_thread = threading.get_ident()
    original = _selector.ask_decision_model

    def spy(endpoint, model, state, question_key, instructions, criteria, **kwargs):
        if threading.get_ident() == my_thread and question_key == 'verdict':
            captured.append({'instructions': instructions,
                             'criteria': criteria,
                             'question_key': question_key})
        return original(endpoint, model, state, question_key, instructions, criteria, **kwargs)

    _selector.ask_decision_model = spy
    try:
        classify_completion(pool, _PROBE_TEXT)
    except Exception:  # noqa: BLE001 — no captured rubric -> '' below
        pass
    finally:
        _selector.ask_decision_model = original
    if not captured:
        return ''
    payload = json.dumps(captured[-1], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def measure_judge(pool, cases, k=0) -> dict:
    """Measure agreement of :func:`classify_completion` over ``cases``.

    ``classify_completion`` is looked up as a module global so tests can
    monkeypatch ``judge_guard.classify_completion``. A verdict of ``None``
    (abstention / fail-open) counts as disagreement. ``self_consistency_mean``
    stays ``None`` in v1: the decision envelope sends no temperature, so
    k-sampling would be degenerate; ``k`` is accepted for the v2 signature.
    """
    verdicts = []
    for case in cases:
        verdict = classify_completion(pool, case.get('state_text', ''))
        verdicts.append(verdict)
    n_gold = len(cases)
    agreed = sum(1 for case, verdict in zip(cases, verdicts)
                 if verdict == case.get('expected_verdict'))
    return {
        'n_gold': n_gold,
        'agreement_rate': (agreed / n_gold) if n_gold else 0.0,
        'self_consistency_mean': None,
        'agreements': agreed,
        'abstentions': sum(1 for v in verdicts if v is None),
        'verdicts': verdicts,
    }


# ---------------------------------------------------------------------------
# Health state machine (pure)
# ---------------------------------------------------------------------------
def evaluate_health(meas, history=(), thresholds=None) -> JudgeHealthDecision:
    """Reduce one measurement to a trust status.

    ``history`` is the last two stored rows (oldest first); ``prev_row`` alone
    is insufficient because recalibration exit needs two consecutive passing
    measurements. ``meas`` may carry ``model`` / ``rubric_hash``; a change vs
    the latest row re-anchors the baseline as RECALIBRATE (human-initiated
    re-labels set ``meas['recalibrate']``). Below ``JUDGE_MIN_GOLD`` the
    prior status is kept. Every delta is paired with N in the reasoning.
    """
    th = dict(JUDGE_GUARD_THRESHOLDS)
    if thresholds:
        th.update(thresholds)
    floor = float(th['JUDGE_AGREE_FLOOR'])
    drift_pts = float(th['JUDGE_DRIFT_PTS'])
    min_gold = int(th['JUDGE_MIN_GOLD'])

    rows = [r for r in (history or ()) if isinstance(r, JudgeHealthRow)]
    last = rows[-1] if rows else None
    n = int(meas.get('n_gold', 0))
    agreement_pct = float(meas.get('agreement_rate', 0.0)) * 100.0

    if n < min_gold:
        prior = last.status if last else HEALTHY
        return JudgeHealthDecision(
            prior, ('small_n',),
            f'n={n} < JUDGE_MIN_GOLD={min_gold}: keeping prior status {prior}')

    change = bool(meas.get('recalibrate')) or (
        last is not None and (
            (meas.get('model') not in (None, '') and meas.get('model') != last.model)
            or (meas.get('rubric_hash') not in (None, '') and meas.get('rubric_hash') != last.rubric_hash)))
    recalibrating = change or (last is not None and last.status == RECALIBRATE)

    def _passing(baseline_pct):
        return agreement_pct >= floor and (
            baseline_pct is None or baseline_pct - agreement_pct < drift_pts)

    if recalibrating:
        # A fresh change re-anchors: do not drift-check against the old
        # baseline. Only while already recalibrating does the last row
        # become the (provisional) baseline.
        fresh_anchor = change and (last is None or last.status != RECALIBRATE)
        baseline_pct = None if fresh_anchor else (
            last.agreement_rate * 100.0 if last else None)
        if _passing(baseline_pct):
            # Two consecutive confirmations after the re-anchor: the anchor
            # row plus one passing recalibration row in history, plus this
            # passing measurement, exits. Count trailing passing RECALIBRATE
            # rows in history (last two only); the current passing measurement
            # is the second confirmation only when history already holds two.
            trailing = 0
            for r in reversed(rows):
                if r.status == RECALIBRATE and r.agreement_rate * 100.0 >= floor:
                    trailing += 1
                else:
                    break
            if not change and trailing >= 2:
                return JudgeHealthDecision(
                    HEALTHY, (),
                    f'recalibration confirmed: {trailing + 1} consecutive passing '
                    f'measurements, agreement={agreement_pct:.1f}% (n={n})')
            return JudgeHealthDecision(
                RECALIBRATE, ('recalibrating',),
                f're-anchoring baseline after model/rubric change: '
                f'agreement={agreement_pct:.1f}% (n={n}), confirmation '
                f'{min(trailing, 2)}/2')
        failing = ('agree_floor',) if agreement_pct < floor else ('drift',)
        return JudgeHealthDecision(
            DRIFTED, failing,
            f'during recalibration agreement={agreement_pct:.1f}% (n={n}) vs '
            f'floor={floor:g}% / drift>={drift_pts:g} pts')

    baseline = next((r for r in reversed(rows) if r.status == HEALTHY), None)
    if agreement_pct < floor:
        return JudgeHealthDecision(
            DRIFTED, ('agree_floor',),
            f'agreement={agreement_pct:.1f}% < floor={floor:g}% (n={n})')
    if baseline is not None:
        baseline_pct = baseline.agreement_rate * 100.0
        if baseline_pct - agreement_pct >= drift_pts:
            return JudgeHealthDecision(
                DRIFTED, ('drift',),
                f'agreement dropped {baseline_pct - agreement_pct:.1f} pts '
                f'({baseline_pct:.1f}% -> {agreement_pct:.1f}%) >= {drift_pts:g} '
                f'pts (n={n})')
    return JudgeHealthDecision(
        HEALTHY, (), f'agreement={agreement_pct:.1f}% (n={n})')


# ---------------------------------------------------------------------------
# Store: one JSON line per measurement in <telemetry_dir>/judge_health.jsonl
# ---------------------------------------------------------------------------
def _store_path(store) -> Path:
    if store is None:
        try:
            from . import settings
            store = os.path.join(settings.DEFAULT_WORKSPACE, 'telemetry')
        except Exception:  # noqa: BLE001 — fall back to a local dir
            store = 'telemetry'
    path = Path(store)
    return path if path.suffix == '.jsonl' else path / 'judge_health.jsonl'


def append_row(row: JudgeHealthRow, store) -> None:
    path = _store_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a', encoding='utf-8', newline='\n') as fh:
        fh.write(json.dumps(asdict(row), ensure_ascii=False) + '\n')


def recent_rows(store, limit=2) -> list[JudgeHealthRow]:
    """Last ``limit`` rows, oldest first; unparseable lines are skipped."""
    path = _store_path(store)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(JudgeHealthRow(**json.loads(line)))
        except (json.JSONDecodeError, TypeError):
            continue
    return rows[-limit:] if limit else rows


def latest_row(store) -> JudgeHealthRow | None:
    rows = recent_rows(store, limit=1)
    return rows[0] if rows else None


def judge_trust(judge_id=JUDGE_ID, store=None) -> str:
    """Latest trust status for ``judge_id``; HEALTHY when no row exists yet."""
    row = latest_row(store)
    if row is None or row.judge_id != judge_id:
        return HEALTHY
    return row.status


# ---------------------------------------------------------------------------
# Orchestrator (single-flight)
# ---------------------------------------------------------------------------
def run_judge_guard(store, *, dry_run=False, pool=None, cases=None,
                    golden_path=DEFAULT_GOLDEN_PATH) -> str:
    """Measure the judge once and append a :class:`JudgeHealthRow`.

    Skips (no row, no LLM calls) when there is no pool or no usable
    ``skill_selector`` endpoint. ``dry_run=True`` evaluates but appends
    nothing. Returns the decision status, or the in-progress sentinel.
    """
    if not _GUARD_LOCK.acquire(blocking=False):
        return _IN_PROGRESS
    try:
        if cases is None:
            cases, _golden_hash = load_golden_set(golden_path)
        if pool is None:
            return 'judge guard: no pool; skipped'
        endpoints = resolve_endpoints(pool, 'skill_selector', log_prefix='JUDGE-GUARD')
        if not endpoints:
            return 'judge guard: no usable skill_selector endpoint; skipped'
        model = getattr(endpoints[0], 'model', '') or ''
        meas = measure_judge(pool, cases)
        meas['model'] = model
        meas['rubric_hash'] = rubric_fingerprint(pool)
        decision = evaluate_health(meas, recent_rows(store, limit=2))
        row = JudgeHealthRow(
            judge_id=JUDGE_ID, model=model, rubric_hash=meas['rubric_hash'],
            n_gold=meas['n_gold'], agreement_rate=meas['agreement_rate'],
            self_consistency_mean=None, measured_at=_now_utc_iso(),
            status=decision.status)
        if not dry_run:
            append_row(row, store)
        return decision.status
    finally:
        _GUARD_LOCK.release()
