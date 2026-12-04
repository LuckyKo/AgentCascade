"""BUG_0473 P3: snapshot/integrity re-key to ``session_id`` (flag-gated).

The integrity join that today keys off a log's FILENAME basename is re-keyed to the stable
``session_id`` (the immutable log stem, never changed by a copy/rotation), with the legacy
basename kept as a fallback. Everything is behind ``SESSION_FILES_ENABLED`` (default OFF):

* the resolver ``_session_id_for_log_path`` reads the session-file manifest (no pool needed —
  the manifest dir hangs off the log's own already-instance-scoped parent);
* the shared join primitive ``_envelope_log_snapshots`` matches by ``session_id`` primarily,
  basename secondarily, and is byte-for-byte the old basename-only join when ``session_id`` is
  ``None`` (flag OFF / no manifest) — that is the non-vacuity guard: reverting the re-key to
  basename-only makes the rotation tests fail;
* the loader ``_resolve_manifest_input`` turns a ``*.session.json`` path into its ``active_log_path``
  when the flag is ON, and is the identity function when OFF (the P2 listing never offers a
  manifest path, so the legacy path is byte-for-byte unchanged).
"""

import json
import os

from agent_cascade import settings, snapshot
from agent_cascade.session_file import (
    SessionFile,
    resolve_active_log_path,
    session_files_dir_for_log_dir,
    write_session_file,
)
from agent_cascade.snapshot import (
    _envelope_log_snapshots,
    _session_id_for_log_path,
    find_birth_ts_for_log,
    InstanceSnapshot,
)
from tests._snapshot_fleet_double import PoolDouble, ROOT

# The immutable session_id (== original log stem) shared by the fixtures.
SID = 'coder_Mainee_20260101_143022000000'
TS = '20260101_143022'  # kv_birth_ts carried by the fixture envelope


# ── P3.1 — the loader accepts a manifest (resolves to active_log_path) ───────

def test_resolve_manifest_input_on_resolves_to_active_log(tmp_path, monkeypatch):
    """Flag ON → a manifest path resolves to the *.jsonl it points at (loadable)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    active = log_dir / 'orchestrator_M_20260101_000000000000.jsonl'
    active.write_text('{}\n', encoding='utf-8')
    sf = SessionFile(session_id='orchestrator_M_20260101_000000000000',
                     agent_class='orchestrator', instance_name='M',
                     active_log_path=str(active))
    mpath = write_session_file(sf, session_files_dir_for_log_dir(log_dir))
    p = PoolDouble(log_dir=log_dir)
    assert p._resolve_manifest_input(str(mpath)) == str(active)


def test_resolve_manifest_input_off_is_identity(tmp_path, monkeypatch):
    """Flag OFF (default) → a manifest path is returned UNCHANGED: byte-for-byte legacy."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', False)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    active = log_dir / 'a.jsonl'
    active.write_text('{}\n', encoding='utf-8')
    sf = SessionFile(session_id='a', agent_class='o', instance_name='M',
                     active_log_path=str(active))
    mpath = write_session_file(sf, session_files_dir_for_log_dir(log_dir))
    p = PoolDouble(log_dir=log_dir)
    # OFF: no resolution happens, so a manifest path stays a manifest path (not loadable today).
    assert p._resolve_manifest_input(str(mpath)) == str(mpath)


# ── P3.2 — the shared join primitive keys by session_id and survives rename ──

