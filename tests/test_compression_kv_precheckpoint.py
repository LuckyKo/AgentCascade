"""Pre-checkpoint KV save trigger (COMPRESSION_KV_PRECHECKPOINT + threshold).

These tests lock the user-configurable save band introduced for the warm-prefix pre-checkpoint:
the pre-save is keyed to ``compression_kv_precheckpoint_threshold`` (default 90%), NOT the hardcoded
warning band, while the ``COMPRESSION_KV_PRECHECKPOINT`` toggle still gates the whole thing.

Driving the real ``ExecutionEngine._check_and_trigger_compression`` seam (same fixtures as
``test_compression_warning_injection.py``: 1 message == exactly 1% usage). ``pool.settings`` is a
REAL class instance (not a bare MagicMock) so the new toggle/threshold reads are exact and never
auto-truthy. ``save_precompression_checkpoint`` is patched at the seam so we assert which threshold
triggers the save, independent of the (already-covered) save helper internals.
"""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent_cascade.compression.self_compressor import (
    SelfCompressionFailed, summarize_via_same_agent)
from agent_cascade.llm.schema import SYSTEM, USER, Message

TOKENS_PER_MSG = 900
MAX_TOKENS = 100_000
RESERVE = 10_000

FORCE_THRESHOLD = 96.0
WARNING_THRESHOLD = 90.0
PRECKPT_DEFAULT_THRESHOLD = 90.0  # must match settings.COMPRESSION_KV_PRECHECKPOINT_THRESHOLD default

_SAVE_PATCH = 'agent_cascade.engine.compression_exec.save_precompression_checkpoint'


def _make_engine():
    """Real ExecutionEngine over a real-settings pool. Returns engine, pool, instance, patcher.

    The new toggle/threshold are REAL class attributes (default OFF / 90%) so ``_get_pool_setting``
    returns the exact configured value rather than a truthy MagicMock child. Tests override
    ``pool.settings.compression_kv_precheckpoint`` / ``..._threshold`` per case.
    """
    from agent_cascade.execution_engine import ExecutionEngine

    instance = SimpleNamespace(
        instance_name='test-agent',
        agent_class='Coder',
        _compression_lock=threading.RLock(),
        _tool_warnings=[],
        _current_turn=0,
        _last_compression_warning_turn=-1,
        _last_actual_token_count=0,
        _allocated_max_input_tokens=0,
        _last_token_count_conversation_length=-1,
        _cached_token_count=0,
        _force_compress_count=0,
        _last_force_compress_time=0.0,
    )

    pool = MagicMock()
    pool.get_instance.side_effect = lambda name: instance

    class Settings:
        compression_force_threshold = FORCE_THRESHOLD
        compression_warning_threshold = WARNING_THRESHOLD
        compression_proactive_threshold = 95.0
        compression_context_reserve_tokens = RESERVE
        compression_max_attempts = 100
        compression_force_cooldown = 0.0
        compression_warning_band_dedup = True
        compression_warning_band_size = 10
        # New feature wiring (defaults mirror production: OFF + 90%).
        compression_kv_precheckpoint = False
        compression_kv_precheckpoint_threshold = PRECKPT_DEFAULT_THRESHOLD

    pool.settings = Settings()
    engine = ExecutionEngine(pool)

    patcher = {
        '_count_history_tokens': lambda msgs, instance=None, functions=None: len(msgs) * TOKENS_PER_MSG,
        '_get_max_tokens': lambda instance: MAX_TOKENS,
        '_get_active_functions_for_counting': lambda instance: [],
    }
    return engine, pool, instance, patcher


def _msgs_at(pct):
    return [Message(role=USER, content=f'm{i}') for i in range(int(round(pct)))]


def _drive(engine, instance, patcher, pct):
    """Run one pre-LLM usage check at ``pct`` with _force_compression stubbed out."""
    with patch.multiple(engine, **patcher), \
         patch.object(engine, '_force_compression') as force:
        engine._check_and_trigger_compression(instance, _msgs_at(pct), _msgs_at(pct), None)
        return force


