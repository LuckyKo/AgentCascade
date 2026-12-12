"""Regression tests for BUG_0007 — UI delete/edit rewriting the agent log from the TRIMMED
pool working set, dropping all pre-marker raw history.

Root cause: handle_delete_messages / handle_edit_message read inst.conversation (the trimmed
pool ~144 msgs), popped/edited there, then rewrite_log_with_history(...) overwrote the ENTIRE
on-disk JSONL (full history ~1528) with the small list — destroying pre-marker raw. allow_shrink=True
in the delete path even disabled the shrink guard that would have caught it.

Fix under test:
  - Both handlers now operate on the FULL on-disk history (logger.get_full_history()), mapping
    the UI's displayed indices to file messages by identity (timestamp + content).
  - The delete path no longer passes allow_shrink=True — the shrink guard stays armed so a
    normal delete can never collapse a full-history file.

All tests are self-contained: no LLM, API server, or network required.
"""

import asyncio
import json
import threading
from pathlib import Path

from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger
from agent_cascade.prompts.dna import COMPRESSION_MARKER
from agent_cascade.ws_handlers import WsMessageHandler

# ──────────────────────────────────────────────
# Helpers / fakes
# ──────────────────────────────────────────────


def _user(content: str, ts: str = None) -> dict:
    m = {'role': 'user', 'content': content}
    if ts:
        m['timestamp'] = ts
    return m


def _assistant(content: str, ts: str = None) -> dict:
    m = {'role': 'assistant', 'content': content}
    if ts:
        m['timestamp'] = ts
    return m


def _marker(summary: str, ts: str, kind: str = 'l1') -> dict:
    header = 'L2, Consolidated work log' if kind == 'l2' else summary
    return {
        'role': 'user',
        'content': (f"{COMPRESSION_MARKER} ({header}) ---\n<context_summary>\n{summary}\n</context_summary>"),
        'timestamp': ts,
    }


def _ts(i: int) -> str:
    # Unique, ordered timestamps so identity keys are distinct per message.
    return f"2026-09-01T08:{i // 60:02d}:{i % 60:02d}.000000"


class _FakeInstance:
    """Minimal stand-in for an AgentPool instance: trimmed conversation + rebuild hook."""

    def __init__(self, conversation):
        self._compression_lock = threading.Lock()
        self.conversation = list(conversation)
        self.rebuilt = None

    def rebuild_conversation(self, new_messages):
        with self._compression_lock:
            self.conversation = list(new_messages)
        self.rebuilt = list(new_messages)


class _FakePool:

    def __init__(self, instance, logger_inst, halted=False, paused=False, slicer=None):
        self._inst = instance
        self._logger = logger_inst
        # Halted/paused state drives _instance_is_generating (mirrors the real pool API).
        self._halted = halted
        self._paused = paused
        # slicer drives _display_working_set. Default identity means "the pool's conversation IS
        # the display list" (what most fixtures assume); BUG_0560 tests inject a culling slicer.
        self._slicer = slicer if callable(slicer) else (lambda h: list(h))
        # Pre-populate so handlers can write instance_state[name]['messages'] (mirrors real pool).
        self.instance_state = {'Maine': {'messages': []}}

    def get_instance(self, name):
        return self._inst

    def get_logger(self, name, agent_class):
        return self._logger

    def is_instance_halted(self, name):
        return self._halted

    def is_paused(self):
        return self._paused

    def slice_history_for_llm(self, history):
        # Mirrors the real slicer's [SYS][U0][markers][tail] reduction; the injected _slicer decides
        # whether this fixture culls (BUG_0560 drift) or stays identity (stacked / trimmed fixtures).
        return self._slicer(list(history))


def _culled_slicer(history):
    """Faithful stand-in for pool.slice_history_for_llm's unculled-gap branch.

    Returns [SYS][U0][markers][tail] — culled raw entries before the last marker. For a stacked
    conversation this equals the input; for one with raw entries before the last marker (the
    BUG_0560 loaded / not-yet-stacked case) it is shorter than the raw list.
    """
    if not history:
        return []
    marker_idx = [
        i
        for i, m in enumerate(history)
        if isinstance(m.get('content'), str) and m['content'].startswith(COMPRESSION_MARKER)
    ]
    if not marker_idx:
        return list(history)
    last_marker = marker_idx[-1]
    has_sys = history[0].get('role') == 'system'
    prefix = [history[0]] if has_sys else []
    u0 = next((m for m in history[:last_marker]
               if m.get('role') == 'user' and not (isinstance(m.get('content'), str)
                                                    and m['content'].startswith(COMPRESSION_MARKER))), None)
    markers = [history[i] for i in marker_idx]
    tail = history[last_marker + 1:]
    return prefix + ([u0] if u0 else []) + markers + tail


