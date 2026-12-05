"""BUG_0481 P2 — tri-state save outcome + AC swap-out gate.

A slot swap must not evict a model whose KV state we failed to capture. The save
path now returns a classified ``KvSaveResult`` (``saved`` / ``skipped`` /
``failed``+{``transient``|``permanent``}), and ``yield_caller_slot`` gates the
release on it:

- ``off``      — legacy: always release (byte-identical).
- ``transient``— retry a transient failure once; if it still fails, refuse the
                 swap. A permanent 409 proceeds cold (the session is already gone;
                 blocking cannot recover it).
- ``strict``   — never release on any failed save.

``skipped`` / ``saved`` never block in any mode, and a legacy bool/``None`` save
callback is classified ``skipped`` so it can never block (byte-identical legacy).

Hermetic: no network. Run serially:
    python -m pytest tests/test_bug0481_swap_save_gate.py -n 0 -q
"""

from unittest.mock import MagicMock, patch

from agent_cascade.state_ops import KvSaveResult
from agent_cascade.slot_yield_utils import (
    _classify_save_result,
    _gate_permits_swap,
    yield_caller_slot,
)
from tests.slot_test_helpers import make_mock_instance, make_mock_pool


def _transient_fail():
    return KvSaveResult(False, 'failed', '503', 'transient')


def _permanent_fail():
    return KvSaveResult(False, 'failed', '409', 'permanent')


def _skipped():
    return KvSaveResult(False, 'skipped', 'disabled by toggle')


def _saved():
    return KvSaveResult(True, 'saved')


# ── _classify_save_result: legacy bool/None never block ──────────────────────


def test_classify_legacy_false_is_skipped():
    assert _classify_save_result(False) == ('skipped', None)


def test_classify_legacy_true_is_saved():
    assert _classify_save_result(True) == ('saved', None)


def test_classify_none_is_skipped():
    assert _classify_save_result(None) == ('skipped', None)


def test_classify_kv_result_passes_through():
    status, kind = _classify_save_result(_permanent_fail())
    assert (status, kind) == ('failed', 'permanent')


# ── _gate_permits_swap: the decision matrix ──────────────────────────────────


def _gate(result, gate, save_fn=None):
    """Invoke the gate with a throwaway instance and zero retry-wait (no real sleep)."""
    return _gate_permits_swap(
        result, gate, save_fn,
        MagicMock(), 'before_child', 'TEST_GATE', 'caller1', 0)


def test_off_releases_even_on_transient_failure():
    assert _gate(_transient_fail(), 'off') is True


def test_transient_retries_once_then_blocks():
    save_fn = MagicMock(return_value=_transient_fail())
    assert _gate(_transient_fail(), 'transient', save_fn) is False
    assert save_fn.call_count == 1, 'exactly one bounded retry, then refuse'


def test_transient_retries_then_releases():
    save_fn = MagicMock(return_value=_saved())
    assert _gate(_transient_fail(), 'transient', save_fn) is True


def test_transient_permanent_409_proceeds_cold():
    # A permanent digest refusal means the session is already gone; proceed.
    assert _gate(_permanent_fail(), 'transient') is True


def test_strict_permanent_409_blocks():
    assert _gate(_permanent_fail(), 'strict') is False


def test_strict_transient_failure_blocks():
    save_fn = MagicMock(return_value=_transient_fail())
    assert _gate(_transient_fail(), 'strict', save_fn) is False


def test_skipped_never_blocks_in_any_mode():
    for gate in ('off', 'transient', 'strict'):
        assert _gate(_skipped(), gate) is True, f'skipped must never block under {gate}'


def test_saved_never_blocks_in_any_mode():
    for gate in ('off', 'transient', 'strict'):
        assert _gate(_saved(), gate) is True, f'saved must never block under {gate}'


# ── yield_caller_slot threads a pre-computed save_result into the gate ───────


