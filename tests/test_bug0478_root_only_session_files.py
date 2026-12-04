"""BUG_0478 Phase 1: root-only session-file minting + root-only listing.

A session file is the single ROOT-level artefact (per the BUG_0478 directive). Subagents
carry ``parent_instance`` in their line-1 metadata, so:

* ``_mint_session_file`` (logger creation path) must NOT mint for a subagent;
* ``_ensure_session_file_for_log`` (lazy upgrade of a legacy log) must NOT mint for a subagent;
* ``_scan_sessions_sync`` must EXCLUDE a subagent manifest from the listing.

Root == empty/absent ``parent_instance`` (same rule as the mint gate and the list filter).
"""

import json
from pathlib import Path

from agent_cascade.api_server import _ensure_session_file_for_log, _scan_sessions_sync
from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger
from agent_cascade.session_file import (
    SessionFile,
    session_file_path,
    session_files_dir_for_log_dir,
    write_session_file,
)

ROOT_SID = 'orchestrator_Maine_20261204_100000000000'
SUB_SID = 'coder_worker_20261204_100000000001'


def _write_log(log_path: Path, *, parent_instance=None):
    """Write a minimal loadable session log; ``parent_instance`` seeds line-1 metadata."""
    meta = {'agent_class': 'orchestrator', 'instance_name': log_path.stem.split('_')[1],
            'current_log_path': str(log_path)}
    if parent_instance is not None:
        meta['parent_instance'] = parent_instance
    log_path.write_text(json.dumps({'metadata': meta}) + '\n', encoding='utf-8')


# ── Mint gate: subagent mints NO manifest, root does ────────────────────────

def test_subagent_logger_mints_no_manifest(tmp_path):
    log_dir = tmp_path / 'logs'
    AgentInstanceLogger('coder', 'worker', str(log_dir),
                        base_metadata={'supervisor': 'Maine', 'parent_instance': 'Maine'})
    sessions_dir = session_files_dir_for_log_dir(log_dir)
    assert not sessions_dir.exists(), 'a subagent must not mint a session file (BUG_0478)'


def test_root_logger_mints_manifest(tmp_path):
    log_dir = tmp_path / 'logs'
    log = AgentInstanceLogger('orchestrator', 'Maine', str(log_dir),
                              base_metadata={'supervisor': 'User', 'parent_instance': None})
    sessions_dir = session_files_dir_for_log_dir(log_dir)
    manifest = session_file_path(sessions_dir, Path(log.log_path).stem)
    assert manifest.exists(), f'root must mint a session file at {manifest}'
    raw = json.loads(manifest.read_text(encoding='utf-8'))
    assert raw['parent_instance'] == ''          # root marker on disk
    assert raw['schema_version'] == 2


def test_lazy_upgrade_skips_subagent_log(tmp_path):
    """The second mint site (_ensure_session_file_for_log) honours the same gate."""
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    sub_log = log_dir / f'{SUB_SID}.jsonl'
    _write_log(sub_log, parent_instance='Maine')
    root_log = log_dir / f'{ROOT_SID}.jsonl'
    _write_log(root_log)

    _ensure_session_file_for_log(str(sub_log), log_dir)
    _ensure_session_file_for_log(str(root_log), log_dir)

    sessions_dir = session_files_dir_for_log_dir(log_dir)
    assert not session_file_path(sessions_dir, SUB_SID).exists()
    assert session_file_path(sessions_dir, ROOT_SID).exists()


# ── List filter: subagent manifest excluded from the listing ────────────────

def test_scan_excludes_subagent_manifest(tmp_path):
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True)
    sessions_dir = session_files_dir_for_log_dir(log_dir)
    _write_log(log_dir / f'{ROOT_SID}.jsonl')
    _write_log(log_dir / f'{SUB_SID}.jsonl', parent_instance='Maine')
    write_session_file(SessionFile(session_id=ROOT_SID, agent_class='orchestrator',
                                   instance_name='Maine', active_log_path=str(log_dir / f'{ROOT_SID}.jsonl')),
                       sessions_dir)
    write_session_file(SessionFile(session_id=SUB_SID, agent_class='coder',
                                   instance_name='worker', parent_instance='Maine',
                                   active_log_path=str(log_dir / f'{SUB_SID}.jsonl')),
                       sessions_dir)

    sessions = _scan_sessions_sync(log_dir)
    names = [s['name'] for s in sessions]
    assert names == ['Maine'], f'subagent manifest must be filtered out; got {sessions}'
