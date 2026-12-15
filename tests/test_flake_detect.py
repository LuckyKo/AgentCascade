"""Unit tests for the opt-in flaky-test detection + attribution layer.

Covers the ticket's five verification checks for ``tests/_flake_detect.py``:

1. Default-off no-op — with both flags unset nothing is registered and no files
   are written (``maybe_register_plugin`` returns early).
2. Detection + attribution — an injected flip re-run yields ``'flip'`` and names
   the dependency in the report (report-only; not quarantined).
3. Regression never quarantined — an all-fail re-run is ``'hold'`` and stays
   blocking even when quarantine is enabled (invariant #2).
4. No rug — an expired quarantine makes the collection hook raise
   ``pytest.UsageError`` (invariant #4).
5. Worker-crash de-hiding — a failed report with no ``longrepr`` (crash mode) is
   still re-run and attributed (closes the no-traceback blind spot).

All re-runs are injected callables (no xdist / subprocess spawning): flips, holds
and crashes are simulated directly.
"""

import datetime
import json

import pytest

from tests import _flake_detect as fd


# ---------------------------------------------------------------------------
# Test doubles  (no live pytest session needed for the pure/boundary logic)
# ---------------------------------------------------------------------------

class _FakePluginManager:
    def __init__(self):
        self._plugins = {}

    def hasplugin(self, name):
        return name in self._plugins

    def register(self, plugin, name=None):
        key = name if name is not None else type(plugin).__name__
        self._plugins[key] = plugin


class _FakeConfig:
    def __init__(self):
        self.pluginmanager = _FakePluginManager()


class _FakeItem:
    def __init__(self, nodeid):
        self.nodeid = nodeid


class _Repr:
    """Stand-in for a pytest ReprException: a *normal* failure's non-str longrepr.

    A crash report's longrepr is a plain ``str``; a normal failure's is a Repr
    object. The plugin's ``isinstance(longrepr, str)`` test is what separates them.
    """


class _FakeReport:
    def __init__(self, nodeid, when='call', failed=True, longrepr=None):
        self.nodeid = nodeid
        self.when = when
        self.failed = failed
        # No explicit longrepr -> a normal-failure Repr object (not a crash string).
        self.longrepr = longrepr if longrepr is not None else _Repr()


class _FakeSession:
    def __init__(self):
        self.exitstatus = 0


def _rerun_from(results):
    """Return a rerun callable that yields ``results`` in order, then False.

    Lets a test script flips/holds/crashes: ``[False, True]`` = crash-then-pass.
    """
    remaining = list(results)

    def rerun(_test_id):
        return remaining.pop(0) if remaining else False
    return rerun


def _seed_ledger(path, ledger):
    path.write_text(json.dumps(ledger), encoding='utf-8')


# ---------------------------------------------------------------------------
# Pure classification / eligibility / attribution  (invariants #1, #2)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('flags, expected', [
    ([False, True], 'flip'),        # any pass -> flake
    ([True], 'flip'),
    ([True, True, True], 'flip'),
    ([False, False, False], 'hold'),  # deterministic regression
    ([False], 'hold'),              # crash with no pass is a hold
    ([], 'hold'),                   # no evidence of a pass -> hold
])
def test_classify_reruns(flags, expected):
    assert fd.classify_reruns(flags) == expected


@pytest.mark.parametrize('cls, expected', [
    ('flip', True),   # only a flip-confirmed flake is ever eligible
    ('hold', False),  # a regression is NEVER quarantine-eligible (invariant #2)
    ('unknown', False),
])
def test_is_quarantine_eligible(cls, expected):
    assert fd.is_quarantine_eligible(cls) is expected


@pytest.mark.parametrize('signals, expected', [
    ({}, 'unknown'),
    ({'shared_mutable_state': True}, 'shared-state'),
    ({'shared_mutable_state': True, 'uses_timing': True}, 'shared-state'),  # priority
    ({'uses_timing': True}, 'timing'),
    ({'uses_timing': True, 'cpu_bound': True}, 'timing'),                   # priority
    ({'cpu_bound': True}, 'cpu'),
])
def test_attribute_dependency_priority(signals, expected):
    assert fd.attribute_dependency(signals) == expected


# ---------------------------------------------------------------------------
# Quarantine TTL math  (invariant #4 primitives)
# ---------------------------------------------------------------------------

def test_quarantine_stamps_ttl_and_owner():
    ledger = {}
    now = '2026-01-01T00:00:00+00:00'
    fd.quarantine(ledger, 'tests/t.py::test_x', now, ttl_hours=72, owner='alice')
    q = ledger['tests/t.py::test_x']['quarantined']
    assert q['owner'] == 'alice'
    assert q['till'] == '2026-01-04T00:00:00+00:00'