def _router(holder):
    router = MagicMock()
    router.get_agent_slot_info.return_value = {
        'needs_slot': True, 'api_base': 'http://x', 'concurrency_limit': 1}
    pool = MagicMock()
    pool._running = {holder.instance_name: holder}

    def _release(h):
        pool._running.pop(getattr(h, 'instance_name', None), None)

    pool.release.side_effect = _release
    router.scheduler._get_or_create_pool.return_value = pool
    return router


def test_yield_blocks_on_transient_save_failure():
    """A transient save failure under the transient gate must NOT release the slot."""
    caller = make_mock_instance('caller1', slot_release=lambda *a, **k: None)
    router = _router(caller)
    pool = make_mock_pool(router, [caller])
    engine = MagicMock()
    outcome = {}
    yielded = yield_caller_slot(
        pool, engine, caller, 'caller1',
        log_prefix='TEST_YIELD', release_reason='sync child', before_action='sync',
        save_gate='transient', save_result=_transient_fail(), gate_outcome=outcome)
    assert yielded is False
    assert outcome.get('blocked') is True
    engine._release_slot.assert_not_called(), 'a blocked swap must not evict the model'


def test_yield_proceeds_on_permanent_409():
    """A permanent 409 under the transient gate proceeds cold (no deadlock)."""
    caller = make_mock_instance('caller1', slot_release=lambda *a, **k: None)
    router = _router(caller)
    pool = make_mock_pool(router, [caller])
    engine = MagicMock()
    outcome = {}
    yield_caller_slot(
        pool, engine, caller, 'caller1',
        log_prefix='TEST_YIELD', release_reason='sync child', before_action='sync',
        save_gate='transient', save_result=_permanent_fail(), gate_outcome=outcome)
    assert outcome.get('blocked') is False
    engine._release_slot.assert_called_once(), 'a permanent 409 proceeds cold'


# ── the dispatcher's pre-delegation save returns a classified result ─────────


def test_save_parent_state_before_delegation_returns_result():
    from agent_cascade.tool_dispatcher import ToolDispatcher

    dispatcher = ToolDispatcher.__new__(ToolDispatcher)  # method only needs `instance`
    inst = make_mock_instance('parent')
    with patch('agent_cascade.state_ops.save_instance_state_result',
               return_value=_saved()) as m:
        result = dispatcher._save_parent_state_before_delegation(inst)
    assert isinstance(result, KvSaveResult)
    assert result.saved is True
    m.assert_called_once()


def test_kv_result_bool_mirrors_saved():
    """``__bool__`` mirrors ``saved`` — the sole thing keeping every pre-BUG_0481 bool
    caller (and the ``save_instance_state`` wrapper) correct."""
    assert bool(KvSaveResult(True, 'saved')) is True
    assert bool(KvSaveResult(False, 'skipped', 'disabled')) is False
    assert bool(KvSaveResult(False, 'failed', '503', 'transient')) is False


def test_yield_retries_via_save_fn_when_precomputed_result_transient():
    """F1/F2: a pre-computed transient ``save_result`` PLUS a retry ``save_fn`` must
    re-run the save once and proceed if the retry succeeds — the delegation-path
    contract that ``save_fn=None`` previously broke (no retry ever fired)."""
    caller = make_mock_instance('caller1', slot_release=lambda *a, **k: None)
    router = _router(caller)
    pool = make_mock_pool(router, [caller])
    engine = MagicMock()
    outcome = {}
    retry = MagicMock(return_value=_saved())
    yielded = yield_caller_slot(
        pool, engine, caller, 'caller1',
        log_prefix='TEST_YIELD', release_reason='sync child', before_action='sync',
        save_gate='transient', save_result=_transient_fail(), save_fn=retry,
        gate_outcome=outcome)
    assert yielded is True
    assert outcome.get('blocked') is False
    retry.assert_called_once(), 'the gate must re-run the save exactly once'
