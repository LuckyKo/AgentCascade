"""E2E: double-nested in-flight turn -> /quick job -> park/swap-back restores main usable.

This pins the one thing the unit tests in ``tests/test_job_driver.py`` cannot:
those mock the snapshot seams, so they prove the call ORDER of ``run_job`` but not
that a *real* park of a mid-turn fleet + a real restore hands the parked main back
in a usable state. Here the whole swap runs for real:

    run_job
      -> snapshot.park_active_stack        (real: force-halts the RUNNING main/child/
                                            grandchild chain, discards each turn,
                                            captures the fleet, clears the pool)
      -> create_main_agent_instance        (mocked mint -- no engine/LLM)
      -> execute_agent_turn                (mocked run -- no LLM)
      -> snapshot.park_active_stack        (real: parks the finished job stack)
      -> snapshot.activate_stack(main_env) (real: rehydrates main's fleet)

The pool is the same realistic ``PoolDouble`` the S3/S4 snapshot suites use, so
capture/restore (log re-attach, integrity gate, graph re-seed) run their real code
rather than a hand-rolled stub. Only the two LLM-bearing seams are patched.

Key assertions are non-vacuous side effects, not a return value a degraded path
would also produce:
  * main is back in ``pool.instances`` (it was cleared by the park, re-seeded by the
    restore -- a restore that never ran would leave it absent);
  * main is NOT in ``pool._halted_instances`` (BUG_0377: the park force-halt is
    transient and MUST be excluded from the captured snapshot, or the restored main
    is re-halted and rejects every future turn);
  * the force-halted turn rehydrated with its history intact (conversation non-empty),
    and the pool is not stopped, so a fresh message to main would be accepted.

Run serially (single process; mirrors the swap suites):
    python -m pytest tests/test_job_e2e_nested.py -q -o addopts=""
"""

import json
import threading
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock

from agent_cascade import job_driver
from agent_cascade.agent_instance import AgentState
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, FunctionCall, Message
from agent_cascade.ws_handlers import MsgType, WsEnvelope, WsMessageHandler
from tests._snapshot_fleet_double import (
    ROOT,
    LoggerDouble,
    PoolDouble,
    make_instance,
    register,
    write_jsonl,
)

MAIN = ROOT  # the double's canonical depth-0 root name
CHILD = 'coder_child'
GRANDCHILD = 'coder_grandchild'

# The builtin quick job as it ships after the default-orchestrator change: an EMPTY
# system prompt so the engine builds the default orchestrator prompt.
QUICK_JOB = {'job_id': 'quick', 'system_prompt': '', 'prompt_template': '{payload}',
             'max_turns': 8}

MSG_LINES = 4  # messages written to each fleet log; restore must rehydrate all of them


class _PoolDouble(PoolDouble):
    """``PoolDouble`` plus ``get_instance``, which ``run_job``'s harvest path reads.

    The shared double only models capture/restore; the driver also looks the finished
    job instance up by name to harvest its answer.
    """

    def get_instance(self, name):
        return self.instances.get(name)


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    """Enable stack swap and zero the grace window.

    Swap is gated OFF by default; the job driver's park/restore needs it on. Zeroing
    SNAPSHOT_GRACE_SECONDS makes park force-halt the in-flight turns immediately
    instead of waiting out the 10s window (twice — once for main, once for the job),
    which keeps the test fast and deterministic (mirrors the swap-suite grace tests).
    """
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.SNAPSHOT_GRACE_SECONDS', 0)


def _nested_fleet(tmp_path, state=AgentState.RUNNING):
    """main -> child -> grandchild, all in ``state`` (a live double-nested call chain).

    Logs are written before any capture so the restore-time integrity gate sees the
    same on-disk state the capture recorded. cfg=None keeps every instance non-streaming
    so no KV seam is needed (mirrors the swap suites' non-capable double).

    ``state`` defaults to RUNNING (the whole chain mid-turn / in-flight); the negative
    control passes IDLE to assert the resume gate suppresses a kick on a deliberately
    idle chain (BUG_0377 leaf-resume).
    """
    p = _PoolDouble(log_dir=tmp_path)
    main = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    child = make_instance(CHILD, parent=MAIN, depth=1, cfg=None)
    grandchild = make_instance(GRANDCHILD, parent=CHILD, depth=2, cfg=None)
    for inst in (main, child, grandchild):
        inst.state = state              # RUNNING = mid-turn (in-flight); IDLE for the control
        register(p, inst)               # into pool.instances + _execution.active_stack

    p.children = {MAIN: [CHILD], CHILD: [GRANDCHILD]}
    for name, fname in ((MAIN, 'main.jsonl'), (CHILD, 'child.jsonl'), (GRANDCHILD, 'gc.jsonl')):
        write_jsonl(tmp_path / fname, name, MSG_LINES)
    p.instance_loggers = {
        MAIN: LoggerDouble(str(tmp_path / 'main.jsonl')),
        CHILD: LoggerDouble(str(tmp_path / 'child.jsonl')),
        GRANDCHILD: LoggerDouble(str(tmp_path / 'gc.jsonl')),
    }
    # Force-halt drains in-flight tools via the real tracker seam; MagicMocks keep that
    # best-effort kill guarded without touching any real executor.
    p._async_shell_tracker = MagicMock()
    p._cli_agent_tracker = MagicMock()
    p._async_registry = MagicMock()
    p.stopped = False  # run_job reads/writes pool.stopped for the run window
    return p


