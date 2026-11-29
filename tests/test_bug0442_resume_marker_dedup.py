"""BUG_0442 — session resume must NOT duplicate L2 compression markers.

Invariant: the stacked [SYS][U0][markers][tail] working set is LLM-transient only
(derived on the fly by slice_history_for_llm). The persisted log and the in-memory
conversation keep the RAW structure (markers at their original, scattered positions).
The restore paths (load_session_from_log / _reattach_instance_log) previously fed the
stacked working set into the conversation, which the logger's resume-reconcile re-emitted
as new tail markers on every restart — compounding duplicates.

Covers:
  1. _reattach_instance_log: fresh in-memory conversation == raw log (N markers, original
     positions, not stacked, no duplicates).
  2. Idempotent re-resume: reattaching the restored log again stays at N markers.
  3. slice_history_for_llm dedup: a duplicated marker in the raw conversation yields a
     single copy in the slice.
  4. Non-regression: distinct markers (normal case) are byte-identical through the slice.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from _snapshot_fleet_double import PoolDouble  # noqa: E402

from agent_cascade.agent_instance import AgentInstance  # noqa: E402
from agent_cascade.compression.helpers import build_marker_message  # noqa: E402
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message  # noqa: E402
from agent_cascade.snapshot import _capture_log_reference  # noqa: E402

INSTANCE = 'Maine'


def _marker(i):
    # build_marker_message emits a USER message whose content starts with the
    # compression marker prefix; distinct summary => distinct marker content.
    return build_marker_message(f'--- summary {i} ---', first_ts=1000.0 + i,
                                last_ts=1500.0 + i, n_messages=4)


def _raw_history():
    """[SYS][U0][M1][raw][M2][raw][M3][tail] — 3 distinct markers, scattered."""
    return [
        Message(role=SYSTEM, content='sys prefix'),
        Message(role=USER, content='u0 first task'),
        _marker(1),
        Message(role=ASSISTANT, content='raw middle A'),
        Message(role=USER, content='raw middle B'),
        _marker(2),
        Message(role=ASSISTANT, content='raw middle C'),
        _marker(3),
        Message(role=USER, content='tail user'),
        Message(role=ASSISTANT, content='tail assistant'),
    ]


def _write_log(path, history):
    import json
    lines = [json.dumps({'metadata': {'instance_name': INSTANCE}})]
    for m in history:
        lines.append(json.dumps({'role': m.role, 'content': m.content}))
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _marker_positions(conv):
    """(role, content-prefix-identifying) list of marker messages in order."""
    return [m.content for m in conv if isinstance(m.content, str)
            and m.content.startswith('--- CONTEXT COMPRESSED')]


def _reattach(pool, log_path):
    inst = AgentInstance(instance_name=INSTANCE, agent_class='orchestrator',
                         conversation=[], created_at=0.0, last_activity=0.0,
                         latest_marker_index=-1)
    ref = _capture_log_reference(str(log_path))
    n = pool._reattach_instance_log(inst, ref)
    return inst, n


class TestResumeNoDuplication:
    def test_reattach_keeps_raw_scattered_markers_no_dup(self, tmp_path):
        log = tmp_path / 'maine_origin.jsonl'
        _write_log(log, _raw_history())
        pool = PoolDouble(log_dir=tmp_path)
        pool._logger.workspace_dir = tmp_path

        inst, _ = _reattach(pool, log)
        markers = _marker_positions(inst.conversation)
        assert len(markers) == 3, f'expected 3 markers, got {len(markers)}'
        assert len(set(markers)) == 3, 'duplicate marker content reached the conversation'
        # Positions preserved (raw order, not stacked): marker 1 sits between u0 and
        # the raw middles; marker 3 sits just before the tail.
        contents = [(m.role, m.content) for m in inst.conversation]
        idx_m1 = contents.index((USER, markers[0]))
        idx_m3 = contents.index((USER, markers[2]))
        assert contents[idx_m1 - 1] == (USER, 'u0 first task'), 'marker1 not after u0'
        assert contents[idx_m1 + 1] == (ASSISTANT, 'raw middle A'), 'raw middle lost/stacked'
        assert contents[idx_m3 + 1] == (USER, 'tail user'), 'tail not after marker3'

    def test_re_reattach_is_idempotent(self, tmp_path):
        # First reattach materialises a fresh log; reattaching that log stays at 3.
        log = tmp_path / 'maine_origin.jsonl'
        _write_log(log, _raw_history())
        pool = PoolDouble(log_dir=tmp_path)
        pool._logger.workspace_dir = tmp_path

        _reattach(pool, log)
        # The logger now has a materialised new file for INSTANCE; find it and re-attach.
        new_path = pool._logger._loggers[(INSTANCE, 'orchestrator')].log_path
        assert new_path and Path(new_path).exists()
        inst2, _ = _reattach(pool, Path(new_path))
        markers = _marker_positions(inst2.conversation)
        assert len(markers) == 3, f'markers compounded on re-resume: {len(markers)}'
        assert len(set(markers)) == 3


from agent_cascade.pool.conversation import ConversationMixin as _ConvMixin  # noqa: E402


class SlicePool(_ConvMixin):
    @staticmethod
    def _msg_field(msg, field, default=''):
        return msg.get(field, default) if isinstance(msg, dict) else getattr(msg, field, default)

    def get_logger(self, name, agent_class):
        raise RuntimeError('unused')


class TestSliceDedup:
    def test_duplicate_marker_in_raw_log_is_deduped_keeps_first(self):
        # A leaked exact-duplicate marker in the raw conversation yields a single copy in
        # the stacked working set (first kept), while distinct markers are all preserved.
        pool = SlicePool()
        dup = _marker(1)
        m2 = _marker(2)
        hist = [
            Message(role=SYSTEM, content='sys'),
            Message(role=USER, content='u0'),
            dup,
            Message(role=ASSISTANT, content='x'),
            m2,
            dup,           # exact duplicate marker leaked into the raw conversation
        ]
        out = pool.slice_history_for_llm(hist)
        got = [(m.role, m.content) for m in out]
        want = [(SYSTEM, 'sys'), (USER, 'u0'), (USER, dup.content), (USER, m2.content)]
        assert got == want, f'working set did not dedupe/stack markers cleanly: {got!r}'

    def test_stacked_markers_preserve_all_distinct_markers(self):
        # Stacked working set [SYS][U0][M1][M2][tail] preserves all distinct markers (no
        # silent L1 loss — L1 markers are incremental, not cumulative).
        pool = SlicePool()
        hist = [
            Message(role=SYSTEM, content='sys'),
            Message(role=USER, content='u0'),
            _marker(1),
            _marker(2),
            Message(role=USER, content='tail'),
        ]
        out = pool.slice_history_for_llm(hist)
        got = [(m.role, m.content) for m in out]
        want = [(SYSTEM, 'sys'), (USER, 'u0'), (USER, _marker(1).content),
                (USER, _marker(2).content), (USER, 'tail')]
        assert got == want
