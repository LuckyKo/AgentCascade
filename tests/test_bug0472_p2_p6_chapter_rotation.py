"""BUG_0472 P2–P6: chaptered log rotation (seal + rotate + SYS/spine/session repoint).

Drives the real ``_consolidate_markers`` consolidation path with a real
``AgentInstanceLogger`` on disk, once with ``LOG_CHAPTERS_ENABLED`` ON (chapter
boundary: append-only sealed chapter + fresh working-set head) and once OFF
(byte-for-byte legacy in-place rewrite). Also exercises two consecutive rotations
to prove the chapter chain accumulates in the session-file manifest.
"""

import json
import threading
from unittest.mock import patch

from agent_cascade import settings
from agent_cascade.compression.core import _consolidate_markers, _rotate_chaptered_log
from agent_cascade.compression.helpers import (build_consolidation_marker_message,
                                                build_marker_message)
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.logger.agent_instance_logger import (AgentInstanceLogger,
                                                        is_sealed_chapter)
from agent_cascade.prompts.dna import COMPRESSION_MARKER
from agent_cascade.session_file import (load_session_file, resolve_session_file,
                                        session_file_path, session_files_dir_for_log_dir)

AGENT_CLASS = 'coder'
AGENT_NAME = 'Target'


# ──────────────────────────────────────────────────────────────────────────────
# Helpers / fakes (only the seams _consolidate_markers + rotation touch)
# ──────────────────────────────────────────────────────────────────────────────


def _system_content(log_path: str) -> str:
    return ('You are Target.\n'
            '## Session Metadata\n'
            f'- Your log Path: {log_path}\n'
            'Use your logs to recall details.\n\n'
            '## Body\nkeep me')


def _history(num_markers=8, system_content=None):
    history = [Message(role=SYSTEM, content=system_content or 'You are Target.')]
    for i in range(num_markers):
        if i:
            history.append(Message(role=USER, content=f'user-{i}'))
            history.append(Message(role='assistant', content=f'assistant-{i}'))
        history.append(build_marker_message(
            f'L1 summary {i}', first_ts=1000.0 + i, last_ts=1050.0 + i, n_messages=2))
    return history


class _Inst:
    """Minimal AgentInstance surface used by consolidation + SYS refresh."""

    def __init__(self, conversation):
        self.conversation = list(conversation)
        self._compression_lock = threading.RLock()
        self.agent_class = AGENT_CLASS
        self.instance_name = AGENT_NAME
        self.parent_instance = None
        self.system_started_at = '2026-12-05 12:00'
        self._saved_work_folders = None
        self._skill_hint_counts = {}
        self._last_config_version = 0

    def rebuild_conversation(self, msgs):
        self.conversation = list(msgs)
        self._last_config_version = -1


class _Pool:
    def __init__(self, inst, logger_inst):
        self.inst = inst
        self.logger_inst = logger_inst
        self.operation_manager = None
        self.stopped = False
        self.settings = None

    def get_instance(self, name):
        return self.inst if name == AGENT_NAME else None

    def get_logger(self, name, agent_class):
        return self.logger_inst


def _read_rows(path):
    rows = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _read_msgs(path):
    return [r for r in _read_rows(path) if 'metadata' not in r and 'event' not in r]


def _make_logger(tmp_path):
    """Create a real logger WITHOUT an explicit path (production shape).

    Omitting ``log_path`` makes ``_initial_save`` write the metadata line-1 and mint the
    session-file manifest — exactly what a live ``get_logger`` does, so the rotation runs
    against a realistic log (line-1 metadata + co-located manifest).
    """
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    logger_inst = AgentInstanceLogger(
        agent_class=AGENT_CLASS, instance_name=AGENT_NAME, log_dir=str(log_dir))
    return logger_inst.log_path, logger_inst