def _stub_llm_seams(monkeypatch, pool, tmp_path, recorded):
    """Patch the two LLM-bearing seams ``run_job`` imports lazily.

    ``create_main_agent_instance`` mints a bare IDLE job instance directly into the
    (parked, empty) pool with a coherent log so the job's own park-capture in the
    finally is well-formed; ``execute_agent_turn`` lands an assistant answer and
    returns an exhausted generator (generator exhaustion == turn done).
    """
    import agent_cascade.api_integration as ai
    import agent_cascade.api_integration_pkg.runner as runner_mod

    def create(pool, instance_name, system_message_content='',
               conversation=None, max_turns=None, **kwargs):
        recorded['system_prompts'].append(system_message_content)
        inst = make_instance(instance_name, agent_class='orchestrator', depth=0, cfg=None)
        inst.state = AgentState.IDLE
        logp = tmp_path / f'job-{instance_name}.jsonl'
        write_jsonl(logp, instance_name, 1)
        pool.instances[instance_name] = inst
        pool.instance_loggers[instance_name] = LoggerDouble(str(logp))
        return inst

    def execute(pool, name, prompt, ui_cfg):
        recorded['prompts'].append(prompt)
        # Record which instance a turn was kicked on. The job run lands here once with
        # the job persona name; the BUG_0377 leaf-resume kick lands a second time with
        # the leaf name. Asserting the leaf (not root/child) is what proves the fix.
        recorded.setdefault('kicked', []).append(name)
        pool.instances[name].conversation = [Message(role=ASSISTANT, content='job answer')]
        return iter([])

    monkeypatch.setattr(ai, 'create_main_agent_instance', create)
    monkeypatch.setattr(runner_mod, 'execute_agent_turn', execute)


def test_run_job_swaps_back_double_nested_main_usable(monkeypatch, tmp_path):
    pool = _nested_fleet(tmp_path)
    recorded = {'system_prompts': [], 'prompts': []}
    _stub_llm_seams(monkeypatch, pool, tmp_path, recorded)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')

    assert result['status'] == 'ok', result
    # Task-1 integration: the job minted with an empty system prompt (no bespoke
    # quick-answer prompt), i.e. it will build the default orchestrator prompt.
    assert recorded['system_prompts'] == ['']
    # The job's own prompt ('hello') runs first; the chain was captured RUNNING so the
    # BUG_0377 leaf-resume adds a second kick. Assert the job prompt led (not that it was
    # the only turn — an auto-resume now legitimately follows a mid-turn park).
    assert recorded['prompts'][0] == 'hello'
    assert len(recorded['prompts']) == 2, recorded['prompts']  # job run + leaf resume

    # The whole fleet was parked (cleared) then re-seeded by the real restore.
    for name in (MAIN, CHILD, GRANDCHILD):
        assert name in pool.instances, f'{name} not restored into pool.instances'

    # BUG_0377 regression guard: the park force-halted each in-flight turn, but that
    # halt is transient and MUST NOT propagate into the restored pool, or every
    # instance would be re-halted and reject all future work.
    for name in (MAIN, CHILD, GRANDCHILD):
        assert name not in pool._halted_instances, f'{name} wrongly restored as halted'
        assert name not in pool.terminated_instances

    # The force-halt killed the run threads, so restored instances must be IDLE
    # (not RUNNING) — the engine's IDLE->RUNNING entry guard requires IDLE to accept
    # the next turn. MAIN and CHILD were also re-blocked to RUNNING by Phase 5d
    # (children still on the active stack); run_job's normalize_states=True must win.
    for name in (MAIN, CHILD, GRANDCHILD):
        inst = pool.instances[name]
        assert inst.state == AgentState.IDLE, \
            f'{name} restored as {inst.state}, expected IDLE (no live thread)'

    main = pool.instances[MAIN]
    assert not main.is_terminated

    # History survived the park/restore round-trip (rehydrated from the log, not wiped).
    assert len(main.conversation) >= MSG_LINES, \
        f'history not rehydrated: {[getattr(m, 'role', None) for m in main.conversation]}'

    # Pool not stopped -> the restored main would accept a new message (is_stopped() False).
    assert pool.stopped is False


def test_builtin_quick_job_carries_empty_system_prompt():
    """The builtin quick job ships an empty system_prompt so run_job lets the engine
    build the default orchestrator prompt instead of a bespoke one. This pins only the
    data-side contract (the INPUT); the downstream consequence — the self-augmentation
    skill block actually landing on the system message — is asserted directly in
    tests/test_quick_job_skill_injection.py."""
    from agent_cascade.job_registry import build_builtin_quick_job

    assert build_builtin_quick_job()['system_prompt'] == ''


def test_run_job_on_complete_fires_after_real_restore_with_main_id(monkeypatch, tmp_path):
    """The WS completion callback fires after the REAL restore, with the main root id.

    This is the gap the mocked unit tests above cannot cover: they stub activate_stack, so
    they prove run_job's call order but not that the WebUI callback path — which re-syncs
    session_name and pushes the result — runs once the *real* park/restore has handed the
    parked fleet back. Here the whole swap runs for real; the callback snapshots pool
    membership AT FIRE TIME, so "ran after the restore" is observed, not assumed.
    """
    pool = _nested_fleet(tmp_path)
    recorded = {'system_prompts': [], 'prompts': []}
    _stub_llm_seams(monkeypatch, pool, tmp_path, recorded)

    seen = []

    def on_complete(result):
        # Snapshot the live pool at callback time: if run_job fired the callback before
        # activate_stack re-seeded the fleet, these would be absent/empty.
        seen.append({
            'status': result.get('status'),
            'main': result.get('main_stack_root'),
            'fleet_back': all(n in pool.instances for n in (MAIN, CHILD, GRANDCHILD)),
        })

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello', on_complete=on_complete)

    assert result['status'] == 'ok', result
    assert len(seen) == 1, f'on_complete fired {len(seen)} times, expected exactly once'
    assert seen[0]['status'] == 'ok'
    # run_job surfaced the restored main's root id (the double's canonical depth-0 root).
    assert seen[0]['main'] == MAIN
    # The callback ran only after the real restore re-seeded the whole parked fleet.
    assert seen[0]['fleet_back'] is True


