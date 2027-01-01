"""Parallel call_agent batch state-reload deferral (plan skip-state-reload-parallel-callagent).

A parent that issues several call_agent tool calls in ONE turn_output has an identical
context across them (no LLM generation between tool calls). Only the FIRST child needs to
arm the parent save, and only the LAST child needs to swap the parent model back in. Non-last
children re-acquire their slot but DEFER the KV restore (keeping _state_label pending); a mid-batch
early exit self-heals at the next turn's _setup_turn.

These tests assert on the OBSERVABLE HTTP-bearing state calls — state_ops.save_state (the
/state/save) and state_ops.restore_state (the /state/load) — NOT on reacquire_after_slot_yield
plumbing call counts (which pass even when the real restore no-ops; see
[[wrong-shape-double-false-pass]] and [[defer-per-item-op-to-last-of-static-batch]]).

The batch is driven through the REAL ExecutionEngine._execute_detected_tools loop so the
single-source-of-truth pre-scan, the per-call flag threading, and the try/finally safety net
are all exercised end-to-end. No LLM, no network: the child runner and the state HTTP layer are
patched; the slot machinery is stubbed at reacquire_for.
"""

import threading
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.execution_engine import ExecutionEngine
from agent_cascade.exceptions import AgentTerminatedError
from agent_cascade.state_ops import kv_save_label, restore_instance_state

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _SimpleInstance:
    """Plain instance double (NOT MagicMock) for the parent under test.

    A bare MagicMock would auto-create _state_label as a truthy stub and _last_endpoint_config
    as a non-dict, silently defeating the save/restore gates. The state machinery walks these
    attributes directly, so they are real. See [[wrong-shape-double-false-pass]].
    """

    def __init__(self, instance_name, agent_class, *, slot_release=None,
                 last_endpoint_config=None, is_terminated=False, nest_depth=0):
        self.instance_name = instance_name
        self.agent_class = agent_class
        self._state_lock = threading.RLock()
        self._last_endpoint_config = last_endpoint_config
        self._state_label = None
        # Stable per-session KV save key birth TS (str, YYYYMMDD_HHMMSS). save_instance_state
        # builds the label as <instance_name>_<kv_birth_ts>; production mints it in __post_init__.
        self.kv_birth_ts = '20260101_000000'
        self._slot_release = slot_release
        self._nest_depth = nest_depth
        self.parent_instance = None
        self._slot_key = None
        self.is_terminated = is_terminated
        # BUG_0778: real forced-compression guard state — the confirmed-rebuild
        # discriminator reads _force_compress_count, and the real guard chain
        # mutates all three under _compression_lock. Pin plain values (a MagicMock
        # would freeze/truthy-poison the discriminator).
        self._compression_lock = threading.RLock()
        self._last_force_compress_time = 0.0
        self._force_compress_count = 0
        self._force_compress_fail_streak = 0
        self._last_force_compress_fail_at = 0.0
        self.compression_summary = None
        self.state = MagicMock(name=f"{instance_name}_state")


_ENDPOINT_CFG = {'state_save_enabled': True, 'api_base': 'http://parent-api', 'model': 'parent-model'}
# Fixed held-endpoint the patched resolver returns, so the full-restore path reaches restore_state.
_HELD_CFG = {'api_base': 'http://parent-api', 'model': 'parent-model'}

CALLER_NAME = 'parent1'
CALLER_CLASS = 'researcher'
SYNC_CHILD_CLASS = 'coder'
ASYNC_CHILD_CLASS = 'ponytail'


def _ca_msg(child_name, child_class, task='do the thing'):
    """A turn_output assistant message carrying one call_agent tool call."""
    return {
        'role': 'assistant',
        'function_call': {
            'name': 'call_agent',
            'arguments': {'instance_name': child_name, 'agent_class': child_class, 'task': task},
        },
        'extra': {'function_id': f'fc_{child_name}'},
    }


