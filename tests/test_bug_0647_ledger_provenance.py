"""BUG_0647 — the skill-metrics ledger carries provenance (generated_at + host_root).

A stale/duplicate copy of ``agents/global/skills-metrics.json`` (e.g. the old
``AgentWorkspace`` twin) is indistinguishable from the live ledger: same schema, valid
data, wrong checkout. The fix stamps provenance into the ledger on write and warns on
load when the embedded ``host_root`` does not match the checkout that loaded it.

Guarded here:
1. ``_flush_metrics_to_disk`` writes two top-level provenance keys (``generated_at`` ISO
   UTC, ``host_root`` derived from the metrics-file path — two levels up from the default
   ``agents/global/skills-metrics.json``). Additive: no schema bump, readers use ``.get``.
2. ``_load_metrics`` warns when a present ``host_root`` differs from this manager's
   derived root, and stays silent when it matches or is absent (pre-provenance files).
   It still loads the metrics regardless — only provenance is foreign.
3. ``metrics_source()`` exposes path / mtime / generated_at / host_root without raising,
   including for a missing file.

The wiring into /api/telemetry ``hints`` is a one-line passthrough
(``hints.ledger_source``) verified by key-shape in test_api_endpoints.py; no HTTP test
here (see the brief). Uses hermetic_skill_manager (tests/conftest.py) so no production
artifact is touched.
"""

import json
import logging
from datetime import datetime

from agent_cascade.log import logger as app_logger


def _parseable_iso(value: str) -> datetime:
    """Assert ``value`` is a tz-aware ISO-8601 string and return it parsed."""
    assert isinstance(value, str), f'expected ISO-8601 string, got {value!r}'
    dt = datetime.fromisoformat(value)
    assert dt.tzinfo is not None, f'expected tz-aware timestamp, got {value!r}'
    return dt


def _seed(m, data: dict) -> None:
    """Write ``data`` as the metrics file at ``m._metrics_file`` for a reload test."""
    m._metrics_file.parent.mkdir(parents=True, exist_ok=True)
    m._metrics_file.write_text(json.dumps(data), encoding='utf-8')


# ── writer (1) ───────────────────────────────────────────────────────────────

def test_flush_writes_generated_at_and_host_root(hermetic_skill_manager, tmp_path):
    """A flush stamps tz-aware generated_at and the derived host_root as top-level keys."""
    m = hermetic_skill_manager
    m._metrics = {'demo-skill': {'total_loads': 1, 'status': 'active'}}

    m._flush_metrics_to_disk()

    data = json.loads(m._metrics_file.read_text(encoding='utf-8'))
    _parseable_iso(data['generated_at'])
    # The hermetic fixture lays out <tmp>/agents/global/skills-metrics.json, so the derived
    # root IS tmp_path — pin the meaning (root == the checkout root), not the formula.
    assert data['host_root'] == str(tmp_path.resolve())
    # Additive only — the existing snapshot must still be intact.
    assert data['schema_version'] == '1.3'
    assert data['skills']['demo-skill']['status'] == 'active'


# ── reader warning (2) ──────────────────────────────────────────────────────

def test_load_warns_on_host_root_mismatch(hermetic_skill_manager, caplog):
    """A present host_root from another checkout warns but still loads the metrics."""
    m = hermetic_skill_manager
    foreign = str(m._metrics_file.resolve().parents[2]) + '-FOREIGN'
    _seed(m, {'schema_version': '1.3', 'skills': {'demo-skill': {'total_loads': 7}},
              'host_root': foreign})

    with caplog.at_level(logging.WARNING, logger=app_logger.name):
        m._load_metrics()

    lines = [r.getMessage() for r in caplog.records
             if r.levelname == 'WARNING' and 'host_root mismatch' in r.getMessage()]
    assert lines, f'expected a host_root-mismatch WARNING, got {caplog.text!r}'
    # Loaded anyway — provenance is foreign, data is usable.
    assert m._metrics['demo-skill']['total_loads'] == 7
    assert m._metrics_provenance == {'generated_at': None, 'host_root': foreign}


def test_load_is_silent_on_host_root_match(hermetic_skill_manager, caplog):
    """A host_root that equals this checkout's derived root must not warn."""
    m = hermetic_skill_manager
    _seed(m, {'schema_version': '1.3', 'skills': {'demo-skill': {'total_loads': 3}},
              'host_root': m._ledger_host_root()})

    with caplog.at_level(logging.WARNING, logger=app_logger.name):
        m._load_metrics()

    mismatch = [r.getMessage() for r in caplog.records if 'host_root mismatch' in r.getMessage()]
    assert not mismatch, f'expected no WARNING when host_root matches, got {mismatch}'
    assert m._metrics['demo-skill']['total_loads'] == 3


def test_load_is_silent_when_host_root_absent(hermetic_skill_manager, caplog):
    """Pre-provenance files (no host_root/generated_at keys) load with no warning."""
    m = hermetic_skill_manager
    _seed(m, {'schema_version': '1.3', 'skills': {'demo-skill': {'total_loads': 2}}})

    with caplog.at_level(logging.WARNING, logger=app_logger.name):
        m._load_metrics()

    mismatch = [r.getMessage() for r in caplog.records if 'host_root mismatch' in r.getMessage()]
    assert not mismatch, f'expected no WARNING when host_root is absent, got {mismatch}'
    assert m._metrics['demo-skill']['total_loads'] == 2
    # Absent provenance keys are stored as None so metrics_source reports them cleanly.
    assert m._metrics_provenance == {'generated_at': None, 'host_root': None}


# ── accessor (3) ────────────────────────────────────────────────────────────

def test_metrics_source_reports_path_mtime_and_provenance(hermetic_skill_manager):
    """After a flush, metrics_source reflects the file even WITHOUT a reload (writer syncs
    _metrics_provenance), so a long-running server never pairs a stale generated_at with a
    live mtime."""
    m = hermetic_skill_manager
    m._metrics = {'demo-skill': {'total_loads': 1, 'status': 'active'}}
    m._flush_metrics_to_disk()

    src = m.metrics_source()
    assert src['path'] == str(m._metrics_file.resolve())
    _parseable_iso(src['mtime'])
    on_disk = json.loads(m._metrics_file.read_text(encoding='utf-8'))
    assert src['generated_at'] == on_disk['generated_at']
    assert src['host_root'] == on_disk['host_root']


def test_metrics_source_missing_file_never_raises(hermetic_skill_manager):
    """A never-written / deleted ledger still returns a full, non-raising source dict."""
    m = hermetic_skill_manager
    assert not m._metrics_file.exists()

    src = m.metrics_source()

    assert src['path'] == str(m._metrics_file.resolve())
    assert src['mtime'] is None
    assert src['generated_at'] is None
    assert src['host_root'] is None
