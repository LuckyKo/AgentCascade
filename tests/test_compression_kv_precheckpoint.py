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

from agent_cascade.llm.schema import USER, Message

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
