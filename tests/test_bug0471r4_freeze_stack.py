"""BUG_0471 4th reopen — FREEZE-the-stack catch-tests.

The answered-tail incident: a nested ``call_agent`` leaf parked mid-turn with an
ANSWERED tool tail (no final prose) recorded NOTHING resumable — ``pending_tool_call``
is only captured for a trailing OPEN call — so the restore collapsed the leaf, the
delivery bailed on the "no deliverable answer" shape, and the parent's open
``call_agent`` stranded. The freeze fix records the resume-needed shape for BOTH
sub-shapes (answered-tail and security-await) at park time and re-drives the chain
from the open-call graph at activation.

Harness honesty (per the catch-test skill): every marker is MINTED by the real park
primitives (``park_active_stack`` grace expiry -> ``_suspend_turn`` /
``_force_halt_turn``), never hand-set, and the assertions drive the real consumers
(capture, ``activate_stack``/restore, the resume driver, ``_deliver_leaf_answer_to_parent``).
Only the LLM-bearing seam (``execute_agent_turn``) is stubbed.

Capture-side fields are read via ``getattr(snap, ..., None)`` so this file stays
IMPORTABLE and RUNNABLE on the pre-fix tree (where the fields do not exist yet and
the assertions fail loudly instead of erroring at collection).

Run:  python -m pytest tests/test_bug0471r4_freeze_stack.py -n 0 -q
"""

import inspect
import json
import threading
import time
from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest

from agent_cascade import snapshot
from agent_cascade.agent_instance import AgentInstance, AgentState
from agent_cascade.compression.helpers import extract_instance_output
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, FunctionCall, Message
from agent_cascade.operation_manager import OperationManager

from tests._snapshot_fleet_double import (
    LoggerDouble,
    make_instance,
    point_sessions_dir,
    register,
    seed_root_manifest,
    write_jsonl,
)
from tests.test_job_e2e_nested import (
    KILLED_RESULT_MARK,
    LEAF,
    MAIN,
    OPEN_PARENT_FID,
    PENDING_ARGS,
    PENDING_FID,
    PENDING_TOOL,
    REAL_LEAF_ANSWER,
    REAL_TOOL_RESULT,
    _PoolDouble,
    _install_recording_dispatcher,
    _open_call_jsonl,
)


@pytest.fixture(autouse=True)
def _enable_freeze(monkeypatch):
    """Swap ON, zero grace, suspend ON, freeze flag ON.

    ``raising=False`` keeps this file runnable on the pre-fix tree, where
    ``PARK_EXACT_PRESERVATION`` does not exist yet (monkeypatch creates and then
    removes the attribute around each test).
    """
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.SNAPSHOT_GRACE_SECONDS', 0)
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', True,
                        raising=False)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True,
                        raising=False)


# ── T1: answered-tail freeze + re-drive (the 4th-reopen incident) ─────────────
def test_answered_tail_leaf_freezes_and_redrives_to_real_parent_answer(tmp_path, monkeypatch):
    """A REAL RUNNING leaf holding an ANSWERED tool result is frozen by the REAL
    park (grace expiry) and the freeze is DURABLE:

    * the snapshot records ``resume_needed=True`` / ``mid_turn_boundary=
      'awaiting_llm'`` / the PRE-PARK state (RUNNING — not the primitive's IDLE
      landing), and the child is never closed with a killed-result;
    * ``activate_stack`` re-drives the leaf to a real answer and delivers it into
      the parent's OPEN ``call_agent`` (exactly one FUNCTION result, the real
      answer), then drives the parent.

    Non-vacuity: ``extract_instance_output`` returns the rejected WARNING shape
    BEFORE the re-drive and the real answer AFTER it — the same conversation
    crosses the park/restore boundary, so the transition is the fix, not the
    harness. The blocked parent must NOT become a resume member (its kick comes
    from the delivery cascade, never the driver member loop).
    """
    pool = _answered_tail_fleet(tmp_path, monkeypatch)
    kicked = []
    _stub_kick_seam(monkeypatch, pool, kicked)

    # Non-vacuity precondition: the answered-tail leaf has NO deliverable answer
    # before any re-drive (the WARNING fallback shape delivery rejects).
    leaf = pool.get_instance(LEAF)
    before = extract_instance_output(list(leaf.conversation), LEAF, pool=pool, instance=leaf)
    assert not before or not before.strip() or before.startswith('WARNING:'), (
        f'precondition: answered-tail leaf must yield no deliverable answer; got {before!r}')

    # REAL park, grace expiry: the in-flight nested chain freezes mid-turn.
    env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
    assert env is not None, 'park is a no-op with ENABLE_STACK_SWAP off'

    snap = env.instances[LEAF]
    assert getattr(snap, 'resume_needed', None) is True, (
        'the frozen answered-tail leaf was not recorded as resume-needed')
    assert getattr(snap, 'mid_turn_boundary', None) == 'awaiting_llm', (
        'an answered-tail freeze must record the awaiting_llm boundary')
    assert snap.state['state'] == 'RUNNING', (
        'the snapshot must record the PRE-PARK state, not the IDLE landing')
    assert snap.suspended is True, 'the leaf sub-shape is the park suspend'
    main_snap = env.instances[MAIN]
    assert getattr(main_snap, 'resume_needed', None) is not True, (
        'a blocked parent (open call_agent only) must NOT be a resume member')

    # Restore + re-drive. The kwarg is signature-checked so this file stays
    # runnable on the pre-fix tree (where activate_stack has no resume hook).
    _activate_with_resume(pool, env)
    _settle_drivers()

    # The child was never closed with a killed-result ...
    leaf_r = pool.get_instance(LEAF)
    main_r = pool.get_instance(MAIN)
    leaf_texts = [_content(m) for m in leaf_r.conversation]
    assert not any(KILLED_RESULT_MARK in (t or '') for t in leaf_texts), (
        'the frozen child was closed with a killed-result (poison)')
    # ... and was re-driven to a REAL answer ...
    after = extract_instance_output(list(leaf_r.conversation), LEAF,
                                    pool=pool, instance=leaf_r)
    assert after == REAL_LEAF_ANSWER, (
        f'after the re-drive the leaf must yield its real answer; got {after!r}')
    # ... delivered into the parent's OPEN call_agent, exactly once, on the real fid.
    delivered = [m for m in main_r.conversation
                 if _role(m) == FUNCTION and _name(m) == 'call_agent']
    assert len(delivered) == 1, f'expected exactly one call_agent result; got {len(delivered)}'
    assert _content(delivered[0]) == REAL_LEAF_ANSWER
    assert (delivered[0].get('extra') or {}).get('function_id') == OPEN_PARENT_FID
    # Kick order: the leaf re-drives first; the parent's continuation follows.
    assert LEAF in kicked and MAIN in kicked and kicked.index(LEAF) < kicked.index(MAIN), (
        f'unexpected kick order: {kicked}')
    assert main_r.state == AgentState.RUNNING


# ── helpers ───────────────────────────────────────────────────────────────────
def _role(m):
    return m.get('role') if isinstance(m, dict) else m.role


def _name(m):
    return m.get('name') if isinstance(m, dict) else m.name


def _content(m):
    return m.get('content') if isinstance(m, dict) else m.content


def _answered_tail_conv():
    """The incident shape: a tool call whose result is ANSWERED and NOTHING after
    it — no final prose. ``extract_instance_output`` falls back to its WARNING:
    text here, which is what made the pre-fix re-drive undeliverable."""
    return [
        Message(role=ASSISTANT, content='',
                function_call=FunctionCall(name='shell_cmd', arguments='{"cmd": "ls"}'),
                extra={'function_id': 'c1'}),
        Message(role=FUNCTION, name='shell_cmd', content='tool output',
                extra={'function_id': 'c1', 'tool_success': True}),
    ]