# ──────────────────────────────────────────────────────────────────────────────
# True E2E: /quick WS on_complete over the REAL park/restore (RC2 routing fix)
# ──────────────────────────────────────────────────────────────────────────────
# The unit tests in tests/test_bug0437_ghost_messages.py prove the callback's
# re-sync logic in isolation: they hand-set pool.instances = {'root':…, 'child':…}
# and invoke the callback directly. What they cannot prove is the load-bearing
# premise the RC2 guard depends on — that a child genuinely SURVIVES a real
# park→restore round-trip and is live in the restored pool at on_complete time.
# These two tests drive the WHOLE ``run_job`` flow (real ``park_active_stack`` +
# real ``activate_stack``, only the LLM seams stubbed, exactly like the swap-back
# test above) and hand ``run_job`` the real ``_make_quick_on_complete`` callback,
# so the staleness guard is evaluated against the REAL restored ``pool.instances``.
# If the restore ever dropped the child, the positive test would fall back to the
# root and fail — that is what makes it non-vacuous where the unit test is not.
#
# The ``_push`` coroutine is driven manually (no event loop), mirroring
# ``_capture_scheduled_push`` in test_bug0437_ghost_messages.py: the only awaits
# are the test's in-process fake ``broadcast_fn`` and the stubbed
# ``handle_request_state``, both of which return immediately without yielding on a
# real Future, so a bare coroutine drive is correct and avoids the flaky
# Windows ProactorEventLoop self-pipe under concurrent-test load.
def _drive(coro):
    """Drive an await-only coroutine to completion (no event loop, no sockets).

    INVARIANT: the driven coroutine must await only in-process coroutines that return
    immediately without yielding a real Future. ``_push`` qualifies — its only awaits are
    the recording ``broadcast_fn`` and the stubbed ``handle_request_state``. This mirrors
    the ``_drive`` helper in tests/test_bug0437_ghost_messages.py, which chose a bare drive
    over ``asyncio.run`` to sidestep the Windows ProactorEventLoop self-pipe (WinError
    10055) that intermittently fails under concurrent-test load. If a real-Future ``await``
    is ever added to ``_push``, this raises (StopIteration never fires) and fails loudly.
    """
    while True:
        try:
            coro.send(None)
        except StopIteration:
            return


def _quick_handler_setup(monkeypatch, pool, session_name):
    """Build a WS handler whose real ``_make_quick_on_complete`` will drive ``run_job``.

    Returns ``(handler, scheduled, broadcasts, refreshes)``. ``scheduled`` captures
    every coroutine the callback hands to ``run_coroutine_threadsafe`` (patched to a
    recorder) so the caller can drive it after the real restore has already run.
    """
    import agent_cascade.ws_handlers as ws_handlers

    broadcasts = []
    refreshes = []
    scheduled = []

    async def _record(payload):
        broadcasts.append(payload)

    async def _fake_refresh(data):
        refreshes.append(data)

    handler = WsMessageHandler(
        session={'session_name': session_name},
        agent_pool=pool,                      # the REAL restored PoolDouble
        agents=[],
        send_queue=None,
        broadcast_fn=_record,
        build_state_fn=lambda *a, **k: {},
        start_gen_fn=None,
        session_lock=threading.Lock(),  # constructor-required only; _push writes session_name unlocked (prod invariant)
        app=None,
    )
    handler.handle_request_state = _fake_refresh
    monkeypatch.setattr(ws_handlers.asyncio, 'run_coroutine_threadsafe',
                        lambda coro, loop: scheduled.append(coro))
    return handler, scheduled, broadcasts, refreshes


def test_run_job_quick_on_complete_keeps_child_session_e2e(monkeypatch, tmp_path):
    """A child session being viewed survives the full park/swap-back on_complete path.

    Drives the whole ``run_job`` swap for real, then fires the real WS callback. The
    user was viewing CHILD, so after on_complete routing identity must stay CHILD —
    the stack ROOT is only a fallback, never a downgrade of a live session.

    E2E layer: exercises the real ``run_job`` park→restore flow with the real
    ``pool.instances``. The UNIT twin ``test_quick_on_complete_keeps_child_session_after_restore``
    (test_bug0437_ghost_messages.py) covers the same guard in isolation with a fake pool.
    """
    pool = _nested_fleet(tmp_path)
    recorded = {'system_prompts': [], 'prompts': []}
    _stub_llm_seams(monkeypatch, pool, tmp_path, recorded)
    handler, scheduled, broadcasts, refreshes = _quick_handler_setup(
        monkeypatch, pool, CHILD)

    result = job_driver.run_job(
        pool, dict(QUICK_JOB), 'hello',
        on_complete=handler._make_quick_on_complete(loop=object()))

    assert result['status'] == 'ok', result
    # run_job surfaced the depth-0 ROOT as a candidate fallback — and CHILD must win.
    assert result['main_stack_root'] == MAIN

    # Exactly one scheduled push, driven after the real restore re-seeded the fleet.
    assert len(scheduled) == 1, f'expected 1 scheduled push, got {scheduled}'
    _drive(scheduled[0])

    # RC2: the live child is NOT downgraded to the stack root. This is load-bearing —
    # the guard saw CHILD in the REAL restored pool.instances, not a hand-built dict.
    assert handler.session['session_name'] == CHILD
    ghost = [b for b in broadcasts if b.get(WsEnvelope.TYPE) == MsgType.GHOST_MESSAGE]
    assert len(ghost) == 1, f'expected exactly 1 ghost frame, got {broadcasts}'
    assert ghost[0][WsEnvelope.INSTANCE_NAME] == CHILD
    assert ghost[0][WsEnvelope.MESSAGE] == '✅ Quick job done: job answer'
    assert refreshes == [{WsEnvelope.INSTANCE: CHILD}]

    # Non-vacuity: the child really is live and usable after the real swap-back — this
    # is the premise the unit tests fake. All restored instances must be IDLE so the
    # entry guard accepts the next turn.
    for name in (MAIN, CHILD, GRANDCHILD):
        assert name in pool.instances, f'{name} not restored into pool.instances'
        assert name not in pool._halted_instances
        assert pool.instances[name].state == AgentState.IDLE
    child = pool.instances[CHILD]
    assert child.is_terminated is False


