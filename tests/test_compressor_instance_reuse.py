"""Tests for Compressor warm instance reuse (BUG_0330).

Mirrors the structure of tests/test_security_instance_reuse.py:
  * Claim registry semantics (try_claim / release_claim / claim_holder) — unit, no LLM.
  * The two-branch acquire helper (shape guard, best-effort fresh-spawn fallback) — unit.
  * Engine-level warm acquire (seed/reuse, eligibility, claim hand-off) — real engine + fake pool.
  * Invoker integration (compression / consolidation / reviewer warm switch) — patched engine.
  * §3f no-drop re-interrogation (correction turn, loop bound, kill-switch, held-claim no-wedge).

No test in this file needs an LLM server: transport is patched at the boundary.
"""
import sys
import os
from unittest.mock import MagicMock

import pytest

# Ensure the project root is importable regardless of how pytest is invoked.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_cascade.compressor_reuse import (  # noqa: E402
    try_claim, release_claim, claim_holder, _clear_all, acquire_compressor_agent)

COMPRESSOR_WARM = 'Compressor_warm'
REVIEWER_WARM = 'CompressorReviewer_warm'
FRESH_NAME = 'Compressor_99'


# ── 1. Claim registry ────────────────────────────────────────────────────────


class TestClaimRegistry:
    def setup_method(self):
        _clear_all()

    def teardown_method(self):
        _clear_all()

    def test_first_claim_succeeds_second_fails(self):
        assert try_claim(COMPRESSOR_WARM, 'r1') is True
        assert try_claim(COMPRESSOR_WARM, 'r2') is False  # already owned
        assert claim_holder(COMPRESSOR_WARM) == 'r1'

    def test_same_rid_reclaim_fails_nonreentrant(self):
        # Non-reentrancy is load-bearing for §3f: a per-turn re-acquire must FAIL so the
        # session never re-enters the reset path mid-loop.
        assert try_claim(COMPRESSOR_WARM, 'r1') is True
        assert try_claim(COMPRESSOR_WARM, 'r1') is False

    def test_release_by_wrong_rid_is_noop(self):
        try_claim(COMPRESSOR_WARM, 'r1')
        release_claim(COMPRESSOR_WARM, 'r2')  # wrong rid → must NOT free it
        assert claim_holder(COMPRESSOR_WARM) == 'r1'
        release_claim(COMPRESSOR_WARM, 'r1')  # correct rid → frees it
        assert claim_holder(COMPRESSOR_WARM) is None

    def test_release_allows_reclaim(self):
        try_claim(COMPRESSOR_WARM, 'r1')
        release_claim(COMPRESSOR_WARM, 'r1')
        assert claim_holder(COMPRESSOR_WARM) is None
        assert try_claim(COMPRESSOR_WARM, 'r2') is True
        assert claim_holder(COMPRESSOR_WARM) == 'r2'

    def test_release_twice_is_idempotent(self):
        try_claim(COMPRESSOR_WARM, 'r1')
        release_claim(COMPRESSOR_WARM, 'r1')
        release_claim(COMPRESSOR_WARM, 'r1')  # second release must not raise
        assert claim_holder(COMPRESSOR_WARM) is None

    def test_empty_name_is_noop_everywhere(self):
        assert try_claim('', 'r1') is False
        release_claim('', 'r1')
        assert claim_holder('') is None

    def test_summarizer_and_reviewer_claims_are_independent(self):
        # Distinct warm names → holding the summarizer claim never blocks a review (plan §3a).
        assert try_claim(COMPRESSOR_WARM, 'r1') is True
        assert try_claim(REVIEWER_WARM, 'r2') is True
        assert claim_holder(REVIEWER_WARM) == 'r2'
        release_claim(COMPRESSOR_WARM, 'r1')
        assert claim_holder(REVIEWER_WARM) == 'r2'


# ── 2. Two-branch acquire helper ─────────────────────────────────────────────


def _fake_engine(warm_result=None, warm_raises=None):
    """Fake engine exposing only what acquire_compressor_agent touches.
    Fresh spawns are recorded (kwargs) and return a sentinel instance, so tests
    assert the spawn observable instead of mock call counts."""
    eng = MagicMock()
    eng.created = []
    eng.fresh_inst = object()

    def _create(**kw):
        eng.created.append(kw)
        return eng.fresh_inst

    eng._create_system_agent.side_effect = _create
    if warm_raises is not None:
        eng._acquire_reusable_system_agent.side_effect = warm_raises
    else:
        eng._acquire_reusable_system_agent.return_value = warm_result
    return eng


class TestAcquireHelper:
    def setup_method(self):
        _clear_all()

    def teardown_method(self):
        _clear_all()

    def test_kill_switch_off_never_attempts_warm(self):
        # reuse_name None (the flag-OFF shape): warm path untouched, fresh spawn exactly today.
        eng = _fake_engine()
        inst, reused, name = acquire_compressor_agent(
            eng, agent_class='Compressor', reuse_name=None, fallback_name=FRESH_NAME,
            task='t', caller='Maine', rid='r1')
        assert eng.created == [{'agent_class': 'Compressor', 'instance_name': FRESH_NAME,
                                'task': 't', 'caller': 'Maine'}]
        assert inst is eng.fresh_inst
        assert reused is False and name == FRESH_NAME

    def test_warm_hit_returns_tuple_passthrough(self):
        warm_inst = object()
        eng = _fake_engine(warm_result=(warm_inst, True, COMPRESSOR_WARM))
        inst, reused, name = acquire_compressor_agent(
            eng, agent_class='Compressor', reuse_name=COMPRESSOR_WARM, fallback_name=FRESH_NAME,
            task='t', caller='Maine', rid='r1')
        assert inst is warm_inst and reused is True and name == COMPRESSOR_WARM
        assert eng.created == []

    def test_warm_seed_reports_not_reused(self):
        seed_inst = object()
        eng = _fake_engine(warm_result=(seed_inst, False, COMPRESSOR_WARM))
        inst, reused, name = acquire_compressor_agent(
            eng, agent_class='Compressor', reuse_name=COMPRESSOR_WARM, fallback_name=FRESH_NAME,
            task='t', caller='Maine', rid='r1')
        assert inst is seed_inst and reused is False and name == COMPRESSOR_WARM
        assert eng.created == []

    def test_empty_returned_name_falls_back_to_warm_name(self):
        eng = _fake_engine(warm_result=(object(), True, ''))
        _, _, name = acquire_compressor_agent(
            eng, agent_class='Compressor', reuse_name=COMPRESSOR_WARM, fallback_name=FRESH_NAME,
            task='t', caller='Maine', rid='r1')
        assert name == COMPRESSOR_WARM

    def test_warm_miss_falls_back_to_fresh_spawn(self):
        eng = _fake_engine(warm_result=None)  # claim held / ineligible / no instance
        inst, reused, name = acquire_compressor_agent(
            eng, agent_class='Compressor', reuse_name=COMPRESSOR_WARM, fallback_name=FRESH_NAME,
            task='t', caller='Maine', rid='r1')
        assert reused is False and name == FRESH_NAME
        assert inst is eng.fresh_inst
        assert len(eng.created) == 1 and eng.created[0]['instance_name'] == FRESH_NAME

    def test_magicmock_engine_never_counts_as_warm_hit(self):
        # Known fixture gotcha: a bare-MagicMock ExecutionEngine returns a truthy auto-spec
        # MagicMock from any method — that is NOT our 3-tuple and must not be treated as reuse.
        eng = MagicMock()  # _acquire_reusable_system_agent.return_value is an auto-MagicMock
        eng.created = []
        eng._create_system_agent.side_effect = lambda **kw: eng.created.append(kw) or object()
        acquire_compressor_agent(
            eng, agent_class='Compressor', reuse_name=COMPRESSOR_WARM, fallback_name=FRESH_NAME,
            task='t', caller='Maine', rid='r1')
        assert len(eng.created) == 1 and eng.created[0]['instance_name'] == FRESH_NAME

    def test_bad_shape_returns_none_instance_falls_back(self):
        eng = _fake_engine(warm_result=(None, True, COMPRESSOR_WARM))
        _, reused, name = acquire_compressor_agent(
            eng, agent_class='Compressor', reuse_name=COMPRESSOR_WARM, fallback_name=FRESH_NAME,
            task='t', caller='Maine', rid='r1')
        assert reused is False and name == FRESH_NAME
        assert len(eng.created) == 1

    def test_acquire_exception_degrades_to_fresh_spawn(self):
        eng = _fake_engine(warm_raises=RuntimeError('engine exploded'))
        _, reused, name = acquire_compressor_agent(
            eng, agent_class='Compressor', reuse_name=COMPRESSOR_WARM, fallback_name=FRESH_NAME,
            task='t', caller='Maine', rid='r1')
        assert reused is False and name == FRESH_NAME
        assert len(eng.created) == 1


