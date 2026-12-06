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
from tests._snapshot_fleet_double import (KV_TS, LoggerDouble, PoolDouble, make_instance,
                                          point_sessions_dir, register, seed_root_manifest,
                                          write_jsonl)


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
            function_call=FunctionCall(name='call_agent', arguments=f'{{"instance_name": "{child_name}"}}'),
            extra={'function_id': call_id},
        ),
    ]


def test_park_and_restore_preserves_call_agent_on_root_and_branches(tmp_path, monkeypatch):
    """Root/Branch keep their open call_agent across park; Leaf's tool call stays OPEN
    and is recorded on the snapshot as a QPL ledger op (BUG_0483 §9).

    The deepest in-flight leaf is not force-halted: its trailing tool call is left
    unanswered and captured in ``pending_op_ledger`` as an ``async_tool`` op carrying
    the re-dispatchable core plus the A6 consume-once flag, with ``park_state``
    ``reissue`` — the restore driver re-dispatches it instead of closing it with a
    killed-tool-result. INTENTIONAL contract change: this test previously asserted
    the leaf tool WAS closed at park -- the old buggy behavior this fix removes.
    """
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)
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

    # Pre-clear: park must NOT have closed call_agent on root or branch. The QPL capture
    # leaves the leaf's tool call open too (recorded on the snapshot's ledger for
    # re-drive), so no FUNCTION is appended to the leaf either.
    assert not any(getattr(m, 'role', None) == FUNCTION for m in root.conversation), (
        f'root call_agent was spuriously closed on park: {root.conversation}'
    )
    assert not any(getattr(m, 'role', None) == FUNCTION for m in branch.conversation), (
        f'branch call_agent was spuriously closed on park: {branch.conversation}'
    )
    assert not any(getattr(m, 'role', None) == FUNCTION for m in leaf.conversation), (
        f'leaf tool was spuriously closed on park (re-drive leaves it open): {leaf.conversation}'
    )
    leaf_snap = env.instances['leaf']
    assert leaf_snap.park_state == snapshot.ParkState.REISSUE.value, (
        f'leaf not marked reissue; park_state={leaf_snap.park_state}'
    )
    ops = leaf_snap.pending_op_ledger
    assert len(ops) == 1 and ops[0]['kind'] == 'async_tool', (
        f'leaf open tool call not recorded as async_tool ledger op; ledger={ops}'
    )
    assert ops[0]['name'] == 'shell_cmd' and ops[0]['function_id'] == 'call_leaf_tool', (
        f'ledger op does not carry the leaf tool call core; op={ops[0]}'
    )
    assert ops[0]['resolved_on_restore'] is False, (
        f'fresh ledger op must be unconsumed (A6); op={ops[0]}'
    )

    snapshot.activate_stack(pool, env, gate_checked=True, normalize_states=True)

    assert not any(getattr(m, 'role', None) == FUNCTION for m in pool.instances['root'].conversation)
    assert not any(getattr(m, 'role', None) == FUNCTION for m in pool.instances['branch'].conversation)