def test_run_job_quick_on_complete_falls_back_to_root_e2e(monkeypatch, tmp_path):
    """Negative twin: a vanished session_name still falls back to the restored ROOT.

    Same real park/restore, but the user's routing identity is NOT a live instance
    after the swap-back, so the guard must re-point to the stack root — proving the
    RC2 fix made the root a FALLBACK, not removed the fallback.

    E2E layer: companion to ``test_run_job_quick_on_complete_keeps_child_session_e2e``.
    UNIT twin: ``test_quick_on_complete_falls_back_to_root_when_session_gone``
    (test_bug0437_ghost_messages.py).
    """
    pool = _nested_fleet(tmp_path)
    recorded = {'system_prompts': [], 'prompts': []}
    _stub_llm_seams(monkeypatch, pool, tmp_path, recorded)
    handler, scheduled, broadcasts, refreshes = _quick_handler_setup(
        monkeypatch, pool, 'gone-instance')

    result = job_driver.run_job(
        pool, dict(QUICK_JOB), 'hello',
        on_complete=handler._make_quick_on_complete(loop=object()))

    assert result['status'] == 'ok', result
    assert result['main_stack_root'] == MAIN

    assert len(scheduled) == 1, f'expected 1 scheduled push, got {scheduled}'
    _drive(scheduled[0])

    # The current target is dead, so the guard re-points to the live root.
    assert handler.session['session_name'] == MAIN
    ghost = [b for b in broadcasts if b.get(WsEnvelope.TYPE) == MsgType.GHOST_MESSAGE]
    assert len(ghost) == 1, f'expected exactly 1 ghost frame, got {broadcasts}'
    assert ghost[0][WsEnvelope.INSTANCE_NAME] == MAIN
    assert refreshes == [{WsEnvelope.INSTANCE: MAIN}]


def test_run_job_resumes_nested_leaf_not_root(monkeypatch, tmp_path):
    """BUG_0377: after a /quick swap-back, the LEAF (deepest active instance) resumes, not the root.

    The restore (``activate_stack(normalize_states=True)``) force-normalizes the whole
    chain to IDLE but runs no turn — so the parked in-flight orchestrator chain sits idle
    and never picks its work back up. ``run_job``'s finally must kick exactly one headless
    turn on the DEEPEST non-terminated instance (GRANDCHILD), because that is where the
    in-flight ``call_agent`` chain is actually waiting; kicking the root would restart the
    whole chain from the top and re-entering an already-blocked parent is wrong.

    Non-vacuity: WITHOUT the fix the only ``execute_agent_turn`` call is the job run itself,
    so ``recorded['kicked']`` contains only the (dynamic) job persona name -- ``GRANDCHILD in
    kicked`` is False and this test fails. WITH the fix the leaf kick lands a second call.
    """
    pool = _nested_fleet(tmp_path)          # MAIN -> CHILD -> GRANDCHILD, all RUNNING (mid-turn)
    recorded = {'system_prompts': [], 'prompts': []}
    _stub_llm_seams(monkeypatch, pool, tmp_path, recorded)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')

    assert result['status'] == 'ok', result
    kicked = recorded.get('kicked', [])
    # The leaf (deepest instance) is kicked exactly once -- this is the resume.
    assert GRANDCHILD in kicked, f'leaf not resumed; kicked={kicked}'
    # Root and mid-chain must NOT be kicked: kicking the root would restart the chain and
    # kicking a still-blocked parent would re-enter a turn that is waiting on its child.
    assert MAIN not in kicked, f'root spuriously kicked; kicked={kicked}'
    assert CHILD not in kicked, f'mid-chain spuriously kicked; kicked={kicked}'


def test_run_job_idle_chain_not_kicked(monkeypatch, tmp_path):
    """Negative control for the resume gate: an already-IDLE chain must NOT be kicked.

    Same nested fleet, but every instance was captured IDLE (deliberately idle session, not a
    recoverable mid-turn interruption). The gate keys on "was any chain instance captured
    non-IDLE"; if none was, ``run_job`` must NOT inject a spurious turn. This is what stops
    REST / boot-reconcile / nested callers from over-resuming a session the user left idle.
    """
    pool = _nested_fleet(tmp_path, state=AgentState.IDLE)   # captured already idle
    recorded = {'system_prompts': [], 'prompts': []}
    _stub_llm_seams(monkeypatch, pool, tmp_path, recorded)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')

    assert result['status'] == 'ok', result
    kicked = recorded.get('kicked', [])
    # Only the job persona ran; no instance of the restored main chain was kicked.
    assert MAIN not in kicked, f'idle root spuriously kicked; kicked={kicked}'
    assert CHILD not in kicked, f'idle child spuriously kicked; kicked={kicked}'
    assert GRANDCHILD not in kicked, f'idle leaf spuriously kicked; kicked={kicked}'


