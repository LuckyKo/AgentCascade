"""Durable message-outbox regression.

Proves that a message sent to a reaped/dismissed destination (one absent from
``pool.instances``) is persisted durably and delivered into the queue on that
name's next (re)registration — closing the recurring AFK report-loss gap — and
that the whole feature is inert when the gate flag is OFF.

Self-contained: uses a minimal fake pool (mirrors tests/test_bug0396_send_message_idle_queue.py)
and a tmp outbox directory, so the real logs/outbox is never touched.
"""

import json
import os
import threading
from pathlib import Path

import pytest

from agent_cascade import message_outbox
from agent_cascade import settings
from agent_cascade.tools.custom.send_message import SendMessage


class _FakePool:
    """Minimal pool exposing only what send_message + the drain side touch."""

    def __init__(self):
        self._pool_lock = threading.RLock()
        self._queue_lock = threading.Lock()
        self.message_queues = {}
        self.instances = {}
        # 'gone' is treated as a known (reaped) agent so the durable-outbox gate
        # (BUG_0094) lets the write-side tests persist to it.
        self._known_instance_names = {'gone'}

    def is_known_instance_name(self, name):
        return name in self._known_instance_names

    def enqueue_message(self, instance_name, text):
        with self._queue_lock:
            self.message_queues.setdefault(instance_name, []).append(text)

    def peek_queue(self, instance_name):
        with self._queue_lock:
            return list(self.message_queues.get(instance_name, []))


def _set_sender(name):
    from agent_cascade.operation_manager.path_security import _thread_locals
    original = getattr(_thread_locals, 'instance_name', None)
    _thread_locals.instance_name = name
    return original


def _restore_sender(original):
    from agent_cascade.operation_manager.path_security import _thread_locals
    if original is not None:
        _thread_locals.instance_name = original
    else:
        delattr(_thread_locals, 'instance_name')


def _outbox_file(outbox_dir, destination):
    return Path(outbox_dir) / (message_outbox.safe_filename(destination) + '.jsonl')


# ── module primitive tests ──────────────────────────────────────────────────

def test_record_persists_one_jsonl_line(tmp_path):
    assert message_outbox.record_message('bob', 'alice', 'hello there', base_dir=tmp_path) is True
    f = _outbox_file(tmp_path, 'bob')
    assert f.exists()
    lines = f.read_text(encoding='utf-8').strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec['destination'] == 'bob'
    assert rec['sender'] == 'alice'
    assert rec['text'] == 'hello there'
    assert 'ts' in rec


def test_drain_delivers_tagged_message_and_consumes_once(tmp_path):
    pool = _FakePool()
    message_outbox.record_message('bob', 'alice', 'first', base_dir=tmp_path)
    message_outbox.record_message('bob', 'carol', 'second', base_dir=tmp_path)

    n = message_outbox.drain_into_pool(pool, 'bob', base_dir=tmp_path)
    assert n == 2
    # Delivered exactly like the live send path (sender-tagged).
    assert pool.peek_queue('bob') == [
        '[MESSAGE from alice]: first',
        '[MESSAGE from carol]: second',
    ]
    # Consume-once: file gone, drained temp gone.
    assert _outbox_file(tmp_path, 'bob').exists() is False
    assert Path(str(_outbox_file(tmp_path, 'bob')) + '.drained').exists() is False

    # A second drain finds nothing (no double-fire).
    assert message_outbox.drain_into_pool(pool, 'bob', base_dir=tmp_path) == 0
    assert pool.peek_queue('bob') == [
        '[MESSAGE from alice]: first',
        '[MESSAGE from carol]: second',
    ]


def test_drain_recovers_crashed_drained_leftover(tmp_path):
    """A leftover .drained (crash between rename and delete) is not lost or blocked."""
    pool = _FakePool()
    src = _outbox_file(tmp_path, 'bob')
    src.parent.mkdir(parents=True, exist_ok=True)
    # Simulate a crashed drain: message stranded in the .drained file, no source.
    rec = {'destination': 'bob', 'sender': 'alice', 'text': 'stranded', 'ts': 0}
    Path(str(src) + '.drained').write_text(json.dumps(rec) + '\n', encoding='utf-8')

    n = message_outbox.drain_into_pool(pool, 'bob', base_dir=tmp_path)
    assert n == 1
    assert pool.peek_queue('bob') == ['[MESSAGE from alice]: stranded']
    assert Path(str(src) + '.drained').exists() is False