def test_resume_restored_chain_kicks_leaf_and_delivers_bottom_up(monkeypatch, tmp_path):
    """park_resume.resume_parked_chain kicks the REISSUE leaf, then delivers its real
    answer BOTTOM-UP (BUG_0483 §9).

    The driver iterates the envelope's REISSUE members deepest-first and re-dispatches
    their open ops; the leaf kick bypasses run_child_core, so after the leaf's
    continuation lands, its REAL answer is delivered into branch's open call_agent and
    branch is driven; branch's continuation answer is then delivered into root's open
    call_agent and root is driven. Exactly one delivered FUNCTION result per ancestor,
    carrying the real answer under the open call's function_id — no synthetic/killed
    placeholders, no duplicates.
    """
    from agent_cascade import park_resume

    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)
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

    # The leaf was cut mid-turn at the barrier: the ONE durable "was live at the barrier"
    # trace (BUG_0483 §10) makes its snapshot REISSUE with an empty ledger.
    leaf._park_state_before = AgentState.RUNNING

    def _capture(inst):
        return snapshot._capture_instance(
            inst, now_wall=1000.0, now_mono=500.0,
            log_ref={'path': 'x.jsonl', 'message_count': 0},
            kv_block=None, display_name=inst.instance_name,
            birth_stamp=KV_TS, pop_approvals=False)

    envelope = snapshot.SnapshotEnvelope(
        snapshot_id='s1', stack_id='st1', created_at=1000.0, trigger='swap',
        instances={n: _capture(i)
                   for n, i in (('root', root), ('branch', branch), ('leaf', leaf))},
        pool_state=snapshot.PoolStateSnapshot(),
    )

    calls = []

    def _fake_exec(p, name, prompt, ui_cfg=None):
        calls.append((name, prompt))
        inst = p.get_instance(name)
        inst.conversation.append(Message(role=ASSISTANT, content=f'answer from {name}'))
        return iter(())

    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn', _fake_exec)

    park_resume.resume_parked_chain(pool, envelope)

    # Bottom-up kick order: leaf first, then its parent, then the root. No synthetic prompt.
    assert calls == [('leaf', None), ('branch', None), ('root', None)], \
        f'expected bottom-up kick leaf->branch->root; got {calls}'

    # The leaf's continuation landed (its own turn completed).
    leaf_fn_assistant = [m for m in leaf.conversation
                         if getattr(m, 'role', None) == ASSISTANT]
    assert any(getattr(m, 'content', '') == 'answer from leaf' for m in leaf_fn_assistant)

    # Exactly one REAL delivered result per ancestor, under its open call's function_id.
    for name, fid, answer in (('branch', 'cid_branch', 'answer from leaf'),
                              ('root', 'cid_root', 'answer from branch')):
        conv = pool.instances[name].conversation
        hits = [m for m in conv if getattr(m, 'role', None) == FUNCTION]
        assert len(hits) == 1, f'{name} expected exactly one delivered result; conv={conv}'
        assert getattr(hits[0], 'name', None) == 'call_agent', f'{name} wrong result name'
        extra = getattr(hits[0], 'extra', None) or {}
        assert extra.get('function_id') == fid, f'{name} wrong function_id; extra={extra}'
        assert getattr(hits[0], 'content', None) == answer, \
            f'{name} delivered {getattr(hits[0], 'content', None)!r}, expected {answer!r}'

    # Consume-once (BUG_0483 §9): the members' park_state flipped to idle_parked on the
    # envelope during the drive, so a second pass over the same envelope is a no-op.
    park_resume.resume_parked_chain(pool, envelope)
    assert calls == [('leaf', None), ('branch', None), ('root', None)], \
        f'second driver pass must be a no-op; got {calls}'


def test_swap_stack_normalizes_running_instances_to_idle(tmp_path, monkeypatch):
    """swap_stack restores a mid-turn parked stack as IDLE rather than wedged RUNNING."""
    pool = PoolDouble(log_dir=tmp_path)
    pool.get_instance = lambda n: pool.instances.get(n)
    a = make_instance('sess_a', agent_class='orchestrator', depth=0, cfg=None)
    a.state = AgentState.RUNNING
    register(pool, a)
    write_jsonl(tmp_path / 'a.jsonl', 'sess_a', 2)
    pool.instance_loggers['sess_a'] = LoggerDouble(str(tmp_path / 'a.jsonl'))
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='a', instance_name='sess_a',
                       active_log_path=str(tmp_path / 'a.jsonl'))
    snapshot.register_active_stack('sess_a')

    # Park sess_a while RUNNING, activate sess_b, then swap back to sess_a.
    env_a = snapshot.park_active_stack(pool, trigger='swap')
    assert env_a is not None

    b = make_instance('sess_b', agent_class='orchestrator', depth=0, cfg=None)
    b.state = AgentState.IDLE
    register(pool, b)
    write_jsonl(tmp_path / 'b.jsonl', 'sess_b', 2)
    pool.instance_loggers['sess_b'] = LoggerDouble(str(tmp_path / 'b.jsonl'))
    seed_root_manifest(sessions_dir, session_id='b', instance_name='sess_b',
                       active_log_path=str(tmp_path / 'b.jsonl'))
    snapshot.register_active_stack('sess_b')

    snapshot.swap_stack(pool, 'sess_a')
    assert 'sess_a' in pool.instances
    # Freeze-the-stack: the force-halted mid-turn member lands SLEEPING (skipped by
    # normalization) and the swap-back driver re-drives it — it transitions to IDLE
    # before its kick, so once the driver settles it is IDLE, never wedged RUNNING.
    from agent_cascade import park_resume
    assert park_resume.wait_for_drivers(timeout=10.0)
    assert pool.instances['sess_a'].state == AgentState.IDLE