def _run_consolidation(monkeypatch, tmp_path, chapters_enabled):
    old_path, logger_inst = _make_logger(tmp_path)
    history = _history(system_content=_system_content(old_path))
    for msg in history:
        logger_inst.log_message(msg)

    sf = resolve_session_file(old_path)
    assert sf is not None, 'logger creation must mint the session manifest'
    session_id = sf.session_id

    inst = _Inst(history)
    pool = _Pool(inst, logger_inst)

    monkeypatch.setattr(settings, 'LOG_CHAPTERS_ENABLED', chapters_enabled)
    monkeypatch.setattr(settings, 'COMPRESSION_CONSOLIDATION_THRESHOLD', 8)
    monkeypatch.setattr('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED',
                        False, raising=False)
    monkeypatch.setattr('agent_cascade.compressor_reuse.acquire_warm_consolidation',
                        lambda *a, **k: None, raising=False)

    with patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent',
               return_value=('REGRESSION-CONSOLIDATED-SUMMARY', 'Chapter caption')):
        _consolidate_markers(pool, AGENT_NAME)
    return old_path, session_id, logger_inst, inst, history


# ──────────────────────────────────────────────────────────────────────────────
# 1. Chaptered path (flag ON)
# ──────────────────────────────────────────────────────────────────────────────


def test_chapter_rotation_seals_old_and_opens_working_set_head(monkeypatch, tmp_path):
    old_path, session_id, logger_inst, inst, history = _run_consolidation(
        monkeypatch, tmp_path, True)

    new_path = logger_inst.log_path
    assert new_path != old_path, 'rotation must re-point the logger to a fresh head'
    assert is_sealed_chapter(old_path) is True, 'the prior log must be a sealed chapter'

    # ── Old log: sealed line-1, append-only body (raw history + chapter-end L2) ──
    old_rows = _read_rows(old_path)
    old_meta = old_rows[0]['metadata']
    assert old_meta.get('sealed') is True
    assert old_meta.get('chapter_of') == session_id

    old_contents = [m['content'] for m in _read_msgs(old_path)]
    # The chapter keeps the ORIGINAL (pre-rotation) SYS byte-for-byte — the refresh only
    # edits the live pool/head copy, never the sealed append-only chapter.
    assert _system_content(old_path) in old_contents
    for msg in history:
        if msg.role == SYSTEM:
            continue  # asserted above against the pre-mutation content
        if not (isinstance(msg.content, str) and msg.content.startswith(COMPRESSION_MARKER)):
            assert msg.content in old_contents, 'raw messages must never be deleted by a seal'
    assert any('REGRESSION-CONSOLIDATED-SUMMARY' in c for c in old_contents), \
        'the chapter must end with the new L2 roll-up marker'

    # ── New head: not sealed, carries the spine pointer at the sealed chapter ──
    new_rows = _read_rows(new_path)
    new_meta = new_rows[0]['metadata']
    assert not new_meta.get('sealed')
    assert new_meta['original_log_path'] == old_path
    assert len(new_meta['l2_spine']) == 1
    entry = new_meta['l2_spine'][0]
    assert entry['file'] == old_path
    assert entry['caption'] == 'Chapter caption'
    assert entry['seq'] == 1

    # ── New head body == the in-memory working set (pool/JSONL sync invariant) ──
    new_msgs = _read_msgs(new_path)
    assert [m['content'] for m in new_msgs] == [m.content for m in inst.conversation]

    # ── The fresh head is TRIMMED to [SYS][L2][M7][tail], NOT a full-history copy ──
    # (BUG_0472 design §2: the L2 roll-up replaces the whole consolidated window, so the
    # raw user/assistant turns between M0 and M7 must NOT be re-copied into the head —
    # that re-copy is the "duplicate-on-rotation" growth this chapter system exists to stop.)
    new_contents = [m['content'] for m in new_msgs]
    assert len(new_msgs) < len(old_contents), \
        'the fresh head must be trimmed (smaller than the sealed chapter)'
    for i in range(1, 7):  # the consolidated window (between M0 and M7) is dropped
        assert f'user-{i}' not in new_contents, f'raw turn user-{i} must not be re-copied'
        assert f'assistant-{i}' not in new_contents, \
            f'raw turn assistant-{i} must not be re-copied'

    # ── SYS refresh: the head's Session Metadata points at the new log ──
    new_sys = next(m for m in new_msgs if m['role'] == SYSTEM)
    assert f'- Your log Path: {new_path}' in new_sys['content']
    assert f'- Your log Path: {old_path}' not in new_sys['content']

    # ── Session-file manifest: active repointed, sealed chapter recorded ──
    sessions_dir = session_files_dir_for_log_dir(tmp_path / 'logs')
    sf = load_session_file(session_file_path(sessions_dir, session_id))
    assert sf is not None
    assert sf.active_log_path == new_path
    assert sf.chapter_log_paths == [old_path]
    assert [e['file'] for e in sf.l2_spine] == [old_path]

    # ── The handler's post-compression in-place sync is a no-op on the rotated head ──
    # (marker already present ⇒ dedup keeps the working-set body byte-identical).
    before = _read_rows(new_path)
    logger_inst.reset_history(inst.conversation, rewrite=True)
    assert _read_rows(new_path) == before