def test_expired_quarantines():
    ledger = {
        'past': {'quarantined': {'till': '2026-01-01T00:00:00+00:00', 'owner': 'a'}},
        'future': {'quarantined': {'till': '2030-01-01T00:00:00+00:00', 'owner': 'b'}},
        'none': {'quarantined': None},
    }
    now = '2026-01-05T00:00:00+00:00'
    assert fd.expired_quarantines(ledger, now) == ['past']


# ---------------------------------------------------------------------------
# Check 1 — default-off no-op
# ---------------------------------------------------------------------------

def test_default_off_registers_nothing_and_writes_no_files(tmp_path, monkeypatch):
    for name in ('FLAKY_DETECTION_ENABLED', 'FLAKY_QUARANTINE_ENABLED'):
        monkeypatch.delenv(name, raising=False)
    # The gates are module constants read at import; force them off to prove the
    # registration gate is the flag, not the (already-clean) process env.
    monkeypatch.setattr(fd, 'DETECTION_ON', False)
    monkeypatch.setattr(fd, 'QUARANTINE_ON', False)

    ledger = tmp_path / '_flaky_ledger.json'
    report = tmp_path / '_flake_report.json'
    monkeypatch.setattr(fd, 'LEDGER_PATH', ledger)
    monkeypatch.setattr(fd, 'REPORT_PATH', report)

    config = _FakeConfig()
    fd.maybe_register_plugin(config)

    assert config.pluginmanager.hasplugin(fd.PLUGIN_NAME) is False
    assert not ledger.exists()
    assert not report.exists()


def test_is_enabled_reads_opt_in_flags(monkeypatch):
    monkeypatch.delenv('SOME_FLAG', raising=False)
    assert fd.is_enabled('SOME_FLAG') is False
    for truthy in ('1', 'true', 'TRUE', ' yes '):
        monkeypatch.setenv('SOME_FLAG', truthy)
        assert fd.is_enabled('SOME_FLAG') is True
    for falsy in ('0', 'false', '', 'maybe'):
        monkeypatch.setenv('SOME_FLAG', falsy)
        assert fd.is_enabled('SOME_FLAG') is False


def test_registers_when_detection_on_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, 'DETECTION_ON', True)
    monkeypatch.setattr(fd, 'QUARANTINE_ON', False)
    config = _FakeConfig()

    fd.maybe_register_plugin(config)
    assert config.pluginmanager.hasplugin(fd.PLUGIN_NAME) is True

    # Re-running configure must not double-register.
    fd.maybe_register_plugin(config)
    registered = [p for p in config.pluginmanager._plugins.values()
                  if isinstance(p, fd.FlakeDetectPlugin)]
    assert len(registered) == 1


# ---------------------------------------------------------------------------
# Check 2 — detection + attribution (report-only, quarantine off)
# ---------------------------------------------------------------------------

def test_flip_detected_attributed_not_quarantined(tmp_path, monkeypatch):
    ledger_path = tmp_path / '_flaky_ledger.json'
    report_path = tmp_path / '_flake_report.json'
    monkeypatch.setattr(fd, 'QUARANTINE_ON', False)
    monkeypatch.setattr(fd, '_signals_for',
                        lambda tid: {'shared_mutable_state': True,
                                     'uses_timing': False, 'cpu_bound': False})

    nodeid = 'tests/test_synthetic.py::test_shared_state_flake'
    result = fd.detect_and_report(
        [nodeid],
        rerun=_rerun_from([False, True, True]),
        rerun_count=3,
        commit='deadbeef',
        ledger_path=ledger_path,
        report_path=report_path,
    )

    flake = next(f for f in result['flakes'] if f['test_id'] == nodeid)
    assert flake['classification'] == 'flip'
    assert flake['dependency'] == 'shared-state'
    assert flake['flip_rate'] == pytest.approx(2 / 3)

    # Report-only (quarantine off): nothing quarantined, ledger quarantined is None.
    assert result['quarantined'] == []
    ledger = json.loads(ledger_path.read_text(encoding='utf-8'))
    assert ledger[nodeid]['quarantined'] is None
    assert ledger[nodeid]['last_flip_commit'] == 'deadbeef'
    assert ledger[nodeid]['dependency_tag'] == 'shared-state'
    assert result['regressions'] == []


