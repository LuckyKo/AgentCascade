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
    """Root/Branch keep their open call_agent across park; Leaf's tool call stays OPEN (suspended).

    Under ``SUSPEND_NESTED_CHAIN_ON_PARK`` (ON by default) the deepest in-flight leaf is
    SUSPENDED, not force-halted: its trailing tool call is left unanswered and recorded on the
    snapshot (``suspended`` + ``pending_tool_call``) for resumable re-drive instead of being
    closed with a killed-tool-result. INTENTIONAL contract change: this test previously asserted
    the leaf tool WAS closed at park -- the old buggy behavior this fix removes.
    """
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

    # Pre-clear: park must NOT have closed call_agent on root or branch. Under the flag-ON
    # suspend path the leaf's tool call ALSO stays open (recorded on the snapshot for
    # re-drive), so no FUNCTION is appended to the leaf either.
    assert not any(getattr(m, 'role', None) == FUNCTION for m in root.conversation), (
        f'root call_agent was spuriously closed on park: {root.conversation}'
    )
    assert not any(getattr(m, 'role', None) == FUNCTION for m in branch.conversation), (
        f'branch call_agent was spuriously closed on park: {branch.conversation}'
    )
    assert not any(getattr(m, 'role', None) == FUNCTION for m in leaf.conversation), (
        f'leaf tool was spuriously closed on park (suspend leaves it open): {leaf.conversation}'
    )
    leaf_snap = env.instances['leaf']
    assert leaf_snap.suspended is True, f'leaf not marked suspended; suspended={leaf_snap.suspended}'
    ptc = leaf_snap.pending_tool_call
    assert ptc is not None and ptc.get('function_id') == 'call_leaf_tool', (
        f'leaf pending tool call not recorded on snapshot; pending_tool_call={ptc}'
    )

    snapshot.activate_stack(pool, env, gate_checked=True, normalize_states=True)

    assert not any(getattr(m, 'role', None) == FUNCTION for m in pool.instances['root'].conversation)
    assert not any(getattr(m, 'role', None) == FUNCTION for m in pool.instances['branch'].conversation)


def test_resume_restored_chain_kicks_only_leaf(monkeypatch, tmp_path):
    """resume_restored_chain kicks ONLY the leaf; branch/root ancestors stay intact.

    The new contract: on restore we do NOT unwind the chain. We resume the leaf's own
    interrupted turn (no synthetic prompt) and leave every waiting ancestor EXACTLY as
    restored — still holding its open, unanswered ``call_agent``, with nothing injected
    into its conversation. The chain resolves naturally once the leaf's answer flows up;
    force-driving/closing the ancestors here is what used to trash them.
    """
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

    blocking = [
        {'parent': 'root', 'child': 'branch'},
        {'parent': 'branch', 'child': 'leaf'},
    ]
    job_driver.resume_restored_chain(pool, 'leaf', blocking)

    # Only the leaf was kicked (no synthetic prompt — prompt is None). No ancestor driven.
    assert calls == [('leaf', None)], f'expected exactly the leaf to be kicked; got {calls}'

    # The leaf's continuation landed (its own turn completed).
    leaf_fn_assistant = [m for m in leaf.conversation
                         if getattr(m, 'role', None) == ASSISTANT]
    assert any(getattr(m, 'content', '') == 'answer from leaf' for m in leaf_fn_assistant)

    # Non-vacuity for the old "trash" bug: NO FUNCTION (call_agent result) was injected
    # into branch or root, and their open call_agent is still the trailing assistant call.
    for name in ('branch', 'root'):
        conv = pool.instances[name].conversation
        assert not any(getattr(m, 'role', None) == FUNCTION for m in conv), (
            f'{name} got a spurious call_agent result injected on restore; conv={conv}'
        )
        last = conv[-1]
        assert getattr(last, 'role', None) == ASSISTANT, \
            f'{name} trailing message changed; conv={conv}'
        fc = getattr(last, 'function_call', None)
        assert fc is not None and getattr(fc, 'name', None) == 'call_agent', \
            f'{name} open call_agent was severed; last={last}'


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


def test_quick_job_uses_settings_agent_class(monkeypatch, tmp_path):
    """run_job forwards settings.QUICK_JOB_AGENT_CLASS when non-orchestrator."""
    from agent_cascade import settings
    monkeypatch.setattr(settings, 'QUICK_JOB_AGENT_CLASS', 'generalist')

    pool = PoolDouble(log_dir=tmp_path)
    pool.get_instance = lambda n: pool.instances.get(n)
    pool.stopped = False
    root = make_instance('root', agent_class='orchestrator', depth=0, cfg=None)
    root.state = AgentState.IDLE
    register(pool, root)
    write_jsonl(tmp_path / 'root.jsonl', 'root', 2)
    pool.instance_loggers['root'] = LoggerDouble(str(tmp_path / 'root.jsonl'))

    minted = []

    def _fake_create(pool, instance_name, system_message_content='', max_turns=None, agent_class='orchestrator'):
        minted.append(agent_class)
        inst = make_instance(instance_name, agent_class=agent_class, depth=0, cfg=None)
        inst.state = AgentState.IDLE
        inst.conversation = []
        pool.instances[instance_name] = inst
        logp = tmp_path / f'{instance_name}.jsonl'
        write_jsonl(logp, instance_name, 1)
        pool.instance_loggers[instance_name] = LoggerDouble(str(logp))
        return inst

    def _fake_exec(p, name, prompt, ui_cfg=None):
        p.get_instance(name).conversation.append(Message(role=ASSISTANT, content='ok'))
        return iter(())

    monkeypatch.setattr('agent_cascade.api_integration.create_main_agent_instance', _fake_create)
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn', _fake_exec)

    res = job_driver.run_job(pool, {'job_id': 'quick', 'prompt_template': '{text}'}, {'text': 'hi'})
    assert res['status'] == 'ok'
    assert minted == ['generalist']
