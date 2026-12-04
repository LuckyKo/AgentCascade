"""BUG_0473 P2: session-file-first boot-scan + listing (flag-gated).

All new behavior sits behind ``SESSION_FILES_ENABLED`` (default OFF):

* ON  → ``_scan_sessions_sync`` lists sessions from ``<log_dir>/sessions/*.session.json``
  manifests (identity from the manifest; size/mtime from ``stat`` of the referenced active
  log). A present-but-stale manifest with an EMPTY caption falls back to the content-derived
  caption, never showing blank data (the dual-write staleness window until P3+ updates mints).
* OFF → the ``os.scandir('*.jsonl')`` log-as-session path runs byte-for-byte unchanged.

The scan derives the sessions dir from the already-instance-resolved ``log_dir``, so named
instances read ``logs_<id>/sessions/`` and never plain ``logs/``. A legacy dir with only
``*.jsonl`` (flag ON but nothing migrated, or flag OFF) still lists identically via the
legacy fallback — the "old files still load" dual-read guarantee.
"""

import json
import os
from pathlib import Path

from agent_cascade import settings
from agent_cascade.agent_identity import strip_birth_stamp
from agent_cascade.api_server import (
    _ensure_session_file_for_log,
    _scan_sessions_sync,
    _session_from_manifest,
)
from agent_cascade.instance_id import get_session_files_dir, get_session_log_dir
from agent_cascade.session_file import (
    SessionFile,
    load_session_file,
    session_file_path,
    session_files_dir_for_log_dir,
    write_session_file,
)

# A realistic immutable session id == the log filename stem (agent_class_instance_ts).
SID = 'orchestrator_Maine_20261203_141000123456'


def _write_log(log_path: Path, *, caption: str = '', content: str = 'hello world'):
    """Write a minimal loadable session log (line-1 metadata + a user line for the caption)."""
    meta = {'agent_class': 'orchestrator', 'instance_name': 'Maine',
            'current_log_path': str(log_path)}
    if caption:
        meta['caption'] = caption
    lines = [json.dumps({'metadata': meta}),
             json.dumps({'role': 'user', 'content': content})]
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _write_manifest(sessions_dir: Path, *, active_log_path: str, caption: str = '',
                    instance_name: str = 'Maine'):
    """Write a session-file manifest under ``sessions_dir`` (no log-side state)."""
    sf = SessionFile(session_id=SID, agent_class='orchestrator',
                     instance_name=instance_name, caption=caption,
                     active_log_path=active_log_path)
    write_session_file(sf, sessions_dir)


# ── ON: session-file-first listing ──────────────────────────────────────────

def test_on_lists_session_from_manifest_only(tmp_path, monkeypatch):
    """Flag ON, a dir holding ONLY sessions/<x>.session.json (no top-level *.jsonl) is listed.

    With no top-level *.jsonl, the legacy scan would return nothing, so a non-empty result
    proves the session-file-first branch ran (non-vacuity by construction).
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', False)   # base shape (no display alias)
    log_dir = tmp_path / 'logs'
    sessions_dir = session_files_dir_for_log_dir(log_dir)
    # No log file at all: only the manifest references a (missing) log.
    _write_manifest(sessions_dir, active_log_path=str(log_dir / f'{SID}.jsonl'))

    sessions = _scan_sessions_sync(log_dir)
    assert len(sessions) == 1, f'expected the manifest to be listed; got {sessions}'
    s = sessions[0]
    assert s['name'] == 'Maine'
    assert s['agent'] == 'orchestrator'
    assert s['timestamp'] == '20261203_141000123456'   # parsed from session_id (the log stem)
    assert 'display_name' not in s                     # flag OFF for stack-swap here
    # Missing active log → non-loadable, sized off the manifest mtime, path points at the
    # P0 co-location guess.
    assert s['loadable'] is False
    assert s['path'] == str(log_dir / f'{SID}.jsonl')


def test_on_lists_identity_from_manifest_stat_from_active_log(tmp_path, monkeypatch):
    """Flag ON: caption/size/mtime come from the manifest + referenced active log (stat)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    active = log_dir / f'{SID}.jsonl'
    _write_log(active, caption='a fresh caption')
    _write_manifest(session_files_dir_for_log_dir(log_dir),
                    active_log_path=str(active), caption='manifest caption')

    [s] = _scan_sessions_sync(log_dir)
    assert s['caption'] == 'manifest caption'          # manifest is authoritative when non-empty
    assert s['size'] == active.stat().st_size
    assert s['mtime'] == active.stat().st_mtime
    assert s['loadable'] is True
    assert s['path'] == str(active)                    # path still points at the loadable log