def _make_handler(tmp_path: Path) -> tuple:
    """Build a WsMessageHandler wired to a real logger + fake pool/instance.

    Returns (handler, logger_inst, fake_instance, log_file).
    The on-disk file holds FULL history; the instance.conversation is the TRIMMED pool.
    """
    log_file = tmp_path / 'bug0007_ws.jsonl'

    # ── Full on-disk history: [SYS][U0] + 100 pre-marker raw + L2 marker + 40 mid + tail ──
    full = []
    full.append(_user('system', _ts(0)))
    full.append(_user('initial user', _ts(1)))
    for i in range(100):
        full.append(_user(f"pre {i}", _ts(2 + i)) if i % 2 == 0 else _assistant(f"pa {i}", _ts(2 + i)))
    l2 = _marker('L2 consolidated', _ts(102), kind='l2')
    full.append(l2)
    for i in range(40):
        full.append(_user(f"mid {i}", _ts(103 + i)) if i % 2 == 0 else _assistant(f"m {i}", _ts(103 + i)))

    lines = [json.dumps({'metadata': {'agent_class': 'orchestrator'}})]
    for m in full:
        lines.append(json.dumps(m))
    log_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    logger_inst = AgentInstanceLogger(
        agent_class='orchestrator',
        instance_name='Maine',
        log_dir=str(tmp_path),
        log_path=str(log_file),
    )
    # Mirror what load_session_from_log leaves: data["history"] = full tracked set.
    logger_inst.load_history_from_file()

    # ── Trimmed pool working set (what the UI displays): [SYS][U0][L2][last few tail] ──
    trimmed = [full[0], full[1], l2, full[-3], full[-2], full[-1]]

    fake_inst = _FakeInstance(trimmed)
    fake_pool = _FakePool(fake_inst, logger_inst)

    async def _noop_broadcast(*a, **k):
        return None

    handler = WsMessageHandler(
        session={'session_name': 'Maine'},
        agent_pool=fake_pool,
        agents=[],
        send_queue=None,
        broadcast_fn=_noop_broadcast,
        build_state_fn=lambda *a, **k: {},
        start_gen_fn=None,
        session_lock=threading.Lock(),
        app=None,
    )
    return handler, logger_inst, fake_inst, log_file


def _read_msgs(log_file: Path):
    out = []
    for line in log_file.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and 'metadata' not in item and 'event' not in item:
            out.append(item)
    return out


def _raw_contents(msgs):
    return [
        m['content']
        for m in msgs
        if isinstance(m.get('content'), str) and not m['content'].startswith(COMPRESSION_MARKER)
    ]


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ──────────────────────────────────────────────
# (a) Delete one displayed message on a full-history file → pre-marker raw survive
# ──────────────────────────────────────────────


def test_delete_one_preserves_pre_marker_raw(tmp_path):
    handler, lg, fake_inst, log_file = _make_handler(tmp_path)

    before = _read_msgs(log_file)
    # Pre-marker raw = every non-marker message that sits BEFORE the L2 marker on disk.
    l2_idx = next(i for i, m in enumerate(before)
                  if isinstance(m.get('content'), str) and m['content'].startswith(COMPRESSION_MARKER))
    pre_marker_raw = set(_raw_contents(before[:l2_idx]))
    assert pre_marker_raw, 'seed sanity: pre-marker raw present on disk'

    # The displayed (trimmed) pool has 6 messages. Delete the LAST one (index 5 = full[-1]).
    trimmed = fake_inst.conversation
    target_content = trimmed[5]['content']
    data = {'indices': [5], 'instance_name': 'Maine'}

    _run(handler.handle_delete_messages(data))

    after = _read_msgs(log_file)
    raw_after = set(_raw_contents(after))

    # 1. ALL pre-marker raw must survive the delete (the actual BUG_0007 invariant).
    lost_pre = pre_marker_raw - raw_after
    assert lost_pre == set(), f"BUG_0007: delete dropped {len(lost_pre)} pre-marker raw, e.g. {list(lost_pre)[:5]}"

    # 2. The targeted message was actually removed (exactly one fewer message overall).
    assert len(after) == len(before) - 1, f"expected {len(before)-1} msgs after deleting 1, got {len(after)}"
    assert target_content not in raw_after, 'targeted message should be removed'

    # 3. Pool working set stayed trimmed and dropped the same message by identity.
    assert len(fake_inst.rebuilt) == len(trimmed) - 1
    assert all(m['content'] != target_content for m in fake_inst.rebuilt)


# ──────────────────────────────────────────────
# (b) Shrink guard aborts a rewrite that would drop far more than requested
# ──────────────────────────────────────────────


def test_shrink_guard_aborts_massive_drop(tmp_path):
    handler, lg, fake_inst, log_file = _make_handler(tmp_path)

    before_count = len(_read_msgs(log_file))
    # data["history"] was loaded as the full set, so a rewrite that shrinks it dramatically
    # (as the old buggy code did: trimmed pool over full file) must be REFUSED.
    tiny = [lg._format_message(fake_inst.conversation[0])]  # 1 message

    ok = lg.rewrite_log_with_history(tiny, caller='ws_delete_test')  # allow_shrink NOT set
    assert ok is False, 'shrink guard should refuse a massive shrink without allow_shrink=True'

    after_count = len(_read_msgs(log_file))
    assert after_count == before_count, 'file must be unchanged when the shrink guard aborts'