def test_kv_verify_arms_endpoint_only_block_and_turn_setup_restores_unlimited_slot(monkeypatch):
    """Leaf KV arms from an endpoint-only block and restores when needs_slot=False."""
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
    """_make_quick_on_start swaps UI to job session; _make_quick_on_complete resyncs the
    UI only — the resume driver belongs to run_job's finally-block (BUG_0483 §10)."""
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

    from agent_cascade import park_resume
    spawned = []
    monkeypatch.setattr(park_resume, 'spawn_resume_driver',
                        lambda *a, **k: spawned.append((a, k)))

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
    # BUG_0483 §10: the completion handler resyncs the UI only — it must NOT spawn a
    # resume driver; that is run_job's finally-block job (park_resume.spawn_resume_driver).
    assert spawned == [], f'on_complete must not spawn a resume driver; got {spawned}'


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


# ── BUG_0471 — park-side waiting-ancestor preservation (unit pins) ────────────────
# The run-side finalize keeps a barrier-interrupted ancestor SLEEPING (waiting) at RUN
# time; the park side keeps the swap-broken child's parent->child edge alive across park
# so Phase 5e does not collapse the ancestor to IDLE on restore. Both fire ONLY on the
# _park_state_before barrier stamp (ENABLE_STACK_SWAP-gated), so every non-swap run is
# byte-identical.
def test_blocking_edges_second_pass_for_swap_broken_child(monkeypatch):
    """An off-active_stack child stamped _park_state_before at the barrier (BUG_0483 §10)
    still emits a parent->child edge, so the parent is recognized as a blocked
    (skip_names) parent.

    Non-vacuity: WITHOUT the stamp the same off-stack child emits NO edge (the stamp is
    the gate), and WITH the stamp but ENABLE_STACK_SWAP off the second pass is also inert
    (the gate is ENABLE_STACK_SWAP, aligned with the run-side finalize). Acceptance: swap
    ON / suspend OFF — the documented-legal combo where the run-side finalize preserves
    the ancestor SLEEPING — STILL emits the edge.
    """
    from agent_cascade.snapshot import _blocking_edges

    parent = make_instance('bug471_parent', agent_class='orchestrator', depth=0, cfg=None)
    child = make_instance('bug471_child', parent='bug471_parent', depth=1, cfg=None)
    child.state = AgentState.IDLE  # cleanly swap-broken: off-stack, not in-flight
    child._park_state_before = AgentState.RUNNING  # the barrier stamp (BUG_0483 §10)
    instances = {'bug471_parent': parent, 'bug471_child': child}
    active_stack = [('bug471_parent', 0)]  # child popped off the stack before capture

    edges = _blocking_edges(instances, active_stack)  # ENABLE_STACK_SWAP on via autouse fixture
    assert {'parent': 'bug471_parent', 'child': 'bug471_child'} in edges, \
        f'swap-broken child edge not emitted; edges={edges}'
    # The edge's 'parent' key is exactly what feeds park blocked_parents / restore
    # Phase 5e skip_names; re-deriving a set off this just-asserted edge would be vacuous.

    # Acceptance (BUG_0471 POLISH #5): swap ON / suspend OFF is the documented-legal combo
    # where the run-side finalize preserves the ancestor SLEEPING. The edge MUST still be
    # emitted (gate = ENABLE_STACK_SWAP, NOT SUSPEND_NESTED_CHAIN_ON_PARK) — else the
    # preserved-SLEEPING ancestor is dropped park-side and re-strands.
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', False)
    assert {'parent': 'bug471_parent', 'child': 'bug471_child'} in _blocking_edges(instances, active_stack), \
        'edge dropped with SUSPEND_NESTED_CHAIN_ON_PARK off (would re-strand a swap-ON ancestor)'

    # Non-vacuity: same shape WITHOUT the barrier stamp -> no edge (stamp is the gate).
    child._park_state_before = None
    assert _blocking_edges(instances, active_stack) == [], \
        'edge emitted without the barrier stamp (not inert)'

    # Non-vacuity: the second pass is gated on ENABLE_STACK_SWAP.
    child._park_state_before = AgentState.RUNNING
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    assert _blocking_edges(instances, active_stack) == [], \
        'edge emitted with ENABLE_STACK_SWAP off (not inert)'

    # On-stack child is handled by the first pass and must NOT be duplicated by the second.
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    active_stack_on = [('bug471_parent', 0), ('bug471_child', 1)]
    on_edges = _blocking_edges(instances, active_stack_on)
    assert on_edges.count({'parent': 'bug471_parent', 'child': 'bug471_child'}) == 1, \
        f'on-stack edge duplicated by second pass; edges={on_edges}'