def _answered_tail_log_lines():
    """The same answered tail as full log dicts, so it survives the restore
    round-trip (write_jsonl only emits role/content)."""
    return [
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{"cmd": "ls"}'},
         'extra': {'function_id': 'c1'}},
        {'role': 'function', 'name': 'shell_cmd', 'content': 'tool output',
         'extra': {'function_id': 'c1', 'tool_success': True}},
    ]


def _answered_tail_fleet(tmp_path, monkeypatch):
    """MAIN (RUNNING, open ``call_agent`` in its log) -> LEAF (RUNNING, answered
    tool tail in both live conversation and log). Both are on the active stack, so
    the REAL park sweep sees an in-flight nested chain: the leaf is the suspend
    candidate and the parent is a blocked parent kept off the force-halt sweep."""
    pool = _PoolDouble(log_dir=tmp_path)
    main = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    leaf = make_instance(LEAF, parent=MAIN, depth=1, cfg=None)
    main.state = AgentState.RUNNING
    leaf.state = AgentState.RUNNING
    leaf.conversation = _answered_tail_conv()
    leaf._compression_lock = threading.RLock()
    register(pool, main)   # seeds the active stack: [(MAIN, 0), (LEAF, 1)]
    register(pool, leaf)
    pool._halted_instances = set()
    pool._compression_halted = set()
    pool.stopped = False
    pool.terminated_instances = set()
    pool.children = {MAIN: [LEAF]}
    pool._async_shell_tracker = MagicMock()
    pool._cli_agent_tracker = MagicMock()
    pool._async_registry = MagicMock()
    _open_call_jsonl(tmp_path, 'main.jsonl', MAIN, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': LEAF})},
         'extra': {'function_id': OPEN_PARENT_FID}},
    ])
    _open_call_jsonl(tmp_path, 'leaf.jsonl', LEAF, _answered_tail_log_lines())
    pool.instance_loggers = {
        MAIN: LoggerDouble(str(tmp_path / 'main.jsonl')),
        LEAF: LoggerDouble(str(tmp_path / 'leaf.jsonl')),
    }
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='maine', instance_name=MAIN,
                       active_log_path=tmp_path / 'main.jsonl')
    return pool


def _stub_kick_seam(monkeypatch, pool, kicked, answers=None):
    """Stub ONLY the LLM-bearing seam (``execute_agent_turn``): record the kick,
    set the instance RUNNING, append the real answer (the leaf's is the incident
    deliverable; ``answers`` overrides the per-instance deliverable for the
    multi-level chain tests). Everything else — park, capture, restore, delivery,
    driver — is REAL."""
    import agent_cascade.api_integration_pkg.runner as runner_mod

    def _execute(pool_arg, instance_name, prompt, ui_cfg=None, **kwargs):
        kicked.append(instance_name)
        inst = pool_arg.get_instance(instance_name)
        if inst is not None:
            inst.state = AgentState.RUNNING
            if answers is not None:
                answer = answers.get(instance_name, 'job answer')
            else:
                answer = REAL_LEAF_ANSWER if instance_name == LEAF else 'job answer'
            inst.conversation.append(Message(role=ASSISTANT, content=answer))
        return iter([])

    monkeypatch.setattr(runner_mod, 'execute_agent_turn', _execute)


def _activate_with_resume(pool, envelope):
    """activate_stack with the resume hook when the tree has it (post-fix), else
    plain activation — keeps this file runnable on the pre-fix tree."""
    kw = {}
    if 'resume_on_activate' in inspect.signature(snapshot.activate_stack).parameters:
        kw['resume_on_activate'] = True
    snapshot.activate_stack(pool, envelope, gate_checked=True, normalize_states=True, **kw)


def _settle_drivers(timeout=10.0):
    """Join any in-flight freeze driver threads; a no-op on the pre-fix tree
    (the driver module does not exist there — the re-drive assertions fail
    loudly instead of this helper erroring)."""
    try:
        from agent_cascade import park_resume
    except ImportError:
        return
    park_resume.wait_for_drivers(timeout=timeout)


# ── T2–T7 shapes, constants, helpers ──────────────────────────────────────────
MID = 'coder_mid'
SEC_FID = 's1'
MID_EDGE_FID = 'call_main_to_mid'
LEAF_EDGE_FID = 'call_mid_to_leaf'
MID_ANSWER = 'MID ANSWER: leaf delivered'
T5B_TARGET = 'freeze_target'


def _extra(m):
    """The ``extra`` dict of a conversation message (dict- or object-shaped)."""
    if isinstance(m, dict):
        return m.get('extra') or {}
    return getattr(m, 'extra', None) or {}


def _call_agent_results(inst):
    """FUNCTION ``call_agent`` result messages on an instance's conversation."""
    return [m for m in inst.conversation
            if _role(m) == FUNCTION and _name(m) == 'call_agent']


def _fid_results(inst, function_id):
    """FUNCTION results on an instance's conversation carrying ``function_id``."""
    return [m for m in inst.conversation
            if _role(m) == FUNCTION and _extra(m).get('function_id') == function_id]


def _open_tail_conv():
    """A child blocked in a tool call: the trailing call is OPEN (no result yet)
    — the shape a real security/approval gate blocks inside."""
    return [
        Message(role=ASSISTANT, content='',
                function_call=FunctionCall(name='shell_cmd', arguments='{"cmd": "risky"}'),
                extra={'function_id': SEC_FID}),
    ]


def _open_tail_log_lines():
    return [
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{"cmd": "risky"}'},
         'extra': {'function_id': SEC_FID}},
    ]


def _open_tail_fleet(tmp_path, monkeypatch):
    """MAIN -> LEAF fleet where LEAF's trailing tool call is OPEN (the
    security-await shape). The ``_pool_ref`` / ``operation_manager`` wiring is
    the test's (it owns the approval manager)."""
    pool = _PoolDouble(log_dir=tmp_path)
    main = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    leaf = make_instance(LEAF, parent=MAIN, depth=1, cfg=None)
    main.state = AgentState.RUNNING
    leaf.state = AgentState.RUNNING
    leaf.conversation = _open_tail_conv()
    leaf._compression_lock = threading.RLock()
    register(pool, main)
    register(pool, leaf)
    pool._halted_instances = set()
    pool._compression_halted = set()
    pool.stopped = False
    pool.terminated_instances = set()
    pool.children = {MAIN: [LEAF]}
    pool._async_shell_tracker = MagicMock()
    pool._cli_agent_tracker = MagicMock()
    pool._async_registry = MagicMock()
    _open_call_jsonl(tmp_path, 'main.jsonl', MAIN, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': LEAF})},
         'extra': {'function_id': OPEN_PARENT_FID}},
    ])
    _open_call_jsonl(tmp_path, 'leaf.jsonl', LEAF, _open_tail_log_lines())
    pool.instance_loggers = {
        MAIN: LoggerDouble(str(tmp_path / 'main.jsonl')),
        LEAF: LoggerDouble(str(tmp_path / 'leaf.jsonl')),
    }
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='maine', instance_name=MAIN,
                       active_log_path=tmp_path / 'main.jsonl')
    return pool