def test_on_stale_empty_caption_falls_back_to_content(tmp_path, monkeypatch):
    """Carried-forward staleness fix: an EMPTY manifest caption falls back to the content caption.

    P0 only mints caption at creation and nothing updates it until later phases, so a
    present-but-stale manifest can have an empty caption while the legacy path would compute
    one fresh. The listing must show the content-derived caption, never a blank.
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    active = log_dir / f'{SID}.jsonl'
    _write_log(active, content='the very first user message')   # log has content, no caption field
    _write_manifest(session_files_dir_for_log_dir(log_dir),
                    active_log_path=str(active), caption='')      # stale/blank manifest caption

    [s] = _scan_sessions_sync(log_dir)
    assert s['caption'] == 'the very first user message', \
        f"blank caption leaked to the listing: {s['caption']!r}"


# ── OFF / legacy fallback: backwards-compat regression ──────────────────────

def test_off_lists_legacy_jsonl_unchanged(tmp_path, monkeypatch):
    """Flag OFF (default): only *.jsonl → listed via the untouched legacy path."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', False)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    _write_log(log_dir / f'{SID}.jsonl', caption='legacy')

    sessions = _scan_sessions_sync(log_dir)
    assert [s['name'] for s in sessions] == ['Maine']
    # OFF mints nothing.
    assert not session_files_dir_for_log_dir(log_dir).exists()


def test_on_falls_back_to_legacy_when_no_manifests(tmp_path, monkeypatch):
    """ON but not yet migrated (only *.jsonl, no sessions/) → legacy scan still lists them.

    The dual-read "old files still load" guarantee: session-file-first only wins when at
    least one readable manifest exists.
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    _write_log(log_dir / f'{SID}.jsonl', caption='legacy-only')
    (log_dir / 'sessions').mkdir()   # sessions dir exists but is empty

    sessions = _scan_sessions_sync(log_dir)
    assert [s['name'] for s in sessions] == ['Maine']
    assert sessions[0]['caption'] == 'legacy-only'


def test_on_ignores_session_json_in_top_level(tmp_path, monkeypatch):
    """The legacy top-level scan must never pick up *.session.json as a session."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    # Session file placed at top level (wrong place) — not a *.jsonl, must be ignored.
    (log_dir / f'{SID}.session.json').write_text('{}', encoding='utf-8')

    assert _scan_sessions_sync(log_dir) == []


# ── Instance isolation: route through get_session_files_dir ─────────────────

def _make_pool(workspace: Path):
    from agent_cascade.agent_pool import AgentPool

    class _StubOperationManager:
        base_dir = workspace

    llm_cfg = {'model': 'test_model', 'model_server': 'http://127.0.0.1:1/v1',
               'api_key': 'EMPTY', 'model_type': 'qwenvl_oai', 'max_input_tokens': 8192}
    return AgentPool(llm_cfg, agents_dir=str(Path(settings.__file__).parent / 'agents'),
                     workspace_dir=str(workspace), operation_manager=_StubOperationManager())


def test_on_named_instance_reads_suffixed_sessions_dir(tmp_path, monkeypatch):
    """With AGENT_CASCADE_INSTANCE_ID set, sessions in logs_<id>/sessions/ are listed.

    Drives the real get_session_log_dir / get_session_files_dir resolvers under the env var.
    The session lives ONLY in the suffixed dir; plain logs/ (with a decoy manifest) must be
    ignored — proving every new read path is instance-isolated, not hardcoded.
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    instance_id = 'p2inst'
    saved = os.environ.get('AGENT_CASCADE_INSTANCE_ID')
    os.environ['AGENT_CASCADE_INSTANCE_ID'] = instance_id
    try:
        workspace = tmp_path / 'workspace'
        pool = _make_pool(workspace)
        resolved_log = get_session_log_dir(pool)
        resolved_files = get_session_files_dir(pool)

        # Resolver sanity: the files dir is exactly the instance-suffixed log dir / 'sessions'.
        suffixed = workspace / f'logs_{instance_id}'
        assert resolved_log == suffixed
        assert resolved_files == suffixed / 'sessions'

        # Real session lives ONLY in logs_<id>/sessions/ (no top-level jsonl).
        _write_manifest(resolved_files, active_log_path=str(resolved_log / f'{SID}.jsonl'))
        # Decoy in the PLAIN logs dir: must never be listed for a named instance.
        _write_manifest(workspace / 'logs' / 'sessions',
                        active_log_path=str(workspace / 'logs' / f'{SID}.jsonl'),
                        instance_name='decoy')

        names = sorted(s['name'] for s in _scan_sessions_sync(resolved_log))
        assert names == ['Maine'], f"named-instance scan should see only logs_<id>/, got {names}"
    finally:
        if saved is None:
            os.environ.pop('AGENT_CASCADE_INSTANCE_ID', None)
        else:
            os.environ['AGENT_CASCADE_INSTANCE_ID'] = saved


# ── Lazy upgrade on open/load ───────────────────────────────────────────────

def test_lazy_upgrade_materializes_manifest_from_line1(tmp_path, monkeypatch):
    """Flag ON: loading a legacy log with no manifest materializes sessions/<stem>.session.json."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    log = log_dir / f'{SID}.jsonl'
    _write_log(log, caption='from line1')

    _ensure_session_file_for_log(str(log), log_dir)

    manifest = session_file_path(session_files_dir_for_log_dir(log_dir), SID)
    assert manifest.exists(), 'lazy upgrade did not materialize the manifest'
    sf = SessionFile.from_dict(json.loads(manifest.read_text(encoding='utf-8')))
    assert sf.session_id == SID
    assert sf.active_log_path == str(log)              # seeded from current_log_path
    assert sf.agent_class == 'orchestrator'
    assert sf.instance_name == 'Maine'
    assert sf.caption == 'from line1'