# ── 3. Engine-level warm acquire (Phase 1) ───────────────────────────────────

import threading  # noqa: E402
import time  # noqa: E402

import agent_cascade.compressor_reuse as compressor_reuse  # noqa: E402
import agent_cascade.security_reuse as security_reuse  # noqa: E402
from agent_cascade.agent_instance import AgentInstance, AgentState  # noqa: E402
from agent_cascade.compression.agent_invoker import COMPRESSOR_WARM_NAME  # noqa: E402
from agent_cascade.llm.schema import Message, SYSTEM, USER, ASSISTANT  # noqa: E402

import agent_cascade.compression.agent_invoker as agent_invoker  # noqa: E402
from unittest.mock import patch  # noqa: E402


def _make_warm_compressor(name=COMPRESSOR_WARM_NAME, dirty_tail=False):
    """A clean, eligible warm Compressor. dirty_tail=True adds a stale [user, assistant] tail
    so tests can assert the reuse reset drops it while keeping conversation[0]."""
    conversation = [Message(role=SYSTEM, content='COMPRESSOR_SYS_PREFIX')]
    if dirty_tail:
        conversation += [Message(role=USER, content='old task'),
                         Message(role=ASSISTANT, content='old summary')]
    inst = AgentInstance(
        instance_name=name,
        agent_class='Compressor',
        conversation=conversation,
        created_at=time.monotonic(),
        last_activity=time.monotonic() - 60.0,  # well past the idle epsilon
        latest_marker_index=-1,
    )
    inst.freeze_system_prompt()
    return inst


def _make_pool(inst=None):
    """Minimal fake pool exposing exactly what _acquire_reusable_system_agent touches.
    Fake pool deliberately has NO .lifecycle attribute (mirrors a real AgentPool)."""
    pool = MagicMock()
    pool.instances = {inst.instance_name: inst} if inst else {}
    pool.message_queues = {}
    exec_obj = MagicMock()
    exec_obj._state_lock = threading.RLock()
    exec_obj.active_stack = []
    pool._execution = exec_obj
    pool.is_instance_halted.return_value = False
    pool.is_instance_terminated.return_value = False
    return pool


def _make_engine(pool):
    from agent_cascade.execution_engine import ExecutionEngine
    engine = ExecutionEngine(pool)
    engine._update_webui_state = MagicMock()
    engine.stream_publisher = MagicMock()
    return engine


def _acquire(engine, name=COMPRESSOR_WARM_NAME, task='summarize', caller='Maine', rid='r1',
             agent_class='Compressor'):
    return engine._acquire_reusable_system_agent(
        agent_class=agent_class, instance_name=name, task=task, caller=caller, rid=rid)


class TestGateRejectReasonSink:
    """The shared reuse gate must record WHY it missed via the ``reject_reason_out`` sink, and
    the bounded-wait treats transient reasons differently from permanent ones. Drives the real
    ``_acquire_reusable_system_agent`` (gate boundary), not the acquire helper."""

    def setup_method(self):
        compressor_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()

    @staticmethod
    def _gate(warm, rid='caller_rid'):
        from agent_cascade.reuse_reason import is_transient
        engine = _make_engine(_make_pool(warm))
        sink = []
        got = engine._acquire_reusable_system_agent(
            agent_class='Compressor', instance_name=COMPRESSOR_WARM_NAME,
            task='summarize', caller='Maine', rid=rid, reject_reason_out=sink)
        return got, (sink[0] if sink else None), is_transient

    def test_missing_gate_records_distinct_non_none_reason(self):
        # A miss must record EXACTLY one reason (sink appended once) — never None/empty.
        warm = _make_warm_compressor()
        warm.agent_class = 'Admin'  # permanent: another class owns the fixed name
        got, reason, _ = self._gate(warm)
        assert got is None
        assert reason is not None, 'a miss must record a reason in the sink'
        from agent_cascade.reuse_reason import ReuseRejectReason
        assert reason == ReuseRejectReason.CLASS_MISMATCH

    def test_transient_vs_permanent_classification(self):
        from agent_cascade.reuse_reason import ReuseRejectReason, is_transient
        assert is_transient(ReuseRejectReason.CLAIM_HELD) is True
        assert is_transient(ReuseRejectReason.LIVE_LLM_STREAM) is True
        assert is_transient(ReuseRejectReason.CLASS_MISMATCH) is False

    def test_claim_held_miss_is_transient(self):
        # Concurrent holder owns the claim -> CLAIM_HELD, worth bounded-waiting on.
        warm = _make_warm_compressor()
        compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, 'owner_rid')
        got, reason, is_transient = self._gate(warm)
        assert got is None
        assert reason is not None and is_transient(reason) is True

    def test_live_stream_miss_is_transient(self):
        # Eligible warm instance still mid-read (reader Event present-and-unset) -> LIVE_LLM_STREAM,
        # transient: the bounded wait must retry rather than fresh-spawn.
        warm = _make_warm_compressor()
        warm._stream_reader_done = threading.Event()  # present-and-unset => in flight
        got, reason, is_transient = self._gate(warm)
        assert got is None
        assert reason is not None and is_transient(reason) is True

    def test_class_mismatch_miss_is_permanent(self):
        # Wrong owner class can only be fixed by a fresh seed -> permanent, stop-early.
        warm = _make_warm_compressor()
        warm.agent_class = 'Admin'
        got, reason, is_transient = self._gate(warm)
        assert got is None
        assert reason is not None and is_transient(reason) is False