def test_envelope_join_matches_by_session_id_across_rename(tmp_path, monkeypatch):
    """A rotated log (new basename) still finds its envelope via the stable session_id.

    Non-vacuity: the same envelope does NOT match the rotated basename when session_id is None,
    so a re-key that drops the session_id branch would make the positive assertion fail.
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    old = tmp_path / 'sid_oldstem.jsonl'
    raw = {'instances': {ROOT: {'log': {'path': str(old), 'session_id': SID},
                                'clocks': {'kv_birth_ts': TS}}}}
    new = tmp_path / 'sid_newstem.jsonl'            # basename differs from 'old'
    target = os.path.normcase(new.name)
    hits = list(_envelope_log_snapshots(raw, target, session_id=SID))
    assert hits and hits[0]['log']['session_id'] == SID
    # basename-only (the flag-OFF shape) cannot see the rotated name → proves the hit is from
    # the session_id branch, not an accidental basename match.
    assert list(_envelope_log_snapshots(raw, target, session_id=None)) == []


def test_session_id_for_log_path_resolves_through_rotation(tmp_path, monkeypatch):
    """_session_id_for_log_path (used by all three helpers + capture) maps a rotated log to its
    immutable session_id via the manifest; OFF it is inert (None → basename fallback)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    rotated = log_dir / f'{SID}_rotated_999999.jsonl'   # stem != session_id
    rotated.write_text('{}\n', encoding='utf-8')
    write_session_file(
        SessionFile(session_id=SID, agent_class='coder', instance_name='M',
                    active_log_path=str(rotated)),
        session_files_dir_for_log_dir(log_dir),
    )
    # fast path (co-located <stem>.session.json) misses; the active_log_path scan finds SID.
    assert _session_id_for_log_path(str(rotated)) == SID
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', False)
    assert _session_id_for_log_path(str(rotated)) is None   # OFF: inert → basename fallback


# ── P3.3 — find_birth_ts_for_log (X7) resolves by session_id across a copy ───

def _write_env(snap_dir, log_path, *, session_id=None, ts=TS):
    """Drop a minimal (find_birth_ts does a bare json.loads, not full schema validation) envelope."""
    log = {'path': str(log_path), 'offset': 0, 'prefix_sha256': '', 'message_count': 0}
    if session_id:
        log['session_id'] = session_id
    raw = {'schema_version': snapshot.CURRENT_SCHEMA_VERSION,
           'instances': {ROOT: {'log': log, 'clocks': {'kv_birth_ts': ts}}}}
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / 'env.json').write_text(json.dumps(raw), encoding='utf-8')


def test_find_birth_ts_resolves_by_session_id_across_rename(tmp_path, monkeypatch):
    """X7 end-to-end: envelope captured under the ORIGINAL name + session_id; the active log was
    rotated (new name, manifest points at it under the same session_id) → birth TS still carried.
    Flag-OFF twin (non-vacuity): no session resolution → basename miss → None."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    snap_dir = tmp_path / 'snaps'
    monkeypatch.setattr('agent_cascade.snapshot.get_snapshot_dir', lambda p: snap_dir)
    old = log_dir / f'{SID}.jsonl'                 # name the envelope was captured with
    _write_env(snap_dir, old, session_id=SID)
    rotated = log_dir / f'{SID}_rotated_999999.jsonl'   # basename != old; manifest points here
    rotated.write_text('{}\n', encoding='utf-8')
    write_session_file(
        SessionFile(session_id=SID, agent_class='coder', instance_name='M',
                    active_log_path=str(rotated)),
        session_files_dir_for_log_dir(log_dir),
    )
    p = PoolDouble(log_dir=log_dir)
    assert find_birth_ts_for_log(p, str(rotated)) == TS
    # OFF: basename join (rotated != old) misses → None (the rotation test only passes on session_id).
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', False)
    assert find_birth_ts_for_log(p, str(rotated)) is None


# ── P3.4 — dual-read: a legacy basename-only envelope still resolves ─────────

def test_dual_read_legacy_basename_only_envelope_still_resolves(tmp_path, monkeypatch):
    """Backwards-compat: a pre-session-file envelope (no session_id) still resolves by basename.

    Flag is ON but no manifest exists for this log → session_id is None → the legacy basename
    join runs unchanged, proving dual-read (the re-key did not break old envelopes).
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    snap_dir = tmp_path / 'snaps'
    monkeypatch.setattr('agent_cascade.snapshot.get_snapshot_dir', lambda p: snap_dir)
    log = log_dir / 'legacy_Main_20260101_000000000000.jsonl'
    log.write_text('{}\n', encoding='utf-8')
    _write_env(snap_dir, log, session_id=None)     # legacy shape: no session_id
    p = PoolDouble(log_dir=log_dir)
    assert find_birth_ts_for_log(p, str(log)) == TS


# ── P3.5 — envelope session_id round-trips through from_dict (additive) ──────