LEAF = 'coder_leaf'
PENDING_TOOL = 'run_command'
PENDING_ARGS = '{"cmd": "echo hi"}'
PENDING_FID = 'call_leaf_tool'
OPEN_PARENT_FID = 'call_root_to_leaf'
REAL_TOOL_RESULT = 'REAL TOOL RESULT: hi'
REAL_LEAF_ANSWER = 'REAL LEAF ANSWER: the echo said hi'


def _open_call_jsonl(tmp_path, fname, meta_name, extra_lines):
    """Write a fleet log: metadata line + an OPEN assistant tool call (+ plain lines).

    ``write_jsonl`` only emits ``{role, content}`` so an assistant ``function_call``
    never round-trips through the restore path (Phase 5a rebuilds the conversation from
    the log via the real ``_build_restored_messages`` -> ``Message(**dict)``). This writes
    the full dict shape so the PARENT's open ``call_agent`` survives restore and the
    unwind in ``resume_restored_chain`` can close it with the leaf's real answer.
    """
    lines = [json.dumps({'metadata': {'instance_name': meta_name}})]
    lines.extend(json.dumps(d) for d in extra_lines)
    path = tmp_path / fname
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path


def _midtool_fleet(tmp_path):
    """MAIN -> LEAF, both mid-turn; the leaf is stopped WITH an open tool call.

    The leaf's live conversation ends on an unanswered ``function_call`` (this is what
    the park captures as ``pending_tool_call``). MAIN's log carries an OPEN
    ``call_agent`` so its restored conversation has the dangling call the unwind closes.
    """
    p = _PoolDouble(log_dir=tmp_path)
    main = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    leaf = make_instance(LEAF, parent=MAIN, depth=1, cfg=None)
    for inst in (main, leaf):
        inst.state = AgentState.RUNNING
        register(p, inst)
    p.children = {MAIN: [LEAF]}
    # Leaf mid-tool: the trailing assistant message has an open, unanswered tool call.
    leaf.conversation = [
        Message(role=ASSISTANT, content='',
                function_call=FunctionCall(name=PENDING_TOOL, arguments=PENDING_ARGS),
                extra={'function_id': PENDING_FID}),
    ]
    # MAIN's log round-trips an OPEN call_agent so restore rebuilds the dangling call.
    _open_call_jsonl(tmp_path, 'main.jsonl', MAIN, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': LEAF})},
         'extra': {'function_id': OPEN_PARENT_FID}},
    ])
    write_jsonl(tmp_path / 'leaf.jsonl', LEAF, 2)
    p.instance_loggers = {
        MAIN: LoggerDouble(str(tmp_path / 'main.jsonl')),
        LEAF: LoggerDouble(str(tmp_path / 'leaf.jsonl')),
    }
    p._async_shell_tracker = MagicMock()
    p._cli_agent_tracker = MagicMock()
    p._async_registry = MagicMock()
    p.stopped = False
    return p


def _stub_midtool_seams(monkeypatch, pool, tmp_path, recorded):
    """Job-instance mint + a turn that lands a real assistant answer on its target.

    The leaf turn appends ``REAL_LEAF_ANSWER`` (its continuation); ``_harvest_last_assistant``
    reads exactly that, and the unwind closes MAIN's open ``call_agent`` with it.
    """
    import agent_cascade.api_integration as ai
    import agent_cascade.api_integration_pkg.runner as runner_mod

    def create(pool, instance_name, system_message_content='',
               conversation=None, max_turns=None, **kwargs):
        inst = make_instance(instance_name, agent_class='orchestrator', depth=0, cfg=None)
        inst.state = AgentState.IDLE
        logp = tmp_path / f'job-{instance_name}.jsonl'
        write_jsonl(logp, instance_name, 1)
        pool.instances[instance_name] = inst
        pool.instance_loggers[instance_name] = LoggerDouble(str(logp))
        return inst

    def execute(pool, name, prompt, ui_cfg):
        recorded.setdefault('kicked', []).append(name)
        inst = pool.instances[name]
        answer = REAL_LEAF_ANSWER if name == LEAF else 'job answer'
        conv = getattr(inst, 'conversation', None)
        if conv is None:
            conv = []
            inst.conversation = conv
        conv.append(Message(role=ASSISTANT, content=answer))
        return iter([])

    monkeypatch.setattr(ai, 'create_main_agent_instance', create)
    monkeypatch.setattr(runner_mod, 'execute_agent_turn', execute)


def _install_recording_dispatcher(pool, calls):
    """Put a minimal ``tool_dispatcher`` on the pool so the re-dispatch seam is observable.

    ``_redispatch_pending_tool`` reaches ``pool._execution.tool_dispatcher.execute_tool``;
    the double's ``_execution`` has no such attribute, so without this the re-dispatch
    silently falls back (returns False). This records the exact call and returns a result
    that the production code then appends as the leaf's FUNCTION result.
    """
    def execute_tool(inst, tool_name, tool_args, llm_messages, *, function_id=None):
        calls.append({
            'instance_name': inst.instance_name, 'name': tool_name,
            'arguments': tool_args, 'function_id': function_id,
        })
        return REAL_TOOL_RESULT
    pool._execution.tool_dispatcher = SimpleNamespace(execute_tool=execute_tool)