def _make_pool(caller, *, allow_parallel=True, real_router=None):
    """Mock AgentPool configured so handle_call_agent reaches the save + routing path.

    Every attribute the code walks is set EXPLICITLY (a MagicMock truthy default would
    defeat a gate; see [[magicmock-engine-defeats-terminal-stop-gate]]).
    """
    pool = MagicMock()
    pool.api_router = real_router if real_router is not None else MagicMock()

    pool.settings = MagicMock()
    pool.settings.allow_parallel_agents = allow_parallel
    pool.settings.max_nesting_depth = 10
    pool.settings.cache_threshold_chars = 10**9
    # BUG_0575: a MagicMock auto-creates these as TRUTHY child mocks, which would make
    # `usage_pct > proactive_threshold` truthy and skip the deferred restore in tests 1-4
    # (which expect it to fire). Pin them to real high floats so compression never fires
    # unless a test explicitly overrides them (see magicmock-pool-setting-truthy-default).
    pool.settings.compression_proactive_threshold = 100.0
    pool.settings.compression_warning_threshold = 100.0
    # BUG_0778: pin the confirmed-rebuild discriminator inputs to real values.
    pool.settings.compression_max_attempts = 100
    pool.settings.compression_force_cooldown = 2.0
    # BUG_0778 follow-up: self-compression ordering is opt-in; pin OFF so the
    # legacy-compressor deferral tests stay explicit. Tests for the self-compression
    # ordering set it True themselves (a MagicMock default is truthy and would silently
    # flip the branch — see magicmock-pool-setting-truthy-default).
    pool.settings.self_compression_enabled = False

    pool.instances = {caller.instance_name: caller}
    pool.get_instance.side_effect = lambda name: pool.instances.get(name)

    def _resolve(name, exclude=None):
        name = name.strip()
        for n in pool.instances:
            if n != exclude and n.lower() == name.lower():
                return n
        return name
    pool._resolve_instance_name.side_effect = _resolve

    # get_template: None for the caller (so the loop skips the disabled-tools block),
    # truthy for child classes (so the unknown-class guard does not reject the spawn).
    def _get_template(agent_class):
        if agent_class == CALLER_CLASS:
            return None
        return MagicMock(name=f'template_{agent_class}')
    pool.get_template.side_effect = _get_template
    pool.list_agents.return_value = [CALLER_CLASS, SYNC_CHILD_CLASS, ASYNC_CHILD_CLASS]

    pool.is_paused.return_value = False
    pool.telemetry = None  # _telemetry() -> None so telemetry blocks skip
    pool._mark_activity = MagicMock(return_value=None)
    pool.register_async_call = MagicMock()
    pool.get_conversation.return_value = None

    # P2 stacked-name guard iterates this — must be a real empty list.
    pool._execution.active_stack = []
    pool._execution._state_lock = threading.RLock()
    return pool


def _make_engine(pool, caller):
    """Real ExecutionEngine with the heavy loop methods stubbed; real state machinery kept."""
    engine = ExecutionEngine(pool)
    engine.compression_handler = None  # skip the assemble_tool_result block
    engine._append_and_log = lambda *a, **k: None
    engine._cache_tool_output = lambda *a, **k: None
    engine._rebuild_working_set = lambda *a, **k: None
    engine._resolve_placeholders = lambda args, iname, tool: args
    engine._cache_tool_args = lambda *a, **k: None
    engine._release_slot = lambda *a, **k: None
    engine._is_suspended_by_compression = lambda name: False
    engine._is_stopped = lambda name: False
    engine._wait_for_compression_to_clear = lambda name: True
    # Re-acquire the slot without touching the real FIFO (the deferral/restore logic is what we test).
    engine.reacquire_for = lambda instance, holder_name, context='reacquire': True
    # _is_terminal_stop is the loop's early-exit gate — default False (no early exit).
    engine._is_terminal_stop = lambda name: False
    return engine


def _run_batch(engine, caller, turn_output):
    engine._execute_detected_tools(
        instance=caller, inst_name=CALLER_NAME,
        turn_output=turn_output, messages=[], llm_messages=[], response=[])