def test_off_toggle_saves_nothing_at_band():
    """Toggle OFF (default): usage deep in the save band must not call save_precompression_checkpoint,
    and must not set the once-gate field (byte-identical OFF)."""
    engine, pool, instance, patcher = _make_engine()
    pool.settings.compression_kv_precheckpoint = False
    with patch(_SAVE_PATCH) as save:
        _drive(engine, instance, patcher, 93)
    save.assert_not_called()
    assert not hasattr(instance, '_preckpt_saved_this_window')


def test_off_toggle_saves_nothing_on_force_path():
    """Byte-identical OFF even on the FORCE path. The pre-save block now runs ABOVE the force
    branch (so a jump past both thresholds still writes a checkpoint when ON). When OFF, the same
    usage must STILL take the force path, STILL call no save, and STILL set no once-gate field."""
    engine, pool, instance, patcher = _make_engine()
    pool.settings.compression_kv_precheckpoint = False
    # 97% > force_threshold (96) → force branch; 97% is also > save band, so this is exactly the
    # case the relocation was for. OFF here must be indistinguishable from OFF below force.
    with patch(_SAVE_PATCH) as save:
        force = _drive(engine, instance, patcher, 97)
    save.assert_not_called()
    assert not hasattr(instance, '_preckpt_saved_this_window')
    force.assert_called_once()  # the force path still fires — relocation did not shield it


def test_on_above_force_threshold_still_saves_before_force_returns():
    """THE FIX-1 regression test: a jump past BOTH thresholds (97% > force 96 AND > save band 90)
    must still write a checkpoint. Pre-relocation the save block sat AFTER the force branch's early
    `return`, so at 97% no save ever fired and the suite stayed green — this locks that defect out.
    The save must happen BEFORE the force path returns."""
    engine, pool, instance, patcher = _make_engine()
    pool.settings.compression_kv_precheckpoint = True
    pool.settings.compression_kv_precheckpoint_threshold = 90.0  # default save band
    with patch(_SAVE_PATCH, return_value=True) as save:
        force = _drive(engine, instance, patcher, 97)  # > force_threshold (96) AND > save band (90)
    save.assert_called_once()          # checkpoint written even though force fires this pass
    assert instance._preckpt_saved_this_window is True
    force.assert_called_once()          # ...and the force path still runs after the save


def test_on_above_threshold_saves_once():
    """Toggle ON, usage above the (default 90%) save threshold: save called exactly once with the
    once-gate flag set."""
    engine, pool, instance, patcher = _make_engine()
    pool.settings.compression_kv_precheckpoint = True
    pool.settings.compression_kv_precheckpoint_threshold = 90.0
    with patch(_SAVE_PATCH, return_value=True) as save:
        _drive(engine, instance, patcher, 93)
        save.assert_called_once()
        assert instance._preckpt_saved_this_window is True
        # Second pass through the same band: once-gate prevents re-save.
        _drive(engine, instance, patcher, 93)
    assert save.call_count == 1


def test_on_below_threshold_does_not_save():
    """Toggle ON, usage below the save threshold: no save, no flag."""
    engine, pool, instance, patcher = _make_engine()
    pool.settings.compression_kv_precheckpoint = True
    pool.settings.compression_kv_precheckpoint_threshold = 90.0
    with patch(_SAVE_PATCH) as save:
        _drive(engine, instance, patcher, 85)
    save.assert_not_called()
    assert not hasattr(instance, '_preckpt_saved_this_window')