def _three_level_fleet(tmp_path, monkeypatch):
    """MAIN -> MID -> LEAF: each parent holds an OPEN ``call_agent`` on its child
    (in its log), the leaf holds the answered tail (the incident shape at depth 2).
    All three are RUNNING and on the active stack, so the REAL park sweep sees an
    in-flight 3-level chain."""
    pool = _PoolDouble(log_dir=tmp_path)
    main = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    mid = make_instance(MID, agent_class='coder', parent=MAIN, depth=1, cfg=None)
    leaf = make_instance(LEAF, parent=MID, depth=2, cfg=None)
    for inst in (main, mid, leaf):
        inst.state = AgentState.RUNNING
    leaf.conversation = _answered_tail_conv()
    leaf._compression_lock = threading.RLock()
    register(pool, main)
    register(pool, mid)
    register(pool, leaf)
    pool._halted_instances = set()
    pool._compression_halted = set()
    pool.stopped = False
    pool.terminated_instances = set()
    pool.children = {MAIN: [MID], MID: [LEAF]}
    pool._async_shell_tracker = MagicMock()
    pool._cli_agent_tracker = MagicMock()
    pool._async_registry = MagicMock()
    _open_call_jsonl(tmp_path, 'main.jsonl', MAIN, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': MID})},
         'extra': {'function_id': MID_EDGE_FID}},
    ])
    _open_call_jsonl(tmp_path, 'mid.jsonl', MID, [
        {'role': 'user', 'content': 'sub-task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': LEAF})},
         'extra': {'function_id': LEAF_EDGE_FID}},
    ])
    _open_call_jsonl(tmp_path, 'leaf.jsonl', LEAF, _answered_tail_log_lines())
    pool.instance_loggers = {
        MAIN: LoggerDouble(str(tmp_path / 'main.jsonl')),
        MID: LoggerDouble(str(tmp_path / 'mid.jsonl')),
        LEAF: LoggerDouble(str(tmp_path / 'leaf.jsonl')),
    }
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='maine', instance_name=MAIN,
                       active_log_path=tmp_path / 'main.jsonl')
    return pool


def _start_approval_waiter(mgr, leaf_name, verdicts, land_in=None):
    """Drive the REAL blocking approval API on a real thread; return the thread.

    ``land_in`` (a pool double) receives the verdict as a FUNCTION tool result on
    the CURRENT (post-restore) instance's conversation — the shape a real
    security-gated tool frame records when its approval resolves.
    """
    def _waiter():
        ok, reason = mgr.request_user_approval(
            leaf_name, 'shell_cmd', {'cmd': 'risky'}, description='freeze-stack test approval')
        verdicts.append((ok, reason))
        if land_in is not None:
            inst = land_in.get_instance(leaf_name)
            if inst is not None and getattr(inst, 'conversation', None) is not None:
                with getattr(inst, '_compression_lock', nullcontext()):
                    inst.conversation.append(Message(
                        role=FUNCTION, name='shell_cmd',
                        content=REAL_TOOL_RESULT if ok else 'REJECTED by verdict',
                        extra={'function_id': SEC_FID, 'tool_success': bool(ok)}))

    thread = threading.Thread(target=_waiter, daemon=True)
    thread.start()
    return thread


