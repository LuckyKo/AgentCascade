"""BUG_0455 regression: session save/load persists + restores work folders (ro/rw).

Root cause: work folders lived ONLY as human-readable text in the '## Session Metadata'
system-prompt block, sourced from the LIVE global operation_manager singleton. The JSONL
line-1 metadata dict had NO folder keys, so on load there was nothing to restore.

This file covers two of the three planes:
  * Persistence (Phase 1) — the logger writes machine-readable folder keys + a workspace-root
    working_dir (om.base_dir, not os.getcwd()) into JSONL line 1.
  * Display (Phase 3) — a restored instance's prompt shows the SAVED folders, not the divergent
    live global folders.

The third plane, enforcement (Phase 2 + 4a: load swaps the live global operation_manager so
path_security / code-interpreter grants match the prompt), is tested in
test_session_restore_pool_ref.py where the proven _PoolDouble(SessionIOMixin) load harness lives.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock

from agent_cascade.engine.helpers import _build_session_metadata
from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger
from agent_cascade.operation_manager import OperationManager


def _read_line1_metadata(path):
    """Parse the JSONL line-1 metadata dict (the machine-readable persisted state)."""
    with open(path, 'r', encoding='utf-8') as f:
        first = f.readline().strip()
    return json.loads(first)['metadata']


# ── Phase 1: persistence ──────────────────────────────────────────────

def test_logger_persists_work_folders_and_workspace_root(tmp_path):
    """Line-1 metadata carries the live OM's folders + base_dir (not os.getcwd())."""
    om = OperationManager(base_dir=str(tmp_path / 'workspace'))
    ro = tmp_path / 'ro1'
    rw = tmp_path / 'rw1'
    ro.mkdir()
    rw.mkdir()
    om.set_extra_work_folders([str(ro)], [str(rw)])

    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    logger = AgentInstanceLogger('coder', 'wkr', str(log_dir), operation_manager=om)
    try:
        md = _read_line1_metadata(logger.log_path)

        # Folder keys round-trip as the OM's resolved paths.
        assert sorted(Path(p) for p in md['extra_work_folders_ro']) == sorted({ro.resolve()})
        assert sorted(Path(p) for p in md['extra_work_folders_rw']) == sorted({rw.resolve()})
        # working_dir is the workspace root, not the process CWD.
        assert Path(md['working_dir']) == om.base_dir
    finally:
        logger.close()


def test_logger_without_operation_manager_degrades_safely(tmp_path):
    """Bare construction (legacy / test call sites with no OM): keys exist as empty lists,
    working_dir is a non-empty string — never raises. Keeps ~20+ existing call sites working."""
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    logger = AgentInstanceLogger('coder', 'wkr', str(log_dir))
    try:
        md = _read_line1_metadata(logger.log_path)
        assert md['extra_work_folders_ro'] == []
        assert md['extra_work_folders_rw'] == []
        assert isinstance(md['working_dir'], str) and md['working_dir']
    finally:
        logger.close()


# ── Phase 3: display prefers saved folders ────────────────────────────

def _make_pool_with_live_folders():
    """MagicMock pool whose live operation_manager has divergent folders."""
    pool = MagicMock()
    pool.operation_manager = MagicMock()
    pool.operation_manager.base_dir = '/live/base'
    pool.operation_manager.extra_work_folders_ro = ['/live/ro']
    pool.operation_manager.extra_work_folders_rw = ['/live/rw']
    log_inst = MagicMock()
    log_inst.data = {'metadata': {}}
    log_inst.log_path = '/fake/log.jsonl'
    pool.get_logger.return_value = log_inst
    return pool


def _make_instance(saved_folders):
    """MagicMock instance with _saved_work_folders set (or auto-MagicMock if None)."""
    inst = MagicMock()
    inst.instance_name = 'restored'
    inst.agent_class = 'coder'
    inst.parent_instance = None
    if saved_folders is not None:
        inst._saved_work_folders = saved_folders
    return inst


def test_build_session_metadata_prefers_saved_folders():
    """A restored instance shows the SAVED folders, not the divergent live global folders."""
    pool = _make_pool_with_live_folders()
    inst = _make_instance({'ro': ['/saved/ro'], 'rw': ['/saved/rw']})

    result = _build_session_metadata(pool, inst)

    assert '/saved/ro' in result, f"Expected saved RO in metadata:\n{result}"
    assert '/saved/rw' in result, f"Expected saved RW in metadata:\n{result}"
    assert '/live/ro' not in result, f"Live RO leaked into restored display:\n{result}"
    assert '/live/rw' not in result, f"Live RW leaked into restored display:\n{result}"


def test_build_session_metadata_falls_back_to_live_om_when_no_saved_folders():
    """Negative control: a fresh instance (no real _saved_work_folders dict) still shows the
    live global folders. This is also the guard that keeps a MagicMock's auto-attribute
    (non-dict) from being mistaken for a saved folder set."""
    pool = _make_pool_with_live_folders()
    inst = _make_instance(None)  # _saved_work_folders stays an auto-MagicMock, not a dict

    result = _build_session_metadata(pool, inst)

    assert '/live/ro' in result, f"Expected live RO for fresh instance:\n{result}"
    assert '/live/rw' in result, f"Expected live RW for fresh instance:\n{result}"


def test_saved_folders_win_over_logger_fallback_when_om_is_none():
    """BUG_0530: with no operation_manager the logger fallback re-assigns the folder lists.

    The saved snapshot must be applied AFTER that fallback, otherwise a soul-refreshed
    (or restored) session silently reverts to the logged/live folders and loses the path
    list the user configured.
    """
    pool = MagicMock()
    pool.operation_manager = None  # force the logger fallback branch
    log_inst = MagicMock()
    log_inst.data = {'metadata': {
        'working_dir': '/logged/base',
        'extra_work_folders_ro': ['/logged/ro'],
        'extra_work_folders_rw': ['/logged/rw'],
    }}
    log_inst.log_path = '/fake/log.jsonl'
    pool.get_logger.return_value = log_inst
    inst = _make_instance({'ro': ['/saved/ro'], 'rw': ['/saved/rw']})

    result = _build_session_metadata(pool, inst)

    assert '/saved/ro' in result, f"Saved RO clobbered by logger fallback:\n{result}"
    assert '/saved/rw' in result, f"Saved RW clobbered by logger fallback:\n{result}"
    assert '/logged/ro' not in result, f"Logger RO leaked:\n{result}"
    assert '/logged/rw' not in result, f"Logger RW leaked:\n{result}"