# ──────────────────────────────────────────────
# (c) Edit path preserves pre-marker raw
# ──────────────────────────────────────────────


def test_edit_preserves_pre_marker_raw(tmp_path):
    handler, lg, fake_inst, log_file = _make_handler(tmp_path)

    before = _read_msgs(log_file)
    l2_idx = next(i for i, m in enumerate(before)
                  if isinstance(m.get('content'), str) and m['content'].startswith(COMPRESSION_MARKER))
    pre_marker_raw = set(_raw_contents(before[:l2_idx]))

    # Edit the LAST displayed message (index 5) to new content.
    trimmed = fake_inst.conversation
    target_content = trimmed[5]['content']
    data = {'index': 5, 'content': 'EDITED CONTENT', 'instance_name': 'Maine'}

    _run(handler.handle_edit_message(data))

    after = _read_msgs(log_file)
    raw_after = set(_raw_contents(after))

    # 1. ALL pre-marker raw survive the edit (BUG_0007 invariant).
    lost_pre = pre_marker_raw - raw_after
    assert lost_pre == set(), f"BUG_0007: edit dropped {len(lost_pre)} pre-marker raw, e.g. {list(lost_pre)[:5]}"

    # 2. Message count unchanged (edit is in-place, not a delete).
    assert len(after) == len(before), f"edit should not change message count: {len(before)} -> {len(after)}"

    # 3. The edit was actually applied to the on-disk copy of that message.
    assert 'EDITED CONTENT' in raw_after, 'edited content should be present on disk'
    assert target_content not in raw_after or 'EDITED CONTENT' in raw_after


# ──────────────────────────────────────────────
# (d) Fresh/uncompressed session: pool == file, delete still works via fallback
# ──────────────────────────────────────────────


def test_delete_on_fresh_session_no_file(tmp_path):
    """When the on-disk file is empty/missing (fresh session), delete falls back to the pool
    view and still removes the targeted message without error."""
    log_file = tmp_path / 'fresh.jsonl'
    logger_inst = AgentInstanceLogger(
        agent_class='orchestrator',
        instance_name='Maine',
        log_dir=str(tmp_path),
        log_path=str(log_file),
    )
    # No file written yet.
    conv = [_user('system', _ts(0)), _user('hello', _ts(1)), _assistant('hi', _ts(2))]
    fake_inst = _FakeInstance(conv)
    fake_pool = _FakePool(fake_inst, logger_inst)

    async def _noop(*a, **k):
        return None

    handler = WsMessageHandler(
        session={'session_name': 'Maine'},
        agent_pool=fake_pool,
        agents=[],
        send_queue=None,
        broadcast_fn=_noop,
        build_state_fn=lambda *a, **k: {},
        start_gen_fn=None,
        session_lock=threading.Lock(),
        app=None,
    )

    _run(handler.handle_delete_messages({'indices': [1], 'instance_name': 'Maine'}))

    rebuilt = fake_inst.rebuilt
    assert len(rebuilt) == 2
    assert all(m['content'] != 'hello' for m in rebuilt), 'targeted message should be removed from pool'


# ──────────────────────────────────────────────
# (e) #1 — Edit target whose identity has DRIFTED (not in full history): the edit must NOT be
#     silently lost. The handler must persist it via the pool fallback rather than writing an
#     un-edited full-history file that lacks a claim the UI already shows as applied.
# ──────────────────────────────────────────────


