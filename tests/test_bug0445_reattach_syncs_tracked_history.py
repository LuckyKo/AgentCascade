"""BUG_0445 — reattach must sync the logger's tracked history to the rebuilt conversation.

Root cause
----------
`_reattach_instance_log` rebuilds the in-memory conversation from the full raw log (e.g. 12K
messages) and installs a FRESH `AgentInstanceLogger` whose `data['history']` starts EMPTY (its
`__init__` does not load the on-disk file). FINAL_SYNC (engine/run_loop.py) computes
`already_logged_count = len(logger.data['history'])` and re-logs `conv[already_logged_count:]`
whenever tracked history is shorter than the conversation — so on a big reattached session it
re-logged the ENTIRE conversation every turn: a massive per-turn I/O op that also appended
duplicates and grew the JSONL unboundedly.

`load_session_from_log` is NOT affected — it calls `rewrite_log_with_history(cleaned)`, which
sets both the file and `data['history']`. Only the reattach path was broken.

Fix: a new `AgentInstanceLogger.sync_tracked_history(messages)` sets `data['history']` to the
formatted form of the messages WITHOUT touching the authoritative on-disk file; `_reattach_instance_log`
calls it right after installing the fresh logger, so FINAL_SYNC's counts match and it re-logs nothing.

These tests drive the REAL `_reattach_instance_log` via the `PoolDouble` harness (same as
test_bug0441), so they prove the wiring, not just the helper.
"""

import json
from pathlib import Path

from agent_cascade import snapshot
from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger
from tests._snapshot_fleet_double import (
    PoolDouble,
    ROOT,
    make_instance,
)


def _write_log(path: Path, meta: dict, n_msgs: int) -> None:
    lines = [json.dumps({'metadata': meta})]
    for i in range(n_msgs):
        lines.append(json.dumps({'role': 'user' if i % 2 else 'assistant', 'content': f'msg {i}'}))
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _reattach(pool, inst, origin):
    """Drive the REAL _reattach_instance_log; return the freshly installed logger."""
    inst.conversation = []
    inst.rebuild_conversation = lambda msgs: setattr(inst, 'conversation', list(msgs))
    pool.instances[inst.instance_name] = inst
    log_ref = snapshot._capture_log_reference(str(origin))
    assert snapshot.validate_log_reference(log_ref) is None
    pool._reattach_instance_log(inst, log_ref, snapshot_id='s445')
    return pool._logger._loggers[(inst.instance_name, 'orchestrator')]


class TestReattachSyncsTrackedHistory:
    def test_reattach_syncs_history_count(self, tmp_path):
        """After reattach: len(logger.data['history']) == len(conversation) == N.

        This is FINAL_SYNC's exact invariant — if the two are equal, already_logged_count
        == conv_len and FINAL_SYNC re-logs nothing. Without the fix the fresh logger's
        tracked history is empty (0) while the conversation is N, so the assertion fails.
        """
        n = 200
        p = PoolDouble(log_dir=tmp_path)
        inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)

        origin = tmp_path / 'big_origin.jsonl'
        _write_log(origin, {'instance_name': ROOT}, n)

        new_logger = _reattach(p, inst, origin)

        assert len(inst.conversation) == n
        assert len(new_logger.data['history']) == n, (
            'BUG_0445 regression: tracked history (%d) must equal conversation (%d); a '
            'shorter value makes FINAL_SYNC re-log the whole conversation every turn'
            % (len(new_logger.data['history']), len(inst.conversation))
        )
        assert len(new_logger.data['history']) == len(inst.conversation)
        # Marked synced so a later update_history() won't reload the file over the synced view.
        assert new_logger._file_history_synced is True

    def test_reattach_does_not_duplicate_on_disk(self, tmp_path):
        """sync_tracked_history must NOT rewrite/append to the materialised log file."""
        n = 150
        p = PoolDouble(log_dir=tmp_path)
        inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)

        origin = tmp_path / 'big_origin2.jsonl'
        _write_log(origin, {'instance_name': ROOT}, n)

        new_logger = _reattach(p, inst, origin)

        # Count message-bearing lines in the materialised copy; must still be N (no re-log
        # duplication). The reattach appends exactly one provenance 'restored_from' event,
        # which has no 'role', so it is excluded.
        msg_lines = 0
        with open(new_logger.log_path, 'r', encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if isinstance(rec, dict) and 'role' in rec and 'event' not in rec:
                    msg_lines += 1
        assert msg_lines == n, (
            'BUG_0445 regression: materialised log should hold N=%d message lines, got %d '
            '(sync_tracked_history must not rewrite the file)' % (n, msg_lines)
        )

    def test_reattach_small_marker_free_still_works(self, tmp_path):
        """A small marker-free session reattaches cleanly with history synced (no crash)."""
        p = PoolDouble(log_dir=tmp_path)
        inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)

        origin = tmp_path / 'small_origin.jsonl'
        _write_log(origin, {'instance_name': ROOT}, 3)

        new_logger = _reattach(p, inst, origin)
        assert len(new_logger.data['history']) == 3 == len(inst.conversation)


class TestSyncTrackedHistoryMethod:
    """Direct semantics of the new AgentInstanceLogger.sync_tracked_history helper."""

    def _mk_logger(self, tmp_path, file_msgs):
        log_path = tmp_path / 'unit_log.jsonl'
        lines = [json.dumps({'metadata': {'instance_name': 'u1', 'agent_class': 'orchestrator'}})]
        for m in file_msgs:
            lines.append(json.dumps(m))
        log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        lg = AgentInstanceLogger(
            agent_class='orchestrator', instance_name='u1',
            log_dir=str(tmp_path), log_path=str(log_path),
        )
        return lg, log_path

    def test_sets_history_without_touching_file(self, tmp_path):
        msgs = [{'role': 'user', 'content': f'u{i}', 'timestamp': 1000 + i} for i in range(5)]
        file_msgs = [{'role': 'user', 'content': 'old', 'timestamp': 10}]
        lg, log_path = self._mk_logger(tmp_path, file_msgs)
        bytes_before = log_path.read_bytes()

        lg.sync_tracked_history(msgs, caller='unit')

        assert len(lg.data['history']) == 5
        assert all('timestamp' in h for h in lg.data['history'])
        # File untouched — sync is in-memory only.
        assert log_path.read_bytes() == bytes_before
        assert lg._file_history_synced is True

    def test_empty_input_is_fine(self, tmp_path):
        lg, _ = self._mk_logger(tmp_path, [{'role': 'user', 'content': 'x', 'timestamp': 1}])
        lg.sync_tracked_history([], caller='unit')
        assert lg.data['history'] == []
        assert lg._file_history_synced is True