def test_run_job_completes_midturn_leaf_tool_and_returns_real_parent_answer(monkeypatch, tmp_path):
    """BUG_0465 (ON): a parked mid-turn leaf's open tool call is RE-DISPATCHED on restore,
    its turn completes against the REAL result, and the parent's ``call_agent`` returns that
    real answer instead of a killed-close/interrupted summary.

    Fleet: MAIN -> LEAF, both mid-turn, leaf stopped WITH an open ``run_command`` call and
    MAIN's log carrying an open ``call_agent``. With ``SUSPEND_NESTED_CHAIN_ON_PARK`` ON the
    leaf is SUSPENDED (tool left open, recorded), so ``resume_restored_chain`` re-dispatches
    that one call and drives the leaf's continuation; the unwind then closes MAIN's
    ``call_agent`` with the leaf's real answer.

    Non-vacuity: without the fix the leaf is force-halted to IDLE (no ``pending_tool_call``),
    so the re-dispatch seam is NEVER called, and the leaf's conversation carries a
    killed-close. The first assertion below fails on the pre-fix path.
    """
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', True)
    pool = _midtool_fleet(tmp_path)
    recorded = {}
    _stub_midtool_seams(monkeypatch, pool, tmp_path, recorded)
    calls = []
    _install_recording_dispatcher(pool, calls)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')
    assert result['status'] == 'ok', result

    # (a) The leaf's open tool call was re-dispatched once, with its EXACT recorded args.
    assert calls == [
        {'instance_name': LEAF, 'name': PENDING_TOOL,
         'arguments': PENDING_ARGS, 'function_id': PENDING_FID},
    ], f're-dispatch seam not invoked with the leaf pending tool; calls={calls}'

    leaf_conv = pool.instances[LEAF].conversation
    leaf_texts = [m.get('content') if isinstance(m, dict) else m.content for m in leaf_conv]
    # (b) The leaf was suspended, not killed: no killed-tool-result close in its conversation.
    assert not any('Tool execution skipped' in (t or '') for t in leaf_texts), \
        f'leaf got a killed-tool-result close (old contract); texts={leaf_texts}'
    # The re-dispatched result IS present as a FUNCTION result (the turn completed against it).
    func_msgs = [m for m in leaf_conv
                 if (m.get('role') if isinstance(m, dict) else m.role) == FUNCTION]
    assert any((m.get('name') if isinstance(m, dict) else m.name) == PENDING_TOOL for m in func_msgs), \
        f're-dispatched tool result missing from leaf conversation; conv={leaf_conv}'
    # (c) The leaf ends on its real assistant answer.
    last_assistant = next(
        (m for m in reversed(leaf_conv)
         if (m.get('role') if isinstance(m, dict) else m.role) == ASSISTANT), None)
    assert last_assistant is not None
    assert (last_assistant.get('content') if isinstance(last_assistant, dict)
            else last_assistant.content) == REAL_LEAF_ANSWER

    # (d) The parent's call_agent FUNCTION result == that real answer (not a summary/kill).
    main_conv = pool.instances[MAIN].conversation
    parent_close = [m for m in main_conv
                    if (m.get('role') if isinstance(m, dict) else m.role) == FUNCTION
                    and (m.get('name') if isinstance(m, dict) else m.name) == 'call_agent']
    assert parent_close, f'MAIN call_agent never closed with the leaf answer; main_conv={main_conv}'
    closed = parent_close[-1]
    assert (closed.get('content') if isinstance(closed, dict) else closed.content) == REAL_LEAF_ANSWER


def test_run_job_kills_midturn_leaf_tool_when_suspend_disabled(monkeypatch, tmp_path):
    """BUG_0465 (OFF): documents today's defect -- the leaf's open tool call is DISCARDED.

    Same fleet, but ``SUSPEND_NESTED_CHAIN_ON_PARK`` OFF routes the leaf through the legacy
    force-halt: no ``pending_tool_call`` is recorded and the leaf is NOT re-driven from its
    interrupted point -- so the re-dispatch seam is NEVER invoked. This is the exact behavior
    the ON test above proves is wrong: the leaf's in-progress work is collapsed, and the real
    answer is never recovered by completing that call. (The double's ``execute_agent_turn``
    still lands an answer, so this variant asserts only the discriminator that genuinely
    differs today: the pending tool is not re-dispatched.)
    """
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', False)
    pool = _midtool_fleet(tmp_path)
    recorded = {}
    _stub_midtool_seams(monkeypatch, pool, tmp_path, recorded)
    calls = []
    _install_recording_dispatcher(pool, calls)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')
    assert result['status'] == 'ok', result
    # Legacy path: no re-dispatch of the leaf's pending tool (the tool call was discarded).
    assert calls == [], f'OFF path unexpectedly re-dispatched; calls={calls}'


# ──────────────────────────────────────────────────────────────────────────────
# 3-level chain: ROOT3 -> PARENT3 -> LEAF3 (pins the intermediate-parent unwind)
# ──────────────────────────────────────────────────────────────────────────────
ROOT3 = 'root_3'
PARENT3 = 'parent_3'
LEAF3 = 'leaf_3'
PARENT_FID3 = 'call_parent3_to_leaf3'   # PARENT3's open call_agent(LEAF3)
ROOT_FID3 = 'call_root3_to_parent3'      # ROOT3's open call_agent(PARENT3)
PARENT_ANSWER3 = 'PARENT ANSWER: leaf said the echo said hi'