def test_edit_target_absent_from_disk_falls_back_loudly(tmp_path):
    """(e) #1 — GENUINE no-match (a timestamp ABSENT from the file, NOT content-drift-same-ts).
    The displayed (pool) message carries _ts(99), which is NOT on disk, so the edit cannot reach
    the authoritative file. The handler must persist it to the pool working set (fallback) AND
    emit a loud edit_result(applied=False) ack instead of silently succeeding. (Under the ts
    key it behaves identically to the old composite key — ts(99) misses either way.)"""
    log_file = tmp_path / 'drift.jsonl'

    # Full on-disk history: [SYS][U0] + L2 marker + tail. NOTE: no message with content "DRIFT".
    full = []
    full.append(_user('system', _ts(0)))
    full.append(_user('initial user', _ts(1)))
    full.append(_marker('L2 consolidated', _ts(2), kind='l2'))
    for i in range(5):
        full.append(_user(f"tail {i}", _ts(3 + i)))

    # Trimmed pool working set: [SYS][U0][L2] + a message "DRIFT" whose _ts(99) is NOT on disk.
    drifted = {'role': 'user', 'content': 'DRIFT', 'timestamp': _ts(99)}  # ts 99 not in file
    pool = [full[0], full[1], full[2], drifted]

    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, full, pool)

    # Edit the drifted message (index 3 in the displayed pool).
    _run(handler.handle_edit_message({'index': 3, 'content': 'DRIFT EDITED', 'instance_name': 'Maine'}))

    # The edit must be persisted to the pool working set (fallback path).
    rebuilt = fake_inst.rebuilt
    assert any(m['content'] == 'DRIFT EDITED' for m in rebuilt), \
        'edit must be persisted to the pool working set when identity drifted'
    assert all(m['content'] != 'DRIFT' for m in rebuilt), 'old drifted content should be replaced'

    # The on-disk file must NOT be left as a full-history copy that silently LACKS the edit.
    # (The pre-fix bug wrote `edited_full` with applied=False → an un-edited 8-msg full history.)
    after = _read_msgs(log_file)
    after_contents = [m['content'] for m in after]

    # The chosen behavior is pool fallback: the file now reflects the edited pool (4 msgs),
    # NOT the un-edited 8-msg full history. Either way, the edit must be present on disk and
    # the old drifted content gone — we never wrote a full copy that drops the claimed edit.
    assert 'DRIFT EDITED' in after_contents, \
        'BUG #1: file written WITHOUT the edit the UI claims was applied (silent no-op)'
    assert 'DRIFT' not in after_contents, 'old drifted content should be replaced on disk'

    # Confirm we did NOT fall into the pre-fix failure mode: an un-edited full-history write.
    assert len(after) != len(full) or 'DRIFT EDITED' in after_contents, \
        'BUG #1: file kept full-history shape but lacks the claimed edit (un-edited clobber)'

    # BUG_0501: a genuine no-match must surface a loud edit_result(applied=False) ack rather than
    # let the bubble silently revert — the fallback write's bool is folded into the reason.
    frames = _edit_result_frames(sent)
    assert frames, 'genuine no-match edit must emit an edit_result ack, not a silent success'
    assert frames[-1]['applied'] is False, 'no-match ack must report applied=False'
    assert frames[-1]['reason'], 'no-match ack must carry an explicit reason'


def test_edit_no_match_large_session_fallback_aborted_by_shrink_guard(tmp_path):
    """(e) #2 — GENUINE no-match on a LARGE session: the ts-absent pool message triggers the
    pool fallback, but the shrink guard ABORTS the pool write (a small pool over a large tracked
    file) → ``pool_fallback_ok is False``. The loud ack must say the fallback write failed, and
    the on-disk file must be left intact (guard-armed invariant). This is the exact shape of the
    original bug report and exercises the branch a small-file no-match (guard passes) cannot."""
    # Large on-disk file (43 records) so the shrink guard aborts a small pool fallback.
    on_disk = [_user('system', _ts(0)), _user('initial', _ts(1))]
    for i in range(40):
        on_disk.append(_user(f"pre {i}", _ts(2 + i)))
    on_disk.append(_assistant('RAW TAIL', _ts(50)))

    # Small trimmed pool with a ts-absent message (genuine no-match, _ts(999) not on disk).
    absent = {'role': 'assistant', 'content': 'ABSENT', 'timestamp': _ts(999)}
    pool = [on_disk[0], on_disk[1], absent]

    log_file = tmp_path / 'nomatch_big.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, on_disk, pool)

    _run(handler.handle_edit_message({'index': 2, 'content': 'ABSENT EDITED', 'instance_name': 'Maine'}))

    # Genuine no-match → loud ack with applied=False and the fallback-write-failed reason.
    frames = _edit_result_frames(sent)
    assert frames, 'genuine no-match edit must emit an edit_result ack'
    assert frames[-1]['applied'] is False
    assert 'pool fallback write failed' in frames[-1]['reason'], \
        'large-session no-match: the guard aborts the pool fallback → reason must say the write failed'

    # The shrink guard aborted the small-pool-over-large-file write → the full file stays intact.
    after = _read_msgs(log_file)
    assert len(after) == len(on_disk), \
        'shrink guard must abort the pool fallback → the full on-disk file stays intact'
    assert all(m['content'] != 'ABSENT EDITED' for m in after), \
        'a guard-aborted fallback must not have clobbered the full file with the pool'


