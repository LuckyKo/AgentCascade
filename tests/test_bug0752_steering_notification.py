"""BUG_0752 regression tests — parent is told when its sub-agent is externally steered.

Covers:
  * enqueue-time sender provenance + run-scoped capture on MessageQueueMixin
  * sync run_child_core output carries a fenced <system-notification> naming the
    deduplicated sender(s), keeps ``Log: <path>`` last, and is byte-identical when
    no external steering occurred
  * pre-run / idle-queued and untagged framework messages are excluded
  * failure/stop paths still surface the steering sender(s)
  * async call_agent delivery preserves the decorated child result to the parent
  * legacy 2-argument enqueue_message fakes remain compatible
"""

import threading
import time
import types

import pytest

from agent_cascade.async_tools import AsyncToolRegistry
from agent_cascade.child_runner import (
    ChildAgentFailedError,
    _failure_detail,
    _format_result,
    run_child_core,
)
from agent_cascade.pool.message_queue import MessageQueueMixin
from agent_cascade.steering_provenance import (
    SENDER_KIND_AGENT,
    SENDER_KIND_USER,
    enqueue_steering_message,
)


class _SteeringPool(MessageQueueMixin):
    """Minimal real MessageQueueMixin pool for steering-capture tests."""

    def __init__(self, log_paths=None):
        self.message_queues = {}
        self._queue_lock = threading.Lock()
        self._message_condition = threading.Condition(self._queue_lock)
        self._message_queue_meta = {}
        self._steering_captures = {}
        self.stopped = False
        self.terminated_instances = set()
        self._halted_instances = set()
        self._compression_halted = set()
        self._instances = {}
        self.instance_loggers = {
            name: types.SimpleNamespace(log_path=path)
            for name, path in (log_paths or {}).items()
        }

    def is_instance_terminated(self, instance_name):
        return instance_name in self.terminated_instances

    def _mark_activity(self, instance_name):
        pass

    def get_instance(self, name):
        return self._instances.get(name)


class _FakeInst:
    def __init__(self, name):
        self.instance_name = name
        self.agent_class = 'coder'
        self.is_terminated = False
        self._park_state_before = None
        self._child_instances = []
        self.trace_id = ''


class _FakeEngine:
    """Runs an on_run callback inside _create_and_run_agent (capture window)."""

    def __init__(self, inst, conv, on_run=None, exc=None):
        self._inst = inst
        self._conv = conv
        self._on_run = on_run
        self._exc = exc

    def _create_and_run_agent(self, *args, **kwargs):
        if self._on_run is not None:
            self._on_run()
        if self._exc is not None:
            raise self._exc
        return self._inst, self._conv


def _inject_and_drain(pool, child, messages):
    """Enqueue external steering and consume it (simulating mid-run injection)."""
    for text, sender, kind in messages:
        enqueue_steering_message(
            pool, child, text, sender=sender, sender_kind=kind)
    drained = pool.drain_queue(child)
    pool.record_injected_steering(child, drained)
    return drained


def _run_child(pool, child='child1', conv_text='child result', on_run=None,
               exc=None, terminated=False, stopped=False):
    inst = _FakeInst(child)
    pool._instances[child] = inst
    if terminated:
        pool.terminated_instances.add(child)
    pool.stopped = stopped
    engine = _FakeEngine(
        inst,
        [{'role': 'assistant', 'content': conv_text}],
        on_run=on_run,
        exc=exc,
    )
    return run_child_core(
        engine=engine,
        pool=pool,
        agent_class='coder',
        instance_name=child,
        args={'task': 't'},
        caller_name='parent',
        child_depth=1,
    )


# ── Queue provenance + run-scoped capture ────────────────────────────────────


def test_queue_metadata_records_injected_sender_once():
    pool = _SteeringPool()
    token = pool.begin_steering_capture('child1')
    enqueue_steering_message(
        pool, 'child1', 'steer', sender='user', sender_kind=SENDER_KIND_USER)
    drained = pool.drain_queue('child1')
    assert drained == ['steer']
    assert drained.meta[0]['sender'] == 'user'
    pool.record_injected_steering('child1', drained)
    events = pool.end_steering_capture('child1', token)
    assert [(e['sender'], e['sender_kind']) for e in events] == [('user', 'user')]