# ──────────────────────────────────────────────────────────────────────────────
# 2. Flag OFF ⇒ legacy in-place behavior (gated proof)
# ──────────────────────────────────────────────────────────────────────────────


def test_flag_off_is_legacy_in_place_rewrite(monkeypatch, tmp_path):
    old_path, _session_id, logger_inst, inst, _history_msgs = _run_consolidation(
        monkeypatch, tmp_path, False)

    assert logger_inst.log_path == old_path, 'flag OFF must not rotate/re-point the log'
    jsonl_files = [p.name for p in (tmp_path / 'logs').glob('*.jsonl')]
    assert jsonl_files == [old_path.rsplit('\\', 1)[-1].rsplit('/', 1)[-1]], \
        'flag OFF must keep exactly one log file (no chapter/head split)'
    assert is_sealed_chapter(old_path) is False

    # Legacy in-place consolidation still leaves exactly two markers (L2 + newest).
    msgs = _read_msgs(old_path)
    marker_count = sum(1 for m in msgs
                       if isinstance(m.get('content'), str)
                       and m['content'].startswith(COMPRESSION_MARKER))
    assert marker_count == 2


# ──────────────────────────────────────────────────────────────────────────────
# 3. Two rotations ⇒ the chapter chain accumulates (manifest resolver across stems)
# ──────────────────────────────────────────────────────────────────────────────


def test_second_rotation_accumulates_chapter_chain(tmp_path):
    old_path, logger_inst = _make_logger(tmp_path)
    sf = resolve_session_file(old_path)
    assert sf is not None
    session_id = sf.session_id

    sys_msg = Message(role=SYSTEM, content='You are Target.')
    logger_inst.log_message(sys_msg)

    l2a = build_consolidation_marker_message('summary A', first_ts=1.0, last_ts=2.0, caption='A')
    l2b = build_consolidation_marker_message('summary B', first_ts=3.0, last_ts=4.0, caption='B')
    inst = _Inst([sys_msg])
    pool = _Pool(inst, logger_inst)

    assert _rotate_chaptered_log(
        pool, AGENT_NAME, inst, logger_inst, old_path, [sys_msg, l2a], l2a,
        'summary A', 'A', 1.0, 2.0) is True
    head1 = logger_inst.log_path
    assert head1 != old_path

    assert _rotate_chaptered_log(
        pool, AGENT_NAME, inst, logger_inst, head1, [sys_msg, l2a, l2b], l2b,
        'summary B', 'B', 3.0, 4.0) is True
    head2 = logger_inst.log_path
    assert head2 not in (old_path, head1)

    sessions_dir = session_files_dir_for_log_dir(tmp_path / 'logs')
    sf = load_session_file(session_file_path(sessions_dir, session_id))
    assert sf is not None
    assert sf.active_log_path == head2
    assert sf.chapter_log_paths == [old_path, head1]
    assert [e['seq'] for e in sf.l2_spine] == [1, 2]
    assert [e['file'] for e in sf.l2_spine] == [old_path, head1]
    assert [e['caption'] for e in sf.l2_spine] == ['A', 'B']


# ──────────────────────────────────────────────────────────────────────────────
# 4. Rotation failure ⇒ the seal is rolled back (never a sealed-but-live log)
# ──────────────────────────────────────────────────────────────────────────────