def _state_ops_patches():
    """Patch the three state_ops seams: the two HTTP calls + the held-endpoint resolver."""
    save = patch('agent_cascade.state_ops.save_state',
                 side_effect=lambda api_base, model, name, label=None: label if label is not None else name)
    restore = patch('agent_cascade.state_ops.restore_state', return_value=True)
    resolve = patch('agent_cascade.state_ops.resolve_held_endpoint', return_value=_HELD_CFG)
    return save, restore, resolve


def _child_runner_patch():
    return patch('agent_cascade.child_runner.run_child_core', return_value='child done')


def _probe_pending_restore(caller, rs):
    """Public drive observing the consume-once pending label (no private read).

    Calls the public ``restore_instance_state`` inside the patch context:
    a pending label fires the boundary ``restore_state`` once with the
    stable ``kv_save_label`` and returns True; a consumed label returns
    False with no boundary call. Returns (result, boundary_delta,
    restore_label_arg or None).
    """
    before = rs.call_count
    result = restore_instance_state(caller, held_endpoint_cfg=dict(_HELD_CFG))
    delta = rs.call_count - before
    label_arg = rs.call_args[0][2] if delta else None
    return result, delta, label_arg


def _assert_label_consumed(caller, rs):
    result, delta, _label = _probe_pending_restore(caller, rs)
    assert result is False and delta == 0, (
        f'pending label must be consumed by the batch restore: probe fired '
        f'{delta} extra restore(s), result={result!r}')


def _assert_label_consumed_from_probe(caller, probe):
    result, delta, _label = probe
    assert result is False and delta == 0, (
        f'pending label must be consumed by the batch restore: probe fired '
        f'{delta} extra restore(s), result={result!r}')


def _assert_label_pending_from_probe(caller, probe):
    result, delta, label_arg = probe
    assert result is True and delta == 1, (
        f'pending label must survive for the next-turn self-heal: probe '
        f'fired {delta} restore(s), result={result!r}')
    assert label_arg == kv_save_label(caller), (
        f'pending label must be the stable per-session label, got {label_arg!r}')


def _assert_label_pending(caller, rs):
    result, delta, label_arg = _probe_pending_restore(caller, rs)
    assert result is True and delta == 1, (
        f'pending label must survive for the next-turn self-heal: probe '
        f'fired {delta} restore(s), result={result!r}')
    assert label_arg == kv_save_label(caller), (
        f'pending label must be the stable per-session label, got {label_arg!r}')


# ---------------------------------------------------------------------------
# Test 1: multi-SYNC batch → save ONCE, /state/load EXACTLY ONCE after the last child
# ---------------------------------------------------------------------------


def test_multi_sync_batch_saves_once_and_loads_once():
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)  # force SYNC for both children
    engine = _make_engine(pool, caller)

    turn_output = [
        _ca_msg('childA', SYNC_CHILD_CLASS),
        _ca_msg('childB', SYNC_CHILD_CLASS),
    ]

    save, restore, resolve = _state_ops_patches()
    with save as sv, restore as rs, resolve, _child_runner_patch():
        _run_batch(engine, caller, turn_output)
        # The last child's full restore consumed the label (probe: no re-fire).
        _assert_label_consumed(caller, rs)

    assert sv.call_count == 1, f"parent save must fire ONCE (first child only), got {sv.call_count}"
    assert rs.call_count == 1, f"/state/load must fire EXACTLY ONCE (last child), got {rs.call_count}"


# ---------------------------------------------------------------------------
# Test 2: single call_agent control → 1 save + 1 /state/load (must match today)
# ---------------------------------------------------------------------------


def test_single_call_agent_control_one_save_one_load():
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    engine = _make_engine(pool, caller)

    turn_output = [_ca_msg('childA', SYNC_CHILD_CLASS)]

    save, restore, resolve = _state_ops_patches()
    with save as sv, restore as rs, resolve, _child_runner_patch():
        _run_batch(engine, caller, turn_output)
        _assert_label_consumed(caller, rs)

    assert sv.call_count == 1, f"single call_agent must save ONCE, got {sv.call_count}"
    assert rs.call_count == 1, f"single call_agent must load ONCE, got {rs.call_count}"


