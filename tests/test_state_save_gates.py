"""KV state-save gates: cooldown + min-context at save_instance_state_result."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import agent_cascade.state_ops as state_ops

CAPABLE = {'state_save_enabled': True, 'api_base': 'http://127.0.0.1:1234/v1', 'model': 'test-model'}


def _inst(tok=150000, ts=None, cooldown=600, min_ctx=100000, pool=True):
    inst = MagicMock()
    inst.instance_name = 'agent-1'
    inst.kv_birth_ts = '20260101_143022'
    inst.agent_class = 'assistant'
    inst._state_lock = threading.RLock()
    inst._state_label = None
    inst._last_endpoint_config = dict(CAPABLE)
    inst._last_actual_token_count = tok
    inst._last_kv_save_ts = ts
    inst._pool_ref = SimpleNamespace(settings=SimpleNamespace(
        state_save_cooldown_s=cooldown, state_save_min_context_tokens=min_ctx)) if pool else None
    return inst


def test_1_first_save_allowed():
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(_inst()) is True
    assert s.call_count == 1


def test_2_cooldown_blocks_second():
    inst = _inst()
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(inst) is True
        assert state_ops.save_instance_state(inst) is False
    assert s.call_count == 1


def test_3_cooldown_expiry_allows():
    inst = _inst(ts=time.monotonic() - 601)
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(inst) is True
    assert s.call_count == 1


def test_4_cooldown_disabled():
    inst = _inst(cooldown=0)
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(inst) is True
        assert state_ops.save_instance_state(inst) is True
    assert s.call_count == 2


def test_5_below_min_context_skips():
    inst = _inst(tok=99999)
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(inst) is False
    assert s.call_count == 0 and inst._state_label is None


def test_6_above_min_context_saves():
    for tok in (100000, 100001):
        with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
            assert state_ops.save_instance_state(_inst(tok=tok)) is True
        assert s.call_count == 1


def test_7_unknown_context_fail_open():
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(_inst(tok=0)) is True
    assert s.call_count == 1


def test_8_min_context_disabled():
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(_inst(tok=10, min_ctx=0)) is True
    assert s.call_count == 1


def test_9_failed_save_does_not_consume_cooldown():
    inst = _inst()
    with patch.object(state_ops, 'save_state', side_effect=[None, 'lbl-1']) as s:
        assert state_ops.save_instance_state(inst) is False
        assert state_ops.save_instance_state(inst) is True
    assert s.call_count == 2


def test_10_manual_exempt_both():
    inst = _inst(tok=10, ts=time.monotonic())
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(inst, set_label=False,
                                             bypass_cooldown=True, bypass_min_context=True) is True
    assert s.call_count == 1 and inst._state_label is None


def test_11_safe_mode_cooldown_exempt():
    inst = _inst(ts=time.monotonic())
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(inst, bypass_cooldown=True) is True
    assert s.call_count == 1


def test_12_checkpoint_untouched():
    inst = _inst(tok=10, ts=time.monotonic())
    with patch.object(state_ops, 'save_state', return_value='L1ckp_agent-1') as s:
        assert state_ops.save_precompression_checkpoint(inst) is True
    assert s.call_count == 1
    assert s.call_args.kwargs['label'].startswith('L1ckp_') and s.call_args.kwargs['cleanup'] is False


def test_13_result_form_reasons():
    r = state_ops.save_instance_state_result(_inst(ts=time.monotonic()))
    assert (r.status, r.reason, bool(r), r.failure_kind) == ('skipped', 'cooldown', False, None)
    r = state_ops.save_instance_state_result(_inst(tok=1))
    assert (r.status, r.reason, bool(r), r.failure_kind) == ('skipped', 'context below minimum', False, None)


def test_14_gate_out_no_http():
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(_inst(tok=1)) is False
    assert s.call_count == 0


def test_15_settings_live_edit():
    inst = _inst()
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(inst) is True
        assert state_ops.save_instance_state(inst) is False
        inst._pool_ref.settings.state_save_cooldown_s = 0
        assert state_ops.save_instance_state(inst) is True
    assert s.call_count == 2


def test_16_no_pool_falls_back_to_constants():
    # _pool_ref is None (early lifecycle / MagicMock doubles): both gates still
    # apply at the imported constant defaults (600 s / 100000 tokens).
    with patch.object(state_ops, 'save_state', return_value='lbl-1') as s:
        assert state_ops.save_instance_state(_inst(ts=time.monotonic(), pool=False)) is False
        assert state_ops.save_instance_state(_inst(tok=1, pool=False)) is False
    assert s.call_count == 0