class TestEngineWarmAcquireCompressor:
    def setup_method(self):
        compressor_reuse._clear_all()
        security_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()
        security_reuse._clear_all()

    def test_seed_on_miss_then_reuse(self):
        warm = _make_warm_compressor()
        engine = _make_engine(_make_pool(None))          # empty pool → seed path
        created = []
        engine._create_system_agent = lambda **kw: (created.append(kw), warm)[1]
        got = _acquire(engine, task='TASK_A')
        assert got is not None and got[1] is False and got[2] == COMPRESSOR_WARM_NAME
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) == 'r1'  # handed to caller
        compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'r1')  # caller's finally
        # Second op: warm instance now exists in the pool under the fixed name.
        engine.pool.instances[COMPRESSOR_WARM_NAME] = warm
        got2 = _acquire(engine, task='TASK_B', rid='r2')
        assert got2 is not None and got2[1] is True
        assert got2[0] is warm and got2[2] == COMPRESSOR_WARM_NAME
        assert len(created) == 1  # seeded exactly once; second op reused

    def test_claims_land_in_compressor_registry_not_security(self):
        engine = _make_engine(_make_pool(_make_warm_compressor()))
        assert _acquire(engine) is not None
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) == 'r1'
        assert security_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None

    def test_claim_held_returns_none_and_leaves_instance_untouched(self):
        warm = _make_warm_compressor()
        before = list(warm.conversation)
        compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, 'owner_rid')  # concurrent op holds it
        engine = _make_engine(_make_pool(warm))
        assert _acquire(engine, rid='caller_rid') is None  # FIFO fallback → caller spawns fresh
        assert warm.conversation == before               # never mutated by the loser
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) == 'owner_rid'  # not freed

    def test_wrong_class_instance_releases_claim(self):
        warm = _make_warm_compressor()
        warm.agent_class = 'Admin'  # another class owns the fixed name
        engine = _make_engine(_make_pool(warm))
        assert _acquire(engine) is None
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None  # never wedged

    @pytest.mark.blackbox_exempt('JWB: reuse reset clears private _state_label/_generate_cfg_override with no public accessor; conversation/max_turns effects asserted publicly')
    def test_reuse_reset_keeps_conversation0_identity_and_drops_stale_tail(self):
        warm = _make_warm_compressor(dirty_tail=True)
        sys0 = warm.conversation[0]
        warm._state_label = 'stale-state-label'  # must be cleared so warm KV cache is kept
        warm.max_turns = 99
        warm._generate_cfg_override = {'stale': True}
        engine = _make_engine(_make_pool(warm))
        got = _acquire(engine, task='NEW_TASK')
        assert got is not None
        assert warm.conversation[0] is sys0                 # prefix-cache win: same object
        assert warm.conversation[-1].role == USER
        assert 'NEW_TASK' in warm.conversation[-1].content
        assert len(warm.conversation) == 2                  # stale tail dropped
        assert warm._state_label is None                    # warm-KV [STATE_RESTORE_SKIP] branch
        assert warm.max_turns is None and warm._generate_cfg_override is None  # caller re-applies

    def test_warm_hit_sets_restricted_shell_pinned(self):
        # Plan §3b caveat, ACCEPT-AND-PIN (build review F-2): the reuse reset sets
        # inst.restricted_shell = True unconditionally (engine/system_agent.py), so a warm
        # Compressor inherits this Security-only flag. It is INERT for the tool-less Compressor
        # (it never builds a shell/tool registry), so the plan's recommendation is to accept it;
        # pinned here so any future change to that line is a deliberate, test-visible decision.
        warm = _make_warm_compressor()
        assert warm.restricted_shell is False  # fresh instances start unrestricted
        engine = _make_engine(_make_pool(warm))
        got = _acquire(engine, task='T')
        assert got is not None and got[1] is True           # warm hit
        assert warm.restricted_shell is True


# ── 4. Invoker wiring (Phase 1) ──────────────────────────────────────────────


def _invoker_pool():
    pool = MagicMock()
    pool.stopped = False
    pool.instance_state = {}
    pool._execution._state_lock = threading.RLock()
    return pool


def _call_compression(pool, *, enabled, warm_result=None):
    """One invoke_compression_agent run with transport + config plumbing mocked."""
    with patch.object(agent_invoker, 'COMPRESSOR_REUSE_ENABLED', enabled), \
            patch.object(agent_invoker, '_ensure_compressor_loaded'), \
            patch('agent_cascade.execution_engine.ExecutionEngine') as EE, \
            patch.object(agent_invoker, '_configure_compressor_instance') as cfg, \
            patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                         return_value=('## Objective\n- SUMMARY', '')) as x, \
            patch.object(compressor_reuse, 'acquire_compressor_agent',
                         return_value=warm_result) as acq, \
            patch.object(compressor_reuse, 'release_claim') as rel:
        result = agent_invoker.invoke_compression_agent(pool, [MagicMock()], caller_name='Maine')
    return result, EE, acq, cfg, x, rel