# ---------------------------------------------------------------------------
# Test 3: terminal-stop / termination mid-batch → safety net forces exactly one /state/load
# ---------------------------------------------------------------------------


def test_terminal_stop_mid_batch_forces_one_load():
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    engine = _make_engine(pool, caller)

    # Break path: first child runs (defers), then the loop breaks before the last call_agent.
    calls = {'n': 0}

    def _terminal_stop(name):
        calls['n'] += 1
        return calls['n'] >= 2  # False on iteration 1, True on iteration 2 -> break

    engine._is_terminal_stop = _terminal_stop

    turn_output = [
        _ca_msg('childA', SYNC_CHILD_CLASS),
        _ca_msg('childB', SYNC_CHILD_CLASS),
    ]

    save, restore, resolve = _state_ops_patches()
    with save as sv, restore as rs, resolve, _child_runner_patch():
        _run_batch(engine, caller, turn_output)
        _assert_label_consumed(caller, rs)

    assert sv.call_count == 1, f"first child must save ONCE, got {sv.call_count}"
    assert rs.call_count == 1, (
        f"safety net must force EXACTLY ONE /state/load after an early break, got {rs.call_count}")


def test_raise_mid_batch_forces_one_load():
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    engine = _make_engine(pool, caller)

    # Raise path: first child runs (defers); on iteration 2 the instance is seen terminated
    # -> AgentTerminatedError raised at the get_instance/is_terminated check.
    calls = {'n': 0}

    def _terminal_stop(name):
        calls['n'] += 1
        if calls['n'] >= 2:
            caller.is_terminated = True  # trip the :131-133 raise, but do NOT break
        return False

    engine._is_terminal_stop = _terminal_stop

    turn_output = [
        _ca_msg('childA', SYNC_CHILD_CLASS),
        _ca_msg('childB', SYNC_CHILD_CLASS),
    ]

    save, restore, resolve = _state_ops_patches()
    with save as sv, restore as rs, resolve, _child_runner_patch():
        with pytest.raises(AgentTerminatedError):
            _run_batch(engine, caller, turn_output)
        _assert_label_consumed(caller, rs)

    assert sv.call_count == 1, f"first child must save ONCE, got {sv.call_count}"
    assert rs.call_count == 1, (
        f"safety net must force EXACTLY ONE /state/load after the AgentTerminatedError raise, "
        f"got {rs.call_count}")


# ---------------------------------------------------------------------------
# Test 4: mixed sync/async batch (last is async) → no in-batch load; label self-heals
# ---------------------------------------------------------------------------


def test_mixed_batch_last_async_no_in_batch_load():
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))

    # Real router so the FIRST child routes SYNC (conc=0) and the LAST routes ASYNC (conc=-1).
    router = MagicMock()

    def _slot_info(agent_class):
        if agent_class == SYNC_CHILD_CLASS:
            return {'needs_slot': True, 'is_sequential': True}  # conc=0 -> SYNC
        return {'needs_slot': False}  # conc=-1 -> ASYNC
    router.get_agent_slot_info.side_effect = _slot_info

    pool = _make_pool(caller, allow_parallel=True, real_router=router)
    engine = _make_engine(pool, caller)

    turn_output = [
        _ca_msg('childA', SYNC_CHILD_CLASS),   # first, sync -> save + defer
        _ca_msg('childB', ASYNC_CHILD_CLASS),  # last, async -> no save, no in-batch restore
    ]

    save, restore, resolve = _state_ops_patches()
    with save as sv, restore as rs, resolve, _child_runner_patch():
        _run_batch(engine, caller, turn_output)
        # The label stays pending — it self-heals at the next turn's _setup_turn.
        _assert_label_pending(caller, rs)

    assert sv.call_count == 1, f"only the first child may save, got {sv.call_count}"
    assert rs.call_count == 1, (
        f"probe must fire the single deferred /state/load (no in-batch load), got {rs.call_count}")
    # The last child genuinely routed async.
    assert pool.register_async_call.called, 'last call_agent must have taken the async path'