def test_bug0501_edit_content_drift_same_timestamp(tmp_path):
    """(BUG_0501 a) Pool content drifted from disk but SHARES the timestamp (compression
    rewrites content, preserves the slot): the on-disk record at that timestamp must receive the
    NEW content. Pre-fix the (ts, ORIGINAL content) composite missed the slot, the edit lived
    only in the pool, and the file resurfaced un-edited. Mirrors delete's
    test_bug0496_delete_content_drift_same_timestamp."""
    on_disk = [_user('system', _ts(0)), _user('initial', _ts(1))]
    for i in range(40):
        on_disk.append(_user(f"pre {i}", _ts(2 + i)))
    on_disk.append(_assistant('RAW TAIL', _ts(50)))  # disk copy of the drifted slot

    # Pool shows the SAME slot (_ts(50)) but compressed content → composite key mismatch pre-fix.
    pool = [on_disk[0], on_disk[1], {**on_disk[-1], 'content': 'COMPRESSED TAIL'}]

    log_file = tmp_path / 'drift501.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, on_disk, pool)

    before = _read_msgs(log_file)
    _run(handler.handle_edit_message({'index': 2, 'content': 'EDITED TAIL', 'instance_name': 'Maine'}))
    after = _read_msgs(log_file)

    # The timestamp-keyed on-disk record now carries the NEW content (landed on disk, not just pool).
    tail = [m for m in after if m.get('timestamp') == _ts(50)]
    assert len(tail) == 1, 'BUG_0501: expected exactly one record at the drifted slot _ts(50)'
    assert tail[0]['content'] == 'EDITED TAIL', \
        'BUG_0501: content-drift slot edit did not land on disk by timestamp → would resurface un-edited'

    # Message count unchanged (edit is in-place) and all pre-marker raw survive (BUG_0007 invariant).
    assert len(after) == len(before), f"edit should not change message count: {len(before)} -> {len(after)}"
    pre = set(_raw_contents([m for m in before if m.get('timestamp') != _ts(50)]))
    assert pre, 'seed sanity: pre-marker raw present on disk'
    assert pre <= set(_raw_contents(after)), 'BUG_0007: edit dropped pre-marker raw'

    # Clean success: no edit_result ack.
    assert _edit_result_frames(sent) == [], 'a successful edit must not emit an ack'


# ──────────────────────────────────────────────
# BUG_0496 — delete by the logger's PRIMARY key (timestamp), loud acks, mid-generation guard
# ──────────────────────────────────────────────


def _capture_handler(tmp_path, log_file, full_on_disk, pool, *, state=None, halted=False, paused=False, slicer=None):
    """Wire a handler with a RECORDING broadcast_fn so delete_result acks can be asserted.

    Returns (handler, logger_inst, fake_inst, sent). The on-disk file holds FULL history;
    ``pool`` is the trimmed working set. If ``state`` is given it is set on the instance so
    _instance_is_generating sees a RUNNING agent. ``halted``/``paused`` drive the pool's halt/
    pause API (default False) so a RUNNING-but-parked instance is correctly treated as safe.
    ``slicer`` drives the display view (index-resolution); default identity == pool-as-display.
    """
    lines = [json.dumps({'metadata': {'agent_class': 'orchestrator'}})]
    for m in full_on_disk:
        lines.append(json.dumps(m))
    log_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    logger_inst = AgentInstanceLogger(
        agent_class='orchestrator', instance_name='Maine',
        log_dir=str(tmp_path), log_path=str(log_file))
    logger_inst.load_history_from_file()

    fake_inst = _FakeInstance(pool)
    if state is not None:
        fake_inst.state = state
    fake_pool = _FakePool(fake_inst, logger_inst, halted=halted, paused=paused, slicer=slicer)

    sent = []

    async def _record(data, *a, **k):
        sent.append(data)

    handler = WsMessageHandler(
        session={'session_name': 'Maine'}, agent_pool=fake_pool, agents=[],
        send_queue=None, broadcast_fn=_record, build_state_fn=lambda *a, **k: {},
        start_gen_fn=None, session_lock=threading.Lock(), app=None)
    return handler, logger_inst, fake_inst, sent


def _result_frames(sent):
    return [f for f in sent if f.get('type') == 'delete_result']


def _edit_result_frames(sent):
    return [f for f in sent if f.get('type') == 'edit_result']


def test_bug0496_delete_content_drift_same_timestamp(tmp_path):
    """(a) Pool content drifted from disk but SHARES the timestamp (compression rewrites
    content, preserves the slot): the on-disk record must be pruned by the timestamp key."""
    on_disk = [_user('system', _ts(0)), _user('initial', _ts(1))]
    for i in range(40):
        on_disk.append(_user(f"pre {i}", _ts(2 + i)))
    on_disk.append(_assistant('RAW TAIL', _ts(50)))  # disk copy of the drifted slot

    # Pool shows the SAME slot (_ts(50)) but compressed content → identity key mismatch pre-fix.
    pool = [on_disk[0], on_disk[1], {**on_disk[-1], 'content': 'COMPRESSED TAIL'}]

    log_file = tmp_path / 'drift496.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, on_disk, pool)

    before = _read_msgs(log_file)
    _run(handler.handle_delete_messages({'indices': [2], 'instance_name': 'Maine'}))
    after = _read_msgs(log_file)

    # The timestamp-keyed record is gone from the FILE (this is what stops the resurface).
    assert not any(m.get('timestamp') == _ts(50) for m in after), \
        'BUG_0496: timestamp-keyed record survived on disk → would resurface on resync'
    # Gone from the pool too (same key prunes both).
    assert all(m.get('timestamp') != _ts(50) for m in fake_inst.rebuilt)
    # All pre-marker raw survive (BUG_0007 invariant).
    pre = set(_raw_contents([m for m in before if m.get('timestamp') != _ts(50)]))
    assert pre, 'seed sanity: pre-marker raw present on disk'
    assert pre <= set(_raw_contents(after)), 'BUG_0007: delete dropped pre-marker raw'
    # Clean success: no refusal ack.
    assert _result_frames(sent) == [], 'a successful delete must not emit a refusal ack'