def test_pre_run_queued_message_excluded_by_timestamp():
    pool = _SteeringPool()
    enqueue_steering_message(
        pool, 'child1', 'idle queued msg', sender='user', sender_kind=SENDER_KIND_USER)
    token = pool.begin_steering_capture('child1')
    drained = pool.drain_queue('child1')
    pool.record_injected_steering('child1', drained)
    assert pool.end_steering_capture('child1', token) == []


def test_untagged_framework_message_not_steering():
    pool = _SteeringPool()
    token = pool.begin_steering_capture('child1')
    pool.enqueue_message('child1', '[Background Tool Result]:\n[SYSTEM]')
    drained = pool.drain_queue('child1')
    assert drained.meta == [None]
    pool.record_injected_steering('child1', drained)
    assert pool.end_steering_capture('child1', token) == []


def test_drain_and_inject_records_steering_provenance():
    """The real ExecutionEngine._drain_and_inject choke point records provenance."""
    from agent_cascade.engine.core import ExecutionEngine

    pool = _SteeringPool()
    token = pool.begin_steering_capture('child1')
    enqueue_steering_message(
        pool, 'child1', 'mid-run steering', sender='user', sender_kind=SENDER_KIND_USER)

    engine = object.__new__(ExecutionEngine)
    engine.pool = pool
    engine.compression_handler = None
    engine._append_and_log = lambda *a, **k: None
    engine._tail_sync_conversation = lambda *a, **k: None
    engine._proactive_compression_check = lambda *a, **k: None
    inst = types.SimpleNamespace(
        instance_name='child1',
        _compression_lock=threading.RLock(),
        _state_lock=threading.RLock(),
    )
    response = []
    assert engine._drain_and_inject(inst, 'child1', [], [], response) is True
    assert len(response) == 1
    events = pool.end_steering_capture('child1', token)
    assert [(e['sender'], e['sender_kind']) for e in events] == [('user', 'user')]


def test_enqueue_steering_falls_back_for_two_arg_fake():
    class LegacyFake:
        def __init__(self):
            self.items = []

        def enqueue_message(self, instance_name, text):
            self.items.append((instance_name, text))

    fake = LegacyFake()
    enqueue_steering_message(
        fake, 'child1', 'hello', sender='user', sender_kind=SENDER_KIND_USER)
    assert fake.items == [('child1', 'hello')]


def test_dismiss_and_wait_keep_metadata_aligned():
    pool = _SteeringPool()
    enqueue_steering_message(
        pool, 'child1', 'first', sender='user', sender_kind=SENDER_KIND_USER)
    enqueue_steering_message(
        pool, 'child1', 'second', sender='agentA', sender_kind=SENDER_KIND_AGENT)
    assert pool.dismiss_queue_message('child1', 0)
    drained = pool.drain_queue('child1')
    assert drained == ['second']
    assert drained.meta[0]['sender'] == 'agentA'

    token = pool.begin_steering_capture('child1')
    enqueue_steering_message(
        pool, 'child1', 'third', sender='agentB', sender_kind=SENDER_KIND_AGENT)
    assert pool.wait_for_message('child1', timeout=0.1) == 'third'
    events = pool.end_steering_capture('child1', token)
    assert [e['sender'] for e in events] == ['agentB']


# ── Sync run_child_core output ───────────────────────────────────────────────


def test_no_steering_output_has_no_notification():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})
    out = _run_child(pool)
    assert out.startswith("[Agent 'child1' Completed")
    assert '<system-notification>' not in out
    assert out.endswith(f'\nLog: {log_path}')


def test_sync_steering_by_user_and_agent_adds_deduped_notice():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})

    def on_run():
        _inject_and_drain(pool, 'child1', [
            ('user steer 1', 'user', SENDER_KIND_USER),
            ('user steer 2', 'user', SENDER_KIND_USER),
            ('[MESSAGE from agentA]: x', 'agentA', SENDER_KIND_AGENT),
            ('[MESSAGE from agentA]: y', 'agentA', SENDER_KIND_AGENT),
        ])

    out = _run_child(pool, on_run=on_run)
    assert out.count('<system-notification>') == 1
    assert out.count('</system-notification>') == 1
    assert 'was externally instructed while running by: user, agent \'agentA\'.' in out
    assert 'user, user' not in out
    assert 'agent \'agentA\', agent \'agentA\'' not in out
    assert log_path in out
    # Notice sits between the child result and the Log trailer; Log stays last.
    assert out.index('child result') < out.index('<system-notification>') < out.index(f'Log: {log_path}')
    assert out.endswith(f'Log: {log_path}')