# ---------------------------------------------------------------------------
# BUG_0575: the last SYNC child's KV restore is deferred to AFTER the post-tool
# compression check, so a reload is skipped exactly when compression will rebuild
# the working set (discarding the restore) — and still runs when it will not.
# Driven through the REAL _proactive_compression_check: only its measurement inputs
# are overridden, so the single-source-of-truth threshold decision is exercised.
# ---------------------------------------------------------------------------


def _drive_with_measurement(engine, pool, caller, usage_pct, threshold=80.0, outcome='success',
                            events=None):
    """Run a single SYNC call_agent batch through the REAL compression guard chain.

    BUG_0778: only the measurement seams and the IO boundary ``compress_context``
    are faked. ``_proactive_compression_check`` → ``_force_compression`` →
    ``CompressionHandler.check_cooldown`` / ``check_overfeeding`` /
    ``execute_force_compression`` all run for real, mutating the pinned guard
    state on ``caller`` — a MagicMock on ``engine._force_compression`` would
    freeze ``_force_compress_count`` and pass the discriminator vacuously.
    ``outcome`` selects the compress_context result: 'success' (rebuilt),
    'fast-fail' (success=False, streak++), or 'cooldown' (caller pinned inside
    the cooldown window). ``events`` (optional) records 'restore' and
    'compress_context' in call order.
    Returns (save, restore, compress_mock, probe) where probe is the
    ``_probe_pending_restore`` tuple taken inside the patch context.
    """
    import time as _time

    from agent_cascade.compression.handler import CompressionHandler
    from agent_cascade.compression.result import CompressResult

    pool.settings.compression_proactive_threshold = threshold
    pool.settings.compression_warning_threshold = 95.0  # above usage → warning branch skipped
    engine._get_max_tokens = lambda inst: 1000
    engine._measure_usage = lambda inst, msgs, maxt: (900, 1000, usage_pct)
    engine._inject_compression_warning = lambda *a, **k: None

    handler = CompressionHandler(pool)
    handler.set_engine(engine)
    engine.compression_handler = handler
    if outcome == 'cooldown':
        caller._last_force_compress_time = _time.monotonic()  # inside cooldown window

    if outcome == 'fast-fail':
        result = CompressResult(success=False, summary_text=None, marker_message=None,
                                messages_discarded=0, tail_count=0,
                                error='fast-fail', mode='auto')
    else:
        result = CompressResult(success=True, summary_text='summary', marker_message=None,
                                messages_discarded=10, tail_count=5, error=None,
                                mode='auto', tokens_before=900, tokens_after=300)
    if events is not None:
        def _compress_event(*a, **k):
            events.append('compress_context')
            return result
        compress = MagicMock(side_effect=_compress_event)
    else:
        compress = MagicMock(return_value=result)
    engine._telemetry = lambda: None
    pool.halt_instance = MagicMock()
    pool.resume_all_instances = MagicMock()
    pool.get_conversation.return_value = None

    turn_output = [_ca_msg('childA', SYNC_CHILD_CLASS)]
    save, restore, resolve = _state_ops_patches()
    with save as sv, restore as rs, resolve, _child_runner_patch(), \
            patch('agent_cascade.compression.core.compress_context', compress):
        if events is not None:
            rs.side_effect = lambda *a, **k: events.append('restore') or True
        _run_batch(engine, caller, turn_output)
        rs_before_probe = rs.call_count
        probe = _probe_pending_restore(caller, rs)
    return sv, rs, compress, probe, rs_before_probe