def _raw_instance_snapshot(log_block):
    return {
        'identity': {'instance_name': 'Maine', 'agent_class': 'coder'},
        'clocks': {'kv_birth_ts': TS},
        'log': log_block,
        'state': {'state': 'IDLE'},
        'compression': {}, 'system_prompt': {}, 'token_counters': {}, 'budget': {},
        'loop_detection': {}, 'mcp': {}, 'memory_hints': {}, 'llm_override': {},
    }


def test_envelope_session_id_roundtrips_through_from_dict():
    """session_id lives in the opaque log block, so it round-trips with no schema change, and an
    OLD envelope (without the field) still loads — the dual-read at the envelope level."""
    snap = InstanceSnapshot.from_dict(_raw_instance_snapshot(
        {'path': 'x.jsonl', 'offset': 0, 'prefix_sha256': '', 'message_count': 0}))
    snap.log['session_id'] = SID
    back = InstanceSnapshot.from_dict(snap.to_dict())
    assert back.log['session_id'] == SID
    # an older envelope written before session_id existed loads unchanged
    old_payload = snap.to_dict()
    old_payload['log'].pop('session_id')
    back2 = InstanceSnapshot.from_dict(old_payload)
    assert 'session_id' not in back2.log
    assert back2.log['path'] == 'x.jsonl'


# ── P3 R6 — reattach hydrate reads l2_spine/caption/display_name from the manifest ──

def _manifest_for(tmp_path, *, session_id, active_log, display_name='', caption='',
                  l2_spine=None):
    """Materialise an active log + its co-located manifest; return (log_dir, manifest_path)."""
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    active_log.parent.mkdir(parents=True, exist_ok=True)
    active_log.write_text('{}\n', encoding='utf-8')
    sf = SessionFile(session_id=session_id, agent_class='coder', instance_name='M',
                     display_name=display_name, caption=caption,
                     l2_spine=list(l2_spine or []), active_log_path=str(active_log))
    return log_dir, write_session_file(sf, session_files_dir_for_log_dir(log_dir))


def test_hydrate_metadata_reads_manifest_not_line1(tmp_path, monkeypatch):
    """Flag ON + manifest present → l2_spine/caption/display_name come from the manifest, not
    line-1. Non-vacuity: the manifest values are planted DIVERGENT from line-1, so a helper that
    ignored the manifest (reading line-1) would fail these exact-string asserts."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log = tmp_path / 'logs' / f'{SID}.jsonl'
    log_dir, _ = _manifest_for(
        tmp_path, session_id=SID, active_log=log,
        display_name='ManifestName', caption='ManifestCaption', l2_spine=[{'title': 'M1'}])
    line1 = {'display_name': 'Line1Name', 'caption': 'Line1Caption',
             'l2_spine': [{'title': 'L1'}], 'other': 'keep'}
    p = PoolDouble(log_dir=log_dir)
    out = p._hydrate_metadata_from_session_file(line1, str(log))
    assert out['display_name'] == 'ManifestName'
    assert out['caption'] == 'ManifestCaption'
    assert out['l2_spine'] == [{'title': 'M1'}]
    assert out['other'] == 'keep'          # an unrelated line-1 field is preserved


def test_hydrate_metadata_off_is_identity(tmp_path, monkeypatch):
    """Flag OFF (default) → metadata returned UNCHANGED even with a manifest present: byte-for-byte
    legacy line-1 hydrate."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', False)
    log = tmp_path / 'logs' / f'{SID}.jsonl'
    log_dir, _ = _manifest_for(
        tmp_path, session_id=SID, active_log=log,
        display_name='ManifestName', caption='C', l2_spine=[{'t': 1}])
    line1 = {'display_name': 'Line1Name', 'caption': 'Line1C', 'l2_spine': [{'t': 0}]}
    p = PoolDouble(log_dir=log_dir)
    out = p._hydrate_metadata_from_session_file(line1, str(log))
    assert out == line1   # OFF: manifest ignored


