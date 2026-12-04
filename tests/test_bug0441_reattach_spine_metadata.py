"""BUG_0441: the l2_spine manifest (and caption) must survive a session restart.

_reattach_instance_log reopened the logger with base_metadata=None, so the origin
log's line-1 metadata (which carries l2_spine, written by the L2 consolidation
hook) was dropped. The spine ToC then rendered blank after every restore.

Fix: pass the parsed origin metadata as base_metadata so the manifest survives.
"""
import json
from pathlib import Path

from agent_cascade import snapshot
from tests._snapshot_fleet_double import (
    PoolDouble,
    ROOT,
    make_instance,
)

_SPINE = [
    {'seq': 1, 'caption': 'security hardening', 'time_range': [10, 20], 'file': '/s/a.jsonl'},
    {'seq': 2, 'caption': 'L2 spine archive', 'time_range': [30, 40], 'file': '/s/b.jsonl'},
]


def _reattach(pool, inst, origin):
    """Drive the REAL _reattach_instance_log against a bare instance double."""
    inst.conversation = []
    inst.rebuild_conversation = lambda msgs: setattr(inst, 'conversation', list(msgs))
    pool.instances[inst.instance_name] = inst
    log_ref = snapshot._capture_log_reference(str(origin))
    assert snapshot.validate_log_reference(log_ref) is None
    pool._reattach_instance_log(inst, log_ref, snapshot_id='s441')
    return pool._logger._loggers[(inst.instance_name, 'orchestrator')]


def _write_log(path, meta, n_msgs):
    lines = [json.dumps({'metadata': meta})]
    for i in range(n_msgs):
        lines.append(json.dumps({'role': 'user' if i % 2 else 'assistant', 'content': f'msg {i}'}))
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def test_reattach_preserves_l2_spine_manifest(tmp_path):
    """The l2_spine manifest (plus caption) from the origin log's line-1 metadata
    must be carried into the reopened logger. Reattach is IN-PLACE (BUG_0473 P1 /
    BUG_0476 removed copy-on-reattach): the logger reopens the origin file and appends
    a restored_from marker, so current_log_path == the origin path."""
    p = PoolDouble(log_dir=tmp_path)
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)

    origin = tmp_path / 'spine_origin.jsonl'
    _write_log(origin, {'instance_name': ROOT, 'l2_spine': _SPINE, 'caption': 'session caption'}, 4)

    new_logger = _reattach(p, inst, origin)
    meta = new_logger.data['metadata']

    # The manifest (2 entries) survives the restart.
    assert meta['l2_spine'] == _SPINE
    assert meta['caption'] == 'session caption'
    # In-place reattach: current_log_path points back to the origin file (no copy).
    assert meta['current_log_path'] == new_logger.log_path
    assert Path(new_logger.log_path).name == origin.name


def test_reattach_without_spine_key_is_clean(tmp_path):
    """A legacy log with no l2_spine key re-attaches cleanly (no manifest, no crash)."""
    p = PoolDouble(log_dir=tmp_path)
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)

    origin = tmp_path / 'plain_origin.jsonl'
    _write_log(origin, {'instance_name': ROOT}, 3)

    new_logger = _reattach(p, inst, origin)
    assert 'l2_spine' not in new_logger.data['metadata']