@pytest.mark.blackbox_exempt('irreducible: _force_compress_count/_force_compress_fail_streak guard bookkeeping, read only by next guard; no public accessor')
def test_last_sync_child_skips_restore_when_compression_fires():
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)  # force SYNC (the child is also last)
    engine = _make_engine(pool, caller)

    sv, rs, compress, probe, rs_before_probe = _drive_with_measurement(engine, pool, caller, usage_pct=95.0, threshold=80.0, outcome='success')

    # Precondition: real guard chain ran and CONFIRMED a rebuild (count advanced,
    # streak reset) — not a MagicMock vacuous pass.
    assert 95.0 > pool.settings.compression_proactive_threshold
    assert compress.called, 'compress_context must have been entered'
    assert caller._force_compress_count == 1, 'cooldown gate must have advanced the counter'
    assert caller._force_compress_fail_streak == 0
    # Confirmed rebuild discards the just-restored KV, so the deferred restore must NOT fire.
    assert sv.call_count == 1, f"the sync last child must still save ONCE, got {sv.call_count}"
    assert rs_before_probe == 0, (
        f"/state/load must be SKIPPED when compression actually rebuilt, got {rs_before_probe}")
    _assert_label_pending_from_probe(caller, probe)


@pytest.mark.blackbox_exempt('irreducible: _force_compress_count/_force_compress_fail_streak guard bookkeeping, read only by next guard; no public accessor')
def test_last_sync_child_reloads_when_no_compression():
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    engine = _make_engine(pool, caller)

    sv, rs, compress, probe, rs_before_probe = _drive_with_measurement(engine, pool, caller, usage_pct=5.0, threshold=80.0)

    assert 5.0 <= pool.settings.compression_proactive_threshold
    assert not compress.called, 'compression must not fire below the threshold'
    assert caller._force_compress_count == 0
    assert sv.call_count == 1, f"single sync child must save ONCE, got {sv.call_count}"
    assert rs.call_count == 1, (
        f"deferred /state/load must fire EXACTLY ONCE when no compression fires, got {rs.call_count}")
    _assert_label_consumed_from_probe(caller, probe)


@pytest.mark.blackbox_exempt('irreducible: _force_compress_count/_force_compress_fail_streak guard bookkeeping, read only by next guard; no public accessor')
def test_last_sync_child_reloads_when_compression_fast_fails():
    """BUG_0778 (a): usage > threshold but compress_context fast-fails (success=False,
    streak++). The gate must NOT treat the threshold prediction as a rebuild — the
    deferred restore fires exactly once and consumes the label."""
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    engine = _make_engine(pool, caller)

    sv, rs, compress, probe, rs_before_probe = _drive_with_measurement(engine, pool, caller, usage_pct=95.0, threshold=80.0, outcome='fast-fail')

    # Execution witnesses: the real chain ran — counter advanced by the cooldown gate,
    # compress_context entered, failure recorded on the instance (not a frozen mock).
    assert compress.called, 'compress_context must have been entered'
    assert caller._force_compress_count == 1, 'cooldown gate must have advanced the counter'
    assert caller._force_compress_fail_streak == 1, 'fast-fail must increment the fail streak'
    # Black-box effect: restore fired exactly once and the label was consumed.
    assert sv.call_count == 1, f"sync last child must save ONCE, got {sv.call_count}"
    assert rs.call_count == 1, (
        f"deferred /state/load must fire EXACTLY ONCE when compression did not rebuild, "
        f"got {rs.call_count}")
    _assert_label_consumed_from_probe(caller, probe)


@pytest.mark.blackbox_exempt('irreducible: _force_compress_count/_force_compress_fail_streak guard bookkeeping, read only by next guard; no public accessor')
def test_last_sync_child_reloads_when_compression_cooldown_skipped():
    """BUG_0778: cooldown guard-skip returns True from _force_compression but advances
    no counter — the discriminator must report no rebuild and restore anyway."""
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    engine = _make_engine(pool, caller)

    sv, rs, compress, probe, rs_before_probe = _drive_with_measurement(engine, pool, caller, usage_pct=95.0, threshold=80.0, outcome='cooldown')

    assert not compress.called, 'cooldown gate must short-circuit before compress_context'
    assert caller._force_compress_count == 0, 'cooldown skip must not advance the counter'
    assert rs.call_count == 1, f"restore must fire once on cooldown skip, got {rs.call_count}"
    _assert_label_consumed_from_probe(caller, probe)