class TestInvokerCompressionWiring:
    def setup_method(self):
        compressor_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()

    @pytest.mark.blackbox_exempt('JWB: patches sit at LLM-transport (_execute_compressor_and_extract_summary), engine-construction, and compressor-config boundaries; asserts are return values, warm-instance identity, state key, and claim_holder')
    def test_flag_off_never_touches_warm_path(self):
        # Kill-switch OFF (explicit fallback via AGENT_CASCADE_COMPRESSOR_REUSE=0; no longer the
        # default): no warm attempt at all; fresh name per op, exactly as pre-feature.
        pool = _invoker_pool()
        with patch.object(agent_invoker, 'COMPRESSOR_REUSE_ENABLED', False), \
                patch.object(agent_invoker, '_ensure_compressor_loaded'), \
                patch('agent_cascade.execution_engine.ExecutionEngine') as EE, \
                patch.object(agent_invoker, '_configure_compressor_instance'), \
                patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                             return_value=('## Objective\n- SUMMARY', '')) as x:
            agent_invoker.invoke_compression_agent(pool, [MagicMock()], caller_name='Maine')
        assert x.call_count == 1
        EE.return_value._acquire_reusable_system_agent.assert_not_called()
        fresh_name = EE.return_value._create_system_agent.call_args.kwargs['instance_name']
        assert fresh_name.startswith('Compressor_') and fresh_name != COMPRESSOR_WARM_NAME
        assert x.call_args.args[3] == fresh_name          # state key = fresh name
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None

    @pytest.mark.blackbox_exempt('JWB: patches sit at LLM-transport (_execute_compressor_and_extract_summary), engine-construction, and compressor-config boundaries; asserts are return values, warm-instance identity, state key, and claim_holder')
    def test_flag_on_warm_hit_reapplies_config_and_state_key(self):
        pool = _invoker_pool()
        warm = _make_warm_compressor()
        warm.max_turns = None               # exactly the post-reset state the engine leaves
        warm._generate_cfg_override = None
        result, EE, acq, cfg, x, rel = _call_compression(
            pool, enabled=True, warm_result=(warm, True, COMPRESSOR_WARM_NAME))
        assert result == ('## Objective\n- SUMMARY', '')
        assert x.call_count == 1
        assert acq.call_args.args[2] == COMPRESSOR_WARM_NAME   # warm name passed to the helper
        cfg.assert_called_once()                                # config re-applied after reset
        assert x.call_args.args[2] is warm                      # the WARM instance ran
        assert x.call_args.args[3] == COMPRESSOR_WARM_NAME      # state key re-pointed to warm
        assert warm.max_turns == agent_invoker.COMPRESSOR_AGENT_MAX_TURNS
        rel.assert_called_once_with(COMPRESSOR_WARM_NAME, acq.call_args.args[6])

    @pytest.mark.blackbox_exempt('JWB: patches sit at LLM-transport (_execute_compressor_and_extract_summary), engine-construction, and compressor-config boundaries; asserts are return values, warm-instance identity, state key, and claim_holder')
    def test_warm_claim_released_in_finally_on_hard_failure(self):
        pool = _invoker_pool()
        with patch.object(agent_invoker, 'COMPRESSOR_REUSE_ENABLED', True), \
                patch.object(agent_invoker, '_ensure_compressor_loaded'), \
                patch('agent_cascade.execution_engine.ExecutionEngine'), \
                patch.object(agent_invoker, '_configure_compressor_instance'), \
                patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                             side_effect=RuntimeError('infra exploded')) as x, \
                patch.object(compressor_reuse, 'acquire_compressor_agent',
                             return_value=(_make_warm_compressor(), True, COMPRESSOR_WARM_NAME)), \
                patch.object(compressor_reuse, 'release_claim') as rel:
            with pytest.raises(RuntimeError):
                agent_invoker.invoke_compression_agent(pool, [MagicMock()], caller_name='Maine')
        rel.assert_called_once()   # finally released even though the run raised

    @pytest.mark.blackbox_exempt('JWB: patches sit at LLM-transport (_execute_compressor_and_extract_summary), engine-construction, and compressor-config boundaries; asserts are return values, warm-instance identity, state key, and claim_holder')
    def test_consolidation_warm_hit_reapplies_config(self):
        pool = _invoker_pool()
        warm = _make_warm_compressor()
        warm.max_turns = None
        warm._generate_cfg_override = None
        with patch.object(agent_invoker, 'COMPRESSOR_REUSE_ENABLED', True), \
                patch.object(agent_invoker, '_ensure_compressor_loaded'), \
                patch('agent_cascade.execution_engine.ExecutionEngine'), \
                patch.object(agent_invoker, '_configure_compressor_instance') as cfg, \
                patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                             return_value=('CONSOLIDATED', '')) as x, \
                patch.object(compressor_reuse, 'acquire_compressor_agent',
                             return_value=(warm, True, COMPRESSOR_WARM_NAME)), \
                patch.object(compressor_reuse, 'release_claim') as rel:
            summary, _ = agent_invoker.invoke_consolidation_agent(
                pool, ['S1', 'S2'], caller_name='Maine')
        assert summary == 'CONSOLIDATED'
        cfg.assert_called_once()
        assert x.call_args.args[2] is warm and x.call_args.args[3] == COMPRESSOR_WARM_NAME
        assert warm.max_turns == agent_invoker.COMPRESSOR_AGENT_MAX_TURNS
        rel.assert_called_once()


# ── 5. Reviewer warm wiring (Phase 2) ────────────────────────────────────────


def _call_reviewer(pool, *, enabled, warm_result=None, exec_side_effect=None, exec_return=('{"is_pass": true, "missing_items": []}', '')):
    with patch.object(agent_invoker, 'COMPRESSOR_REUSE_ENABLED', enabled), \
            patch.object(agent_invoker, '_ensure_compressor_loaded'), \
            patch('agent_cascade.execution_engine.ExecutionEngine'), \
            patch.object(agent_invoker, '_configure_reviewer_instance') as cfg, \
            patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                         side_effect=exec_side_effect, return_value=exec_return if exec_side_effect is None else None) as x, \
            patch.object(compressor_reuse, 'acquire_compressor_agent',
                         return_value=warm_result) as acq, \
            patch.object(compressor_reuse, 'release_claim') as rel:
        try:
            result = agent_invoker.invoke_compaction_reviewer(pool, 'IN', 'OUT', 'Maine')
        except RuntimeError as e:
            result = e
    return result, acq, cfg, x, rel