def test_bug0496_in_flight_refused_with_reason(tmp_path):
    """(b) In-flight message (in pool, absent from disk): refused with an explicit ack,
    not a silent success."""
    on_disk = [_user('system', _ts(0)), _user('initial', _ts(1)), _assistant('settled', _ts(2))]
    inflight = {'role': 'assistant', 'content': 'INFLIGHT', 'timestamp': _ts(999)}  # not on disk
    pool = [on_disk[0], on_disk[1], on_disk[2], inflight]

    log_file = tmp_path / 'inflight496.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, on_disk, pool)

    _run(handler.handle_delete_messages({'indices': [3], 'instance_name': 'Maine'}))

    frames = _result_frames(sent)
    assert frames, 'in-flight delete must yield a delete_result ack, not a silent success'
    assert frames[-1]['refused'] >= 1, 'ack must report the refused count'
    assert frames[-1]['reason'], 'ack must carry an explicit reason'

    # The file was never corrupted (in-flight was never on it).
    after = _read_msgs(log_file)
    assert all(m.get('timestamp') != _ts(999) for m in after)


def test_bug0496_settled_control_still_deletes(tmp_path):
    """(c) Control: a settled, byte-identical message still deletes cleanly."""
    on_disk = [_user('system', _ts(0))]
    for i in range(30):
        on_disk.append(_user(f"pre {i}", _ts(2 + i)))
    on_disk.append(_assistant('TARGET', _ts(60)))
    pool = [on_disk[0], on_disk[1], on_disk[-1]]

    log_file = tmp_path / 'ctrl496.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, on_disk, pool)

    before = _read_msgs(log_file)
    _run(handler.handle_delete_messages({'indices': [2], 'instance_name': 'Maine'}))
    after = _read_msgs(log_file)

    assert 'TARGET' not in _raw_contents(after), 'settled control should delete'
    assert len(after) == len(before) - 1
    assert _result_frames(sent) == [], 'a successful delete must not emit a refusal ack'


def test_bug0496_out_of_range_emits_ack(tmp_path):
    """A non-matching delete (index past the pool) yields a loud ack, not a silent success."""
    on_disk = [_user('system', _ts(0)), _user('a', _ts(1))]
    pool = [on_disk[0], on_disk[1]]
    log_file = tmp_path / 'ack496.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, on_disk, pool)

    # index 5 is out of range (len(pool) == 2) → refused ack.
    _run(handler.handle_delete_messages({'indices': [5], 'instance_name': 'Maine'}))
    frames = _result_frames(sent)
    assert frames and frames[-1]['refused'] >= 1, 'out-of-range delete must be a loud ack'


def test_bug0496_mid_generation_refused(tmp_path):
    """(3) Deleting while the instance is RUNNING is refused with an explicit reason and
    causes NO pool/file mutation."""
    from agent_cascade.agent_instance import AgentState
    on_disk = [_user('system', _ts(0)), _assistant('gen', _ts(1))]
    pool = [on_disk[0], on_disk[1]]
    log_file = tmp_path / 'gen496.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(
        tmp_path, log_file, on_disk, pool, state=AgentState.RUNNING)

    before = _read_msgs(log_file)
    _run(handler.handle_delete_messages({'indices': [1], 'instance_name': 'Maine'}))

    frames = _result_frames(sent)
    assert frames and 'cannot delete while generating' in frames[-1]['reason'], \
        'mid-generation delete must be refused with an explicit reason'
    assert fake_inst.rebuilt is None, 'mid-generation delete must NOT mutate the pool'
    assert _read_msgs(log_file) == before, 'file must be untouched on refusal'


# ──────────────────────────────────────────────
# BUG_0502 — harden the EDIT path: mid-generation guard + loud out-of-range/None ack
# ──────────────────────────────────────────────