def _midtool_fleet_3level(tmp_path, *, root_state=AgentState.RUNNING,
                          parent_state=AgentState.RUNNING):
    """ROOT3 -> PARENT3 -> LEAF3, all mid-turn; LEAF3 stopped WITH an open tool call.

    PARENT3's log carries an OPEN call_agent(LEAF3) and ROOT3's log carries an OPEN
    call_agent(PARENT3), so the restored conversations have the dangling calls the
    bottom-up unwind closes. This is the 3-deep shape the 2-level ``_midtool_fleet``
    cannot exercise: the INTERMEDIATE parent (PARENT3) must keep its open call_agent
    through the park/restore round-trip, or the leaf's completed turn has nowhere to
    return (the lower-branch-node gap).

    ``root_state`` / ``parent_state`` let the caller model the real nested-``call_agent``
    shape where the ancestors are BLOCKED (SLEEPING) on their children rather than
    RUNNING: a genuine nested chain has ROOT blocked on PARENT and PARENT blocked on
    LEAF, so only the leaf is RUNNING. The ``suspend_leaf`` in-flight-ancestor gate
    must cover that shape too.
    """
    p = _PoolDouble(log_dir=tmp_path)
    root = make_instance(ROOT3, agent_class='orchestrator', display='Root', depth=0, cfg=None)
    parent = make_instance(PARENT3, parent=ROOT3, depth=1, cfg=None)
    leaf = make_instance(LEAF3, parent=PARENT3, depth=2, cfg=None)
    for inst in (root, parent, leaf):
        inst.state = AgentState.RUNNING
        register(p, inst)
    root.state = root_state      # RUNNING (all-in-flight) or SLEEPING (blocked on child)
    parent.state = parent_state  # RUNNING (all-in-flight) or SLEEPING (blocked on child)
    p.children = {ROOT3: [PARENT3], PARENT3: [LEAF3]}
    # Leaf mid-tool: the trailing assistant message has an open, unanswered tool call.
    leaf.conversation = [
        Message(role=ASSISTANT, content='',
                function_call=FunctionCall(name=PENDING_TOOL, arguments=PENDING_ARGS),
                extra={'function_id': PENDING_FID}),
    ]
    # PARENT3's log round-trips an OPEN call_agent(LEAF3) so restore rebuilds the dangling call.
    _open_call_jsonl(tmp_path, 'parent3.jsonl', PARENT3, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': LEAF3})},
         'extra': {'function_id': PARENT_FID3}},
    ])
    # ROOT3's log round-trips an OPEN call_agent(PARENT3).
    _open_call_jsonl(tmp_path, 'root3.jsonl', ROOT3, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': PARENT3})},
         'extra': {'function_id': ROOT_FID3}},
    ])
    write_jsonl(tmp_path / 'leaf3.jsonl', LEAF3, 2)
    p.instance_loggers = {
        ROOT3: LoggerDouble(str(tmp_path / 'root3.jsonl')),
        PARENT3: LoggerDouble(str(tmp_path / 'parent3.jsonl')),
        LEAF3: LoggerDouble(str(tmp_path / 'leaf3.jsonl')),
    }
    p._async_shell_tracker = MagicMock()
    p._cli_agent_tracker = MagicMock()
    p._async_registry = MagicMock()
    p.stopped = False
    return p


def _stub_midtool_seams_3level(monkeypatch, pool, tmp_path, recorded):
    """Job-instance mint + a turn that lands the right answer per instance name.

    LEAF3 lands ``REAL_LEAF_ANSWER`` (its continuation); PARENT3 lands ``PARENT_ANSWER3``
    (its continuation, built on the leaf's answer); everything else lands 'job answer'.
    """
    import agent_cascade.api_integration as ai
    import agent_cascade.api_integration_pkg.runner as runner_mod

    def create(pool, instance_name, system_message_content='',
               conversation=None, max_turns=None, **kwargs):
        inst = make_instance(instance_name, agent_class='orchestrator', depth=0, cfg=None)
        inst.state = AgentState.IDLE
        logp = tmp_path / f'job-{instance_name}.jsonl'
        write_jsonl(logp, instance_name, 1)
        pool.instances[instance_name] = inst
        pool.instance_loggers[instance_name] = LoggerDouble(str(logp))
        return inst

    def execute(pool, name, prompt, ui_cfg):
        recorded.setdefault('kicked', []).append(name)
        inst = pool.instances[name]
        if name == LEAF3:
            answer = REAL_LEAF_ANSWER
        elif name == PARENT3:
            answer = PARENT_ANSWER3
        else:
            answer = 'job answer'
        conv = getattr(inst, 'conversation', None)
        if conv is None:
            conv = []
            inst.conversation = conv
        conv.append(Message(role=ASSISTANT, content=answer))
        return iter([])

    monkeypatch.setattr(ai, 'create_main_agent_instance', create)
    monkeypatch.setattr(runner_mod, 'execute_agent_turn', execute)