def test_force_halt_sweep_skips_sleeping_ancestor():
    """Fix A/B park-sweep unit: a preserved (SLEEPING) waiting ancestor is NOT in the
    force-halt sweep's in-flight set (which is RUNNING-only) — collapsing it would trash
    the open call_agent. Non-vacuity: a RUNNING instance IS swept.
    """
    from agent_cascade.snapshot import _inflight_turn_instances

    pool = PoolDouble()
    sleeping = make_instance('bug471_sleeping_anc', agent_class='orchestrator', depth=0, cfg=None)
    sleeping.state = AgentState.SLEEPING
    register(pool, sleeping)
    running = make_instance('bug471_running_turn', agent_class='coder', depth=1, cfg=None)
    running.state = AgentState.RUNNING
    register(pool, running)

    names = {i.instance_name for i in _inflight_turn_instances(pool)}
    assert 'bug471_sleeping_anc' not in names, \
        f'force-halt sweep must skip a SLEEPING ancestor; in-flight={names}'
    assert 'bug471_running_turn' in names, \
        f'sanity: a RUNNING turn must be swept; in-flight={names}'


def test_extract_instance_output_suppresses_warning_under_swap_marker():
    """extract_instance_output suppresses the 'terminated with a tool result' WARNING when
    the instance carries the barrier stamp (``_park_state_before``, BUG_0483 §10): a
    barrier-truncated tail is not a harvestable answer.

    Non-vacuity: without the stamp the WARNING still fires (pins non-swap behavior).
    """
    from agent_cascade.compression.helpers import extract_instance_output

    # Trailing message is an ANSWERED FUNCTION result with no assistant prose after it —
    # the exact tail shape that would otherwise emit the WARNING.
    conv = [
        {'role': USER, 'content': 'do the task'},
        {'role': ASSISTANT, 'content': ''},
        {'role': FUNCTION, 'name': 'run_command', 'content': 'tool result',
         'extra': {'function_id': 'call_leaf_tool', 'tool_success': True}},
    ]

    flagged = SimpleNamespace(_park_state_before=AgentState.RUNNING)
    out_flagged = extract_instance_output(conv, 'bug471_leaf', instance=flagged)
    assert 'terminated with a tool result' not in out_flagged, out_flagged
    assert out_flagged == '', f'expected neutral empty result under the stamp; got {out_flagged!r}'

    # Non-vacuity: a plain instance (no stamp) still gets the WARNING — non-swap unchanged.
    plain = SimpleNamespace()
    out_plain = extract_instance_output(conv, 'bug471_leaf', instance=plain)
    assert 'terminated with a tool result' in out_plain, \
        f'WARNING must still fire without the barrier stamp; got {out_plain!r}'


# ── BUG_0471 run-side pins ──────────────
# The e2e tests synthesize the barrier stamp / parent_state in fixtures, so removing the
# run-side raise / finalize logic would fail NONE of them. These two pins exercise the
# REAL run-side decision code (run_child_core's raise condition and run()'s clean-exit →
# _run_finalize) so each is genuinely covered.

