"""BUG_0643 — per-instance telemetry summary (Web UI panel fix).

Two layers, mirroring the skill guidance "prove the producer, not just the reader":

1. Unit: drive the REAL record_* chain for two instances and assert
   ``get_instance_summary`` equals that instance's own counters — and that they are a
   subset of the session aggregate (tokens/cost tie out). Plus legacy-row tolerance:
   a row checkpointed before the BUG_0643 keys existed must read zeros, not KeyError.
2. API: ``/api/telemetry?instance=A`` swaps ONLY the ``session`` slice; the no-param
   payload stays the global aggregate (byte-identical contract asserted structurally —
   every other key is compared to the no-param response).

Harness pattern borrowed from tests/test_skill_cache_telemetry_api.py: a MagicMock pool
(startup-safe) with a REAL TelemetryCollector, so the projection is the production one.
"""

import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock

from agent_cascade.api_server import create_app
from agent_cascade.telemetry import TelemetryCollector


@pytest.fixture
def collector(tmp_path):
    c = TelemetryCollector(log_dir=str(tmp_path), instance_id='bug0643_test')
    yield c
    c.close()


def _llm_call(collector, inst, input_tokens, output_tokens, streaming_ms=None):
    """One real LLM call through the production choke point.

    Without server-reported usage the call is not cache-classified, so no cost is
    booked — that is the unpriced path; cost is exercised separately.
    """
    collector.record_llm_call_start(inst, input_tokens_est=input_tokens)
    if streaming_ms is not None:
        # Backdate first_token_time so streaming_time_ms is deterministic-ish: any
        # positive value exercises the streamed-output guard (0-token guard too).
        collector._active_llm_calls[inst]['first_token_time'] = (
            collector._active_llm_calls[inst]['start_time'])
    collector.record_llm_call_end(inst, output_tokens_est=output_tokens)


def _tool_call(collector, inst, tool='read_file', latency_ms=None, is_call_agent=False):
    collector.record_tool_call_start(inst, tool)
    collector.record_tool_call_end(inst, tool, success=True, latency_ms=latency_ms,
                                   is_call_agent=is_call_agent)


def _turn(collector, inst, body):
    """One complete turn: start -> body() -> end."""
    collector.record_turn_start(inst, config_fingerprint='fp-x', agent_class='coder')
    body()
    collector.record_turn_end(inst)


class TestGetInstanceSummaryUnit:

    def test_per_instance_values_are_the_instances_own(self, collector):
        _turn(collector, 'Alice', lambda: (
            _llm_call(collector, 'Alice', 100, 10),
            _tool_call(collector, 'Alice', latency_ms=20.0),
        ))
        _turn(collector, 'Bob', lambda: (
            _llm_call(collector, 'Bob', 300, 40),
            _tool_call(collector, 'Bob', tool='grep', latency_ms=5.0),
            _tool_call(collector, 'Bob', tool='call_agent', latency_ms=1000.0,
                       is_call_agent=True),
        ))

        a = collector.get_instance_summary('Alice')
        b = collector.get_instance_summary('Bob')

        assert a['instance'] == 'Alice' and b['instance'] == 'Bob'
        assert a['total_runs'] == 1 and a['total_llm_calls'] == 1
        assert a['total_tool_calls'] == 1 and a['call_agent_count'] == 0
        assert a['total_output_tokens_est'] == 10
        assert a['total_input_tokens_est'] == 100
        assert a['total_tokens'] == 110
        # Bob's delegation wait is counted but excluded from the latency average.
        assert b['total_tool_calls'] == 2 and b['call_agent_count'] == 1
        assert b['total_output_tokens_est'] == 40
        assert b['avg_tool_latency_ms'] == 5.0
        # Alice sees none of Bob's traffic.
        assert a['total_input_tokens_est'] < b['total_input_tokens_est']
        assert a['total_tool_calls'] != b['total_tool_calls']

    def test_subset_of_and_ties_out_with_global_aggregate(self, collector):
        for inst in ('Alice', 'Bob'):
            _turn(collector, inst, lambda i=inst: (
                _llm_call(collector, i, 100, 10),
                _tool_call(collector, i, latency_ms=10.0),
            ))
        summary = collector.get_session_summary()
        a = collector.get_instance_summary('Alice')
        b = collector.get_instance_summary('Bob')

        for key in ('total_llm_calls', 'total_tool_calls', 'total_input_tokens_est',
                    'total_output_tokens_est', 'total_runs'):
            assert summary[key] == a[key] + b[key], f'{key} does not tie out'
            assert a[key] <= summary[key]

    def test_omits_session_only_fields(self, collector):
        _turn(collector, 'Alice', lambda: _llm_call(collector, 'Alice', 10, 1))
        a = collector.get_instance_summary('Alice')
        # Not collected per-instance today: absent (renders "—"), never a fake zero.
        for key in ('llm_cache_hit_ratio', 'total_hints_posted', 'total_compressions',
                    'loops_outer', 'tool_effectiveness'):
            assert key not in a, f'{key} must be omitted, not zero-filled'
        # Unpriced → no misleading $0 (same convention as get_session_summary).
        assert 'session_cost' not in a

    def test_unknown_instance_reads_zeros_not_none(self, collector):
        s = collector.get_instance_summary('ghost')
        assert s is not None and s['instance'] == 'ghost'
        assert s['total_llm_calls'] == 0 and s['total_tokens'] == 0
        # Never-seen instance must not raise on any derived division.
        assert s['avg_tps'] == 0 and s['avg_llm_latency_ms'] == 0

    def test_accepts_object_with_instance_name(self, collector):
        _turn(collector, 'Alice', lambda: _llm_call(collector, 'Alice', 5, 2))

        class Inst:
            instance_name = 'Alice'

        assert collector.get_instance_summary(Inst())['total_output_tokens_est'] == 2

    def test_legacy_row_without_new_keys_reads_zeros(self, collector):
        """A row restored from a pre-BUG_0643 checkpoint tolerates missing keys."""
        # Exact legacy shape written before this change.
        collector._instance_usage['Oldie'] = {
            'total_tokens': 500, 'generated_tokens': 25, 'cost': 0.0, 'priced': False}
        s = collector.get_instance_summary('Oldie')
        assert s['total_input_tokens_est'] == 475
        assert s['total_output_tokens_est'] == 25
        assert s['total_runs'] == 0 and s['total_llm_calls'] == 0
        assert s['avg_llm_latency_ms'] == 0 and s['avg_tool_latency_ms'] == 0
        # Accumulating onto the legacy row must not KeyError.
        collector._inc_instance_usage('Oldie', llm_calls=1, total_llm_latency_ms=12.5)
        assert collector.get_instance_summary('Oldie')['total_llm_calls'] == 1

    def test_cost_surfaces_only_when_priced_positive(self, collector):
        rec = collector._ensure_instance_usage('Priced')
        rec['priced'] = True
        rec['cost'] = 0.123456789
        assert collector.get_instance_summary('Priced')['session_cost'] == 0.123457
        # priced but $0 (rounding to zero) still must not render "$0.000" as real spend
        rec['cost'] = 0.0
        assert 'session_cost' not in collector.get_instance_summary('Priced')