def test_save_keys_to_new_threshold_not_warning_band():
    """THE discriminating test: save keys to compression_kv_precheckpoint_threshold, independent of
    the warning band. Threshold raised to 60, usage 70 (above 60 save band, BELOW 90 warning) → save
    CALLED. Control: threshold 95, usage 93 (above 90 warning, below 95 save band) → save NOT called."""
    # Above the configured save threshold but below the warning threshold.
    engine, pool, instance, patcher = _make_engine()
    pool.settings.compression_kv_precheckpoint = True
    pool.settings.compression_kv_precheckpoint_threshold = 60.0
    with patch(_SAVE_PATCH, return_value=True) as save:
        _drive(engine, instance, patcher, 70)
    save.assert_called_once()

    # Control: usage is above the WARNING threshold but below the save threshold.
    engine2, pool2, instance2, patcher2 = _make_engine()
    pool2.settings.compression_kv_precheckpoint = True
    pool2.settings.compression_kv_precheckpoint_threshold = 95.0
    with patch(_SAVE_PATCH) as save2:
        _drive(engine2, instance2, patcher2, 93)
    save2.assert_not_called()


def test_save_failure_is_best_effort():
    """A failing save (returns False) must not raise and must not latch the once-gate (retry later)."""
    engine, pool, instance, patcher = _make_engine()
    pool.settings.compression_kv_precheckpoint = True
    pool.settings.compression_kv_precheckpoint_threshold = 90.0
    with patch(_SAVE_PATCH, return_value=False) as save:
        _drive(engine, instance, patcher, 93)
    save.assert_called_once()
    assert getattr(instance, '_preckpt_saved_this_window', False) is False


def test_rearm_when_below_band():
    """Leaving the save band re-arms the once-gate so the next climb re-saves."""
    engine, pool, instance, patcher = _make_engine()
    pool.settings.compression_kv_precheckpoint = True
    pool.settings.compression_kv_precheckpoint_threshold = 90.0
    with patch(_SAVE_PATCH, return_value=True) as save:
        _drive(engine, instance, patcher, 93)        # save 1
        _drive(engine, instance, patcher, 85)        # below band → re-arm
        _drive(engine, instance, patcher, 93)        # save 2
    assert save.call_count == 2


def _make_real_instance():
    """A REAL AgentInstance (slotted dataclass) — not SimpleNamespace.

    Regression guard: production runs against AgentInstance, whose __slots__ rejects
    undeclared attributes. A SimpleNamespace fixture silently accepts any attribute,
    which is how the missing once-gate field escaped the original suite.
    """
    from agent_cascade.agent_instance import AgentInstance

    return AgentInstance(
        instance_name='real-agent',
        agent_class='Coder',
        conversation=[],
        created_at=0.0,
        last_activity=0.0,
        latest_marker_index=-1,
    )


def test_real_agent_instance_latches_once_gate_without_attribute_error():
    """Regression (production crash): saving the pre-checkpoint must latch the once-gate on a
    real slotted AgentInstance. The flag was written but never declared as a field, so the
    assignment raised AttributeError ('AgentInstance' object has no attribute
    '_preckpt_saved_this_window') and killed the run right after the checkpoint was saved."""
    engine, pool, _ns_instance, patcher = _make_engine()
    instance = _make_real_instance()
    pool.get_instance.side_effect = lambda name: instance
    pool.settings.compression_kv_precheckpoint = True
    pool.settings.compression_kv_precheckpoint_threshold = 90.0

    with patch(_SAVE_PATCH, return_value=True) as save:
        _drive(engine, instance, patcher, 93)

    save.assert_called_once()
    assert instance._preckpt_saved_this_window is True


def test_real_agent_instance_rearms_without_attribute_error():
    """Leaving the save band clears the gate on a real slotted instance too."""
    engine, pool, _ns_instance, patcher = _make_engine()
    instance = _make_real_instance()
    pool.get_instance.side_effect = lambda name: instance
    pool.settings.compression_kv_precheckpoint = True
    pool.settings.compression_kv_precheckpoint_threshold = 90.0

    with patch(_SAVE_PATCH, return_value=True):
        _drive(engine, instance, patcher, 93)
        assert instance._preckpt_saved_this_window is True
        _drive(engine, instance, patcher, 85)

    assert instance._preckpt_saved_this_window is False