class TestInvokerReviewerWiring:
    def setup_method(self):
        compressor_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()

    @pytest.mark.blackbox_exempt('JWB: patches sit at LLM-transport (_execute_compressor_and_extract_summary), engine-construction, and compressor-config boundaries; asserts are return values, warm-instance identity, state key, and claim_holder')
    def test_flag_on_warm_hit_is_toolless_single_shot(self):
        pool = _invoker_pool()
        warm = _make_warm_compressor(name='CompressorReviewer_warm')
        warm.max_turns = 99                       # stale budget from a previous config
        warm._generate_cfg_override = {'disabled_tools': []}  # stale: tools enabled
        result, acq, cfg, x, rel = _call_reviewer(
            pool, enabled=True, warm_result=(warm, True, 'CompressorReviewer_warm'))
        assert result == (True, [])               # JSON is_pass verdict parsed normally
        assert acq.call_args.args[2] == 'CompressorReviewer_warm'   # distinct warm name
        cfg.assert_called_once()                   # tool-less config re-applied after reset
        assert x.call_args.args[2] is warm
        assert x.call_args.args[3] == 'CompressorReviewer_warm'
        assert warm.max_turns == agent_invoker.COMPACTION_REVIEWER_MAX_TURNS  # stays 1

    @pytest.mark.blackbox_exempt('JWB: patches sit at LLM-transport (_execute_compressor_and_extract_summary), engine-construction, and compressor-config boundaries; asserts are return values, warm-instance identity, state key, and claim_holder')
    def test_flag_off_spawns_fresh_reviewer_per_launch(self):
        # Kill-switch OFF (the default): real helper runs, warm path never attempted, fresh
        # per-launch reviewer name — identical to today.
        pool = _invoker_pool()
        with patch.object(agent_invoker, 'COMPRESSOR_REUSE_ENABLED', False), \
                patch.object(agent_invoker, '_ensure_compressor_loaded'), \
                patch('agent_cascade.execution_engine.ExecutionEngine') as EE, \
                patch.object(agent_invoker, '_configure_reviewer_instance'), \
                patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                             return_value=('{"is_pass": true, "missing_items": []}', '')) as x:
            result = agent_invoker.invoke_compaction_reviewer(pool, 'IN', 'OUT', 'Maine')
        assert result == (True, [])
        EE.return_value._acquire_reusable_system_agent.assert_not_called()
        fresh = EE.return_value._create_system_agent.call_args.kwargs['instance_name']
        assert fresh != 'CompressorReviewer_warm' and fresh.startswith('CompressionReviewer_')
        assert x.call_args.args[3] == fresh
        assert compressor_reuse.claim_holder('CompressorReviewer_warm') is None

    @pytest.mark.blackbox_exempt('JWB: patches sit at LLM-transport (_execute_compressor_and_extract_summary), engine-construction, and compressor-config boundaries; asserts are return values, warm-instance identity, state key, and claim_holder')
    def test_failopen_contract_preserved_and_claim_released(self):
        # Infra failure still raises RuntimeError (so the caller's gate fail-opens) and the
        # warm claim is still released in finally.
        pool = _invoker_pool()
        result, acq, cfg, x, rel = _call_reviewer(
            pool, enabled=True, warm_result=(_make_warm_compressor(name='CompressorReviewer_warm'),
                                             True, 'CompressorReviewer_warm'),
            exec_side_effect=RuntimeError('reviewer infra down'))
        assert isinstance(result, RuntimeError) and 'Compaction review failed' in str(result)
        rel.assert_called_once()

    def test_summarizer_claim_held_does_not_block_reviewer(self):
        # Distinct claims are the point: compressor warm held + reviewer warm free → the
        # reviewer wiring uses the reviewer name regardless (registry-level independence is
        # pinned in TestClaimRegistry; this pins the invoker passes the reviewer name).
        compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, 'r_other')
        try:
            pool = _invoker_pool()
            result, acq, cfg, x, rel = _call_reviewer(
                pool, enabled=True, warm_result=(object(), True, 'CompressorReviewer_warm'))
            assert acq.call_args.args[2] == 'CompressorReviewer_warm'
            assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) == 'r_other'  # untouched
        finally:
            compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'r_other')


# ── 6. §3f warm consolidation session — no-drop re-interrogation ─────────────

from agent_cascade.compressor_reuse import (  # noqa: E402
    WarmCompressorSession, acquire_warm_consolidation)
from agent_cascade.compression.agent_invoker import (  # noqa: E402
    _build_consolidation_prompt, _preserve_items_instruction)
from agent_cascade.compression.core import _validate_and_reconsolidate  # noqa: E402
from agent_cascade.prompts.dna import END_MARKER_INSTRUCTION  # noqa: E402
from agent_cascade.settings import COMPRESSION_REVIEW_MAX_RETRIES  # noqa: E402

_GATE_KW = dict(
    agent_pool=None,  # per-test MagicMock(stopped=False)
    target_agent_name='Target',
    summaries_to_consolidate=['S1', 'S2'],
    summary_spans=[(None, None), (None, None)],
    initial_summary='INITIAL',
)


class TestWarmSessionRefine:
    """(a) No-drop retention through the REAL engine continuation method."""

    def setup_method(self):
        compressor_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()

    @pytest.mark.blackbox_exempt('JWB: _reset_terminated_compressor_for_retry stubbed at the retry boundary; append-only effect asserted via conversation identity/length, transport via returned summary')
    def test_refine_appends_only_keeps_full_context(self):
        warm = _make_warm_compressor()
        warm.append_message(Message(role=USER, content='ORIG_CONSOLIDATION_TASK'))
        warm.append_message(Message(role=ASSISTANT, content='REJECTED_SUMMARY'))
        assert len(warm.conversation) == 3  # sys + task + rejected answer
        task0, rejected0 = warm.conversation[1], warm.conversation[2]

        pool = _make_pool(warm)
        rid = 'r_sess'
        assert compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, rid)
        engine = _make_engine(pool)
        sess = WarmCompressorSession(warm, COMPRESSOR_WARM_NAME, rid, engine, pool, 'Maine')
        # Patch at the agent_invoker module boundary (where the helpers are looked up).
        with patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                          return_value=('FIXED_SUMMARY', 'cap')), \
                patch.object(agent_invoker, '_reset_terminated_compressor_for_retry'):
            res = sess.refine(['BUG_0330'])
        assert res == ('FIXED_SUMMARY', 'cap')
        # Append-only: original task + rejected summary still present, one new user turn.
        assert len(warm.conversation) == 4
        assert warm.conversation[1] is task0 and warm.conversation[2] is rejected0
        assert warm.conversation[-1].role == USER
        corr = warm.conversation[-1].content
        assert 'BUG_0330' in corr and 'MUST retain them verbatim' in corr
        assert END_MARKER_INSTRUCTION in corr  # output contract preserved (§3f F-3)
        # Append-only length/identity above proves no reset ran; claim kept for the session.
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) == rid

    def test_refine_refused_after_claim_lost(self):
        # A session whose claim was freed (e.g. stale finally) must not mutate the instance.
        warm = _make_warm_compressor()
        warm.append_message(Message(role=USER, content='TASK'))
        warm.append_message(Message(role=ASSISTANT, content='ANSWER'))
        before = list(warm.conversation)
        rid = 'r_lost'
        assert compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, rid)
        compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, rid)  # externally wedged loose
        engine = _make_engine(_make_pool(warm))
        sess = WarmCompressorSession(warm, COMPRESSOR_WARM_NAME, rid, engine, _make_pool(warm), 'Maine')
        assert sess.refine(['x']) is None
        assert warm.conversation == before

    def test_release_is_idempotent(self):
        rid = 'r_rel'
        assert compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, rid)
        sess = WarmCompressorSession(object(), COMPRESSOR_WARM_NAME, rid, None, None, 'Maine')
        sess.release()
        sess.release()
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None
        assert sess.refine(['x']) is None  # refined after release → refused


class _CountingSession:
    """Explicit-method stub (never MagicMock: auto-attrs would fake the session protocol)."""

    def __init__(self, outputs=None):
        self._outputs = list(outputs or [])
        self.refines = 0

    def refine(self, preserve_items):
        self.refines += 1
        if self._outputs:
            return self._outputs.pop(0)
        return ('ROUND' + str(self.refines), '')