def test_bug0502_mid_generation_edit_refused(tmp_path):
    """(1) Editing while the instance is RUNNING (not halted/paused) is refused with an
    explicit reason and causes NO pool/file mutation (mirrors the delete-path guard)."""
    from agent_cascade.agent_instance import AgentState
    on_disk = [_user('system', _ts(0)), _assistant('gen', _ts(1))]
    pool = [on_disk[0], on_disk[1]]
    log_file = tmp_path / 'gen502.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(
        tmp_path, log_file, on_disk, pool, state=AgentState.RUNNING, halted=False)

    before_bytes = log_file.read_bytes()
    # A valid index (1) — only the guard, not the bounds check, should stop it.
    _run(handler.handle_edit_message({'index': 1, 'content': 'EDITED WHILE GEN', 'instance_name': 'Maine'}))

    frames = _edit_result_frames(sent)
    assert frames and frames[-1]['reason'] == 'cannot edit while generating', \
        'mid-generation edit must be refused with an explicit reason'
    assert frames[-1]['applied'] is False, 'refusal ack must report applied=False'
    assert fake_inst.rebuilt is None, 'mid-generation edit must NOT mutate the pool'
    assert log_file.read_bytes() == before_bytes, 'file must be byte-identical on refusal'


def test_bug0502_halted_edit_allowed(tmp_path):
    """(2) A RUNNING-but-parked (halted) instance sits at a clean boundary → NOT refused;
    the edit applies normally and lands on disk."""
    from agent_cascade.agent_instance import AgentState
    on_disk = [_user('system', _ts(0))]
    for i in range(40):
        on_disk.append(_user(f"pre {i}", _ts(2 + i)))
    on_disk.append(_assistant('TARGET', _ts(60)))
    pool = [on_disk[0], on_disk[1], on_disk[-1]]  # last (settled) message at _ts(60)

    log_file = tmp_path / 'halted502.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(
        tmp_path, log_file, on_disk, pool, state=AgentState.RUNNING, halted=True)

    _run(handler.handle_edit_message({'index': 2, 'content': 'EDITED TARGET', 'instance_name': 'Maine'}))

    refusal = [f for f in _edit_result_frames(sent)
               if 'cannot edit while generating' in (f.get('reason') or '')]
    assert refusal == [], 'a halted (parked) edit must NOT be refused as mid-generation'
    assert fake_inst.rebuilt is not None, 'a halted edit must apply (pool mutated)'
    after = _read_msgs(log_file)
    assert 'EDITED TARGET' in _raw_contents(after), 'halted edit must land on disk'


def test_bug0502_out_of_range_edit_acks(tmp_path):
    """(3) An out-of-range edit index yields a loud edit_result(applied=False, reason=
    'index out of range') instead of the old silent no-op; the file is untouched."""
    on_disk = [_user('system', _ts(0)), _user('a', _ts(1))]
    pool = [on_disk[0], on_disk[1]]
    log_file = tmp_path / 'oor502.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, on_disk, pool)

    before = _read_msgs(log_file)
    _run(handler.handle_edit_message({'index': 5, 'content': 'X', 'instance_name': 'Maine'}))

    frames = _edit_result_frames(sent)
    assert frames and frames[-1]['applied'] is False and frames[-1]['reason'] == 'index out of range', \
        'out-of-range edit must yield a loud ack, not a silent no-op'
    assert fake_inst.rebuilt is None, 'out-of-range edit must NOT mutate the pool'
    assert _read_msgs(log_file) == before, 'file must be untouched on out-of-range ack'


def test_bug0502_none_index_acks(tmp_path):
    """(4) A None/omitted index yields a loud edit_result(applied=False, reason=
    'no index provided') instead of the old silent no-op; the file is untouched."""
    on_disk = [_user('system', _ts(0)), _user('a', _ts(1))]
    pool = [on_disk[0], on_disk[1]]
    log_file = tmp_path / 'none502.jsonl'
    handler, lg, fake_inst, sent = _capture_handler(tmp_path, log_file, on_disk, pool)

    before = _read_msgs(log_file)
    _run(handler.handle_edit_message({'content': 'X', 'instance_name': 'Maine'}))  # no index

    frames = _edit_result_frames(sent)
    assert frames and frames[-1]['applied'] is False and frames[-1]['reason'] == 'no index provided', \
        'None-index edit must yield a loud ack, not a silent no-op'
    assert _read_msgs(log_file) == before, 'file must be untouched on None-index ack'


# ──────────────────────────────────────────────
# BUG_0560 — path C index drift: client indices are positions in the CULLED display list
# (slice_history_for_llm of inst.conversation), not the raw conversation the handler prunes.
# They diverge whenever raw entries sit before the last compression marker — the common
# "some I can trash, some I can't" discriminator.
# ──────────────────────────────────────────────


def _drift_raw():
    """RAW conversation with raw entries BEFORE the last marker (loaded / not-yet-stacked).

    Display (culled) view = [SYS][U0][L2][TAIL X][TAIL Y] (5 entries);
    raw view = [SYS][U0][RAW A][RAW B][L2][TAIL X][TAIL Y] (7 entries).
    The first message carries role='system' so the slicer's U0 scan does not mistake it for U0.
    """
    return [
        {'role': 'system', 'content': 'system', 'timestamp': _ts(0)},          # display 0
        _user('u0', _ts(1)),                                                   # display 1
        _user('RAW A', _ts(2)),                                                # culled (raw-only)
        _assistant('RAW B', _ts(3)),                                           # culled (raw-only)
        _marker('L2 consolidated', _ts(4), kind='l2'),                         # display 2
        _assistant('TAIL X', _ts(5)),                                          # display 3  <-- trashed
        _user('TAIL Y', _ts(6)),                                               # display 4
    ]