def test_reset_conversation_rearms_once_gate():
    """Session reset re-arms the gate so the next session saves its own warm prefix."""
    instance = _make_real_instance()
    assert instance._preckpt_saved_this_window is False  # declared field, default OFF
    instance._preckpt_saved_this_window = True
    instance.reset_conversation()
    assert instance._preckpt_saved_this_window is False


class TestSettingRoundTrip:
    """Registry + config-handler + UI seams for compression_kv_precheckpoint_threshold."""

    def test_key_in_pool_settings_keys(self):
        from agent_cascade.settings_registry import POOL_SETTINGS_KEYS
        assert 'compression_kv_precheckpoint_threshold' in POOL_SETTINGS_KEYS

    def test_config_handler_registered_and_clamps(self):
        from agent_cascade.config_handlers import CONFIG_HANDLERS
        assert 'compression_kv_precheckpoint_threshold' in CONFIG_HANDLERS
        handler = CONFIG_HANDLERS['compression_kv_precheckpoint_threshold']
        pool = MagicMock()
        pool.settings = SimpleNamespace(compression_kv_precheckpoint_threshold=90.0)

        handler({'compression_kv_precheckpoint_threshold': '75'}, pool, [])
        assert pool.settings.compression_kv_precheckpoint_threshold == 75.0

        handler({'compression_kv_precheckpoint_threshold': '120'}, pool, [])  # clamp high
        assert pool.settings.compression_kv_precheckpoint_threshold == 99.0

        handler({'compression_kv_precheckpoint_threshold': '10'}, pool, [])   # clamp low
        assert pool.settings.compression_kv_precheckpoint_threshold == 50.0

    def test_poolsettings_default_is_90_float(self):
        from agent_cascade.agent_instance import PoolSettings
        assert PoolSettings().compression_kv_precheckpoint_threshold == 90.0

    def test_frontend_seams_reference_input(self):
        """The UI input id is referenced by both index.html and the app.js hydration + emit sites."""
        root = Path(__file__).resolve().parents[1]
        html = (root / 'web_ui' / 'index.html').read_text(encoding='utf-8')
        js = (root / 'web_ui' / 'app.js').read_text(encoding='utf-8')
        assert 'setting-compression-precheckpoint-threshold' in html
        assert js.count('setting-compression-precheckpoint-threshold') >= 2  # MAP + getGenerateCfg
        assert 'compression_kv_precheckpoint_threshold' in js


# ── Restore half: gated on _preckpt_saved_this_window, placement, and label safety ──

_RESTORE_SUMM_PATCH = 'agent_cascade.compression.self_compressor.restore_precompression_checkpoint'


def _warm_view():
    """A [SYS][U0][tail…] working view → _head_boundary_in_view gives head=2 (no markers)."""
    return [
        Message(role=SYSTEM, content='sys'),
        Message(role=USER, content='u0'),
        Message(role=USER, content='t1'),
        Message(role=USER, content='t2'),
    ]


def _summ_instance(saved_this_window=False, cold=False):
    """Minimal live-instance stand-in for summarize_via_same_agent.

    cold=True leaves _cached_llm_messages empty so summarize bails at the warm-view guard (the
    exact SelfCompressionFailed core.py catches to fall back to the Compressor) BEFORE the restore
    point. saved_this_window=True mirrors the once-gate flag the engine sets after a real pre-save.
    """
    inst = SimpleNamespace(
        instance_name='test-agent',
        _compression_lock=threading.RLock(),
        _last_actual_token_count=500,
        _allocated_max_input_tokens=100_000,
        _cached_llm_messages=None if cold else _warm_view(),
    )
    if saved_this_window:
        inst._preckpt_saved_this_window = True
    return inst