def test_idle_prequeued_message_does_not_add_notice():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})
    enqueue_steering_message(
        pool, 'child1', 'queued while idle', sender='user', sender_kind=SENDER_KIND_USER)

    def on_run():
        drained = pool.drain_queue('child1')
        pool.record_injected_steering('child1', drained)

    out = _run_child(pool, on_run=on_run)
    assert '<system-notification>' not in out


def test_unrelated_framework_message_does_not_add_notice():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})

    def on_run():
        pool.enqueue_message('child1', '[Background Tool Result]:\nframework output')
        drained = pool.drain_queue('child1')
        pool.record_injected_steering('child1', drained)

    out = _run_child(pool, on_run=on_run)
    assert '<system-notification>' not in out


def test_steering_notice_not_carried_to_next_run():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})

    def steer():
        _inject_and_drain(pool, 'child1', [
            ('steer once', 'user', SENDER_KIND_USER),
        ])

    out1 = _run_child(pool, on_run=steer)
    assert '<system-notification>' in out1
    out2 = _run_child(pool)
    assert '<system-notification>' not in out2


def test_format_result_without_notice_is_exact_legacy_shape():
    out = _format_result('child1', 'done', log_path='X')
    assert out == "[Agent 'child1' Completed]:\ndone\nLog: X"


# ── Failure / stop paths ────────────────────────────────────────────────────


def test_stopped_child_still_carries_steering_notice():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})

    def on_run():
        _inject_and_drain(pool, 'child1', [
            ('steer then stop', 'user', SENDER_KIND_USER),
        ])

    out = _run_child(pool, on_run=on_run, stopped=True)
    assert out.startswith("[Agent 'child1' Stopped]")
    assert '<system-notification>' in out
    assert 'user' in out
    assert out.endswith(f'Log: {log_path}')


def test_failed_child_failure_detail_names_steering_sender():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})

    def on_run():
        _inject_and_drain(pool, 'child1', [
            ('steer before crash', 'agentA', SENDER_KIND_AGENT),
        ])

    with pytest.raises(ChildAgentFailedError) as exc:
        _run_child(pool, conv_text='[SYSTEM ERROR: boom]', on_run=on_run)
    msg = str(exc.value)
    assert "Externally instructed while running by: agent 'agentA'." in msg
    assert log_path in msg


def test_terminated_child_failure_detail_names_steering_sender():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})

    def on_run():
        _inject_and_drain(pool, 'child1', [
            ('steer before termination', 'user', SENDER_KIND_USER),
        ])

    with pytest.raises(ChildAgentFailedError) as exc:
        _run_child(pool, on_run=on_run, terminated=True)
    msg = str(exc.value)
    assert 'was terminated' in msg
    assert 'Externally instructed while running by: user.' in msg
    assert log_path in msg


def test_failure_detail_without_steering_is_unchanged():
    pool = _SteeringPool({'child1': r'N:\logs\child1.jsonl'})
    conv = [{'role': 'assistant', 'content': 'last note'}]
    detail = _failure_detail(pool, 'child1', None, conv, reason='boom')
    assert 'Externally instructed' not in detail
    assert detail.startswith('Reason: boom')


# ── Async delivery path ─────────────────────────────────────────────────────


def test_async_delivery_preserves_steering_notice_to_parent():
    log_path = r'N:\logs\child1.jsonl'
    pool = _SteeringPool({'child1': log_path})

    def child_tool():
        def on_run():
            _inject_and_drain(pool, 'child1', [
                ('async steer', 'user', SENDER_KIND_USER),
            ])
        return _run_child(pool, on_run=on_run)

    registry = AsyncToolRegistry(pool=pool)
    registry.register('parent1', child_tool, function_id='call_1')
    deadline = time.monotonic() + 5.0
    while registry.has_pending('parent1') and time.monotonic() < deadline:
        time.sleep(0.02)

    drained = pool.drain_queue('parent1')
    assert len(drained) == 1
    delivered = drained[0]
    # Child result already starts with [Agent ...] so async_tools delivers it raw
    # (not wrapped in [Background Tool Result]) — notice must be intact.
    assert delivered.startswith("[Agent 'child1' Completed")
    assert '<system-notification>' in delivered
    assert 'was externally instructed while running by: user.' in delivered
    assert log_path in delivered
    assert delivered.rstrip().endswith(f'Log: {log_path}')