def test_run_job_completes_3level_leaf_and_unwinds_intermediate_parent(monkeypatch, tmp_path):
    """BUG_0465 (3-level): a parked mid-turn leaf in a 3-deep call_agent chain
    (ROOT3 -> PARENT3 -> LEAF3) is re-dispatched on restore, its REAL answer unwinds
    through the INTERMEDIATE parent's open call_agent (not a killed-close), and the
    parent's own answer then closes the root's call_agent.

    This pins the lower-branch-node gap the 2-level suite cannot: the intermediate
    PARENT3 must keep its open call_agent(LEAF3) through the park/restore round-trip
    so the leaf's completed turn has somewhere to return. Without the fix the
    intermediate parent is force-halted to IDLE with its call_agent replied, so the
    leaf's answer is lost (parent idle, no open call to close).

    Non-vacuity: the intermediate parent's call_agent FUNCTION result must equal the
    leaf's REAL answer (not a killed-close / interrupted summary), and the parent's
    own turn must be driven to produce its answer, which then closes the root's call.
    """
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', True)
    pool = _midtool_fleet_3level(tmp_path)
    recorded = {}
    _stub_midtool_seams_3level(monkeypatch, pool, tmp_path, recorded)
    calls = []
    _install_recording_dispatcher(pool, calls)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')
    assert result['status'] == 'ok', result

    # (a) The leaf's open tool call was re-dispatched once, with its EXACT recorded args.
    assert calls == [
        {'instance_name': LEAF3, 'name': PENDING_TOOL,
         'arguments': PENDING_ARGS, 'function_id': PENDING_FID},
    ], f're-dispatch seam not invoked with the leaf pending tool; calls={calls}'

    # (b) The INTERMEDIATE parent's call_agent was closed with the leaf's REAL answer.
    parent_conv = pool.instances[PARENT3].conversation
    parent_close = [m for m in parent_conv
                    if (m.get('role') if isinstance(m, dict) else m.role) == FUNCTION
                    and (m.get('name') if isinstance(m, dict) else m.name) == 'call_agent']
    assert parent_close, f'PARENT3 call_agent never closed with the leaf answer; conv={parent_conv}'
    closed = parent_close[-1]
    assert (closed.get('content') if isinstance(closed, dict) else closed.content) == REAL_LEAF_ANSWER, \
        f'PARENT3 call_agent closed with the wrong content; got={closed}'

    # (c) The intermediate parent's turn was driven and produced its OWN answer.
    assert PARENT3 in recorded.get('kicked', []), \
        f'PARENT3 not driven (leaf answer had nowhere to return); kicked={recorded.get('kicked')}'
    parent_last = next(
        (m for m in reversed(parent_conv)
         if (m.get('role') if isinstance(m, dict) else m.role) == ASSISTANT), None)
    assert parent_last is not None
    assert (parent_last.get('content') if isinstance(parent_last, dict) else parent_last.content) == PARENT_ANSWER3

    # (d) The root's call_agent was closed with the parent's answer.
    root_conv = pool.instances[ROOT3].conversation
    root_close = [m for m in root_conv
                  if (m.get('role') if isinstance(m, dict) else m.role) == FUNCTION
                  and (m.get('name') if isinstance(m, dict) else m.name) == 'call_agent']
    assert root_close, f'ROOT3 call_agent never closed with the parent answer; conv={root_conv}'
    closed_root = root_close[-1]
    assert (closed_root.get('content') if isinstance(closed_root, dict) else closed_root.content) == PARENT_ANSWER3


def test_run_job_suspends_leaf_with_sleeping_intermediate_parent(monkeypatch, tmp_path):
    """BUG_0465 (lower-branch-node gap): the REAL nested-``call_agent`` shape has BOTH
    ancestors BLOCKED (SLEEPING) — ROOT blocked on PARENT, PARENT blocked on LEAF — so
    only the leaf is RUNNING. The ``suspend_leaf`` gate keys on "the leaf has an
    in-flight (RUNNING) ancestor"; with every ancestor SLEEPING that check fails, the
    leaf is force-halted (its open tool call discarded), and on restore the leaf re-drives
    from a poisoned point while the idle parent's open call_agent has no real answer to
    receive ("the lower branch nodes get their call_agent replied; when the leaf ends it
    has nowhere to return because that parent agent is idle").

    Non-vacuity: with the pre-fix gate the re-dispatch seam is NEVER called (``calls == []``)
    and the leaf's conversation carries a killed-tool-result close; assertions (a) and (b)
    fail.
    """
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', True)
    pool = _midtool_fleet_3level(tmp_path, root_state=AgentState.SLEEPING,
                                 parent_state=AgentState.SLEEPING)
    recorded = {}
    _stub_midtool_seams_3level(monkeypatch, pool, tmp_path, recorded)
    calls = []
    _install_recording_dispatcher(pool, calls)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')
    assert result['status'] == 'ok', result

    # (a) The leaf's open tool call was re-dispatched once, with its EXACT recorded args —
    #     even though BOTH ancestors are SLEEPING, not RUNNING.
    assert calls == [
        {'instance_name': LEAF3, 'name': PENDING_TOOL,
         'arguments': PENDING_ARGS, 'function_id': PENDING_FID},
    ], f'leaf not suspended with a SLEEPING ancestor chain; calls={calls}'

    # (b) The leaf was suspended, not killed: no killed-tool-result close in its conversation.
    leaf_conv = pool.instances[LEAF3].conversation
    leaf_texts = [m.get('content') if isinstance(m, dict) else m.content for m in leaf_conv]
    assert not any('Tool execution skipped' in (t or '') for t in leaf_texts), \
        f'leaf got a killed-tool-result close (SLEEPING ancestors broke the suspend gate); texts={leaf_texts}'

    # (c) The intermediate parent's call_agent was closed with the leaf's REAL answer.
    parent_conv = pool.instances[PARENT3].conversation
    parent_close = [m for m in parent_conv
                    if (m.get('role') if isinstance(m, dict) else m.role) == FUNCTION
                    and (m.get('name') if isinstance(m, dict) else m.name) == 'call_agent']
    assert parent_close, f'PARENT3 call_agent never closed with the leaf answer; conv={parent_conv}'
    closed = parent_close[-1]
    assert (closed.get('content') if isinstance(closed, dict) else closed.content) == REAL_LEAF_ANSWER