class TestGateWarmSessionLoop:
    """(b) loop bound + best-so-far semantics with a warm session, (c) flag-OFF identity."""

    def _run(self, *, warm_session, review_fn, retries=2, cons_return=('CONSOLIDATED', '')):
        pool = MagicMock(stopped=False)
        pool.settings.compression_review_max_retries = retries
        cons_calls, review_calls = [], []

        def _cons(**kw):
            cons_calls.append(kw)
            return cons_return

        def _review(**kw):
            review_calls.append(kw)
            return review_fn(**kw)

        with patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', True), \
                patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent',
                      side_effect=_cons), \
                patch('agent_cascade.compression.agent_invoker.invoke_compaction_reviewer',
                      side_effect=_review):
            result, _ = _validate_and_reconsolidate(
                **{**_GATE_KW, 'agent_pool': pool, 'warm_session': warm_session})
        return result, cons_calls, review_calls

    def test_warm_refine_respects_loop_bound_and_beats_fresh_path(self):
        sess = _CountingSession()
        # INITIAL: 3 flagged; warm rounds: 2 then 2 (tie → latest wins the best-so-far slot).
        def review(**kwargs):
            counts = {'INITIAL': 3, 'ROUND1': 2, 'ROUND2': 2}
            return (False, ['i%d' % n for n in range(counts[kwargs['outgoing_summary']])])
        result, cons_calls, review_calls = self._run(warm_session=sess, review_fn=review, retries=3)  # 3 total rounds (BUG_0487) => 2 warm rounds
        assert result == 'ROUND2'                 # best-so-far semantics unchanged (ties → latest)
        assert sess.refines == 2                  # == COMPRESSION_REVIEW_MAX_RETRIES, not exceeded
        assert cons_calls == []                   # warm healthy → fresh-respawn never used
        assert len(review_calls) == 3             # INITIAL + both warm rounds reviewed

    def test_bound_matches_production_setting(self):
        sess = _CountingSession()
        result, mc, mr = self._run(warm_session=sess, review_fn=lambda **kw: (False, ['x']),
                                   retries=COMPRESSION_REVIEW_MAX_RETRIES)
        assert sess.refines == COMPRESSION_REVIEW_MAX_RETRIES - 1  # N total rounds => N-1 warm refines (BUG_0487)

    @pytest.mark.blackbox_exempt('JWB: gate collaborators patched at invoker boundary; asserts are result, refine count, and fresh-branch preserve_items')
    def test_warm_degrade_falls_back_to_fresh_respawn(self):
        # First refine unusable → this AND remaining retries take the byte-identical fresh path.
        class _DeadSession(_CountingSession):
            def refine(self, preserve_items):
                self.refines += 1
                return None
        sess = _DeadSession()
        seen = []

        def cons(**kwargs):
            seen.append(kwargs.get('preserve_items'))
            return ('FRESH_ROUND', '')
        pool = MagicMock(stopped=False)
        pool.settings.compression_review_max_retries = 3  # 3 total rounds => 2 fresh retries (BUG_0487)
        with patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', True), \
                patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent',
                      side_effect=cons) as mc, \
                patch('agent_cascade.compression.agent_invoker.invoke_compaction_reviewer',
                      side_effect=lambda **kw: (False, ['a'])) as mr:
            result, _ = _validate_and_reconsolidate(
                **{**_GATE_KW, 'agent_pool': pool, 'warm_session': sess})
        assert result == 'FRESH_ROUND'            # best-so-far updated by fresh round (tie→latest)
        assert sess.refines == 1                  # degrades permanently after first failure
        assert seen == [['a'], ['a']]             # both retries take the fresh branch, pinning preserve_items

    @pytest.mark.blackbox_exempt('JWB: kill-switch flag patched at module boundary; asserts are acquire return None, registry untouched, and fresh-branch preserve_items')
    def test_flag_off_acquire_returns_none_and_gate_takes_fresh_branch(self):
        # (c) Kill-switch OFF: session open short-circuits before touching the registry, and the
        # gate behaves exactly like the pre-BUG_0330 code (fresh respawn with preserve_items).
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', False):
            assert acquire_warm_consolidation(MagicMock(), ['S1'], 'Caller') is None
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None  # registry untouched
        seen = []

        def cons(**kwargs):
            seen.append(kwargs.get('preserve_items'))
            return ('FRESH', '')
        pool = MagicMock(stopped=False)
        pool.settings.compression_review_max_retries = 2  # 2 total rounds => 1 fresh retry (BUG_0487)
        with patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', True), \
                patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent',
                      side_effect=cons) as mc, \
                patch('agent_cascade.compression.agent_invoker.invoke_compaction_reviewer',
                      side_effect=lambda **kw: (False, ['z'])):
            result, _ = _validate_and_reconsolidate(**{**_GATE_KW, 'agent_pool': pool})  # no session
        assert result == 'FRESH'
        assert seen == [['z']]
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None

    @pytest.mark.blackbox_exempt('JWB: pure prompt builders have no lighter public caller; determinism and preserve-wording mapping asserted directly')
    def test_shared_builders_are_deterministic_and_pinned(self):
        # Single-source prompt builders (§3f): byte-identical repeats + preserve wording in both.
        p1 = _build_consolidation_prompt(['S1', 'S2'], None)
        p2 = _build_consolidation_prompt(['S1', 'S2'], None)
        assert p1 == p2 and 'MUST retain them verbatim' not in p1
        p3 = _build_consolidation_prompt(['S1'], None, ['KEEP_ME'])
        assert p3 != p1 and 'MUST retain them verbatim' in p3 and 'KEEP_ME' in p3
        assert _preserve_items_instruction([]) == '' and _preserve_items_instruction(None) == ''
        assert 'KEEP_ME' in _preserve_items_instruction([' KEEP_ME '])


class TestSessionAcquireForeignClaim:
    """(d) A foreign held claim must not wedge warm consolidation — no-drop never starves."""

    def setup_method(self):
        compressor_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()

    def test_foreign_claim_held_returns_none_foreign_kept_instance_untouched(self):
        warm = _make_warm_compressor()
        warm.append_message(Message(role=USER, content='TASK'))
        warm.append_message(Message(role=ASSISTANT, content='ANSWER'))
        before = list(warm.conversation)
        assert compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, 'foreign_rid')
        # BUG_0340 added a bounded held-claim wait; pin it to 0 so this foreign-held test stays
        # on the immediate fresh-spawn fallback (and does not block for the default window).
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', True), \
                patch.object(compressor_reuse, 'COMPRESSOR_REUSE_CLAIM_WAIT_SECONDS', 0.0):
            sess = acquire_warm_consolidation(_make_pool(warm), ['S1', 'S2'], 'Caller',
                                              marker_time_ranges=[(None, None), (None, None)])
        assert sess is None                       # caller degrades to today's fresh path
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) == 'foreign_rid'  # no cross-free
        assert warm.conversation == before        # never mutated by the loser
        # No wedge: once the foreign owner releases, the very next call opens a session.
        compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'foreign_rid')
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', True):
            sess2 = acquire_warm_consolidation(_make_pool(warm), ['S1'], 'Caller')
        assert sess2 is not None and sess2.actual_name == COMPRESSOR_WARM_NAME
        sess2.release()
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None

    def test_flag_off_never_touches_registry_or_engine(self):
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', False):
            assert acquire_warm_consolidation(MagicMock(), ['S'], 'C') is None
        # (registry untouched == nothing claimable was ever recorded)
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None