def test_hydrate_metadata_per_field_fallback_on_empty_manifest_field(tmp_path, monkeypatch):
    """Per-field fallback: a field EMPTY in the manifest keeps its line-1 value (a manifest must
    never blank a field the legacy path would have filled)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log = tmp_path / 'logs' / f'{SID}.jsonl'
    log_dir, _ = _manifest_for(          # display_name only; caption + l2_spine empty
        tmp_path, session_id=SID, active_log=log,
        display_name='ManifestName', caption='', l2_spine=[])
    line1 = {'display_name': 'Line1Name', 'caption': 'Line1C', 'l2_spine': [{'t': 7}]}
    p = PoolDouble(log_dir=log_dir)
    out = p._hydrate_metadata_from_session_file(line1, str(log))
    assert out['display_name'] == 'ManifestName'    # non-empty in manifest → manifest wins
    assert out['caption'] == 'Line1C'               # empty in manifest → line-1 kept
    assert out['l2_spine'] == [{'t': 7}]            # empty in manifest → line-1 kept


def test_hydrate_metadata_no_manifest_falls_back_to_line1(tmp_path, monkeypatch):
    """Flag ON but NO manifest for this session → unchanged line-1 (the reattach of a session predating
    session files is unaffected)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    log = log_dir / 'coder_M_20260101_000000000000.jsonl'
    log.write_text('{}\n', encoding='utf-8')
    line1 = {'display_name': 'Line1Name', 'caption': 'L', 'l2_spine': [{'t': 1}]}
    p = PoolDouble(log_dir=log_dir)
    out = p._hydrate_metadata_from_session_file(line1, str(log))
    assert out == line1   # sid resolution → None → metadata unchanged


# ============================================================================
# Finding #1 — R6 base consistency: hydrate uses origin.parent, not logger.log_dir.
# Proves the single base is Path(log_path).parent: the PoolDouble's logger.log_dir points at a
# DIFFERENT, empty dir, yet R6 still hydrates because the manifest lives under origin.parent.
# ============================================================================

def test_hydrate_metadata_uses_origin_parent_not_logger_logdir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_a = tmp_path / 'logA'
    log_a.mkdir()
    log = log_a / f'{SID}.jsonl'
    log.write_text('{}\n')
    write_session_file(
        SessionFile(session_id=SID, agent_class='coder', instance_name='M',
                    display_name='ManifestName', active_log_path=str(log)),
        session_files_dir_for_log_dir(log_a))
    # The logger's log_dir points at a DIFFERENT dir that has no manifest at all.
    other = tmp_path / 'logB'
    other.mkdir()
    p = PoolDouble(log_dir=other)
    out = p._hydrate_metadata_from_session_file({'display_name': 'Line1Name'}, str(log))
    assert out['display_name'] == 'ManifestName'   # resolved via origin.parent, not p._logger.log_dir


# ============================================================================
# Finding #2 — single-source-of-truth active_log_path resolution (all three bases).
# ============================================================================

def test_resolve_active_log_path_three_bases(tmp_path):
    """resolve_active_log_path: absolute as-is, relative against log_dir, empty → co-location."""
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    # absolute pointer -> returned unchanged
    ap = str(log_dir / f'{SID}.jsonl')
    assert resolve_active_log_path(
        SessionFile(session_id=SID, agent_class='c', instance_name='M', active_log_path=ap), log_dir) == ap
    # relative pointer -> resolved against log_dir
    assert resolve_active_log_path(
        SessionFile(session_id=SID, agent_class='c', instance_name='M', active_log_path='x.jsonl'), log_dir) == str(log_dir / 'x.jsonl')
    # empty pointer -> co-location fallback log_dir/<session_id>.jsonl
    assert resolve_active_log_path(
        SessionFile(session_id=SID, agent_class='c', instance_name='M', active_log_path=''), log_dir) == str(log_dir / f'{SID}.jsonl')


def test_resolve_manifest_input_relative_active_log(tmp_path, monkeypatch):
    """A manifest storing a RELATIVE active_log_path resolves against the log dir (previously
    only absolute was exercised)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    (log_dir / f'{SID}.jsonl').write_text('{}\n')
    mpath = write_session_file(
        SessionFile(session_id=SID, agent_class='coder', instance_name='M',
                    active_log_path=f'{SID}.jsonl'),   # relative -> must resolve against log_dir
        session_files_dir_for_log_dir(log_dir))
    p = PoolDouble(log_dir=log_dir)
    assert p._resolve_manifest_input(str(mpath)) == str(log_dir / f'{SID}.jsonl')