def test_failed_rotation_unseals_the_log(monkeypatch, tmp_path):
    old_path, logger_inst = _make_logger(tmp_path)
    sys_msg = Message(role=SYSTEM, content='You are Target.')
    logger_inst.log_message(sys_msg)
    l2 = build_consolidation_marker_message('summary', first_ts=1.0, last_ts=2.0, caption='C')

    inst = _Inst([sys_msg])
    pool = _Pool(inst, logger_inst)

    monkeypatch.setattr(AgentInstanceLogger, 'rotate_to_new_log', lambda *a, **k: False)

    rotated = _rotate_chaptered_log(
        pool, AGENT_NAME, inst, logger_inst, old_path, [sys_msg, l2], l2,
        'summary', 'C', 1.0, 2.0)

    assert rotated is False
    assert logger_inst.log_path == old_path, 'a failed rotation must not re-point the logger'
    assert is_sealed_chapter(old_path) is False, 'a failed rotation must never leave a sealed live log'
    contents = [m['content'] for m in _read_msgs(old_path)]
    assert sys_msg.content in contents, 'rollback must preserve the append-only chapter body'
    assert any('summary' in c for c in contents), 'the appended L2 roll-up must survive the rollback'


# ──────────────────────────────────────────────────────────────────────────────
# 5. Subagent rotation stays manifest-free (BUG_0478 root-only)
# ──────────────────────────────────────────────────────────────────────────────


def test_subagent_rotation_stays_manifest_free(tmp_path):
    """A subagent's log (``parent_instance`` set) rotates but never mints a session manifest.

    The rotation itself (seal + re-point + SYS refresh) still runs; only the manifest
    repoint is skipped. An explicit ``log_path`` means no manifest was minted at creation,
    so ``resolve_session_file`` returns None and the ``is_subagent`` guard must keep it that way.
    """
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    explicit = log_dir / 'coder_Sub_0001.jsonl'
    logger_inst = AgentInstanceLogger(
        agent_class=AGENT_CLASS, instance_name='Sub', log_dir=str(log_dir),
        log_path=str(explicit))
    sys_msg = Message(role=SYSTEM, content='You are Sub.')
    logger_inst.log_message(sys_msg)
    l2 = build_consolidation_marker_message('summary', first_ts=1.0, last_ts=2.0, caption='S')

    inst = _Inst([sys_msg])
    inst.parent_instance = 'Parent'      # subagent marker
    pool = _Pool(inst, logger_inst)

    assert _rotate_chaptered_log(
        pool, AGENT_NAME, inst, logger_inst, str(explicit), [sys_msg, l2], l2,
        'summary', 'S', 1.0, 2.0) is True

    assert logger_inst.log_path != str(explicit), 'the subagent log must still rotate'
    sessions_dir = session_files_dir_for_log_dir(log_dir)
    assert list(sessions_dir.glob('*.session.json')) == [], \
        'a subagent log must stay manifest-free (BUG_0478 root-only)'


# ──────────────────────────────────────────────────────────────────────────────
# 6. Rotation retires the sealed chapter's snapshot pins
# ──────────────────────────────────────────────────────────────────────────────


def test_rotation_retires_snapshot_pins(monkeypatch, tmp_path):
    """Rotation retires the sealed chapter's snapshot pins, called with the OLD log path."""
    import agent_cascade.snapshot as _snap

    old_path, logger_inst = _make_logger(tmp_path)
    sys_msg = Message(role=SYSTEM, content='You are Target.')
    logger_inst.log_message(sys_msg)
    l2 = build_consolidation_marker_message('summary', first_ts=1.0, last_ts=2.0, caption='R')

    inst = _Inst([sys_msg])
    pool = _Pool(inst, logger_inst)

    calls = []
    monkeypatch.setattr(_snap, 'retire_snapshots_for_log',
                        lambda pool, path: (calls.append(path), 0)[1])

    assert _rotate_chaptered_log(
        pool, AGENT_NAME, inst, logger_inst, old_path, [sys_msg, l2], l2,
        'summary', 'R', 1.0, 2.0) is True

    assert calls == [old_path], \
        'the sealed chapter\'s stale pins must be retired against the old (pre-rotation) path'