# ── 6b. BUG_0340 — bounded held-claim wait for L2 consolidation ──────────────

def _release_after(delay, name, rid):
    """Background helper: hold-then-release a warm claim to simulate the in-flight op (e.g. an
    L1 base compression) that frees the claim inside the bounded-wait window."""
    time.sleep(delay)
    release_claim(name, rid)


class TestConsolidationClaimWait:
    """BUG_0340: a miss because the warm claim is HELD (transient) is bounded-waited and
    retried, instead of immediately fresh-spawning. A miss on a FREE claim (ineligible) is
    never waited on. The claim-leak lesson is honored on every path: success (held-then-
    release) -> claim clean; window-expiry -> holder's rid intact (no cross-free); free-miss
    -> clean; post-acquire exception -> the except-block rid-guarded release cleans it."""

    def setup_method(self):
        compressor_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()

    def test_held_claim_released_in_window_reuses_warm(self):
        # The headline fix: a concurrent op holds the claim, releases inside the window -> the
        # waiter re-acquires Compressor_warm (KV win preserved) instead of returning None.
        warm = _make_warm_compressor()
        pool = _make_pool(warm)
        assert compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, 'holder_rid')  # in-flight op
        t = threading.Thread(target=_release_after,
                             args=(0.15, COMPRESSOR_WARM_NAME, 'holder_rid'), daemon=True)
        t.start()
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', True), \
                patch.object(compressor_reuse, 'COMPRESSOR_REUSE_CLAIM_WAIT_SECONDS', 3.0):
            sess = acquire_warm_consolidation(pool, ['S1', 'S2'], 'Caller',
                                              marker_time_ranges=[(None, None), (None, None)])
        t.join(timeout=2.0)
        assert sess is not None and sess.actual_name == COMPRESSOR_WARM_NAME  # reused, not fresh
        sess.release()
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None  # claim clean after success

    def test_held_claim_past_window_falls_back_bounded(self):
        # Holder never releases within the window -> None (fresh-spawn signal), but bounded: it
        # must NOT block for the default 60s and must not cross-free the foreign holder's claim.
        warm = _make_warm_compressor()
        warm.append_message(Message(role=USER, content='TASK'))
        warm.append_message(Message(role=ASSISTANT, content='ANSWER'))
        before = list(warm.conversation)
        pool = _make_pool(warm)
        assert compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, 'holder_rid')
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', True), \
                patch.object(compressor_reuse, 'COMPRESSOR_REUSE_CLAIM_WAIT_SECONDS', 0.3):
            t0 = time.monotonic()
            sess = acquire_warm_consolidation(pool, ['S1'], 'Caller')
            elapsed = time.monotonic() - t0
        assert sess is None
        assert elapsed < 2.5                                                 # bounded by the 0.3s window, not the 60s default
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) == 'holder_rid'  # no cross-free
        assert warm.conversation == before                                   # loser never mutates
        compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'holder_rid')   # cleanup

    def test_free_claim_ineligible_returns_immediately_no_wait(self):
        # A miss with a FREE claim (the engine released its own on the ineligible instance) is
        # NOT transient: even a generous window must not be consumed -> immediate fresh-spawn.
        warm = _make_warm_compressor()
        warm.agent_class = 'Admin'           # another class owns the fixed name -> ineligible
        pool = _make_pool(warm)
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', True), \
                patch.object(compressor_reuse, 'COMPRESSOR_REUSE_CLAIM_WAIT_SECONDS', 5.0):
            t0 = time.monotonic()
            sess = acquire_warm_consolidation(pool, ['S1'], 'Caller')
            elapsed = time.monotonic() - t0
        assert sess is None
        assert elapsed < 1.0                                                # far under the 5s window
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None  # engine's own release

    def test_exception_after_acquire_releases_claim(self):
        # The claim-leak lesson's load-bearing path: acquire SUCCEEDS (claim HELD) then a later
        # step throws -> the except's rid-guarded release_claim must free the name or it wedges.
        warm = _make_warm_compressor()
        pool = _make_pool(warm)
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', True), \
                patch.object(compressor_reuse, 'WarmCompressorSession',
                             side_effect=RuntimeError('boom')) as sessm:
            assert acquire_warm_consolidation(pool, ['S1'], 'Caller') is None
        sessm.assert_called_once()  # witness: acquire SUCCEEDED (claim held) then the ctor threw
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None  # no wedge after exception

    def test_zero_window_byte_identity_held_claim_immediate_none(self):
        # COMPRESSOR_REUSE_CLAIM_WAIT_SECONDS = 0 disables the wait: a held claim falls back to
        # None immediately, no sleep, no claim_holder read, no cross-free (byte-identical to today).
        warm = _make_warm_compressor()
        pool = _make_pool(warm)
        assert compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, 'holder_rid')
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_ENABLED', True), \
                patch.object(compressor_reuse, 'COMPRESSOR_REUSE_CLAIM_WAIT_SECONDS', 0.0):
            t0 = time.monotonic()
            sess = acquire_warm_consolidation(pool, ['S1'], 'Caller')
            elapsed = time.monotonic() - t0
        assert sess is None
        assert elapsed < 0.2                                                 # zero window -> no sleep
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) == 'holder_rid'  # no cross-free
        compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'holder_rid')   # cleanup


# ── 7. Re-mint on COMPRESSOR_REUSE_MAX_REUSES (Phase 3) ──────────────────────

from agent_cascade.settings import COMPRESSOR_REUSE_MAX_REUSES  # noqa: E402


