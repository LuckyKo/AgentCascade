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
from unittest.mock import MagicMock

from agent_cascade.api_server import _ensure_session_file_for_log, _scan_sessions_sync
from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger
from agent_cascade.pool.logger_mgr import LoggerManager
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


# ── Chokepoint: a bare get_logger must resolve parent_instance from the registry ──────
#
# BUG_0478 root cause: LoggerManager.get_logger defaulted a bare call (no base_metadata) to
# parent_instance=None, so _mint_session_file's root-only guard (agent_instance_logger.py:577)
# was falsy and minted a manifest for EVERY instance — including subagents. Any of ~20 bare
# re-fetch sites could win the create race. The fix resolves parent_instance from the live pool
# instance registry at the create-branch (the single chokepoint), so all bare sites are correct.

def _mock_pool(registry):
    """Mock pool for the LoggerManager chokepoint test.

    ``instances`` MUST be a real dict: on a bare MagicMock ``.instances`` is an auto-attr mock and
    ``.get(name)`` returns a truthy mock regardless of contents, which would mark every instance as
    a child and pass the subagent test for the wrong reason (see magicmock-autoattr-truthy-guard).
    ``operation_manager``/``api_router`` are pinned to None so a MagicMock never leaks into logger
    internals (AgentInstanceLogger reads extra_work_folders/agent_priorities off them)."""
    pool = MagicMock()
    pool.instances = registry
    pool.operation_manager = None
    pool.api_router = None
    return pool


def test_bare_get_logger_for_subagent_resolves_parent_and_skips_mint(tmp_path):
    """Race-winner simulation: a registered child reached by a BARE get_logger must get its real
    parent (truthy) so the mint guard skips — this is the bug being fixed."""
    pool = _mock_pool({'worker': MagicMock(parent_instance='ACWork')})
    mgr = LoggerManager(pool, str(tmp_path))

    log = mgr.get_logger('worker', 'coder')            # bare call — no base_metadata
    assert log.data['metadata']['parent_instance'] == 'ACWork', \
        'bare get_logger must read parent_instance from the live registry'
    # Truthy parent_instance → _mint_session_file's guard returns early → no manifest dir minted.
    sessions_dir = session_files_dir_for_log_dir(Path(mgr.log_dir))
    assert not sessions_dir.exists(), \
        'subagent bare get_logger must not mint a session file (BUG_0478 chokepoint)'


def test_bare_get_logger_for_root_still_mints(tmp_path):
    """A registered root (parent_instance None) must still mint — the fix must not regress roots.
    parent resolves via `parent or ''` to '' (falsy) → mint allowed."""
    pool = _mock_pool({'Maine': MagicMock(parent_instance=None)})
    mgr = LoggerManager(pool, str(tmp_path))

    log = mgr.get_logger('Maine', 'orchestrator')      # bare call — no base_metadata
    assert log.data['metadata']['parent_instance'] == '', \
        "root's parent_instance must resolve to '' (parent or '')"
    sessions_dir = session_files_dir_for_log_dir(Path(mgr.log_dir))
    assert sessions_dir.exists(), 'root bare get_logger must still mint (no regression)'


def test_bare_get_logger_for_child_via_create_new_session_skips_mint(tmp_path):
    """create_new_session shares the same chokepoint helper — a New-Session on a child must not
    mint either, even though its callers are root-targeted today."""
    pool = _mock_pool({'worker': MagicMock(parent_instance='ACWork')})
    mgr = LoggerManager(pool, str(tmp_path))

    mgr.create_new_session('worker', 'coder')          # no base_metadata param exists here
    log = mgr.get_logger('worker', 'coder')
    assert log.data['metadata']['parent_instance'] == 'ACWork'
    assert not session_files_dir_for_log_dir(Path(mgr.log_dir)).exists()


def test_bare_mock_pool_degrades_to_root(tmp_path):
    """The auto-attribute trap: pool.instances on a BARE MagicMock is a truthy mock, not a dict.
    _resolve_parent_instance must treat it as 'no registry' (root '') rather than letting a truthy
    mock parent mark every instance as a child and silently suppress root mints."""
    pool = MagicMock()                                 # .instances is an auto-attr mock, NOT a dict
    pool.operation_manager = None
    pool.api_router = None
    mgr = LoggerManager(pool, str(tmp_path))

    log = mgr.get_logger('Maine', 'orchestrator')
    assert log.data['metadata']['parent_instance'] == '', \
        'bare mock pool must degrade to root, not auto-truthy parent_instance'
    assert session_files_dir_for_log_dir(Path(mgr.log_dir)).exists(), \
        'a bare-mock root must still mint (the guard did not mis-fire as child)'