def _make_app(pool):
    return create_app(agents=[], agent_pool=pool,
                      config={'session_name': 'bug0643_api'}, auto_security=False)


class TestTelemetryEndpointInstanceParam:

    @pytest.fixture
    def live_client(self, tmp_path):
        c = TelemetryCollector(log_dir=str(tmp_path), instance_id='bug0643_api')
        _turn(c, 'Alice', lambda: (
            _llm_call(c, 'Alice', 100, 10), _tool_call(c, 'Alice', latency_ms=7.0)))
        _turn(c, 'Bob', lambda: (
            _llm_call(c, 'Bob', 400, 50), _tool_call(c, 'Bob', tool='grep', latency_ms=3.0)))
        pool = MagicMock()
        pool.telemetry = c
        with TestClient(_make_app(pool)) as client:
            yield client
        c.close()

    def test_param_swaps_only_the_session_slice(self, live_client):
        base = live_client.get('/api/telemetry')
        assert base.status_code == 200
        payload = base.json()
        scoped = live_client.get('/api/telemetry', params={'instance': 'Alice'})
        assert scoped.status_code == 200
        got = scoped.json()

        # Only the session slice differs; every other key is byte-identical JSON.
        import json as _json
        for key in payload:
            if key == 'session':
                continue
            assert _json.dumps(payload[key], sort_keys=True) == \
                _json.dumps(got[key], sort_keys=True), f'{key} slice changed under ?instance='
        # And it really is per-instance now.
        assert got['session']['instance'] == 'Alice'
        assert got['session']['total_input_tokens_est'] == 100
        assert payload['session'].get('instance') is None, \
            'global summary must not carry an instance key'
        assert payload['session']['total_input_tokens_est'] == 500

    def test_no_param_returns_global_aggregate(self, live_client):
        """The no-param path is the pre-change behavior: process-wide totals."""
        data = live_client.get('/api/telemetry').json()['session']
        assert data['total_llm_calls'] == 2
        assert data['total_input_tokens_est'] == 500

    def test_empty_param_falls_back_to_global(self, live_client):
        """?instance= (empty) is treated as absent, never as a zeroed card set."""
        data = live_client.get('/api/telemetry', params={'instance': ''}).json()
        assert data['session'].get('instance') is None
        assert data['session']['total_input_tokens_est'] == 500

    def test_unknown_instance_degrades_to_empty_shape(self, live_client):
        data = live_client.get('/api/telemetry', params={'instance': 'ghost'}).json()
        sess = data['session']
        assert sess['instance'] == 'ghost' and sess['total_llm_calls'] == 0

    def test_no_pool_fallback_shape_stable(self):
        with TestClient(_make_app(None)) as client:
            resp = client.get('/api/telemetry', params={'instance': 'Alice'})
        assert resp.status_code == 200
        assert resp.json()['session'] == {}
