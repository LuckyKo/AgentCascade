"""BUG_0566: a quiescent IDLE member must NOT be re-driven on boot-restore.

Design: an idle agent stays idle across a server restart; only genuinely
mid-turn (RUNNING / stamped / dangling-tail) members auto-continue. Two
compounding defects re-drove an IDLE member:

  A. capture side (``snapshot._capture_instance``): REISSUE was derived
     whenever ``pending_op_ledger`` was non-empty. ``_find_open_tool_calls``
     scans the WHOLE conversation, so a quiescent IDLE member carrying one
     stale mid-conversation orphan tool-call (a lost FUNCTION-result record)
     produced a single async_tool op and misclassified as REISSUE. The fix
     requires a mid-turn-at-capture signal; on demotion to IDLE_PARKED the
     stale async_tool ops are dropped so Phase 5f's killed-close runs
     (its skip is keyed on async_tool ops) and the orphan closes normally.

  B. driver side (``park_resume._drive_member``): the async_tool leg set
     ``kicked = True`` unconditionally after ``_redispatch_pending_tool``,
     discarding its bool return and bypassing the idle guard, so a failed
     re-dispatch on a captured-IDLE member still forced a kick.

Both fixes leave running->auto-continue untouched: genuine mid-turn members
(stamped, dangling tail, or a pending op on a mid-turn captured state) still
derive REISSUE, and a re-dispatch failure on a mid-turn member still kicks
via the ``_MID_TURN_STATES`` leg.

On the unfixed tree T1 fails (idle member parks REISSUE + non-empty drive
list) and T2 fails (a failed re-dispatch on a captured-IDLE member kicks).

Run:  python -m pytest tests/test_bug0566_idle_redrive.py -q
"""

import json

import pytest

from agent_cascade import job_driver, park_resume, snapshot
from agent_cascade.agent_instance import AgentState
from agent_cascade.snapshot import (
    ParkState,
    PoolStateSnapshot,
    SnapshotEnvelope,
)
from tests._snapshot_fleet_double import (
    CAPABLE_CFG,
    KV_TS,
    PoolDouble,
    make_instance,
    register,
)

ROOT = 'Maine_20261213_080000'
ORPHAN_FID = 'call_4f9fe093c8a8b7eb'
USER_MSG = 'read the file'