def _wait_for_pending_rid(mgr, timeout=5.0):
    """Poll the REAL pending-approval registry until the waiter registered."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        pendings = mgr.list_pending_approvals()
        if pendings:
            return pendings[0]['request_id']
        time.sleep(0.02)
    return None


def _saver(inst, kv_cfg):
    """KV saver double — a coherent save-capable kv_block (target-stack shape)."""
    return {'capable': True, 'saved': True, 'reason': None,
            'label': inst.instance_name, 'endpoint_cfg': dict(kv_cfg or {})}


# ── T2: security-await freeze ─────────────────────────────────────────────────
def test_security_await_leaf_freezes_with_rid_and_approval_survives(tmp_path, monkeypatch):
    """A child blocked in a REAL security approval is frozen by the REAL park with
    ``mid_turn_boundary='security_await'`` and its pending request id captured
    durably; the approval is NOT silently rejected by the park, and the member
    lands SLEEPING (not IDLE-collapsed) on restore.

    Honest boundary: the real approval stack IS driven (``request_user_approval``
    blocks a real thread; the rid is minted by the production API and captured
    through the production ``_find_pending_security_rid`` chain via
    ``pool.operation_manager``). What is NOT driven is a live tool frame blocked
    inside ``request_user_approval`` — the security gate lives inside the tool
    implementation, so the test's blocked waiter thread stands in for the child's
    blocked frame. The freeze fields are minted by the REAL capture path, never
    hand-set.
    """
    pool = _open_tail_fleet(tmp_path, monkeypatch)
    mgr = OperationManager(base_dir=str(tmp_path / 'ops'), agent_pool=None)
    old_timeout = mgr.approval_timeout_seconds
    mgr.approval_timeout_seconds = 10  # safety backstop; the test releases the waiter
    verdicts = []
    waiter = _start_approval_waiter(mgr, LEAF, verdicts)
    rid = _wait_for_pending_rid(mgr)
    assert rid, 'the real approval API did not register a pending approval'
    # Wire the production capture chain: instance -> pool -> operation_manager.
    pool.get_instance(LEAF)._pool_ref = pool
    pool.operation_manager = mgr

    try:
        env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
        assert env is not None
        snap = env.instances[LEAF]
        assert getattr(snap, 'resume_needed', None) is True, (
            'a security-blocked child must be recorded as resume-needed')
        assert getattr(snap, 'mid_turn_boundary', None) == 'security_await', (
            'a child blocked in an approval must record the security_await boundary')
        assert getattr(snap, 'pending_security_request_id', None) == rid, (
            'the pending approval rid must be captured durably')
        opens = getattr(snap, 'open_tool_calls', None) or []
        assert [c['function_id'] for c in opens] == [SEC_FID], (
            f'the blocked open call must be recorded; got {opens}')
        assert snap.state['state'] == 'RUNNING', (
            'the snapshot must record the PRE-PARK state, not the IDLE landing')
        assert snap.suspended is True

        # The park did NOT silently reject the approval.
        assert verdicts == [], 'the park must not consume/reject the pending approval'
        assert any(e['request_id'] == rid for e in mgr.list_pending_approvals()), (
            'the approval must still be pending after the park')

        # Restore WITHOUT the resume hook: the member lands SLEEPING, not
        # IDLE-collapsed, and its blocked call is never closed with a killed-result.
        kicked = []
        _stub_kick_seam(monkeypatch, pool, kicked)
        snapshot.activate_stack(pool, env, gate_checked=True, normalize_states=True)
        leaf_r = pool.get_instance(LEAF)
        assert leaf_r.state == AgentState.SLEEPING, (
            'a freeze member must land SLEEPING, not be IDLE-collapsed')
        assert getattr(leaf_r, '_park_resume_needed', None) is True
        texts = [_content(m) or '' for m in leaf_r.conversation]
        assert not any(KILLED_RESULT_MARK in t for t in texts), (
            'the security-blocked child was closed with a killed-result (poison)')
        assert kicked == [], 'no re-drive was requested (activation without the resume hook)'
    finally:
        mgr.user_reject(rid)          # release the waiter through the verdict path
        waiter.join(timeout=10.0)
        mgr.approval_timeout_seconds = old_timeout
    assert len(verdicts) == 1 and verdicts[0][0] is False, (
        f'the released waiter must report exactly one rejection verdict; got {verdicts}')


# ── T3: verdict-arrives-after-restore, consumed exactly once ─────────────────
def test_security_verdict_after_restore_is_consumed_exactly_once(tmp_path, monkeypatch):
    """The approval resolves AFTER the restore: the verdict lands on the restored
    conversation as its tool result, and the freeze re-drive must consume it
    EXACTLY ONCE per rid — the recorded open call is deduped against the already
    answered ``function_id`` (the durable verdict gate), the tool is never
    re-dispatched, no orphan duplicate result appears, and a second verdict for
    the same rid is refused by the approval store itself.

    Same honest boundary as T2 for the blocked frame. The fake here is ONLY the
    tool dispatcher seam (the real one would execute the shell command), and it
    is installed BEFORE any re-drive with a non-vacuity control: an UNANSWERED
    call through the same seam dispatches exactly once — proving the fake is
    reachable with the real call shape, so the dedup skip below cannot pass for
    the wrong reason (a missing dispatcher would bail out before the scan).
    """
    pool = _open_tail_fleet(tmp_path, monkeypatch)
    mgr = OperationManager(base_dir=str(tmp_path / 'ops'), agent_pool=None)
    old_timeout = mgr.approval_timeout_seconds
    mgr.approval_timeout_seconds = 10
    verdicts = []
    waiter = _start_approval_waiter(mgr, LEAF, verdicts, land_in=pool)
    rid = _wait_for_pending_rid(mgr)
    assert rid
    pool.get_instance(LEAF)._pool_ref = pool
    pool.operation_manager = mgr

    try:
        env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
        snap = env.instances[LEAF]
        assert getattr(snap, 'mid_turn_boundary', None) == 'security_await'
        assert getattr(snap, 'pending_security_request_id', None) == rid

        kicked = []
        _stub_kick_seam(monkeypatch, pool, kicked)
        # Restore WITHOUT the resume hook: the verdict arrives after restore.
        snapshot.activate_stack(pool, env, gate_checked=True, normalize_states=True)
        leaf_r = pool.get_instance(LEAF)

        # Non-vacuity: before the verdict the restored leaf does NOT carry the real
        # answer — its harvest is the open-call placeholder (the trailing call is
        # still OPEN; the verdict has not landed yet).
        before = extract_instance_output(list(leaf_r.conversation), LEAF,
                                         pool=pool, instance=leaf_r)
        assert before != REAL_LEAF_ANSWER, (
            'precondition: the restored leaf must not already carry the real answer; '
            f'got {before!r}')

        # The dispatcher fake + a control call through the SAME seam: an
        # unanswered call must dispatch exactly once (the fake is reachable).
        dispatches = []

        class _FakeDispatcher:
            def execute_tool(self, inst, name, arguments, conv, function_id=None):
                dispatches.append((name, function_id))
                return REAL_TOOL_RESULT

        pool._execution.tool_dispatcher = _FakeDispatcher()
        from agent_cascade.job_driver import _redispatch_pending_tool
        control = {'name': 'shell_cmd', 'function_id': 'control_fid', 'arguments': '{}'}
        assert _redispatch_pending_tool(pool, leaf_r, control) is True
        assert dispatches == [('shell_cmd', 'control_fid')]
        dispatches.clear()

        # The verdict resolves through the REAL approval API, exactly once.
        assert mgr.user_approve(rid).startswith('Approved')
        assert mgr.user_approve(rid).startswith('ERROR'), (
            'a second verdict for the same rid must be refused (no orphan re-approve)')
        waiter.join(timeout=10.0)
        assert len(verdicts) == 1 and verdicts[0][0] is True
        assert not mgr.list_pending_approvals()
        assert len(_fid_results(leaf_r, SEC_FID)) == 1, (
            'the verdict must land exactly once on the restored conversation')

        # The re-drive: the recorded open call dedups against the answered fid —
        # the tool is NEVER re-dispatched and no orphan duplicate appears.
        from agent_cascade import park_resume
        park_resume.spawn_resume_driver(pool, env)
        assert park_resume.wait_for_drivers(timeout=10.0)
        assert dispatches == [], (
            f'the answered call must be deduped, not re-dispatched; got {dispatches}')
        assert len(_fid_results(leaf_r, SEC_FID)) == 1, 'no orphan duplicate verdict result'

        # The member still completes: kicked, answered, and its real answer is
        # delivered into the parent's OPEN call_agent exactly once.
        assert LEAF in kicked
        after = extract_instance_output(list(leaf_r.conversation), LEAF,
                                        pool=pool, instance=leaf_r)
        assert after == REAL_LEAF_ANSWER
        main_r = pool.get_instance(MAIN)
        delivered = _call_agent_results(main_r)
        assert len(delivered) == 1, f'parent edge must land once; got {len(delivered)}'
        assert _content(delivered[0]) == REAL_LEAF_ANSWER
        assert _extra(delivered[0]).get('function_id') == OPEN_PARENT_FID

        # Consume-once: a second driver pass must not re-drive the member.
        kicked_before = list(kicked)
        park_resume.resume_parked_chain(pool, env)
        assert kicked == kicked_before, 'a driven member must never be re-driven'
    finally:
        if rid and any(e['request_id'] == rid for e in mgr.list_pending_approvals()):
            mgr.user_reject(rid)
        waiter.join(timeout=10.0)
        mgr.approval_timeout_seconds = old_timeout


# ── T4: 3-level chain, bottom-up, each edge lands exactly once ───────────────
def test_three_level_chain_redrives_bottom_up_each_edge_lands_once(tmp_path, monkeypatch):
    """A 3-level parked chain (MAIN -> MID -> LEAF, each parent holding an OPEN
    ``call_agent`` on its child) re-drives BOTTOM-UP: the leaf's member re-drive
    kicks first, its real answer is delivered into MID's open call, MID's
    continuation is kicked and ITS answer delivered into MAIN's open call — every
    open edge lands EXACTLY once, no level double-fires, and no killed-result
    poison appears anywhere in the chain."""
    pool = _three_level_fleet(tmp_path, monkeypatch)
    kicked = []
    _stub_kick_seam(monkeypatch, pool, kicked,
                    answers={LEAF: REAL_LEAF_ANSWER, MID: MID_ANSWER})

    # Non-vacuity: the answered-tail leaf has no deliverable answer pre-park.
    leaf = pool.get_instance(LEAF)
    before = extract_instance_output(list(leaf.conversation), LEAF, pool=pool, instance=leaf)
    assert not before or not before.strip() or before.startswith('WARNING:')

    env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
    snap = env.instances[LEAF]
    assert getattr(snap, 'resume_needed', None) is True
    assert getattr(snap, 'mid_turn_boundary', None) == 'awaiting_llm'
    mid_snap = env.instances[MID]
    assert getattr(mid_snap, 'resume_needed', None) is not True, (
        'the leaf\u0027s direct parent (blocked on its open call_agent) is not a '
        'resume member — its kick comes from the delivery cascade')

    _activate_with_resume(pool, env)
    _settle_drivers()

    leaf_r = pool.get_instance(LEAF)
    mid_r = pool.get_instance(MID)
    main_r = pool.get_instance(MAIN)
    for inst, label in ((leaf_r, 'leaf'), (mid_r, 'mid'), (main_r, 'main')):
        texts = [_content(m) or '' for m in inst.conversation]
        assert not any(KILLED_RESULT_MARK in t for t in texts), (
            f'{label}: the frozen chain was closed with a killed-result (poison)')

    # Bottom-up kick order: leaf member first, then mid (delivery), then main (cascade).
    assert LEAF in kicked and MID in kicked and MAIN in kicked
    assert kicked.index(LEAF) < kicked.index(MID) < kicked.index(MAIN), (
        f'unexpected bottom-up kick order: {kicked}')

    # Each OPEN call_agent landed exactly once, with the child's REAL answer.
    mid_delivered = _call_agent_results(mid_r)
    assert len(mid_delivered) == 1, f'MID edge must land once; got {len(mid_delivered)}'
    assert _content(mid_delivered[0]) == REAL_LEAF_ANSWER
    assert _extra(mid_delivered[0]).get('function_id') == LEAF_EDGE_FID
    main_delivered = _call_agent_results(main_r)
    assert len(main_delivered) == 1, f'MAIN edge must land once; got {len(main_delivered)}'
    assert _content(main_delivered[0]) == MID_ANSWER
    assert _extra(main_delivered[0]).get('function_id') == MID_EDGE_FID

    after = extract_instance_output(list(leaf_r.conversation), LEAF,
                                    pool=pool, instance=leaf_r)
    assert after == REAL_LEAF_ANSWER
    assert main_r.state == AgentState.RUNNING


# ── T5a: boot normalization keeps the frozen member ──────────────────────────
def test_boot_normalize_keeps_frozen_member_and_driver_redrives(tmp_path, monkeypatch):
    """Boot-style restore: the frozen member lands SLEEPING and the REAL
    ``normalize_boot_restore_states`` pass does NOT collapse it (it is in the
    pass's skip set, keyed on the durable captured field), while a plain restored
    instance IS still collapsed — the skip is selective, not blanket. The driver
    then re-drives the member: kicked, answered, delivered.

    Ordering note: the real boot path spawns the driver at activation; this test
    runs normalization first for determinism. Both orders are safe — the driver's
    wake moves the member to IDLE (normalization leaves IDLE alone) and the skip
    set protects the SLEEPING landing.
    """
    pool = _answered_tail_fleet(tmp_path, monkeypatch)
    kicked = []
    _stub_kick_seam(monkeypatch, pool, kicked)

    env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
    assert getattr(env.instances[LEAF], 'resume_needed', None) is True

    # Boot-style activation WITHOUT the resume hook, then the REAL boot pass.
    snapshot.activate_stack(pool, env, gate_checked=True, normalize_states=False)
    snapshot.normalize_boot_restore_states(pool)

    leaf_r = pool.get_instance(LEAF)
    main_r = pool.get_instance(MAIN)
    assert leaf_r.state == AgentState.SLEEPING, (
        'boot normalization collapsed the frozen member')
    assert main_r.state == AgentState.IDLE, (
        'boot normalization must still collapse a plain stale live-run state')

    before = extract_instance_output(list(leaf_r.conversation), LEAF,
                                     pool=pool, instance=leaf_r)
    assert not before or not before.strip() or before.startswith('WARNING:')

    from agent_cascade import park_resume
    park_resume.spawn_resume_driver(pool, env)
    assert park_resume.wait_for_drivers(timeout=10.0)

    after = extract_instance_output(list(leaf_r.conversation), LEAF,
                                    pool=pool, instance=leaf_r)
    assert after == REAL_LEAF_ANSWER
    delivered = _call_agent_results(main_r)
    assert len(delivered) == 1 and _content(delivered[0]) == REAL_LEAF_ANSWER
    assert _extra(delivered[0]).get('function_id') == OPEN_PARENT_FID
    assert main_r.state == AgentState.RUNNING
    assert LEAF in kicked and MAIN in kicked


# ── T5b: swap rollback never fires the resume driver ─────────────────────────
def test_swap_rollback_never_fires_the_resume_driver(tmp_path, monkeypatch):
    """A REAL ``swap_stack`` whose target activation fails must roll back to the
    source — and the rollback activation deliberately does NOT re-drive: the
    freeze member comes back SLEEPING with its durable carrier intact, nothing is
    kicked, and no answer is delivered. (The rollback re-parks the source intact;
    re-driving it is the next activation's job.)"""
    pool = _answered_tail_fleet(tmp_path, monkeypatch)
    kicked = []
    _stub_kick_seam(monkeypatch, pool, kicked)

    # An independent parked-target stack, registered in the live sessions dir.
    tdir = tmp_path / 'target'
    tdir.mkdir(parents=True, exist_ok=True)
    tp = _PoolDouble(log_dir=tdir)
    ta = make_instance(T5B_TARGET, agent_class='orchestrator', depth=0, cfg=None)
    register(tp, ta)
    tp.instance_loggers = {T5B_TARGET: LoggerDouble(str(tdir / 'a.jsonl'))}
    write_jsonl(tdir / 'a.jsonl', T5B_TARGET, 3)
    target_env = snapshot.capture_fleet_snapshot(tp, stack_id=T5B_TARGET, kv_saver=_saver)
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='target_root', instance_name=T5B_TARGET,
                       active_log_path=tdir / 'a.jsonl', stack_state=target_env.to_dict())

    real_restore = snapshot.restore_fleet_snapshot

    def flaky_restore(target_pool, env, *, normalize_states=False):
        if env.stack_id == T5B_TARGET:
            raise RuntimeError('injected activation failure')
        return real_restore(target_pool, env, normalize_states=normalize_states)

    monkeypatch.setattr(snapshot, 'restore_fleet_snapshot', flaky_restore)
    with pytest.raises(RuntimeError, match='injected activation failure'):
        snapshot.swap_stack(pool, T5B_TARGET, grace_seconds=0.0)

    _settle_drivers()
    assert kicked == [], 'the rollback activation must not fire the resume driver'
    leaf_r = pool.get_instance(LEAF)
    assert leaf_r is not None, 'rollback must restore the source fleet'
    assert leaf_r.state == AgentState.SLEEPING, (
        'the rolled-back member must stay frozen (SLEEPING), not re-driven')
    assert getattr(leaf_r, '_park_resume_needed', None) is True, (
        'non-vacuity: the source envelope must carry the freeze member, else '
        '"driver did not fire" proves nothing')
    main_r = pool.get_instance(MAIN)
    assert _call_agent_results(main_r) == [], (
        'no answer may be delivered on the rollback path')


# ── T6: force-halt minting sub-case ──────────────────────────────────────────
def test_force_halt_mints_marker_freeze_fields_and_redrive_proceeds(tmp_path, monkeypatch):
    """The OTHER park sub-shape: the REAL ``_force_halt_turn`` over an in-flight
    child mints ``_park_truncated`` (strict identity), closes its dangling call
    with the killed-result (the pre-existing poison contract), and leaves the
    parent's edge untouched. The freeze capture records the member from the
    MARKER leg (the killed close answered the dangling call, so the boundary is
    ``awaiting_llm`` with no open calls left), and the re-drive then proceeds and
    delivers the leaf's real answer into the parent's still-OPEN ``call_agent``
    exactly once."""
    pool = _open_tail_fleet(tmp_path, monkeypatch)
    leaf = pool.get_instance(LEAF)

    halted = snapshot._force_halt_turn(pool, leaf, LEAF)
    assert halted == LEAF, 'a first-time force-halt must report the instance'
    assert leaf._park_truncated is True, 'the force-halt must mint the truncated marker'
    assert getattr(leaf, '_park_state_before', None) == AgentState.RUNNING, (
        'the force-halt must preserve the pre-park state under the freeze gate')
    assert LEAF in pool._halted_instances
    assert leaf.state == AgentState.IDLE
    # The dangling call was closed with the killed-result ...
    live_texts = [_content(m) or '' for m in leaf.conversation]
    assert any(KILLED_RESULT_MARK in t for t in live_texts), (
        'force-halt must close the dangling call (pre-existing contract)')
    # Mirror the killed close into the leaf's log so the on-disk state matches the
    # live conversation the park captures (production's logger writes every
    # message; the double does not).
    close_line = {'role': 'function', 'name': 'shell_cmd',
                  'content': snapshot.KILLED_TOOL_RESULT_TEXT.format(inst_name=LEAF),
                  'extra': {'function_id': SEC_FID, 'tool_success': False}}
    with open(tmp_path / 'leaf.jsonl', 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(close_line) + '\n')

    kicked = []
    _stub_kick_seam(monkeypatch, pool, kicked)
    env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
    snap = env.instances[LEAF]
    assert getattr(snap, 'resume_needed', None) is True, (
        'the force-halt marker leg must record the member')
    assert getattr(snap, 'mid_turn_boundary', None) == 'awaiting_llm', (
        'the killed close answered the dangling call; nothing is left to re-dispatch')
    assert not getattr(snap, 'open_tool_calls', None), (
        'no open call may remain after the killed close')
    assert snap.state['state'] == 'RUNNING'
    assert snap.suspended is not True, 'this sub-shape is the force-halt, not the suspend'

    _activate_with_resume(pool, env)
    _settle_drivers()

    leaf_r = pool.get_instance(LEAF)
    assert any(KILLED_RESULT_MARK in (_content(m) or '') for m in leaf_r.conversation), (
        'the force-halt killed close must survive the restore')
    after = extract_instance_output(list(leaf_r.conversation), LEAF,
                                    pool=pool, instance=leaf_r)
    assert after == REAL_LEAF_ANSWER
    main_r = pool.get_instance(MAIN)
    delivered = _call_agent_results(main_r)
    assert len(delivered) == 1, f'parent edge must land once; got {len(delivered)}'
    assert _content(delivered[0]) == REAL_LEAF_ANSWER
    assert _extra(delivered[0]).get('function_id') == OPEN_PARENT_FID
    assert LEAF in kicked and kicked.index(LEAF) < kicked.index(MAIN)


# ── T7: flag-off byte-identity ───────────────────────────────────────────────
def test_flag_off_is_byte_identical_to_pre_freeze_behavior(tmp_path, monkeypatch):
    """PARK_EXACT_PRESERVATION=0: the capture payload OMITS the freeze fields,
    the recorded state is the IDLE landing (no pre-park preference), the restore
    does NOT land SLEEPING and does NOT mirror the carriers, the resume driver is
    never invoked even when ``resume_on_activate=True`` is passed — and the
    LEGACY job_driver resume path (the :819 call-site shape) still kicks the leaf
    and delivers its real answer into the parent's open call exactly once. This
    is the byte-identity contract with HEAD for the shape driven here."""
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', False)
    pool = _answered_tail_fleet(tmp_path, monkeypatch)
    kicked = []
    _stub_kick_seam(monkeypatch, pool, kicked)

    env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
    snap = env.instances[LEAF]
    assert getattr(snap, 'resume_needed', None) is not True
    assert getattr(snap, 'mid_turn_boundary', None) is None
    assert not getattr(snap, 'open_tool_calls', None)
    assert getattr(snap, 'pending_security_request_id', None) is None
    payload = snap.to_dict()
    for key in ('resume_needed', 'mid_turn_boundary', 'open_tool_calls',
                'pending_security_request_id'):
        assert key not in payload, f'flag-off payload must omit {key}'
    # The pre-park state preference is gated off: the IDLE landing is recorded.
    assert snap.state['state'] == 'IDLE'
    snap2 = snapshot.InstanceSnapshot.from_dict(payload)
    assert snap2.resume_needed is not True
    assert snap2.mid_turn_boundary is None

    # Activation with the resume hook PASSED (inert under the gate): no driver,
    # no SLEEPING landing, no carriers.
    _activate_with_resume(pool, env)
    _settle_drivers()
    assert kicked == [], 'flag-off must not invoke the resume driver'
    leaf_r = pool.get_instance(LEAF)
    assert leaf_r.state == AgentState.IDLE, 'no SLEEPING landing with the flag off'
    assert getattr(leaf_r, '_park_resume_needed', None) is not True

    # The LEGACY resume path is intact: the call-site shape kicks the leaf and
    # delivers its real answer into the parent's OPEN call_agent exactly once.
    before = extract_instance_output(list(leaf_r.conversation), LEAF,
                                     pool=pool, instance=leaf_r)
    assert not before or not before.strip() or before.startswith('WARNING:')
    blocking_calls = list(getattr(getattr(env, 'pool_state', None), 'blocking_calls', []) or [])
    from agent_cascade.job_driver import resume_restored_chain
    resume_restored_chain(pool, LEAF, blocking_calls)
    assert kicked == [LEAF, MAIN], f'legacy path kick order; got {kicked}'
    after = extract_instance_output(list(leaf_r.conversation), LEAF,
                                    pool=pool, instance=leaf_r)
    assert after == REAL_LEAF_ANSWER
    main_r = pool.get_instance(MAIN)
    delivered = _call_agent_results(main_r)
    assert len(delivered) == 1
    assert _content(delivered[0]) == REAL_LEAF_ANSWER
    assert _extra(delivered[0]).get('function_id') == OPEN_PARENT_FID
# ── T8: WS-wired /quick path — SLEEPING-aware resume hand-off (Finding 1) ─────
def test_ws_wired_quick_path_wakes_sleeping_member_and_delivers(tmp_path, monkeypatch):
    """WS-wired /quick catch-test: with send_queue+loop wired, run_job suppresses
    the freeze driver at activation (resume_on_activate=False) and phase 5b2 lands
    the resume member SLEEPING. The REAL resume hand-off —
    ``resume_restored_chain(pool, leaf, blocking_calls, ..., send_queue, loop)``,
    the exact call ws_handlers._start_resumed_chain_thread makes — must wake the
    SLEEPING leaf before the streaming kick (the engine's IDLE entry guard raises
    otherwise), re-drive it to a real answer, deliver it bottom-up exactly once,
    and set the consume-once driven mark so a later driver pass cannot double-fire.

    Harness honesty: park/capture/restore/delivery are all REAL; only the
    LLM-bearing streaming seam (``run_agent_thread_unified``) is stubbed, and it
    REPLICATES the engine's IDLE entry guard — the production failure contract
    the wake block prevents — so a SLEEPING kick fails loudly instead of passing
    silently. Kicks run synchronously: no threads are spawned.
    """
    from types import SimpleNamespace
    from agent_cascade.job_driver import run_job, resume_restored_chain

    pool = _answered_tail_fleet(tmp_path, monkeypatch)
    kicks = []

    def _unified(**kwargs):
        name = kwargs.get('instance_name')
        inst = pool.instances.get(name)
        if inst is not None and inst.state is not AgentState.IDLE:
            raise RuntimeError(
                f'streaming kick entered {name} from {inst.state} — engine preflight '
                'would raise; the WS resume path must wake SLEEPING members first')
        kicks.append(name)
        if inst is not None:
            inst.state = AgentState.RUNNING
            inst.conversation.append(Message(role=ASSISTANT, content=(
                REAL_LEAF_ANSWER if name == LEAF else 'job answer')))
        return iter([])

    monkeypatch.setattr('agent_cascade.run_agent_unified.run_agent_thread_unified', _unified)

    minted = []

    def _mint(**kwargs):
        name = kwargs['instance_name']
        inst = make_instance(name, agent_class='coder', depth=0, cfg=None)
        inst.state = AgentState.IDLE  # a freshly minted job instance is IDLE
        inst.conversation = []
        inst._compression_lock = threading.RLock()
        pool.instances[name] = inst
        minted.append(name)
        return inst

    monkeypatch.setattr('agent_cascade.api_integration.create_main_agent_instance', _mint)
    # Registry bookkeeping (writes the global config/session_state.json) — inert.
    monkeypatch.setattr(snapshot, 'register_active_stack', lambda *a, **k: None)

    real_park = snapshot.park_active_stack
    parks = []

    def _spy_park(pool_arg, *a, **k):
        env = real_park(pool_arg, *a, **k)
        parks.append(env)
        return env

    monkeypatch.setattr(snapshot, 'park_active_stack', _spy_park)

    job_def = {'job_id': 'ws_freeze', 'system_prompt': 'job system', 'max_turns': 5,
               'prompt_template': '{payload}'}
    wired = SimpleNamespace()  # inert send_queue/loop stand-ins
    result = run_job(pool, job_def, 'ping', send_queue=wired, loop=wired)

    assert result['status'] == 'ok', result
    assert result['output'] == 'job answer'
    assert result['will_resume'] is True
    assert result['resume_leaf'] == LEAF
    assert result['blocking_calls'], 'the MAIN->LEAF waiting edge must ride the envelope'
    # Driver suppression: only the job's own turn kicked during run_job.
    assert kicks == minted, 'the freeze driver must not fire on the WS-wired path'

    leaf_r = pool.get_instance(LEAF)
    assert leaf_r.state == AgentState.SLEEPING, 'phase 5b2 freeze landing'
    assert getattr(leaf_r, '_park_resume_needed', None) is True

    # The REAL WS resume hand-off (synchronous here — no thread is spawned).
    resume_restored_chain(pool, result['resume_leaf'], result['blocking_calls'],
                          send_queue=wired, loop=wired)

    # The kick did not raise (entry guard): leaf re-driven first, parent follows.
    assert kicks == minted + [LEAF, MAIN], f'unexpected kick sequence: {kicks}'
    after = extract_instance_output(list(leaf_r.conversation), LEAF,
                                    pool=pool, instance=leaf_r)
    assert after == REAL_LEAF_ANSWER, f'the re-driven leaf must answer; got {after!r}'
    delivered = _call_agent_results(pool.get_instance(MAIN))
    assert len(delivered) == 1, f'expected exactly one call_agent result; got {len(delivered)}'
    assert _content(delivered[0]) == REAL_LEAF_ANSWER
    assert _extra(delivered[0]).get('function_id') == OPEN_PARENT_FID
    assert leaf_r._park_resume_driven is True

    # Consume-once: a driver pass over the same envelope must skip the driven member.
    from agent_cascade import park_resume
    park_resume.resume_parked_chain(pool, parks[0])
    assert kicks == minted + [LEAF, MAIN], (
        'the driven mark must prevent a second driver pass from re-kicking')


# ── T9: clean-wind-down swap marker freeze (Finding 2) ────────────────────────
def test_clean_wind_down_swap_marker_freezes_and_redrives_to_real_parent_answer(
        tmp_path, monkeypatch):
    """Clean-wind-down sub-case catch-test: the turn-boundary swap gate
    (run_loop.py:167-177) stamps ``_run_interrupted_by_swap`` and breaks WITHOUT
    the park primitives — so for a child that answered its tail and wound down
    cleanly the marker is the ONLY membership signal. Drives the REAL gate
    (precedent: test_swap_quick_continuity.py's marker-setter test), then proves
    the freeze predicate captures it: the REAL park records resume_needed=True /
    'awaiting_llm' from the marker ALONE (no suspend/truncate stamp), restore
    lands SLEEPING, and the driver body re-drives to a real answer delivered
    bottom-up into the parent's open call_agent.

    The marker is stamped by the production gate — NEVER hand-set. The IDLE
    landing after the break is _run_finalize_state_transition's preserve=False
    contract (a cleanly wound-down child is not a waiting ancestor); it is
    modeled here because post-break finalize on a double is out of scope for
    this leg, exactly as the marker-setter precedent scopes it out.
    """
    import contextlib
    from agent_cascade import park_resume
    from agent_cascade.engine.run_loop import RunLoopMixin

    pool = _answered_tail_fleet(tmp_path, monkeypatch)
    kicked = []
    _stub_kick_seam(monkeypatch, pool, kicked)

    leaf = pool.get_instance(LEAF)

    # ── Leg 1: the REAL turn-boundary swap gate stamps the marker. ──
    pool._run_generation = 0
    pool.has_pending = lambda nm: False
    pool.has_messages = lambda nm: False
    pool._mark_activity = lambda nm: None
    pool._pending_swap_event = threading.Event()
    pool._pending_swap_event.set()

    rl = object.__new__(RunLoopMixin)
    rl.pool = pool
    rl._my_generation = 0
    rl._telemetry = lambda: None
    rl._run_preflight = lambda inst: None
    rl._run_acquire_initial_slot = lambda inst: True  # proceed INTO the loop to reach the gate
    rl._run_turn_setup = lambda inst: ([{'role': 'user', 'content': 'go'}], [], None)
    rl._effort_max_turns = lambda mt, inst: 5
    rl._effort_level = lambda inst: 'high'
    rl._get_pool_setting = lambda key, default: default
    with contextlib.suppress(Exception):
        # Post-break finalize may touch unstubbed double internals; the marker is
        # stamped BEFORE the break, so only the gate is under test here.
        list(rl.run(leaf))

    assert getattr(leaf, '_run_interrupted_by_swap', None) is True, (
        'the real swap gate did not stamp _run_interrupted_by_swap')
    leaf.state = AgentState.IDLE  # preserve=False finalize contract (see docstring)
    # Non-vacuity: the marker is the ONLY membership signal — no park primitive
    # touched this leaf and its answered tail still yields no deliverable answer.
    assert getattr(leaf, '_park_truncated', None) is not True
    assert getattr(leaf, '_suspended_park', None) is not True
    before = extract_instance_output(list(leaf.conversation), LEAF, pool=pool, instance=leaf)
    assert not before or not before.strip() or before.startswith('WARNING:'), (
        f'precondition: answered-tail leaf must yield no deliverable answer; got {before!r}')

    # ── Leg 2: the REAL park captures the member from the marker alone. ──
    env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
    assert env is not None
    snap = env.instances[LEAF]
    assert getattr(snap, 'resume_needed', None) is True, (
        'a cleanly wound-down swap member must be recorded as resume-needed')
    assert getattr(snap, 'mid_turn_boundary', None) == 'awaiting_llm'
    assert snap.state['state'] == 'IDLE', (
        'clean wind-down leaves no pre-park preference: the IDLE landing is recorded')
    assert snap.suspended is not True, (
        'membership must come from the swap marker ALONE (no suspend stamp)')
    main_snap = env.instances[MAIN]
    assert getattr(main_snap, 'resume_needed', None) is not True, (
        'a blocked parent is not a resume member (its kick comes from delivery)')

    # ── Leg 3: freeze landing + driver re-drive + bottom-up delivery. ──
    # Restore WITHOUT the resume hook for a deterministic SLEEPING landing (the
    # hook-spawn path is covered by T1); re-drive through the driver body
    # synchronously (no thread is spawned).
    snapshot.activate_stack(pool, env, gate_checked=True, normalize_states=True)
    leaf_r = pool.get_instance(LEAF)
    main_r = pool.get_instance(MAIN)
    assert leaf_r.state == AgentState.SLEEPING, 'phase 5b2 freeze landing'
    assert getattr(leaf_r, '_park_resume_needed', None) is True

    park_resume.resume_parked_chain(pool, env)
    _settle_drivers()  # no-op here; keeps the settle-seam contract explicit

    assert kicked == [LEAF, MAIN], f'expected leaf-first bottom-up kick order; got {kicked}'
    after = extract_instance_output(list(leaf_r.conversation), LEAF,
                                    pool=pool, instance=leaf_r)
    assert after == REAL_LEAF_ANSWER, f'the re-driven leaf must answer; got {after!r}'
    delivered = _call_agent_results(main_r)
    assert len(delivered) == 1, f'expected exactly one call_agent result; got {len(delivered)}'
    assert _content(delivered[0]) == REAL_LEAF_ANSWER
    assert _extra(delivered[0]).get('function_id') == OPEN_PARENT_FID
    assert leaf_r._park_resume_driven is True
    assert main_r.state == AgentState.RUNNING


# ── T10 (M1 BLOCKER): REAL slotted AgentInstance leaf — the production poison path ──
def _real_instance_open_call_fleet(tmp_path, monkeypatch):
    """MAIN (double, RUNNING, OPEN ``call_agent`` in its log) -> LEAF (a REAL slotted
    ``AgentInstance``, RUNNING, OPEN ``run_command`` tail).

    The leaf is the freeze member and it is REAL on purpose — that is the whole point.
    On a production ``AgentInstance`` (``@dataclass(slots=True)``) ``_suspended_park``
    is NOT a declared slot, so ``_suspend_turn``'s ``inst._suspended_park = True``
    raises and is swallowed: the capture's legacy ``suspended`` marker stays False even
    though the leaf froze (``_park_truncated`` IS a declared slot, so ``resume_needed``
    is True). The ``SimpleNamespace`` doubles used everywhere else silently ACCEPT that
    write, so they cannot reproduce this. Only the real instance drives the Phase 5f
    poison-skip on the durable freeze fields."""
    pool = _PoolDouble(log_dir=tmp_path)
    main = make_instance(MAIN, agent_class='orchestrator', display='Maine', depth=0, cfg=None)
    main.state = AgentState.RUNNING
    leaf = AgentInstance(
        instance_name=LEAF,
        agent_class='coder',
        conversation=[
            Message(role=ASSISTANT, content='',
                    function_call=FunctionCall(name=PENDING_TOOL, arguments=PENDING_ARGS),
                    extra={'function_id': PENDING_FID}),
        ],
        created_at=time.monotonic(),
        last_activity=time.monotonic(),
        latest_marker_index=-1,
        parent_instance=MAIN,
        display_name=LEAF,
        _nest_depth=1,
    )
    leaf.state = AgentState.RUNNING
    register(pool, main)   # seeds the active stack: [(MAIN, 0), (LEAF, 1)]
    register(pool, leaf)
    pool._halted_instances = set()
    pool._compression_halted = set()
    pool.stopped = False
    pool.terminated_instances = set()
    pool.children = {MAIN: [LEAF]}
    pool._async_shell_tracker = MagicMock()
    pool._cli_agent_tracker = MagicMock()
    pool._async_registry = MagicMock()
    _open_call_jsonl(tmp_path, 'main.jsonl', MAIN, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'call_agent',
                           'arguments': json.dumps({'instance_name': LEAF})},
         'extra': {'function_id': OPEN_PARENT_FID}},
    ])
    # The leaf log round-trips the SAME open run_command so restore rebuilds it.
    _open_call_jsonl(tmp_path, 'leaf.jsonl', LEAF, [
        {'role': 'user', 'content': 'do the task'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': PENDING_TOOL, 'arguments': PENDING_ARGS},
         'extra': {'function_id': PENDING_FID}},
    ])
    pool.instance_loggers = {
        MAIN: LoggerDouble(str(tmp_path / 'main.jsonl')),
        LEAF: LoggerDouble(str(tmp_path / 'leaf.jsonl')),
    }
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='maine', instance_name=MAIN,
                       active_log_path=tmp_path / 'main.jsonl')
    return pool