def test_report_file_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, 'QUARANTINE_ON', False)
    monkeypatch.setattr(fd, '_signals_for', lambda tid: {'shared_mutable_state': True})
    report_path = tmp_path / '_flake_report.json'

    fd.detect_and_report(
        ['tests/t.py::t1'], rerun=_rerun_from([False, True]), rerun_count=2,
        commit='c0ffee', ledger_path=tmp_path / 'l.json', report_path=report_path,
    )
    doc = json.loads(report_path.read_text(encoding='utf-8'))
    assert set(doc) == {'generated', 'commit', 'flakes', 'regressions'}
    assert doc['commit'] == 'c0ffee'
    assert doc['flakes'][0]['dependency'] == 'shared-state'


# ---------------------------------------------------------------------------
# Check 3 — a deterministic failure is NEVER quarantined (invariant #2)
# ---------------------------------------------------------------------------

def test_regression_never_quarantined_even_when_enabled(tmp_path, monkeypatch):
    ledger_path = tmp_path / '_flaky_ledger.json'
    report_path = tmp_path / '_flake_report.json'
    # Enable quarantine: a hold must STILL never be quarantined.
    monkeypatch.setattr(fd, 'QUARANTINE_ON', True)

    nodeid = 'tests/test_real.py::test_deterministic_failure'
    result = fd.detect_and_report(
        [nodeid],
        rerun=_rerun_from([False, False, False]),
        rerun_count=3,
        commit='cafe00',
        ledger_path=ledger_path,
        report_path=report_path,
    )

    assert fd.is_quarantine_eligible('hold') is False
    assert result['regressions'][0]['classification'] == 'hold'
    assert result['regressions'][0]['test_id'] == nodeid
    assert result['quarantined'] == []
    assert result['flakes'] == []
    ledger = json.loads(ledger_path.read_text(encoding='utf-8'))
    assert ledger[nodeid]['quarantined'] is None


def test_quarantine_only_flips_when_enabled(tmp_path, monkeypatch):
    ledger_path = tmp_path / '_flaky_ledger.json'
    monkeypatch.setattr(fd, 'QUARANTINE_ON', True)
    monkeypatch.setattr(fd, '_signals_for', lambda tid: {'uses_timing': True})
    monkeypatch.setenv('FLAKY_OWNER', 'bob')

    flake_id = 'tests/t.py::flake'
    hold_id = 'tests/t.py::regression'
    result = fd.detect_and_report(
        [flake_id, hold_id],
        rerun=_rerun_from([False, True, False, False, False, False]),
        rerun_count=3,
        now_iso='2026-01-01T00:00:00+00:00',
        ledger_path=ledger_path,
        report_path=tmp_path / 'r.json',
    )

    assert result['quarantined'] == [flake_id]
    ledger = json.loads(ledger_path.read_text(encoding='utf-8'))
    q = ledger[flake_id]['quarantined']
    assert q['owner'] == 'bob'
    assert q['till'] == '2026-01-04T00:00:00+00:00'  # now + 72h default TTL
    assert ledger[hold_id]['quarantined'] is None


# ---------------------------------------------------------------------------
# Check 4 — an expired quarantine fails the suite loudly (invariant #4)
# ---------------------------------------------------------------------------

def test_expired_quarantine_raises_usage_error(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, 'QUARANTINE_ON', True)
    ledger = tmp_path / '_flaky_ledger.json'
    _seed_ledger(ledger, {
        'tests/t.py::old_flake': {
            'quarantined': {'till': '2000-01-01T00:00:00+00:00', 'owner': 'carol'},
        },
    })
    monkeypatch.setattr(fd, 'LEDGER_PATH', ledger)

    config = _FakeConfig()
    plugin = fd.FlakeDetectPlugin(config)
    items = [_FakeItem('tests/t.py::old_flake')]

    with pytest.raises(pytest.UsageError) as exc:
        plugin.pytest_collection_modifyitems(config, items)
    assert 'old_flake' in str(exc.value)


def test_collection_hook_inactive_when_quarantine_off(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, 'QUARANTINE_ON', False)
    config = _FakeConfig()
    plugin = fd.FlakeDetectPlugin(config)
    items = [_FakeItem('tests/t.py::a'), _FakeItem('tests/t.py::b')]

    # Must return without raising and without mutating items.
    plugin.pytest_collection_modifyitems(config, items)
    assert [i.nodeid for i in items] == ['tests/t.py::a', 'tests/t.py::b']


def test_collection_hook_deselects_live_quarantine(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, 'QUARANTINE_ON', True)
    ledger = tmp_path / '_flaky_ledger.json'
    _seed_ledger(ledger, {
        'tests/t.py::live_flake': {
            'quarantined': {'till': '2999-01-01T00:00:00+00:00', 'owner': 'dave'},
        },
    })
    monkeypatch.setattr(fd, 'LEDGER_PATH', ledger)

    config = _FakeConfig()
    plugin = fd.FlakeDetectPlugin(config)
    items = [_FakeItem('tests/t.py::live_flake'), _FakeItem('tests/t.py::normal')]

    plugin.pytest_collection_modifyitems(config, items)
    assert [i.nodeid for i in items] == ['tests/t.py::normal']