def test_lazy_upgrade_is_idempotent(tmp_path, monkeypatch):
    """A second call with an existing manifest must NOT overwrite it (skip-if-exists)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    log = log_dir / f'{SID}.jsonl'
    _write_log(log)
    manifest = session_file_path(session_files_dir_for_log_dir(log_dir), SID)

    _ensure_session_file_for_log(str(log), log_dir)
    first = manifest.read_text(encoding='utf-8')
    _ensure_session_file_for_log(str(log), log_dir)   # second call: must skip
    assert manifest.read_text(encoding='utf-8') == first


def test_lazy_upgrade_off_is_a_noop(tmp_path, monkeypatch):
    """Flag OFF (non-vacuity twin): the legacy path mints nothing on load."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', False)
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    log = log_dir / f'{SID}.jsonl'
    _write_log(log)

    _ensure_session_file_for_log(str(log), log_dir)
    assert not session_files_dir_for_log_dir(log_dir).exists()


# ── Shape-swap under ENABLE_STACK_SWAP ──────────────────────────────────────

def test_on_stack_swap_shape_swap(tmp_path, monkeypatch):
    """Finding #3: under ENABLE_STACK_SWAP the manifest listing swaps name/display_name/instance_name.

    The suite normally runs with ENABLE_STACK_SWAP=False, so the shape-swap branch in
    _session_from_manifest is otherwise uncovered. Drives _session_from_manifest directly with a
    stamped instance_name so strip_birth_stamp genuinely changes the displayed name.
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
    try:
        stamped = 'Maine_20261203_141000'             # birth-stamped (YYYYMMDD_HHMMSS) → strips to 'Maine'
        log_dir = tmp_path / 'logs'
        log_dir.mkdir(parents=True)
        log = log_dir / f'{SID}.jsonl'
        _write_log(log, caption='x')
        sessions_dir = session_files_dir_for_log_dir(log_dir)
        _write_manifest(sessions_dir, active_log_path=str(log), caption='x',
                        instance_name=stamped)
        manifest_path = session_file_path(sessions_dir, SID)

        sf = load_session_file(manifest_path)
        assert sf is not None
        sess = _session_from_manifest(sf, log_dir, manifest_path)

        expected = strip_birth_stamp(stamped)
        assert 'display_name' in sess, 'display_name must be present under stack-swap'
        assert expected != stamped, 'fixture must carry a stamp that strip actually removes'
        assert sess['name'] == sess['display_name'] == expected
        assert sess['instance_name'] == sf.instance_name == stamped
    finally:
        # Explicitly restore the suite default (False); monkeypatch would restore it anyway.
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', False)


# ── Fail-soft: bad line-1 during lazy upgrade ───────────────────────────────

def test_lazy_upgrade_bad_line1_is_failsoft(tmp_path, monkeypatch):
    """Finding #4: a bad line-1 (non-JSON / empty / metadata-not-dict) must never raise nor mint.

    Each case uses a fresh subdir so the skip-if-exists guard can't mask a spurious earlier mint.
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    bad_line1s = ['not valid json', '', json.dumps({'nope': 1}), json.dumps({'metadata': 'str'})]
    for i, line1 in enumerate(bad_line1s):
        sid = f'orchestrator_Bad_{i}_20260101_000000000000'
        log_dir = tmp_path / f'logs_{i}'
        log_dir.mkdir(parents=True)
        log = log_dir / f'{sid}.jsonl'
        log.write_text(line1 + ('\n' if line1 else ''), encoding='utf-8')

        _ensure_session_file_for_log(str(log), log_dir)          # must not raise
        assert not session_file_path(session_files_dir_for_log_dir(log_dir), sid).exists(), \
            f"bad line-1 {line1!r} must not materialize a manifest"
