"""Regression tests for live session swap, /quick continuity, and leaf KV restore."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_cascade import job_driver, snapshot, state_ops
from agent_cascade.agent_instance import AgentState
from agent_cascade.engine.turn_setup import TurnSetupMixin
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, SYSTEM, USER, FunctionCall, Message
from agent_cascade.ws_handlers import MsgType, WsEnvelope, WsMessageHandler
from tests._snapshot_fleet_double import LoggerDouble, PoolDouble, make_instance, register, write_jsonl


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.SNAPSHOT_GRACE_SECONDS', 0)


def _open_call_agent_conv(inst_name: str, child_name: str, call_id: str):
    return [
        Message(role=SYSTEM, content=f'system for {inst_name}'),
        Message(role=USER, content='do work'),
        Message(
            role=ASSISTANT,
            content='',
            function_call=FunctionCall(name='call_agent', arguments=f'{{"instance": "{child_name}"}}'),
            extra={'function_id': call_id},
        ),
    ]


def test_park_and_restore_preserves_call_agent_on_root_and_branches(tmp_path):
    """Root and Branch keep their open call_agent calls across park/restore; only Leaf tool closes."""
    pool = PoolDouble(log_dir=tmp_path)
    pool.get_instance = lambda n: pool.instances.get(n)
    root = make_instance('root', agent_class='orchestrator', depth=0, cfg=None)
    branch = make_instance('branch', parent='root', depth=1, cfg=None)
    leaf = make_instance('leaf', parent='branch', depth=2, cfg=None)

    root.conversation = _open_call_agent_conv('root', 'branch', 'call_root_1')
    branch.conversation = _open_call_agent_conv('branch', 'leaf', 'call_branch_1')
    leaf.conversation = [
        Message(role=SYSTEM, content='sys leaf'),
        Message(role=USER, content='run tool'),
        Message(
            role=ASSISTANT,
            content='',
            function_call=FunctionCall(name='shell_cmd', arguments='{"cmd": "sleep 10"}'),
            extra={'function_id': 'call_leaf_tool'},
        ),
    ]
    for inst, fname in ((root, 'root.jsonl'), (branch, 'branch.jsonl'), (leaf, 'leaf.jsonl')):
        inst.state = AgentState.RUNNING
        register(pool, inst)
        write_jsonl(tmp_path / fname, inst.instance_name, 3)
        pool.instance_loggers[inst.instance_name] = LoggerDouble(str(tmp_path / fname))
    pool.children = {'root': ['branch'], 'branch': ['leaf']}

    env = snapshot.park_active_stack(pool, trigger='job')
    assert env is not None

    # Pre-clear: park must NOT have closed call_agent on root or branch,
    # while leaf's non-call_agent tool MUST have been closed.
    assert not any(getattr(m, 'role', None) == FUNCTION for m in root.conversation), (
        f'root call_agent was spuriously closed on park: {root.conversation}'
    )
    assert not any(getattr(m, 'role', None) == FUNCTION for m in branch.conversation), (
        f'branch call_agent was spuriously closed on park: {branch.conversation}'
    )
    leaf_fn = [m for m in leaf.conversation if getattr(m, 'role', None) == FUNCTION]
    assert len(leaf_fn) == 1
    assert leaf_fn[0].extra.get('function_id') == 'call_leaf_tool'

    snapshot.activate_stack(pool, env, gate_checked=True, normalize_states=True)

    assert not any(getattr(m, 'role', None) == FUNCTION for m in pool.instances['root'].conversation)
    assert not any(getattr(m, 'role', None) == FUNCTION for m in pool.instances['branch'].conversation)


def test_resume_restored_chain_unwinds_bottom_up_without_garbage(monkeypatch, tmp_path):
    """resume_restored_chain passes user_message_content=None and unwinds leaf -> branch -> root."""
    pool = PoolDouble(log_dir=tmp_path)
    pool.get_instance = lambda n: pool.instances.get(n)
    pool.stopped = False
    root = make_instance('root', agent_class='orchestrator', depth=0, cfg=None)
    branch = make_instance('branch', parent='root', depth=1, cfg=None)
    leaf = make_instance('leaf', parent='branch', depth=2, cfg=None)

    root.conversation = _open_call_agent_conv('root', 'branch', 'cid_root')
    branch.conversation = _open_call_agent_conv('branch', 'leaf', 'cid_branch')
    leaf.conversation = [
        Message(role=SYSTEM, content='sys'),
        Message(role=USER, content='leaf task'),
    ]
    for inst in (root, branch, leaf):
        inst.state = AgentState.IDLE
        register(pool, inst)
    pool.children = {'root': ['branch'], 'branch': ['leaf']}

    calls = []

    def _fake_exec(p, name, prompt, ui_cfg=None):
        calls.append((name, prompt))
        inst = p.get_instance(name)
        inst.conversation.append(Message(role=ASSISTANT, content=f'answer from {name}'))
        return iter(())

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn', _fake_exec)
    monkeypatch.setattr(state_ops, 'save_instance_state', lambda inst: True)

    blocking = [
        {'parent': 'root', 'child': 'branch'},
        {'parent': 'branch', 'child': 'leaf'},
    ]
    job_driver.resume_restored_chain(pool, 'leaf', blocking)

    assert calls == [('leaf', None), ('branch', None), ('root', None)]
    # No synthetic quick-job prompt was injected anywhere.
    for name in ('leaf', 'branch', 'root'):
        assert not any(
            'quick job' in str(getattr(m, 'content', ''))
            for m in pool.instances[name].conversation
        )
    # Branch received leaf's answer; root received branch's answer.
    branch_fn = [m for m in branch.conversation if getattr(m, 'role', None) == FUNCTION]
    assert branch_fn[-1].content == 'answer from leaf'
    assert branch_fn[-1].extra['function_id'] == 'cid_branch'
    root_fn = [m for m in root.conversation if getattr(m, 'role', None) == FUNCTION]
    assert root_fn[-1].content == 'answer from branch'
    assert root_fn[-1].extra['function_id'] == 'cid_root'


def test_swap_stack_normalizes_running_instances_to_idle(tmp_path):
    """swap_stack restores a mid-turn parked stack as IDLE rather than wedged RUNNING."""
    pool = PoolDouble(log_dir=tmp_path)
    pool.get_instance = lambda n: pool.instances.get(n)
    a = make_instance('sess_a', agent_class='orchestrator', depth=0, cfg=None)
    a.state = AgentState.RUNNING
    register(pool, a)
    write_jsonl(tmp_path / 'a.jsonl', 'sess_a', 2)
    pool.instance_loggers['sess_a'] = LoggerDouble(str(tmp_path / 'a.jsonl'))
    snapshot.register_active_stack(pool, 'sess_a')

    # Park sess_a while RUNNING, activate sess_b, then swap back to sess_a.
    env_a = snapshot.park_active_stack(pool, trigger='swap')
    assert env_a is not None

    b = make_instance('sess_b', agent_class='orchestrator', depth=0, cfg=None)
    b.state = AgentState.IDLE
    register(pool, b)
    write_jsonl(tmp_path / 'b.jsonl', 'sess_b', 2)
    pool.instance_loggers['sess_b'] = LoggerDouble(str(tmp_path / 'b.jsonl'))
    snapshot.register_active_stack(pool, 'sess_b')

    snapshot.swap_stack(pool, 'sess_a')
    assert 'sess_a' in pool.instances
    assert pool.instances['sess_a'].state == AgentState.IDLE


def test_kv_verify_allows_missing_digest_and_turn_setup_restores_unlimited_slot(monkeypatch):
    """Leaf KV arms without session_digest_endpoint and restores when needs_slot=False."""
    cfg = {'api_base': 'http://127.0.0.1:8080/v1', 'model': 'm1', 'state_save_enabled': True}
    monkeypatch.setattr(
        state_ops, 'resolve_held_endpoint',
        lambda p, i: {'api_base': cfg['api_base'], 'model': cfg['model']},
    )
    inst = make_instance('leaf', cfg=None)
    inst._state_label = None
    inst._compression_lock = threading.Lock()
    kv_block = {
        'capable': True,
        'saved': True,
        'label': state_ops.kv_save_label(inst),
        'session_digest': None,
        'session_digest_endpoint': None,
        'endpoint_cfg': {'api_base': cfg['api_base'], 'model': cfg['model']},
    }
    assert state_ops.verify_and_restore_instance_kv(None, inst, kv_block) is True
    assert inst._state_label == state_ops.kv_save_label(inst)

    # Now verify TurnSetup._setup_turn restores instead of clearing _state_label
    # when _slot_release is None because needs_slot=False (unlimited concurrency).
    restored = []
    router = SimpleNamespace(
        get_effective_slot_info=lambda cls, instance_name=None: {
            'needs_slot': False,
            'api_base': cfg['api_base'],
        },
    )
    pool = SimpleNamespace(api_router=router)
    inst._slot_release = None
    inst.conversation = [Message(role=SYSTEM, content='sys'), Message(role=USER, content='hi')]

    ts = TurnSetupMixin()
    ts.pool = pool
    ts._restore_held_slot_state = lambda i, n, label=None: restored.append((n, label))
    ts._clear_orphaned_state_label = lambda i, n: restored.append(('CLEARED', n))
    ts._restore_turn_state(inst, 'leaf')
    assert restored == [('leaf', None)]


def test_quick_on_start_and_on_complete_swap_ui_and_launch_resume(monkeypatch):
    """_make_quick_on_start swaps UI to job session; _make_quick_on_complete launches resume."""
    broadcasts = []
    scheduled = []

    async def _broadcast(payload):
        broadcasts.append(payload)

    session = {'session_name': 'root', 'generating': False, 'generation_id': 1, 'stop_requested': False}
    pool = SimpleNamespace(instances={'root': object(), 'leaf': object()}, stopped=False)
    handler = WsMessageHandler(
        session=session,
        agent_pool=pool,
        agents=[],
        send_queue=object(),
        broadcast_fn=_broadcast,
        build_state_fn=lambda generating=None: {'session_name': session['session_name'], 'generating': bool(generating)},
        start_gen_fn=lambda *a: None,
        session_lock=threading.Lock(),
        app=None,
    )

    import agent_cascade.ws_handlers as ws_mod

    def _capture_rcts(coro, loop):
        scheduled.append(coro)
        return MagicMock()

    monkeypatch.setattr(ws_mod.asyncio, 'run_coroutine_threadsafe', _capture_rcts)

    async def _fake_broadcast(responses=None, generating=None, ws_type=MsgType.STATE):
        broadcasts.append({'type': ws_type, 'session_name': session['session_name'], 'generating': generating})

    async def _fake_req_state(data):
        broadcasts.append({'type': 'refresh', 'instance': data.get(WsEnvelope.INSTANCE)})

    handler._broadcast = _fake_broadcast
    handler.handle_request_state = _fake_req_state

    resumed = []
    handler._start_resumed_chain_thread = lambda leaf, bc, lp: resumed.append((leaf, bc))

    on_start = handler._make_quick_on_start(loop=object())
    on_start('job-quick_123')
    assert len(scheduled) == 1
    asyncio.run(scheduled.pop(0))
    assert session['session_name'] == 'job-quick_123'
    assert session['generating'] is True
    assert broadcasts[-1] == {'type': MsgType.STATE, 'session_name': 'job-quick_123', 'generating': True}

    on_complete = handler._make_quick_on_complete(loop=object())
    on_complete({
        'status': 'ok',
        'output': '42',
        'main_stack_root': 'root',
        'will_resume': True,
        'resume_leaf': 'leaf',
        'blocking_calls': [{'parent': 'root', 'child': 'leaf'}],
    })
    assert len(scheduled) == 1
    asyncio.run(scheduled.pop(0))
    assert session['session_name'] == 'root'
    assert session['generating'] is True
    assert resumed == [('leaf', [{'parent': 'root', 'child': 'leaf'}])]
