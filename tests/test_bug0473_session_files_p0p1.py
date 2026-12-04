"""BUG_0473 P0+P1: session-file manifest + in-place reattach dedup (flag-gated).

Covers the two landable phases, both gated behind ``SESSION_FILES_ENABLED`` (default OFF):

* P0 — a freshly created session also mints ``sessions/<stem>.session.json`` whose identity and
  metadata match the JSONL line-1 block field-for-field; with the flag OFF no ``sessions/`` dir is
  created (byte-for-byte legacy, the non-vacuity guard).
* P1 — ``_reattach_instance_log`` reopens the referenced log IN PLACE so restoring twice leaves the
  top-level ``*.jsonl`` count unchanged; with the flag OFF it still copies (legacy). The append
  tolerance of ``validate_log_reference`` keeps the origin's snapshot reference (and therefore its
  basename-keyed birth-TS join) valid across an in-place restore.
"""

import json
from pathlib import Path

import pytest

from agent_cascade import settings, snapshot
from agent_cascade.instance_id import get_session_files_dir
from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger
from agent_cascade.session_file import (
    SCHEMA_VERSION,
    SessionFile,
    session_files_dir_for_log_dir,
)
from tests._snapshot_fleet_double import PoolDouble, ROOT, make_instance, write_jsonl


# ── P0 — manifest mint (creation path) ──────────────────────────────────────

def _new_logger(tmp_path, *, monkeypatch, flag):
    """Create a real AgentInstanceLogger with a fresh log under tmp_path; return it.

    ``log_dir`` has no pool dependency for the mint (it derives the sessions dir from the log
    path's already-resolved parent), so the test stays hermetic and instance-isolated.
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', flag)
    log_dir = tmp_path / 'logs'
    return AgentInstanceLogger('orchestrator', 'Maine', str(log_dir))


def test_flag_off_mints_no_sessions_dir(tmp_path, monkeypatch):
    """Flag OFF (default) → no sessions/ dir, no manifest: byte-for-byte legacy."""
    log = _new_logger(tmp_path, monkeypatch=monkeypatch, flag=False)
    sessions_dir = session_files_dir_for_log_dir(Path(log.log_path).parent)
    assert not sessions_dir.exists()
    assert list(tmp_path.rglob('*.session.json')) == []


def test_flag_on_mints_manifest_field_for_field(tmp_path, monkeypatch):
    """Flag ON → a new session writes a manifest matching line-1 metadata field-for-field."""
    log = _new_logger(tmp_path, monkeypatch=monkeypatch, flag=True)
    meta = log.data['metadata']
    sessions_dir = session_files_dir_for_log_dir(Path(log.log_path).parent)
    manifest_path = sessions_dir / f'{Path(log.log_path).stem}.session.json'
    assert manifest_path.exists(), f'expected manifest at {manifest_path}'
    sf = SessionFile.from_dict(json.loads(manifest_path.read_text(encoding='utf-8')))

    assert sf.schema_version == SCHEMA_VERSION == 1
    assert sf.session_id == Path(log.log_path).stem            # immutable key = log filename stem
    assert sf.agent_class == meta['agent_class']
    assert sf.instance_name == meta['instance_name']
    assert sf.display_name == meta.get('display_name', '')
    assert sf.caption == meta.get('caption', '')
    assert sf.created_at == meta['start_timestamp']
    assert sf.last_update == meta['last_update']
    assert sf.active_log_path == meta['current_log_path'] == log.log_path
    assert sf.working_dir == meta['working_dir']
    assert sf.supervisor == meta['supervisor']
    assert sf.extra_work_folders_ro == meta['extra_work_folders_ro']
    assert sf.extra_work_folders_rw == meta['extra_work_folders_rw']
    assert sf.agent_priorities_snapshot == meta['agent_priorities_snapshot']
    assert sf.l2_spine == []          # empty today (0472 fills chapters via chapter_log_paths)
    assert sf.chapter_log_paths == []  # empty today
    assert sf.checkpoint == {}         # pointer only; P0 has no snapshot yet


def test_reused_log_path_does_not_mint(tmp_path, monkeypatch):
    """An externally-provided (load/reuse) log must NOT mint a manifest (no orphan on reuse)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    existing = log_dir / 'orchestrator_Maine_existing.jsonl'
    existing.write_text(json.dumps({'metadata': {'instance_name': 'Maine'}}) + '\n', encoding='utf-8')
    AgentInstanceLogger('orchestrator', 'Maine', str(log_dir), log_path=str(existing))
    assert not session_files_dir_for_log_dir(log_dir).exists()