# ---------------------------------------------------------------------------
# Check 5 — worker-crash de-hiding (no longrepr) still re-run + attributed
# ---------------------------------------------------------------------------

def test_worker_crash_report_is_captured_and_attributed(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, 'QUARANTINE_ON', False)
    monkeypatch.setattr(fd, '_signals_for',
                        lambda tid: {'shared_mutable_state': True,
                                     'uses_timing': False, 'cpu_bound': False})

    crash_nodeid = 'tests/test_bounded.py::test_crashes_under_load'
    config = _FakeConfig()
    plugin = fd.FlakeDetectPlugin(config)

    # Crash mode: an xdist worker-crash report — ``when`` is not 'call' and
    # ``longrepr`` is a plain string (no traceback). That is the real shape xdist
    # produces, and the blind spot this feature de-hides.
    plugin.pytest_runtest_logreport(_FakeReport(
        crash_nodeid, when='???', failed=True,
        longrepr=f"worker 'gw1' crashed while running {crash_nodeid}",
    ))
    assert crash_nodeid in plugin._failed
    assert crash_nodeid in plugin._crashed

    # Re-run the collected crash serially: crash-then-pass -> flake, dependency named.
    result = fd.detect_and_report(
        plugin._failed,
        rerun=_rerun_from([False, True]),
        rerun_count=2,
        commit='cra5h1',
        ledger_path=tmp_path / 'l.json',
        report_path=tmp_path / 'r.json',
    )
    flake = next(f for f in result['flakes'] if f['test_id'] == crash_nodeid)
    assert flake['classification'] == 'flip'
    assert flake['dependency'] != 'unknown'
    assert flake['dependency'] == 'shared-state'


def test_non_call_phase_not_captured(tmp_path):
    config = _FakeConfig()
    plugin = fd.FlakeDetectPlugin(config)
    # A normal setup-phase failure (Repr object, not a crash string) and a passing
    # call phase must not be recorded as flakes.
    plugin.pytest_runtest_logreport(_FakeReport('t::a', when='setup', failed=True, longrepr=_Repr()))
    plugin.pytest_runtest_logreport(_FakeReport('t::b', when='call', failed=False))
    assert plugin._failed == []


# ---------------------------------------------------------------------------
# Sessionfinish wiring — summary + invariant #4 exitstatus
# ---------------------------------------------------------------------------

def test_sessionfinish_marks_expired_as_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, 'DETECTION_ON', True)
    monkeypatch.setattr(fd, 'QUARANTINE_ON', True)
    monkeypatch.setattr(fd, '_signals_for', lambda tid: {'uses_timing': True})
    # sessionfinish calls detect_and_report with the production rerun boundary; stub
    # it so no subprocess is spawned. The re-hold means the entry is not re-quarantined
    # and its stale (expired) TTL is what surfaces.
    monkeypatch.setattr(fd, '_subprocess_rerun', lambda _tid: False)

    ledger_path = tmp_path / '_flaky_ledger.json'
    monkeypatch.setattr(fd, 'LEDGER_PATH', ledger_path)
    monkeypatch.setattr(fd, 'REPORT_PATH', tmp_path / '_flake_report.json')

    now = '2026-01-01T00:00:00+00:00'
    monkeypatch.setenv('FLAKY_QUARANTINE_TTL_HOURS', '1')

    nodeid = 'tests/t.py::flake'
    plugin = fd.FlakeDetectPlugin(_FakeConfig())
    plugin._failed = [nodeid]

    # First pass: quarantine stamped at `now` with a 1h TTL (flip-confirmed).
    detect_result = fd.detect_and_report(
        [nodeid], rerun=_rerun_from([False, True]), rerun_count=2,
        now_iso=now, ledger_path=ledger_path, report_path=tmp_path / 'r.json',
    )
    assert detect_result['quarantined'] == [nodeid]

    # Later run at a clock well past the TTL: the quarantined entry is expired ->
    # detection surfaces it and forces the session to fail (invariant #4).
    monkeypatch.setattr(fd, '_utcnow_iso', lambda: '2026-01-10T00:00:00+00:00')
    session = _FakeSession()
    plugin.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 1


def test_sessionfinish_is_a_noop_without_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, 'DETECTION_ON', True)
    session = _FakeSession()
    plugin = fd.FlakeDetectPlugin(_FakeConfig())
    plugin._failed = []
    plugin.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 0
