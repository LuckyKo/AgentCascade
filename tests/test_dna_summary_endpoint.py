"""BUG_0528 — compact per-DNA-version telemetry aggregation.

Covers the two seams that carry real logic: ``aggregate_dna_summary`` (group-by
+ ghost filter + token/cost rollup + time-range) and ``_map_dna_gate_status``
(4-state ladder). The HTTP route is a thin wrapper (scan + cache) over these and
is validated indirectly here; the endpoint's degradation/cache is a module-level
concern tested by the pure helper plus manual smoke.
"""
import pytest

from agent_cascade import settings
from agent_cascade.api_server import aggregate_dna_summary, _map_dna_gate_status

CUR_HASH = 'a1b2c3d4e5f60789'
GHOST_HASH = 'ffffffffffffffff'


def _turn(ph, dv, sid, ts, in_tok=0, out_tok=0, llm_calls=1):
    return {'type': 'turn_end', 'prompt_hash': ph, 'dna_version': dv,
            '_session_id': sid, '_file': f'{sid}.jsonl', 'timestamp': ts,
            'input_tokens_est': in_tok, 'output_tokens_est': out_tok,
            'llm_calls': llm_calls}


def _call(ph, dv, sid, ts, model, in_tok=0, out_tok=0):
    return {'type': 'llm_call', 'prompt_hash': ph, 'dna_version': dv,
            '_session_id': sid, '_file': f'{sid}.jsonl', 'timestamp': ts,
            'model': model, 'input_tokens_est': in_tok, 'output_tokens_est': out_tok}


def _records():
    return [
        # Cohort A == the live version: 2 sessions, 2 turns, 300 tokens.
        _turn(CUR_HASH, '1.3.2', 'a1', '2026-12-01T00:00:00Z', 100, 50),
        _call(CUR_HASH, '1.3.2', 'a1', '2026-12-01T00:01:00Z', 'm1', 100, 50),
        _turn(CUR_HASH, '1.3.2', 'a2', '2026-12-09T00:00:00Z', 100, 50),
        # Cohort B: 1 session, 1 turn, 300 tokens, N<10 -> DRAFT.
        _turn('bbbbbbbbbbbbbbbb', '1.1.0', 'b1', '2026-11-05T00:00:00Z', 200, 100),
        _call('bbbbbbbbbbbbbbbb', '1.1.0', 'b1', '2026-11-05T00:01:00Z', 'm1', 200, 100),
        # Ghost cohort: zero llm_calls across its turns -> filtered out of the view.
        _turn(GHOST_HASH, '0.1.0', 'g1', '2026-10-01T00:00:00Z', 0, 0, llm_calls=0),
    ]


def test_groups_ghost_filter_and_sorts_by_sessions():
    rows = aggregate_dna_summary(_records(), CUR_HASH)
    # Ghost cohort is hidden; two usable cohorts remain.
    assert len(rows) == 2
    # Sorted by sessions desc -> A (2 sessions) first.
    assert rows[0]['prompt_hash'] == CUR_HASH
    assert rows[1]['prompt_hash'] == 'bbbbbbbbbbbbbbbb'

    a = rows[0]
    assert a['dna_version'] == '1.3.2'
    assert a['sessions'] == 2
    assert a['total_turns'] == 2
    # token rollup = sum over turn_end (input+output) = 2 * 150.
    assert a['total_tokens'] == 300
    assert a['avg_tokens_per_turn'] == 150.0
    # BUG_0533: generated = output-only rollup = 2 * 50; root_runs = distinct _file (a1/a2).
    assert a['generated_tokens'] == 100
    assert a['root_runs'] == 2
    assert a['avg_generated_tokens_per_root_run'] == 50.0
    # time_range is min/max timestamp across all of A's records.
    assert a['time_range'] == {'start': '2026-12-01T00:00:00Z',
                               'end': '2026-12-09T00:00:00Z'}

    b = rows[1]
    assert b['sessions'] == 1
    assert b['total_turns'] == 1
    assert b['total_tokens'] == 300
    # BUG_0533: generated = output-only rollup = 100; root_runs = distinct _file (b1).
    assert b['generated_tokens'] == 100
    assert b['root_runs'] == 1
    assert b['avg_generated_tokens_per_root_run'] == 100.0


def test_cost_is_none_when_unpriced_and_a_number_when_priced(monkeypatch):
    # Default (empty) pricing -> never emit a misleading $0.
    monkeypatch.setattr(settings, 'MODEL_PRICING', {}, raising=False)
    rows = aggregate_dna_summary(_records(), CUR_HASH)
    a = next(r for r in rows if r['prompt_hash'] == CUR_HASH)
    assert a['total_cost'] is None
    assert a['avg_cost_per_turn'] is None

    # Priced model -> a positive dollar approximation + avg cost.
    monkeypatch.setattr(settings, 'MODEL_PRICING',
                        {'m1': {'input_per_m': 3.0, 'output_per_m': 15.0,
                                'cache_read_per_m': 0.6}}, raising=False)
    rows = aggregate_dna_summary(_records(), CUR_HASH)
    a = next(r for r in rows if r['prompt_hash'] == CUR_HASH)
    assert a['total_cost'] is not None and a['total_cost'] > 0
    assert a['avg_cost_per_turn'] is not None and a['avg_cost_per_turn'] > 0


def test_gate_status_vocabulary(monkeypatch):
    monkeypatch.setattr(settings, 'MODEL_PRICING', {}, raising=False)
    rows = aggregate_dna_summary(_records(), CUR_HASH)
    by_hash = {r['prompt_hash']: r for r in rows}
    # Live version -> APPLIED regardless of gate.
    assert by_hash[CUR_HASH]['gate_status'] == 'APPLIED'
    # A sub-threshold candidate (N<10, no poolable baseline) maps to DRAFT.
    assert by_hash['bbbbbbbbbbbbbbbb']['gate_status'] == 'DRAFT'


class _Dec:
    def __init__(self, status):
        self.status = status


@pytest.mark.parametrize('status,expected', [
    ('CUT_CANDIDATE', 'CUT_CANDIDATE'),
    ('READY', 'READY'),
    ('ACCUMULATING', 'DRAFT'),
    ('HOLD', 'DRAFT'),
])
def test_map_gate_status_candidate(status, expected):
    assert _map_dna_gate_status('other', CUR_HASH, _Dec(status)) == expected


def test_map_gate_status_current_and_absent():
    assert _map_dna_gate_status(CUR_HASH, CUR_HASH, None) == 'APPLIED'
    # No decision (e.g. the frozen baseline itself) -> null, not a fabricated label.
    assert _map_dna_gate_status('baseline', CUR_HASH, None) is None


def test_aggregate_empty_records_returns_empty_list():
    """No telemetry records → no versions, not an error."""
    assert aggregate_dna_summary([], CUR_HASH) == []