@pytest.mark.blackbox_exempt('irreducible: _force_compress_count/_force_compress_fail_streak guard bookkeeping, read only by next guard; no public accessor')
def test_deferred_restore_fires_before_next_llm_call_when_not_rebuilt():
    """BUG_0778 (b) engine-level: sync last call_agent, compression signalled but not
    rebuilt (fast-fail) — the /state/load must fire IN-BATCH (hence before any next
    LLM call), not be left pending for a once-per-run _setup_turn self-heal. The
    'next_llm_call' event is appended after _run_batch returns, so the events
    assertion pins the structural in-batch guarantee via rs.call_count == 1."""
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    engine = _make_engine(pool, caller)

    events = []
    sv, rs, compress, probe, rs_before_probe = _drive_with_measurement(engine, pool, caller, usage_pct=95.0, threshold=80.0, outcome='fast-fail', events=events)
    assert compress.called and caller._force_compress_fail_streak == 1
    assert rs.call_count == 1, f"restore must fire in-batch, got {rs.call_count}"
    _assert_label_consumed_from_probe(caller, probe)
    events.append('next_llm_call')
    # Legacy compressor path (self-compression OFF): compression runs first (its own
    # agent), then the failed attempt falls through to the post-check deferred restore.
    assert events == ['compress_context', 'restore', 'next_llm_call'], (
        f"/state/load must precede the next LLM call, got {events}")


@pytest.mark.blackbox_exempt('irreducible: _force_compress_count/_force_compress_fail_streak guard bookkeeping, read only by next guard; no public accessor')
def test_self_compression_restores_deferred_kv_before_compression():
    """BUG_0778 incident shape: self-compression ON, sync last child returns above
    threshold, and compression SUCCEEDS (rebuilds the working set). The same-agent
    self-compression LLM turn reuses the cached working view on the held endpoint, so
    the deferred parent KV must be restored BEFORE compress_context runs — otherwise
    that turn cold-reprocesses the full context (133,597 tokens / 295 s in the incident).
    Restore runs exactly once (no duplicate after the confirmed rebuild)."""
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    pool.settings.self_compression_enabled = True
    engine = _make_engine(pool, caller)

    events = []
    sv, rs, compress, probe, rs_before_probe = _drive_with_measurement(engine, pool, caller, usage_pct=95.0, threshold=80.0, outcome='success', events=events)

    assert compress.called, 'compress_context must have been entered'
    assert caller._force_compress_count == 1, 'compression rebuild must be confirmed'
    assert sv.call_count == 1, f"sync last child must save ONCE, got {sv.call_count}"
    assert rs.call_count == 1, (
        f"deferred /state/load must fire EXACTLY ONCE before compression, got {rs.call_count}")
    assert events == ['restore', 'compress_context'], (
        f"/state/load must precede compress_context for self-compression, got {events}")
    _assert_label_consumed_from_probe(caller, probe)


@pytest.mark.blackbox_exempt('irreducible: _force_compress_count/_force_compress_fail_streak guard bookkeeping, read only by next guard; no public accessor')
def test_self_compression_restores_deferred_kv_before_fast_fail_compression():
    """BUG_0778 incident shape on the failure branch: self-compression ON and
    compress_context fast-fails. The restore already ran before compression and must
    NOT fire a second time after it (label consumed once)."""
    caller = _SimpleInstance(CALLER_NAME, CALLER_CLASS, slot_release=lambda: None,
                             last_endpoint_config=dict(_ENDPOINT_CFG))
    pool = _make_pool(caller, allow_parallel=False)
    pool.settings.self_compression_enabled = True
    engine = _make_engine(pool, caller)

    events = []
    sv, rs, compress, probe, rs_before_probe = _drive_with_measurement(engine, pool, caller, usage_pct=95.0, threshold=80.0, outcome='fast-fail', events=events)

    assert compress.called and caller._force_compress_fail_streak == 1
    assert sv.call_count == 1
    assert rs.call_count == 1, f"restore must fire exactly once, got {rs.call_count}"
    assert events == ['restore', 'compress_context'], (
        f"/state/load must precede compress_context and not repeat, got {events}")
    _assert_label_consumed_from_probe(caller, probe)


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-v']))