def test_run_child_core_raises_on_truncation_marker_regardless_of_prose(monkeypatch):
    """run_child_core raises ChildAgentInterruptedBySwap when the child carries the
    barrier stamp (``_park_state_before``, set by the clean-wind-down park/swap gate per
    BUG_0483 §10) — REGARDLESS of progress prose. This pins run_child_core's RAISE
    CONDITION only — it synthesizes the stamp on a hand-built namespace, so it does NOT
    exercise where the stamp is SET.

    A child truncated at the barrier is NOT completed, so it must never be harvested as
    "Completed" with or without progress prose (a progress-prose child defeats any
    no-prose predicate).

    Non-vacuity:
      - Remove the stamp term (always harvest) → the stamped cases below would NOT raise →
        the pytest.raises assertions fail.
      - Stamp ABSENT (arm (d), by hand) → the same tail harvests instead of raising → the
        control assertion below fails. It is NOT coverage of the run-loop setter (that is
        the separate test_run_loop_swap_gate_stamps_park_state_before_marker, which drives
        the real run() gate and asserts the stamp lands on the instance).
    """
    from agent_cascade import child_runner as cr
    from agent_cascade.child_runner import ChildAgentInterruptedBySwap

    monkeypatch.setattr(cr, '_sum_subtree_tokens_and_cost', lambda pool, name: (0, 0))
    monkeypatch.setattr(cr, '_check_status', lambda pool, name: (False, False))

    def _tail_with_prose(final_prose):
        msgs = [
            Message(role=ASSISTANT, content='',
                    function_call=FunctionCall(name='shell_cmd', arguments='{"cmd": "ls"}'),
                    extra={'function_id': 'c1'}),
            Message(role=FUNCTION, name='shell_cmd', content='tool output',
                    extra={'function_id': 'c1', 'tool_success': True}),
        ]
        if final_prose:
            msgs.append(Message(role=ASSISTANT, content='here is the final answer'))
        return msgs

    class _Engine:
        def __init__(self, inst, conv):
            self.inst, self.conv = inst, conv
        def _create_and_run_agent(self, *a, **k):
            return self.inst, self.conv

    pool = SimpleNamespace()
    _run = lambda inst, conv: cr.run_child_core(
        _Engine(inst, conv), pool, 'coder', 'swap_child', {}, 'parent', 1, force_fresh=True)

    # (b) Barrier stamp + no-prose tail -> RAISES (not harvested).
    with pytest.raises(ChildAgentInterruptedBySwap):
        _run(SimpleNamespace(_park_state_before=AgentState.RUNNING), _tail_with_prose(False))

    # (c) REOPEN: barrier stamp + FINAL ASSISTANT PROSE present -> STILL RAISES. A gate-truncated
    #     child is never "completed", so progress prose must not defeat the refusal.
    with pytest.raises(ChildAgentInterruptedBySwap):
        _run(SimpleNamespace(_park_state_before=AgentState.RUNNING), _tail_with_prose(True))

    # (d) Non-vacuity: same tail WITHOUT the stamp harvests (no raise) — proving the
    #     raise keys on the stamp ALONE, not the tail shape.
    res_no_marker = _run(SimpleNamespace(), _tail_with_prose(False))
    assert isinstance(res_no_marker, str), \
        f'without the barrier stamp run_child_core must harvest, not raise; got {res_no_marker!r}'


def test_run_side_swap_interrupt_finalizes_waiting_ancestor_sleeping(monkeypatch):
    """Fix A red→green: driving the REAL run() clean-exit that raises
    ChildAgentInterruptedBySwap makes _run_finalize land the swap-interrupted ancestor
    SLEEPING (waiting), NOT IDLE. The e2e tests set parent_state directly, so only this
    exercises the run-side transition itself.

    Non-vacuity:
      - Remove Fix A (the handler marker-set OR the _run_finalize preserve OR) → preserve
        stays False → _finalize_state_transition targets IDLE → the SLEEPING assertion fails.
      - Control: a NON-swap-interrupted run (no marker) still lands IDLE, proving SLEEPING
        is the swap-marker-driven outcome, not a changed default (flag-off / non-swap safe).
    """
    from agent_cascade.engine.run_loop import RunLoopMixin
    from agent_cascade.child_runner import ChildAgentInterruptedBySwap

    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)

    class _Inst:
        def __init__(self):
            self.instance_name = 'bug471_run_side'
            self.agent_class = 'coder'
            self.state = AgentState.RUNNING
            self.conversation = []
            self._compression_lock = threading.Lock()
            self._state_lock = threading.Lock()
            self._continue_saved_msg = None
            self.sleeping_since = None
        def _transition(self, target):
            self.state = target

    class _Pool:
        stopped = False
        _run_generation = 0
        settings = SimpleNamespace(tail_sync_check_enabled=False)
        def has_pending(self, name): return False
        def has_messages(self, name): return False
        def _mark_activity(self, name): return None
        def get_logger(self, *a, **k):  # final-sync is best-effort (wrapped in try/except)
            raise RuntimeError('no logger in double')

    def _mk_run_loop():
        rl = object.__new__(RunLoopMixin)
        rl.pool = _Pool()
        rl._my_generation = 0  # == pool._run_generation → not superseded
        rl._telemetry = lambda: None  # telemetry lives on a sibling mixin; skip its pop
        rl._run_preflight = lambda inst: None
        rl._is_terminal_stop = lambda name: False
        rl._release_slot = lambda *a, **k: None
        return rl

    # (1) Fix A: the swap-interrupted run finalizes to SLEEPING, with the marker set.
    rl = _mk_run_loop()
    def _raise_swap(inst):
        raise ChildAgentInterruptedBySwap('bug471_run_side')
    rl._run_acquire_initial_slot = _raise_swap
    inst = _Inst()
    list(rl.run(inst))  # drives the real run() except-handler + finally → _run_finalize
    assert getattr(inst, '_preserve_waiting_ancestor', False) is True, \
        'Change-2 clean-exit handler did not flag the waiting ancestor (marker missing)'
    assert inst.state == AgentState.SLEEPING, \
        f'swap-interrupted ancestor must finalize SLEEPING (Fix A); got {inst.state}'

    # (2) Control (non-vacuity): a normal non-swap early return (no marker) lands IDLE.
    rl2 = _mk_run_loop()
    rl2._run_acquire_initial_slot = lambda inst: False  # early return; no swap-interrupt
    inst2 = _Inst()
    list(rl2.run(inst2))
    assert getattr(inst2, '_preserve_waiting_ancestor', False) is False, \
        'a non-swap run must not carry the waiting-ancestor marker'
    assert inst2.state == AgentState.IDLE, \
        f'non-swap run must finalize IDLE (default unchanged); got {inst2.state}'




