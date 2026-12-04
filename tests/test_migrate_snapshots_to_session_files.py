"""BUG_0478 Phase 3 migration self-test — fake tree, --log-dir pointed at a temp dir.

Builds a disposable log tree (two v1 root manifests, one stale bug0476-era subagent
manifest, one Phase-1 subagent manifest with ``parent_instance`` set, real *.jsonl logs,
two valid envelopes + one corrupt envelope + a ``_corrupt/`` quarantine) and exercises
:func:`agent_cascade.migrate_snapshots_to_session_files.main`:

- dry-run writes nothing;
- --execute embeds the NEWEST valid envelope, upgrades the envelope-less root to
  schema_version 2, deletes the snapshots tree and the stale subagent manifests, and
  never touches the *.jsonl logs;
- a second --execute run is a no-op (idempotent);
- an embed failure aborts BEFORE any deletion (both copies survive).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_cascade import snapshot
from agent_cascade.migrate_snapshots_to_session_files import main as migrate_main
from agent_cascade.session_file import SCHEMA_VERSION, load_session_file

ALPHA_SESSION = 'orchestrator_Alpha_20260101_000000'
BETA_SESSION = 'orchestrator_Beta_20260101_000001'
STALE_SESSION = 'coder_bug0476-exec_20260101_000002'
CHILD_SESSION = 'coder_child_20260101_000003'


def _write_jsonl(path: Path, n: int = 3) -> bytes:
    lines = [json.dumps({'role': 'user', 'content': f'msg {i}'}) for i in range(n)]
    data = ('\n'.join(lines) + '\n').encode('utf-8')
    path.write_bytes(data)
    return data


def _write_manifest(sessions_dir: Path, session_id: str, instance_name: str,
                    *, log_path: Path, parent_instance: str = '') -> Path:
    """Write a v1-shaped manifest (no parent_instance key, as the old server emitted)."""
    raw = {
        'session_id': session_id,
        'agent_class': 'orchestrator',
        'instance_name': instance_name,
        'schema_version': 1,
        'display_name': instance_name,
        'caption': '',
        'created_at': '2026-01-01T00:00:00',
        'last_update': '2026-01-01T00:00:00',
        'active_log_path': str(log_path),
        'chapter_log_paths': [],
        'checkpoint': {},
        'working_dir': '',
        'supervisor': 'System',
        'extra_work_folders_ro': [],
        'extra_work_folders_rw': [],
        'agent_priorities_snapshot': {},
        'l2_spine': [],
    }
    if parent_instance:
        raw['parent_instance'] = parent_instance
    path = sessions_dir / f'{session_id}.session.json'
    path.write_text(json.dumps(raw, indent=2), encoding='utf-8')
    return path


def _make_envelope(log_path: Path, *, stack_id: str, snapshot_id: str,
                   created_at: float,
                   extra_members: dict | None = None) -> dict:
    """A structurally valid envelope whose log reference passes the integrity gate.

    ``extra_members`` maps additional captured stack-member instance names to their log
    paths — used to regression-test that member-name/log presence does NOT make an
    envelope belong to another manifest (production joins on ``stack_id`` only).
    """
    def _inst(name: str, log: Path) -> snapshot.InstanceSnapshot:
        return snapshot.InstanceSnapshot(
            identity={'name': name, 'agent_class': 'orchestrator'},
            clocks={'kv_birth_ts': None},
            log=snapshot._capture_log_reference(str(log)),
            state={'state': 'IDLE'},
            compression={},
            system_prompt={},
            token_counters={},
            budget={},
            loop_detection={},
            mcp={},
            memory_hints={},
            llm_override={},
        )

    instances = {stack_id: _inst(stack_id, log_path)}
    for name, member_log in (extra_members or {}).items():
        instances[name] = _inst(name, member_log)
    env = snapshot.SnapshotEnvelope(
        snapshot_id=snapshot_id,
        stack_id=stack_id,
        created_at=created_at,
        trigger='park',
        instances=instances,
        pool_state=snapshot.PoolStateSnapshot(),
    )
    return env.to_dict()


@pytest.fixture
def fake_tree(tmp_path: Path):
    """The disposable log tree; returns (log_dir, paths, jsonl_bytes)."""
    log_dir = tmp_path / 'logs'
    sessions_dir = log_dir / 'sessions'
    snapshots_dir = log_dir / 'snapshots'
    sessions_dir.mkdir(parents=True)
    snapshots_dir.mkdir()

    alpha_log = log_dir / f'{ALPHA_SESSION}.jsonl'
    beta_log = log_dir / f'{BETA_SESSION}.jsonl'
    stale_log = log_dir / f'{STALE_SESSION}.jsonl'
    jsonl_bytes = {
        alpha_log: _write_jsonl(alpha_log),
        beta_log: _write_jsonl(beta_log),
        stale_log: _write_jsonl(stale_log),
    }

    _write_manifest(sessions_dir, ALPHA_SESSION, 'Alpha', log_path=alpha_log)
    _write_manifest(sessions_dir, BETA_SESSION, 'Beta', log_path=beta_log)
    _write_manifest(sessions_dir, STALE_SESSION, 'bug0476-exec', log_path=stale_log)
    _write_manifest(sessions_dir, CHILD_SESSION, 'child', log_path=alpha_log,
                    parent_instance='Alpha')

    # Two valid envelopes for Alpha (the older one must LOSE) + one corrupt + quarantine.
    (snapshots_dir / 'env_alpha_old.json').write_text(
        json.dumps(_make_envelope(alpha_log, stack_id='Alpha',
                                  snapshot_id='snap-alpha-old', created_at=100.0)),
        encoding='utf-8')
    (snapshots_dir / 'env_alpha_new.json').write_text(
        json.dumps(_make_envelope(alpha_log, stack_id='Alpha',
                                  snapshot_id='snap-alpha-new', created_at=300.0,
                                  extra_members={'Beta': beta_log})),
        encoding='utf-8')
    (snapshots_dir / 'env_bad.json').write_text(
        json.dumps({'schema_version': 99, 'snapshot_id': 'x', 'stack_id': 'Alpha'}),
        encoding='utf-8')
    corrupt_dir = snapshots_dir / '_corrupt'
    corrupt_dir.mkdir()
    (corrupt_dir / 'legacy.json').write_text('not json', encoding='utf-8')
    (corrupt_dir / 'legacy.json.reason.txt').write_text('quarantined', encoding='utf-8')

    paths = {
        'log_dir': log_dir,
        'sessions_dir': sessions_dir,
        'snapshots_dir': snapshots_dir,
        'alpha_manifest': sessions_dir / f'{ALPHA_SESSION}.session.json',
        'beta_manifest': sessions_dir / f'{BETA_SESSION}.session.json',
        'stale_manifest': sessions_dir / f'{STALE_SESSION}.session.json',
        'child_manifest': sessions_dir / f'{CHILD_SESSION}.session.json',
        'alpha_log': alpha_log,
        'beta_log': beta_log,
        'stale_log': stale_log,
    }
    return log_dir, paths, jsonl_bytes


def _run(log_dir: Path, *extra: str) -> int:
    return migrate_main(['--log-dir', str(log_dir), *extra])


def _tree_snapshot(root: Path):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob('*')) if p.is_file()}


def test_dry_run_writes_nothing(fake_tree, capfd):
    log_dir, _, _ = fake_tree
    before = _tree_snapshot(log_dir)
    rc = _run(log_dir)
    assert rc == 0
    assert _tree_snapshot(log_dir) == before
    out = capfd.readouterr().out
    assert 'WOULD EMBED' in out and ALPHA_SESSION in out
    assert 'WOULD DELETE' in out and STALE_SESSION in out
    assert (log_dir / 'snapshots').exists()  # dry-run never removes the snapshots tree


def test_execute_embeds_upgrades_and_cleans(fake_tree, capfd):
    log_dir, paths, jsonl_bytes = fake_tree
    rc = _run(log_dir, '--execute')
    assert rc == 0
    out = capfd.readouterr().out
    assert 'invalid envelope' in out  # corrupt envelope skipped with a warning

    # Alpha: newest valid envelope embedded, schema bumped to 2.
    alpha = load_session_file(paths['alpha_manifest'])
    assert alpha is not None
    assert alpha.schema_version == SCHEMA_VERSION == 2
    assert alpha.stack_state['snapshot_id'] == 'snap-alpha-new'
    assert alpha.stack_state['stack_id'] == 'Alpha'
    assert alpha.stack_state['instances']['Alpha']['log']['path'] == str(paths['alpha_log'])
    assert alpha.last_update > '2026-01-01T00:00:00'

    # Beta: the only envelope naming it is Alpha's (Beta captured as a MEMBER); the
    # production join is stack_id only, so Beta stays empty and is upgraded to v2 (§5.1).
    beta = load_session_file(paths['beta_manifest'])
    assert beta is not None
    assert beta.schema_version == SCHEMA_VERSION
    assert beta.stack_state == {}

    # Legacy layout + stale subagent manifests deleted (tree incl. _corrupt/).
    assert not paths['snapshots_dir'].exists()
    assert not paths['stale_manifest'].exists()
    assert not paths['child_manifest'].exists()

    # Source of truth untouched: every *.jsonl survives byte-for-byte.
    for log_path, data in jsonl_bytes.items():
        assert log_path.exists()
        assert log_path.read_bytes() == data


def test_execute_is_idempotent(fake_tree):
    log_dir, paths, _ = fake_tree
    assert _run(log_dir, '--execute') == 0
    after_first = {p: p.read_bytes() for p in paths.values() if p.is_file()}
    assert _run(log_dir, '--execute') == 0
    after_second = {p: p.read_bytes() for p in paths.values() if p.is_file()}
    assert after_first == after_second


def test_embed_failure_aborts_before_deletion(fake_tree, monkeypatch, capfd):
    log_dir, paths, jsonl_bytes = fake_tree
    before_alpha = paths['alpha_manifest'].read_bytes()

    def _boom(*args, **kwargs):
        raise OSError('disk on fire')

    monkeypatch.setattr(
        'agent_cascade.migrate_snapshots_to_session_files.write_session_file', _boom)
    rc = _run(log_dir, '--execute')
    assert rc == 1
    assert 'ABORT' in capfd.readouterr().out
    # Nothing deleted: both copies survive the failed run.
    assert paths['snapshots_dir'].exists()
    assert paths['stale_manifest'].exists()
    assert paths['child_manifest'].exists()
    assert paths['alpha_manifest'].read_bytes() == before_alpha
    for log_path, data in jsonl_bytes.items():
        assert log_path.read_bytes() == data