def test_bug0560_display_index_maps_to_culled_view(tmp_path):
    """A trash click on display index 3 must remove 'TAIL X' (culled index 3), NOT 'RAW B'
    (raw position 3). Before the fix the handler resolved indices against the raw list and
    deleted the wrong message, leaving the intended bubble on screen."""
    raw = _drift_raw()
    log_file = tmp_path / 'bug0560_drift.jsonl'
    handler, _lg, fake_inst, sent = _capture_handler(
        tmp_path, log_file, full_on_disk=list(raw), pool=list(raw), slicer=_culled_slicer)

    # The mapping the handler actually uses: display view is shorter than raw and the same
    # position names different messages in each.
    display = handler._display_working_set(raw)
    assert len(display) == 5 and display[3]['content'] == 'TAIL X', \
        'display index 3 must be the visible TAIL X bubble'
    assert raw[3]['content'] == 'RAW B', \
        'raw position 3 is a different message — this is the drift BUG_0560 fixes'

    _run(handler.handle_delete_messages({'indices': [3], 'instance_name': 'Maine'}))

    disk_contents = {m['content'] for m in _read_msgs(log_file)}
    assert 'TAIL X' not in disk_contents, 'the clicked bubble must be gone from the file'
    assert 'RAW B' in disk_contents, 'the wrong message must NOT be removed'

    rebuilt = {m['content'] for m in fake_inst.rebuilt}
    assert 'TAIL X' not in rebuilt, 'pool must drop the clicked bubble too (no resurface)'
    assert 'RAW B' in rebuilt, 'pool must keep the non-selected raw message'

    # Clean delete: no refused ack (the target was found on disk).
    assert not [f for f in sent if f.get('type') == 'delete_result' and f.get('refused')], \
        'a resolved display delete must not emit a refused ack'


def test_bug0560_index_bounded_by_display_view(tmp_path):
    """An index that exists in the raw list but is beyond the CULLED display view is out of the
    client's range: it must be refused (loud ack), never silently delete a raw-only message."""
    raw = _drift_raw()
    log_file = tmp_path / 'bug0560_oob.jsonl'
    handler, _lg, _fake_inst, sent = _capture_handler(
        tmp_path, log_file, full_on_disk=list(raw), pool=list(raw), slicer=_culled_slicer)

    # Index 6 is valid in raw (TAIL Y) but beyond the 5-entry display view.
    assert len(handler._display_working_set(raw)) == 5
    _run(handler.handle_delete_messages({'indices': [6], 'instance_name': 'Maine'}))

    disk_contents = {m['content'] for m in _read_msgs(log_file)}
    assert 'TAIL Y' in disk_contents, 'an index past the display view must not delete a raw message'
    frames = _result_frames(sent)
    assert frames and frames[-1]['refused'] >= 1, 'out-of-display-range must emit a refused ack'


def test_bug0560_edit_display_index_maps_to_culled_view(tmp_path):
    """Mirror of test_bug0560_display_index_maps_to_culled_view for handle_edit_message.

    In a drifted session (culled view shorter than the raw list), an edit at display index 3
    must rewrite 'TAIL X' (culled index 3) — NOT 'RAW B' (raw position 3). Before the fix the
    edit resolved indices against the raw list, so the wrong slot got the new content on disk.
    """
    raw = _drift_raw()
    log_file = tmp_path / 'bug0560_edit_drift.jsonl'
    handler, _lg, fake_inst, _sent = _capture_handler(
        tmp_path, log_file, full_on_disk=list(raw), pool=list(raw), slicer=_culled_slicer)

    display = handler._display_working_set(raw)
    assert len(display) == 5 and display[3]['content'] == 'TAIL X', \
        'display index 3 must be the visible TAIL X bubble'
    assert raw[3]['content'] == 'RAW B', \
        'raw position 3 is a different message — this is the drift BUG_0560 fixes for edit'

    _run(handler.handle_edit_message({'index': 3, 'content': 'EDITED X', 'instance_name': 'Maine'}))

    after = _read_msgs(log_file)
    edited = [m for m in after if m['content'] == 'EDITED X']
    assert len(edited) == 1 and edited[0]['timestamp'] == _ts(5), \
        "the edit must land on the record at the CULLED index's slot (_ts(5) = TAIL X)"
    raw_b = [m for m in after if m['content'] == 'RAW B']
    assert len(raw_b) == 1, 'the raw-only message (RAW B) must keep its original content (not edited)'

    rebuilt = {m['content'] for m in fake_inst.rebuilt}
    assert 'EDITED X' in rebuilt, 'pool must reflect the edited bubble too'
    assert 'RAW B' in rebuilt, 'pool must keep the non-selected raw message unchanged'