def test_run_loop_swap_gate_stamps_park_state_before_marker(monkeypatch):
    """Barrier-stamp SETTER pin: drive the REAL run_loop.run() top-of-loop swap gate
    (run_loop.py:167-185) by setting pool._pending_swap_event, and assert the
    ``instance._park_state_before = instance.state`` stamp lands on the instance (the ONE
    durable "was live at the barrier" trace per BUG_0483 §10). This is the ONLY test that
    exercises the production stamp site; the run_child_core tests only synthesize the
    stamp on a hand-built namespace, so deleting the stamp broke nothing.

    The latch is the ONLY trigger here: the instance is registered in pool.instances, so
    _identity_lost is False and the stamp is set purely by the swap-pending gate.

    Non-vacuity (control): with ENABLE_STACK_SWAP OFF the gate (and its stamp) is skipped,
    so the stamp is NEVER set → the assertion below proves the stamp site is gated by
    ENABLE_STACK_SWAP. Moving the stamp outside the gate, or deleting it, flips exactly
    one of these two assertions.

    We only assert the stamp (set BEFORE the loop break); post-loop finalize on the
    double is out of scope and exercised by
    test_run_side_swap_interrupt_finalizes_waiting_ancestor_sleeping.
    """
    import contextlib
    from threading import Event
    from agent_cascade.engine.run_loop import RunLoopMixin

    name = 'bug471_swap_gate'

    class _Inst:
        def __init__(self):
            self.instance_name = name
            self.agent_class = 'coder'
            self.state = AgentState.RUNNING
            self.max_turns = 5
            self.conversation = []

    class _Pool:
        stopped = False
        _run_generation = 0
        def __init__(self, inst):
            self.instances = {inst.instance_name: inst}  # identity intact → latch-only trigger
            self._pending_swap_event = Event()
        def has_pending(self, nm): return False
        def has_messages(self, nm): return False
        def _mark_activity(self, nm): return None

    def _mk_run_loop(inst):
        rl = object.__new__(RunLoopMixin)
        rl.pool = _Pool(inst)
        rl._my_generation = 0
        rl._telemetry = lambda: None
        rl._run_preflight = lambda i: None
        rl._run_acquire_initial_slot = lambda i: True  # proceed INTO the loop to reach the gate
        rl._run_turn_setup = lambda i: ([{'role': 'user', 'content': 'go'}], [], None)
        rl._effort_max_turns = lambda mt, i: 5
        rl._effort_level = lambda i: 'high'
        rl._get_pool_setting = lambda key, default: default
        return rl

    # (1) swap ON + latch set → the real gate stamps the instance's pre-park state.
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    inst = _Inst()
    rl = _mk_run_loop(inst)
    rl.pool._pending_swap_event.set()
    with contextlib.suppress(Exception):
        # Post-break finalize touches unstubbed double internals; the stamp is already set
        # at the gate before the break, so only that is under test.
        list(rl.run(inst))
    assert getattr(inst, '_park_state_before', None) is AgentState.RUNNING, \
        'the run-loop swap gate did not stamp _park_state_before with the instance state'

    # (2) Control: swap OFF → gate (and stamp) skipped → stamp never set.
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    inst2 = _Inst()
    rl2 = _mk_run_loop(inst2)
    rl2.pool._pending_swap_event.set()  # even with the latch set, an off-swap run skips the gate
    with contextlib.suppress(Exception):
        list(rl2.run(inst2))
    assert getattr(inst2, '_park_state_before', None) is None, \
        'the barrier stamp is not ENABLE_STACK_SWAP-gated (set with swap off)'