def test_real_slotted_instance_leaf_redrives_without_poison(tmp_path, monkeypatch):
    """M1 (the 4th-reopen BLOCKER): a REAL slotted ``AgentInstance`` leaf parked
    mid-tool must re-drive to its REAL tool result with NO killed-close poison — even
    though the legacy ``suspended`` marker is dead on a production instance.

    On a real ``AgentInstance`` (``@dataclass(slots=True)``) ``_suspended_park`` is NOT
    a declared slot, so ``_suspend_turn``'s write raises and is swallowed: the capture's
    ``suspended`` is False. The ``SimpleNamespace`` doubles accept that write, so every
    other test in this suite is blind to it. The Phase 5f poison-skip must therefore key
    on the DURABLE freeze fields (``mid_turn_boundary`` / ``open_tool_calls``), not
    ``suspended`` — otherwise ``_inject_killed_tool_result`` closes the leaf's open
    ``run_command`` with a killed-result, and the re-drive's conversation function_id
    dedup (``_redispatch_pending_tool``) reads that fake close as the answer, so the
    REAL tool result never lands.

    Drives the REAL primitives end to end: park (grace expiry) -> capture -> restore ->
    ``resume_parked_chain`` re-drive. Only the LLM seam (``execute_agent_turn``) and the
    tool dispatcher are stubbed."""
    from agent_cascade import park_resume

    pool = _real_instance_open_call_fleet(tmp_path, monkeypatch)
    kicked = []
    _stub_kick_seam(monkeypatch, pool, kicked)
    calls = []

    # REAL park, grace expiry: the in-flight real leaf freezes mid-tool.
    env = snapshot.park_active_stack(pool, trigger='swap', grace_seconds=0.0)
    assert env is not None, 'park is a no-op with ENABLE_STACK_SWAP off'

    snap = env.instances[LEAF]
    # The legacy suspend marker is DEAD on a real slotted instance — this is the
    # production truth M1 hinges on (the write in _suspend_turn raised + was swallowed).
    assert snap.suspended is False, (
        '_suspended_park must NOT be readable on a real AgentInstance (undeclared slot)')
    # ... yet the leaf DID freeze and is durably recorded as a resume member.
    assert snap.resume_needed is True, (
        'the real frozen leaf was not recorded as resume-needed')
    assert snap.mid_turn_boundary == 'open_tool_call', (
        'a mid-tool freeze must record the open_tool_call boundary')
    assert bool(snap.open_tool_calls) is True, (
        'the capture must record the leaf open tool calls')
    assert snap.state['state'] == 'RUNNING', (
        'the snapshot must record the PRE-PARK state, not the IDLE landing')
    main_snap = env.instances[MAIN]
    assert main_snap.resume_needed is not True, (
        'a blocked parent (open call_agent only) must NOT be a resume member')

    # Restore WITHOUT the resume hook for a deterministic SLEEPING landing, then re-drive
    # synchronously through the driver body (no thread). The recording dispatcher is
    # installed AFTER restore so it survives any _execution re-seeding and is in place
    # before the re-dispatch runs.
    snapshot.activate_stack(pool, env, gate_checked=True, normalize_states=True)
    _install_recording_dispatcher(pool, calls)
    park_resume.resume_parked_chain(pool, env)
    _settle_drivers()  # no-op here; keeps the settle-seam contract explicit

    leaf_r = pool.get_instance(LEAF)
    main_r = pool.get_instance(MAIN)

    # (1) The leaf was NOT closed with a killed-result (the poison M1 prevents).
    leaf_texts = [_content(m) for m in leaf_r.conversation]
    assert not any(KILLED_RESULT_MARK in (t or '') for t in leaf_texts), (
        'the real frozen leaf was closed with a killed-result (M1 poison)')
    # (2) The REAL tool result landed on the leaf's open call — exactly once.
    real_results = _fid_results(leaf_r, PENDING_FID)
    assert len(real_results) == 1, (
        f'expected exactly one REAL tool result on {PENDING_FID}; got {len(real_results)}')
    assert _content(real_results[0]) == REAL_TOOL_RESULT, (
        'the re-dispatch must land the REAL tool result; '
        f'got {_content(real_results[0])!r}')
    # (3) The re-dispatch seam actually ran with the leaf's exact recorded call.
    assert calls == [
        {'instance_name': LEAF, 'name': PENDING_TOOL,
         'arguments': PENDING_ARGS, 'function_id': PENDING_FID},
    ], f're-dispatch seam not invoked with the leaf pending tool; calls={calls}'
    # (4) The leaf's real answer was delivered into the parent's OPEN call_agent.
    delivered = _call_agent_results(main_r)
    assert len(delivered) == 1, f'expected exactly one call_agent result; got {len(delivered)}'
    assert _content(delivered[0]) == REAL_LEAF_ANSWER
    assert _extra(delivered[0]).get('function_id') == OPEN_PARENT_FID
    # (5) Kick order: the leaf re-drives first; the parent's continuation follows.
    assert LEAF in kicked and MAIN in kicked and kicked.index(LEAF) < kicked.index(MAIN), (
        f'unexpected kick order: {kicked}')
    assert main_r.state == AgentState.RUNNING
