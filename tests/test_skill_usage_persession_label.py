"""BUG_0734: the telemetry dump must label the session-scoped `loads` counter and
cross-reference the durable ledger's `total_loads`, without changing counting
semantics. These tests pin the RENDERER only (system_info._render_telemetry_dump);
get_skill_usage_summary's row shape, /api/telemetry, and session_end persistence are
deliberately untouched and covered by test_telemetry.py.

Degradation is pinned too: with no skill_manager (the stub-pool shape used across
test_system_info_server.py), a raising manager, or a bare-MagicMock get_metrics(),
the skill section must be byte-identical to the pre-fix form (plain `Skill usage:`
header, no `total_loads=`, no provenance line).
"""
from unittest.mock import MagicMock

import pytest

from agent_cascade.telemetry import TelemetryCollector
from agent_cascade.tools.custom.system_info import SystemInfo


class _Pool:
    """Minimal pool stand-in: exposes telemetry, and optionally skill_manager."""

    def __init__(self, telemetry, skill_manager=None):
        self.telemetry = telemetry
        if skill_manager is not None:
            self.skill_manager = skill_manager


class _FakeSkillManager:
    """Fake skill_manager exposing get_metrics()/metrics_source()."""

    def __init__(self, metrics, source=None):
        self._metrics = metrics
        self._source = source

    def get_metrics(self, skill_name=None):
        return self._metrics

    def metrics_source(self):
        return self._source


@pytest.fixture
def collector(tmp_path):
    return TelemetryCollector(log_dir=str(tmp_path), instance_id='bug0734')


def _dump(pool):
    return SystemInfo(agent_pool=pool).call('{"help": "telemetry"}')


def _skill_lines(out):
    """Return the contiguous skill-usage block (header + per-skill lines)."""
    lines = out.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln == 'Skill usage:'
                 or ln.startswith('Skill usage ('))
    block = [lines[start]]
    for ln in lines[start + 1:]:
        # Section ends at first blank / unrelated header (missed-skills or beyond).
        if ln.strip() == '' or (not ln.startswith('  ')):
            break
        # A provenance line also starts with two spaces; keep it inside the block.
        block.append(ln)
    return block


class TestDurableCrossReference:
    def test_session_loads_and_durable_total_on_one_line(self, collector):
        collector.record_skills_loaded('x', ['s'], 'runtime')
        sm = _FakeSkillManager({'s': {'total_loads': 14}})
        out = _dump(_Pool(collector, sm))

        header = 'Skill usage (loads = this telemetry session; total_loads = durable ledger):'
        assert header in out
        # 'session' and 'total_loads' both named in the header.
        hdr = next(ln for ln in out.splitlines() if ln.startswith('Skill usage'))
        assert 'session' in hdr and 'total_loads' in hdr

        line = next(ln for ln in out.splitlines() if ln.strip().startswith('s:'))
        assert 'loads=1' in line
        assert 'total_loads=14' in line

    def test_row_exact_line_format_with_total_loads(self, collector):
        # Pins the exact rendered line format for a session row that cross-references
        # a durable ledger entry: session `loads` first, then durable `total_loads`.
        collector.record_skills_loaded('x', ['s'], 'runtime')
        sm = _FakeSkillManager({'s': {'total_loads': 14}})
        out = _dump(_Pool(collector, sm))
        s_line = next(ln for ln in out.splitlines() if ln.strip().startswith('s:'))
        assert s_line == '  s: loads=1 total_loads=14 [x] top_mode=runtime'

    def test_row_absent_from_durable_map_omits_total_loads(self, collector):
        # 't' loaded this session but absent from the fake ledger (e.g. pruned) ->
        # its row carries no total_loads suffix, rendered cleanly with no error
        # painting. The skill that IS in the ledger ('s') keeps its total_loads.
        collector.record_skills_loaded('x', ['s', 't'], 'runtime')
        sm = _FakeSkillManager({'s': {'total_loads': 14}})
        out = _dump(_Pool(collector, sm))
        s_line = next(ln for ln in out.splitlines() if ln.strip().startswith('s:'))
        t_line = next(ln for ln in out.splitlines() if ln.strip().startswith('t:'))
        assert 'total_loads=14' in s_line
        assert t_line == '  t: loads=1 [x] top_mode=runtime'
        assert 'total_loads' not in t_line
        # the skill block must render cleanly — no error text on the missing-ledger path
        assert not any('Error' in ln or 'Traceback' in ln for ln in _skill_lines(out))

    def test_provenance_line_emitted_when_source_resolves(self, collector):
        collector.record_skills_loaded('x', ['s'], 'runtime')
        sm = _FakeSkillManager(
            {'s': {'total_loads': 14}},
            source={'path': '/tmp/skills-metrics.json', 'mtime': '2026-12-27T10:34:00+00:00'},
        )
        out = _dump(_Pool(collector, sm))
        assert '(durable ledger: /tmp/skills-metrics.json  mtime=2026-12-27T10:34:00+00:00)' in out

    def test_metrics_source_raises_keeps_total_loads(self, collector):
        # BUG_0734 follow-up: a provenance (metrics_source) failure must NOT discard a
        # valid durable_map — the total_loads cross-reference survives, just without a
        # provenance line. (Before the fix, metrics_source() shared the try that builds
        # durable_map, so raising here dropped total_loads to the pre-fix plain block.)
        collector.record_skills_loaded('x', ['s'], 'runtime')

        class _NoSourceSM(_FakeSkillManager):
            def metrics_source(self):
                raise RuntimeError('provenance read failed')

        out = _dump(_Pool(collector, _NoSourceSM({'s': {'total_loads': 14}})))
        s_line = next(ln for ln in out.splitlines() if ln.strip().startswith('s:'))
        assert s_line == '  s: loads=1 total_loads=14 [x] top_mode=runtime'
        assert '(durable ledger:' not in out


class TestDegradationIsByteIdentical:
    """No-ledger paths must render the plain, pre-fix block."""

    _EXPECTED_BLOCK = ['Skill usage:', '  s: loads=1 [x] top_mode=runtime']

    def test_stub_pool_no_skill_manager(self, collector):
        collector.record_skills_loaded('x', ['s'], 'runtime')
        out = _dump(_Pool(collector))  # no skill_manager at all
        assert _skill_lines(out) == self._EXPECTED_BLOCK
        assert 'total_loads' not in out
        assert '(durable ledger:' not in out

    def test_get_metrics_raises(self, collector):
        collector.record_skills_loaded('x', ['s'], 'runtime')

        class _BoomSM:
            def get_metrics(self, skill_name=None):
                raise RuntimeError('ledger read failed')

            def metrics_source(self):
                raise RuntimeError('ledger read failed')

        out = _dump(_Pool(collector, _BoomSM()))
        assert _skill_lines(out) == self._EXPECTED_BLOCK
        assert 'total_loads' not in out

    def test_get_metrics_returns_non_dict(self, collector):
        """Bare MagicMock pool: get_metrics auto-attr is not a real dict -> no ledger."""
        collector.record_skills_loaded('x', ['s'], 'runtime')
        sm = MagicMock()
        sm.get_metrics.return_value = MagicMock()  # not a dict
        out = _dump(_Pool(collector, sm))
        assert _skill_lines(out) == self._EXPECTED_BLOCK
        assert 'total_loads' not in out