@pytest.fixture(autouse=True)
def _freeze_gate_on(monkeypatch):
    """The QPL ledger / park_state only exist under the dual gate."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.PARK_EXACT_PRESERVATION', True)


@pytest.fixture
def pool(tmp_path):
    return PoolDouble(log_dir=tmp_path)


def _capture(inst):
    """Direct ``_capture_instance`` with the kwargs the derivation needs."""
    return snapshot._capture_instance(
        inst,
        now_wall=1000.0,
        now_mono=500.0,
        log_ref={'path': 'x.jsonl', 'message_count': 0},
        kv_block=None,
        display_name=inst.instance_name,
        birth_stamp=KV_TS,
        pop_approvals=False,
    )


def _assistant_call(name, fid, arguments='{}'):
    """An assistant message carrying an UNANSWERED tool call (dict form)."""
    return {
        'role': 'assistant',
        'content': '',
        'function_call': {'name': name, 'arguments': arguments},
        'extra': {'function_id': fid},
    }


def _plain_assistant(text='done'):
    return {'role': 'assistant', 'content': text}


def _envelope(name, snap):
    return SnapshotEnvelope(
        snapshot_id='s1', stack_id='st1', created_at=1000.0, trigger='restart',
        instances={name: snap}, pool_state=PoolStateSnapshot(),
    )


# ── A: capture side — an IDLE member with a stale mid-conversation orphan ─────

def test_idle_member_with_mid_conversation_orphan_parks_idle(pool, monkeypatch):
    """T1 (reproducer): an IDLE member whose conversation contains an unanswered
    orphan tool-call MID-conversation (tail is a plain-text turn, so the
    conversation does not END dangling) must park IDLE_PARKED with a clean ledger
    and produce an EMPTY drive list.

    On the unfixed tree the whole-conversation scan yields one async_tool op ->
    non-empty ledger -> REISSUE. With the fix the absence of a mid-turn-at-capture
    signal (IDLE, unstamped, clean tail) demotes the member to IDLE_PARKED and the
    stale async_tool op is dropped so Phase 5f's killed-close can run. The driver
    only selects REISSUE members, so nothing is re-dispatched and nothing is kicked.
    """
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=CAPABLE_CFG,
                         state=AgentState.IDLE)
    inst._pool_ref = pool
    # Orphan is mid-conversation (a FUNCTION result record was lost); the turn
    # completed afterwards, so the trailing assistant is plain text -> not dangling.
    inst.conversation = [
        {'role': 'user', 'content': USER_MSG},
        _assistant_call('read_file', ORPHAN_FID,
                        json.dumps({'path': 'todo.md', 'start_line': 184})),
        _plain_assistant('read it, moving on'),
    ]
    assert getattr(inst, '_park_state_before', None) is None

    snap = _capture(inst)
    assert snap.park_state == ParkState.IDLE_PARKED.value, (
        'IDLE + unstamped + clean tail must park quiescent regardless of a stale op')
    assert snap.pending_op_ledger == [], (
        'the stale async_tool op must be dropped so the orphan closes with a '
        'standard killed-result on restore (Phase 5f)')

    # The drive list must be empty: register the member, run the driver, and
    # prove neither the re-dispatch nor the generic-kick seam ever fires.
    redispatched, kicked = [], []
    monkeypatch.setattr(job_driver, '_redispatch_pending_tool',
                        lambda p, i, call: (redispatched.append(call), True)[1])
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        lambda p, name, msg, cfg: (kicked.append(name), iter(()))[1])
    register(pool, inst)
    park_resume.resume_parked_chain(pool, _envelope(ROOT, snap))
    assert redispatched == [] and kicked == [], (
        'a quiescent IDLE member must produce an empty drive list')


# ── B: driver side — re-dispatch failure must not force a kick on IDLE ───────

def _make_reissue_drive_case(pool, captured_state, monkeypatch):
    """Build a REISSUE member carrying one async_tool op whose re-dispatch is
    forced to fail, and capture the kick / re-dispatch side effects.

    Returns ``(env, pool, redispatched, kicked)``. The re-dispatch seam returns
    False (the boot-race failure shape from BUG_0566) and the generic kick seam
    records which members were driven.
    """
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=CAPABLE_CFG,
                         state=AgentState.RUNNING)   # live state at capture
    inst._pool_ref = pool
    inst.conversation = [_assistant_call('read_file', ORPHAN_FID)]
    register(pool, inst)

    snap = _capture(inst)                      # RUNNING + dangling -> REISSUE
    snap.state = {'state': captured_state}     # drive-side captured-state leg
    assert snap.park_state == ParkState.REISSUE.value

    redispatched, kicked = [], []
    monkeypatch.setattr(job_driver, '_redispatch_pending_tool',
                        lambda p, i, call: (redispatched.append(call), False)[1])
    monkeypatch.setattr('agent_cascade.api_integration_pkg.runner.execute_agent_turn',
                        lambda p, name, msg, cfg: (kicked.append(name), iter(()))[1])
    monkeypatch.setattr('agent_cascade.snapshot._write_stack_state',
                        lambda p, e, **kw: True)
    return _envelope(ROOT, snap), pool, redispatched, kicked




def test_redispatch_fail_idle_captured_no_kick(pool, monkeypatch):
    """T2a (reproducer): a REISSUE member with an async_tool op whose re-dispatch
    FAILS and whose captured state is IDLE must NOT be kicked (the idle guard is
    consulted). On the unfixed tree ``kicked = True`` was forced, bypassing the guard.
    """
    env, pool, redispatched, kicked = _make_reissue_drive_case(
        pool, 'IDLE', monkeypatch)

    park_resume.resume_parked_chain(pool, env)

    assert len(redispatched) == 1, 'the async_tool op is still attempted once'
    assert kicked == [], (
        'a failed re-dispatch on a captured-IDLE member must fall through to the '
        'idle guard and not kick')


def test_redispatch_fail_mid_turn_captured_kick_preserved(pool, monkeypatch):
    """T2b: the same re-dispatch failure must STILL kick when the captured state
    is mid-turn (RUNNING) — running->auto-continue is preserved exactly; only the
    idle case changes.
    """
    env, pool, redispatched, kicked = _make_reissue_drive_case(
        pool, 'RUNNING', monkeypatch)

    park_resume.resume_parked_chain(pool, env)

    assert len(redispatched) == 1, 'the async_tool op is still attempted once'
    assert kicked == [ROOT], (
        'a mid-turn captured member still kicks via the _MID_TURN_STATES leg')