def test_session_files_dir_is_subdir_of_log_dir():
    """get_session_files_dir is exactly get_session_log_dir/'sessions' (inherits the wrap)."""
    from agent_cascade.instance_id import get_session_log_dir
    assert get_session_files_dir(None) == get_session_log_dir(None) / 'sessions'


def test_write_session_file_is_atomic_and_roundtrips(tmp_path):
    """write_session_file + load_session_file round-trip; the .tmp sibling is replaced away."""
    from agent_cascade.session_file import write_session_file, load_session_file, session_file_path
    sf = SessionFile(session_id='sid1', agent_class='orchestrator', instance_name='Maine',
                     caption='hi', l2_spine=[{'seq': 1}])
    final = write_session_file(sf, session_files_dir_for_log_dir(tmp_path))
    assert final == session_file_path(session_files_dir_for_log_dir(tmp_path), 'sid1')
    assert final.name.endswith('.session.json')
    assert not final.with_suffix('.tmp').exists()
    loaded = load_session_file(final)
    assert loaded.to_dict() == sf.to_dict()
    assert load_session_file(tmp_path / 'missing.session.json') is None


# ── P1 — in-place reattach dedup ────────────────────────────────────────────

def _reattach(pool, log_ref):
    """Drive the REAL _reattach_instance_log against a bare instance double."""
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    inst.conversation = []
    inst.rebuild_conversation = lambda msgs: setattr(inst, 'conversation', list(msgs))
    pool.instances[inst.instance_name] = inst
    count = pool._reattach_instance_log(inst, log_ref, snapshot_id='s473')
    return count, inst, pool._logger._loggers[(inst.instance_name, 'orchestrator')]


def _top_level_jsonl_count(d):
    return len(list(Path(d).glob('*.jsonl')))


def test_reattach_in_place_restores_twice_count_unchanged(tmp_path, monkeypatch):
    """Flag ON → restoring twice reopens in place: top-level *.jsonl count stays constant."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    origin = tmp_path / 'tail_origin.jsonl'
    write_jsonl(origin, ROOT, 4)
    log_ref = snapshot._capture_log_reference(str(origin))   # pins offset + prefix_sha256
    p = PoolDouble(log_dir=tmp_path)

    _, _, logger1 = _reattach(p, log_ref)
    assert logger1.log_path == str(origin)                   # reopened in place, not a copy
    count_after_first = _top_level_jsonl_count(tmp_path)

    # Second restore against the (now longer) origin: still in place, count unchanged.
    second_ref = snapshot._capture_log_reference(str(origin))
    _, _, logger2 = _reattach(p, second_ref)
    assert logger2.log_path == str(origin)
    assert _top_level_jsonl_count(tmp_path) == count_after_first


def test_reattach_in_place_keeps_original_ref_and_birth_ts_valid(tmp_path, monkeypatch):
    """Append tolerance keeps the ORIGIN's original snapshot reference (and its basename-keyed
    birth-TS join) resolvable to the same, unchanged log path after an in-place restore."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    origin = tmp_path / 'birth_ts.jsonl'
    write_jsonl(origin, ROOT, 5)
    log_ref = snapshot._capture_log_reference(str(origin))   # captured BEFORE any restore
    p = PoolDouble(log_dir=tmp_path)
    _reattach(p, log_ref)
    # The pre-restore reference to origin still validates (append-only growth) and the path is
    # unchanged — this is exactly what preserves the KV birth-TS lookup across restores.
    assert snapshot.validate_log_reference(log_ref) is None
    assert log_ref['path'] == str(origin)


def test_reattach_off_copies_legacy(tmp_path, monkeypatch):
    """Flag OFF twin (non-vacuity): reattach copies to a new file; count grows (legacy behavior)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', False)
    origin = tmp_path / 'legacy_origin.jsonl'
    write_jsonl(origin, ROOT, 4)
    log_ref = snapshot._capture_log_reference(str(origin))
    p = PoolDouble(log_dir=tmp_path)

    _, _, logger1 = _reattach(p, log_ref)
    assert logger1.log_path != str(origin)                   # legacy: materialised a copy
    assert _top_level_jsonl_count(tmp_path) > 1