def _drive_summarize(inst, preckpt_enabled):
    """Run summarize_via_same_agent with an ephemeral turn that raises, so only the PRE-TURN
    restore decision is observable. The raise becomes SelfCompressionFailed exactly as core.py
    catches it to fall back to the Compressor; returns the patched restore mock."""
    engine = MagicMock()
    # Side-effect raises at CALL time (inside the retry-loop try) → SelfCompressionFailed.
    engine._call_llm_with_injection = MagicMock(side_effect=RuntimeError('stub transport failure'))
    with patch(_RESTORE_SUMM_PATCH) as restore:
        try:
            summarize_via_same_agent(
                engine=engine, instance=inst, target_discard_count=1,
                want_caption=False, max_turns=1, preckpt_enabled=preckpt_enabled,
            )
        except SelfCompressionFailed:
            pass
        return restore


def test_restore_gated_on_saved_flag_not_toggle_alone():
    """The gate is (preckpt_enabled AND _preckpt_saved_this_window), not preckpt_enabled alone.

    A checkpoint can exist on disk from an EARLIER conversation state; firing restore on the toggle
    would load that stale prefix (and load_state would register _last_manual_restore, suppressing the
    .auto.bin auto-restore for 300 s). Only restore when THIS window actually wrote the checkpoint.
    """
    # Toggle ON, nothing saved this window → NO restore.
    _drive_summarize(_summ_instance(saved_this_window=False), preckpt_enabled=True).assert_not_called()
    # Toggle ON AND checkpoint saved this window → restore called exactly once.
    _drive_summarize(_summ_instance(saved_this_window=True), preckpt_enabled=True).assert_called_once()
    # Toggle OFF never restores regardless of the save flag (byte-identical OFF).
    _drive_summarize(_summ_instance(saved_this_window=True), preckpt_enabled=False).assert_not_called()


def test_compressor_fallback_does_not_restore():
    """The Compressor-fallback path (SelfCompressionFailed → core falls through to
    invoke_compression_agent) never touches the autoloader: no restore on an EARLY bail (before
    the attempt), and no SECOND restore when a saved checkpoint's attempt raises (fallback)."""
    # Early bail: cold context raises at the warm-view guard, before the restore point.
    _drive_summarize(_summ_instance(saved_this_window=True, cold=True),
                     preckpt_enabled=True).assert_not_called()
    # Late bail: checkpoint saved, ephemeral turn raises. This mirrors test (a)'s positive case
    # (same drive, same assert_called_once) but here it asserts the SPECIFIC invariant: the
    # single PRE-TURN restore stands and the failure/fallback handling never adds a SECOND restore.
    _drive_summarize(_summ_instance(saved_this_window=True),
                     preckpt_enabled=True).assert_called_once()


def test_restore_checkpoint_never_touches_state_label():
    """state_ops.restore_precompression_checkpoint must NOT clear instance._state_label (unlike
    restore_instance_state, which does). Losing the live consume-once label would silently disarm
    the normal next-turn KV restore. Assert it is unchanged after a successful AND a failed restore."""
    from agent_cascade.state_ops import restore_precompression_checkpoint

    def _inst():
        return SimpleNamespace(
            instance_name='test-agent',
            _state_lock=threading.RLock(),
            _last_endpoint_config={'api_base': 'http://x', 'model': 'm'},
            _state_label='live_session_<label>',
        )

    inst_ok = _inst()
    with patch('agent_cascade.state_ops.is_state_save_capable', return_value=True), \
            patch('agent_cascade.state_ops.restore_state', return_value=True) as r_ok:
        assert restore_precompression_checkpoint(inst_ok) is True
    r_ok.assert_called_once_with('http://x', 'm', 'L1ckp_test-agent')
    assert inst_ok._state_label == 'live_session_<label>'

    inst_fail = _inst()
    with patch('agent_cascade.state_ops.is_state_save_capable', return_value=True), \
            patch('agent_cascade.state_ops.restore_state', return_value=False):
        assert restore_precompression_checkpoint(inst_fail) is False
    assert inst_fail._state_label == 'live_session_<label>'
