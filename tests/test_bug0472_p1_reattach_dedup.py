"""BUG_0472 P1 — kill restore/load log duplication (in-place reattach dedup).

After P1, restoring a session (snapshot/crash/boot → ``_reattach_instance_log``) and
loading a session (manual load → ``_setup_logger_after_load``) into its own identity
reuse the origin log IN PLACE: the filename is the session's stable identity, so
"restore twice" / "load twice" never mints a new top-level *.jsonl. ``copy_session_file``
is reserved for a genuine cross-identity clone/import (recorded identity present AND
different).

The load-bearing regression: "restore twice ⇒ top-level file count unchanged."
"""
import json
from pathlib import Path

from agent_cascade import snapshot
from tests._snapshot_fleet_double import PoolDouble, ROOT, make_instance


def _top_level_jsonl_count(log_dir) -> int:
    """Count top-level *.jsonl files (subdirs such as sessions/ are not counted)."""
    return sum(1 for p in Path(log_dir).glob('*.jsonl') if p.is_file())


def _write_log(path, instance_name, n_msgs=3):
    lines = [json.dumps({'metadata': {'instance_name': instance_name}})]
    for i in range(n_msgs):
        lines.append(json.dumps({'role': 'user' if i % 2 else 'assistant',
                                 'content': f'msg {i}'}))
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _load(p, inst, instance_name, metadata, cleaned):
    key = (instance_name, 'orchestrator')
    p._setup_logger_after_load(
        key, instance_name, 'orchestrator', 'orchestrator', inst, metadata, cleaned)
    return p._logger._loggers[key]


# ── _reattach_instance_log: restore twice ⇒ top-level file count unchanged ──
def test_reattach_twice_mints_no_new_file(tmp_path):
    p = PoolDouble(log_dir=tmp_path)
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    inst.conversation = []
    inst.rebuild_conversation = lambda msgs: setattr(inst, 'conversation', list(msgs))
    p.instances[inst.instance_name] = inst

    origin = tmp_path / 'orchestrator_20261115_143022.jsonl'
    _write_log(origin, ROOT, 3)
    assert _top_level_jsonl_count(tmp_path) == 1

    # Restore (snapshot/crash/boot path) twice — each reopens the origin in place.
    for _ in range(2):
        log_ref = snapshot._capture_log_reference(str(origin))
        assert snapshot.validate_log_reference(log_ref) is None
        p._reattach_instance_log(inst, log_ref, snapshot_id='s0472')

    # No new top-level *.jsonl was minted; the logger still points at the origin.
    assert _top_level_jsonl_count(tmp_path) == 1
    logger = p._logger._loggers[(inst.instance_name, 'orchestrator')]
    assert Path(logger.log_path).name == origin.name


# ── _setup_logger_after_load: load twice (same identity) ⇒ no new file ──
def test_load_same_identity_reuses_in_place(tmp_path):
    p = PoolDouble(log_dir=tmp_path)
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    p.instances[inst.instance_name] = inst

    origin = tmp_path / 'orchestrator_20261115_143022.jsonl'
    _write_log(origin, ROOT, 3)
    assert _top_level_jsonl_count(tmp_path) == 1

    metadata = {'instance_name': ROOT, 'current_log_path': str(origin)}
    cleaned = [{'role': 'assistant', 'content': 'm0'}, {'role': 'user', 'content': 'm1'}]

    # Load twice under the SAME identity — both reuse the origin in place.
    for _ in range(2):
        lg = _load(p, inst, ROOT, dict(metadata), list(cleaned))
        assert Path(lg.log_path).name == origin.name

    # No new top-level *.jsonl was minted.
    assert _top_level_jsonl_count(tmp_path) == 1


def test_load_stale_identity_reuses_in_place(tmp_path):
    """A restart whose recorded instance_name is empty reuses in place (no copy)."""
    p = PoolDouble(log_dir=tmp_path)
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    p.instances[inst.instance_name] = inst

    origin = tmp_path / 'orchestrator_20261115_143022.jsonl'
    _write_log(origin, ROOT, 3)
    assert _top_level_jsonl_count(tmp_path) == 1

    # Recorded identity is EMPTY (the common restart case) → cannot prove a clone → reuse.
    metadata = {'instance_name': '', 'current_log_path': str(origin)}
    cleaned = [{'role': 'assistant', 'content': 'm0'}]
    lg = _load(p, inst, ROOT, metadata, cleaned)
    assert Path(lg.log_path).name == origin.name
    assert _top_level_jsonl_count(tmp_path) == 1


def test_load_cross_identity_clone_still_copies(tmp_path):
    """A genuine cross-identity clone/import (recorded name present AND different) copies."""
    p = PoolDouble(log_dir=tmp_path)
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    p.instances[inst.instance_name] = inst

    origin = tmp_path / 'orchestrator_20261115_143022.jsonl'
    _write_log(origin, 'Worker_20261115_000000', 3)  # recorded as a DIFFERENT identity
    assert _top_level_jsonl_count(tmp_path) == 1

    # Load under ROOT while the source recorded a DIFFERENT identity → copy.
    metadata = {'instance_name': 'Worker_20261115_000000', 'current_log_path': str(origin)}
    cleaned = [{'role': 'assistant', 'content': 'm0'}]
    lg = _load(p, inst, ROOT, metadata, cleaned)
    # A new file was minted (the clone), distinct from the origin.
    assert Path(lg.log_path).name != origin.name
    assert _top_level_jsonl_count(tmp_path) == 2