def test_size_cap_trims_oldest(tmp_path):
    """Over-size file is trimmed to newest lines that fit the cap (drop oldest)."""
    src = _outbox_file(tmp_path, 'bob')
    src.parent.mkdir(parents=True, exist_ok=True)
    # Seed 10 identical-length over-cap lines, tagged with distinct ts (0..9).
    lines = [json.dumps({'destination': 'bob', 'sender': 'x', 'text': 'y' * 80, 'ts': i}) + '\n'
             for i in range(10)]
    line_len = len(lines[0])
    max_bytes = line_len * 5
    # Seed in binary (LF) so the on-disk size matches the module's byte accounting.
    src.write_bytes(''.join(lines).encode('utf-8'))
    assert src.stat().st_size == line_len * 10
    message_outbox.record_message('bob', 'z', 'newest',
                                  base_dir=tmp_path, max_bytes=max_bytes)
    kept = src.read_text(encoding='utf-8').strip().splitlines()
    # Trim keeps exactly the 5 newest originals (ts 5..9) that fit under the cap,
    # then appends the new line → 6 total; the 5 oldest originals are dropped.
    assert len(kept) == 6
    assert [json.loads(k)['ts'] for k in kept[:5]] == [5, 6, 7, 8, 9]
    assert json.loads(kept[-1])['text'] == 'newest'


def test_ttl_drops_stale_file(tmp_path):
    """A destination whose newest write is older than the TTL is dropped before append."""
    src = _outbox_file(tmp_path, 'bob')
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(json.dumps({'destination': 'bob', 'sender': 'old', 'text': 'stale', 'ts': 0}) + '\n',
                   encoding='utf-8')
    # Backdate mtime beyond the TTL.
    old = 0
    os.utime(src, (old, old))
    assert message_outbox.record_message('bob', 'fresh', 'hello',
                                         base_dir=tmp_path, ttl_s=1) is True
    kept = src.read_text(encoding='utf-8').strip().splitlines()
    assert len(kept) == 1  # stale dropped, only the fresh line remains
    assert json.loads(kept[0])['text'] == 'hello'


def test_sanitization_blocks_traversal(tmp_path):
    """A malicious destination name can never resolve outside the outbox dir."""
    outbox = Path(tmp_path).resolve()
    for evil in ['../../etc/passwd', '..\\..\\evil', '..', '.', '../bob', 'a/../b']:
        dest = message_outbox._destination_path(evil, base_dir=tmp_path)
        assert dest.parent == outbox, f'{evil!r} escaped to {dest}'
        assert dest.name not in ('.', '..'), f'{evil!r} resolved to traversal token {dest.name}'
        assert os.path.sep not in dest.name and '/' not in dest.name
        assert os.path.commonpath([str(dest), str(outbox)]) == str(outbox)


# ── write-side (tool) tests ───────────────────────────────────────────────

@pytest.fixture
def outbox_env(tmp_path, monkeypatch):
    """Point the default (no-arg) outbox resolution at tmp_path, and force the flag ON."""
    monkeypatch.setenv('AGENT_CASCADE_OUTBOX_DIR', str(tmp_path))
    monkeypatch.setattr(settings, 'DURABLE_MESSAGE_OUTBOX_ENABLED', True)
    return tmp_path


def test_tool_send_to_missing_persists_and_confirms(outbox_env):
    pool = _FakePool()  # destination 'gone' is NOT in pool.instances
    tool = SendMessage(agent_pool=pool)
    original = _set_sender('MainDev')
    try:
        result = tool.call(json.dumps({'destination': 'gone', 'message': 'report ready'}))
        assert 'queued durably' in result, result
        assert 'ERROR' not in result, result
        # Persisted.
        f = _outbox_file(outbox_env, 'gone')
        assert f.exists()
        assert json.loads(f.read_text(encoding='utf-8').strip())['text'] == 'report ready'
    finally:
        _restore_sender(original)


def test_message_delivered_on_next_registration(outbox_env):
    """End-to-end: send to a reaped name → drain on (re)registration delivers it."""
    pool = _FakePool()
    tool = SendMessage(agent_pool=pool)
    original = _set_sender('MainDev')
    try:
        tool.call(json.dumps({'destination': 'gone', 'message': 'report ready'}))
    finally:
        _restore_sender(original)

    # Simulate the destination coming back: fresh registration drains its outbox.
    n = message_outbox.drain_into_pool(pool, 'gone')
    assert n == 1
    assert pool.peek_queue('gone') == ['[MESSAGE from MainDev]: report ready']
    assert _outbox_file(outbox_env, 'gone').exists() is False


def test_flag_off_returns_lossy_error_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_OUTBOX_DIR', str(tmp_path))
    monkeypatch.setattr(settings, 'DURABLE_MESSAGE_OUTBOX_ENABLED', False)
    pool = _FakePool()
    tool = SendMessage(agent_pool=pool)
    original = _set_sender('MainDev')
    try:
        result = tool.call(json.dumps({'destination': 'gone', 'message': 'report ready'}))
    finally:
        _restore_sender(original)
    # Byte-identical legacy behavior.
    assert result == "ERROR: No agent instance named 'gone' exists.", result
    # Nothing was written.
    assert list(Path(tmp_path).rglob('*')) == []


def test_drain_is_noop_when_flag_off(tmp_path):
    """Draining with no persisted messages is harmless (no side effects)."""
    pool = _FakePool()
    assert message_outbox.drain_into_pool(pool, 'nobody', base_dir=tmp_path) == 0
    assert pool.peek_queue('nobody') == []