class TestRemintReuses:
    def setup_method(self):
        compressor_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()

    def test_default_is_off(self):
        assert COMPRESSOR_REUSE_MAX_REUSES == 0

    def test_max_reuses_zero_never_retires(self):
        warm = _make_warm_compressor()
        engine = _make_engine(_make_pool(warm))
        pool = engine.pool
        pool.instances[COMPRESSOR_WARM_NAME] = warm
        for i in range(4):
            got = compressor_reuse.acquire_compressor_agent(
                engine, 'Compressor', COMPRESSOR_WARM_NAME, 'Compressor_x', 't', 'Maine', f'r{i}')
            assert got[1] is True
            compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, f'r{i}')
        assert COMPRESSOR_WARM_NAME in pool.instances  # no retirement at 0

    def test_re_mints_after_n_reuses(self):
        warm = _make_warm_compressor()
        engine = _make_engine(_make_pool(None))   # empty pool → first call seeds
        pool = engine.pool
        engine._create_system_agent = MagicMock(return_value=warm)
        with patch.object(compressor_reuse, 'COMPRESSOR_REUSE_MAX_REUSES', 2):
            # Seed (not counted) + simulate the registration the real _create_system_agent does.
            got = compressor_reuse.acquire_compressor_agent(
                engine, 'Compressor', COMPRESSOR_WARM_NAME, 'Compressor_x', 't', 'Maine', 'r0')
            assert (got[0], got[1], got[2]) == (warm, False, COMPRESSOR_WARM_NAME)
            compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'r0')
            pool.instances[COMPRESSOR_WARM_NAME] = warm
            # Reuse 1 < 2: kept.
            got = compressor_reuse.acquire_compressor_agent(
                engine, 'Compressor', COMPRESSOR_WARM_NAME, 'Compressor_x', 't', 'Maine', 'r1')
            assert got[1] is True
            compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'r1')
            assert COMPRESSOR_WARM_NAME in pool.instances
            # Reuse 2 == 2: retire the pool slot.
            got = compressor_reuse.acquire_compressor_agent(
                engine, 'Compressor', COMPRESSOR_WARM_NAME, 'Compressor_x', 't', 'Maine', 'r2')
            assert got[1] is True
            compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'r2')
            assert COMPRESSOR_WARM_NAME not in pool.instances
            # Next op re-seeds a brand-new warm instance under the same fixed name.
            fresh = _make_warm_compressor()
            engine._create_system_agent = MagicMock(return_value=fresh)
            got = compressor_reuse.acquire_compressor_agent(
                engine, 'Compressor', COMPRESSOR_WARM_NAME, 'Compressor_x', 't', 'Maine', 'r3')
            assert (got[0], got[1], got[2]) == (fresh, False, COMPRESSOR_WARM_NAME)
            compressor_reuse.release_claim(COMPRESSOR_WARM_NAME, 'r3')


# ── 8. Gate-level claim release across all exit paths (build review F-3) ─────

from agent_cascade import settings as _settings  # noqa: E402
from agent_cascade.agent_pool import AgentPool as _AgentPool  # noqa: E402
from agent_cascade.compression import core as _core  # noqa: E402
from agent_cascade.compression.core import _consolidate_markers  # noqa: E402


def _target_inst(name):
    """Real AgentInstance with enough history that the patched marker indices are valid."""
    inst = _make_warm_compressor(name=name)
    for i in range(8):
        inst.append_message(Message(role=USER, content='msg%d' % i))
    return inst


def _real_session(pool, rid='f3_rid'):
    """Real WarmCompressorSession riding REAL claim-registry state (never a bare MagicMock:
    auto-attrs would fake the held/released distinction). engine._continue_... returns False
    so gate refines degrade to the fresh-respawn branch without LLM plumbing."""
    warm = _make_warm_compressor()
    assert compressor_reuse.try_claim(COMPRESSOR_WARM_NAME, rid)
    engine = MagicMock()
    engine._continue_reusable_system_agent_turn.return_value = False
    return compressor_reuse.WarmCompressorSession(
        warm, COMPRESSOR_WARM_NAME, rid, engine, pool, 'Caller')


class TestConsolidateMarkersClaimRelease:
    """F-3: the ONE finally in _consolidate_markers Phase 2 (core.py) must release a live
    warm claim on every exit: gate pass / retry exhaustion / agent_pool.stopped / exception."""

    def setup_method(self):
        compressor_reuse._clear_all()

    def teardown_method(self):
        compressor_reuse._clear_all()

    def _drive(self, *, target, review_fn, cons_exc=None, stopped=False):
        """Run one _consolidate_markers end-to-end with a live held session claim."""
        pool = _invoker_pool()
        pool.stopped = stopped
        pool.settings.compression_review_max_retries = 2
        pool.get_instance.return_value = _target_inst(target)
        session = _real_session(pool)
        held = []  # observed claim-holder while the gate actually ran
        real_release = compressor_reuse.release_claim  # capture before patching (no recursion)
        def _review(**kw):
            held.append(compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME))
            return review_fn(**kw)
        cons_calls = []

        def _cons(**kw):
            cons_calls.append(kw)
            if cons_exc is not None:
                raise cons_exc
            return ('CONSOLIDATED', '')

        with patch.object(compressor_reuse, 'acquire_warm_consolidation', return_value=session), \
                patch.object(_settings, 'COMPRESSION_CONSOLIDATION_THRESHOLD', 3), \
                patch.object(_core, 'select_markers_for_consolidation',
                             return_value=([2, 5], 8)), \
                patch.object(_core, 'extract_summary_from_marker',
                             return_value='S1'), \
                patch.object(_core, 'get_marker_time_range',
                             return_value=(0.0, 1.0)), \
                patch.object(_AgentPool, 'find_all_marker_indices', return_value=[2, 5, 8]), \
                patch.object(compressor_reuse, 'release_claim',
                             side_effect=real_release) as rel, \
                patch('agent_cascade.compression.agent_invoker.invoke_consolidation_agent',
                      side_effect=_cons), \
                patch('agent_cascade.compression.core.COMPRESSION_REVIEWER_ENABLED', True), \
                patch('agent_cascade.compression.agent_invoker.invoke_compaction_reviewer',
                      side_effect=_review):
            _consolidate_markers(pool, target)
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None  # THE point: no wedge
        assert compressor_reuse.claim_holder(REVIEWER_WARM) is None
        # Claim released exactly once: holder is None after the gate (checked above) and
        # the live held observations prove it was still held during the run.
        return session, held, cons_calls

    def test_pass_path_releases(self):
        session, held, mc = self._drive(
            target='t_pass', review_fn=lambda **kw: (True, []))
        assert held and all(h == 'f3_rid' for h in held)  # claim stayed live during the gate
        session.release()  # idempotent: second release must not raise or cross-free
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None

    def test_retry_exhaustion_releases(self):
        session, held, mc = self._drive(
            target='t_exhaust', review_fn=lambda **kw: (False, ['x']))
        assert len(held) == 2  # 2 total review rounds (1 initial + 1 retry, per BUG_0487; _drive uses setting=2)
        assert all(h == 'f3_rid' for h in held)
        session.release()
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None

    def test_pool_stopped_releases(self):
        session, held, mc = self._drive(
            target='t_stopped', review_fn=lambda **kw: (False, ['x']), stopped=True)
        assert len(held) == 1  # initial review only — retry loop bails on pool.stopped
        session.release()
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None

    def test_consolidation_exception_releases(self):
        session, held, cons_calls = self._drive(
            target='t_exc', review_fn=lambda **kw: (True, []),
            cons_exc=RuntimeError('boom'))
        assert held == []          # never reached the gate
        assert len(cons_calls) == 1  # single Phase-2 attempt, then early return
        session.release()
        assert compressor_reuse.claim_holder(COMPRESSOR_WARM_NAME) is None


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
