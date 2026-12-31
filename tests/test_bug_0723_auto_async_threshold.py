"""BUG_0723 — shell_cmd auto-async threshold is user-configurable via pool settings.

Background: ``shell_cmd`` previously hardcoded ``timeout > 60s`` as the trigger for
backgrounding a command in async mode. This makes the threshold a live pool setting
(``auto_async_timeout_threshold``, default 60 = old behavior), where ``0`` DISABLES
auto-async entirely (long jobs then run blocking sync). Explicit ``execution_mode``
(sync / async / safe) always overrides the threshold.

Test strategy (three layers):
1. Pure decision — ``ShellCmd._resolve_run_async(mode, timeout, threshold)`` — proves the
   whole rule matrix without touching a pool or spawning a shell.
2. Live read — ``ShellCmd._resolve_auto_async_threshold()`` — proves the threshold is read
   from ``agent_pool.settings`` at CALL time (constant fallback 60 when pool / settings /
   field absent). A REAL ``SimpleNamespace`` settings object is used deliberately: a bare
   MagicMock auto-creates the attribute chain and ``int(MagicMock())`` == 1, silently
   defeating the fallback under test (documented trap — see [[settings-live-edit-stream-stomp]]-adjacent
   MagicMock-int trap in the task lesson).
3. Handler + wiring + ``call()`` integration — proves the seam chain (handler coerces & clamps,
   registry persists/broadcasts, NON_LLM_KEYS belt, UI control present) and that the real
   dispatch (patched ``_launch_async`` / ``_execute_sync``) honors the resolved decision.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.tools.custom.shell_cmd import ShellCmd
from agent_cascade.settings import AUTO_ASYNC_TIMEOUT_THRESHOLD

KEY = 'auto_async_timeout_threshold'


# ────────────────────────────────────────────────────────────────────────────────
# Layer 1 — pure decision helper (no pool, no shell)
# ────────────────────────────────────────────────────────────────────────────────
class TestResolveRunAsyncPure:
    """The decision rule in isolation — this IS the acceptance matrix."""

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_auto_above_threshold_is_async(self):
        assert ShellCmd._resolve_run_async('auto', 120, 60) is True

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_auto_at_threshold_is_sync(self):
        # Strictly greater-than boundary: 60 > 60 is False.
        assert ShellCmd._resolve_run_async('auto', 60, 60) is False

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_auto_just_above_threshold_is_async(self):
        assert ShellCmd._resolve_run_async('auto', 61, 60) is True

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_auto_below_threshold_is_sync(self):
        assert ShellCmd._resolve_run_async('auto', 30, 60) is False

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_auto_no_timeout_is_sync(self):
        # timeout=None (caller did not set one) never auto-asyncs.
        assert ShellCmd._resolve_run_async('auto', None, 60) is False

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_threshold_zero_disables_auto_async_even_at_120(self):
        # The core of BUG_0723: 0 = disabled, so a 120s timeout stays sync.
        assert ShellCmd._resolve_run_async('auto', 120, 0) is False

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_threshold_zero_never_auto_asyncs(self):
        # Any positive timeout with threshold 0 stays sync.
        assert ShellCmd._resolve_run_async('auto', 1, 0) is False

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_negative_threshold_treated_as_disabled(self):
        assert ShellCmd._resolve_run_async('auto', 120, -5) is False

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_explicit_async_wins_over_disabled_threshold(self):
        # threshold 0 must not suppress an explicit async request.
        assert ShellCmd._resolve_run_async('async', 10, 0) is True

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_explicit_async_wins_at_low_timeout(self):
        assert ShellCmd._resolve_run_async('async', 10, 60) is True

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_explicit_sync_wins_over_large_timeout(self):
        assert ShellCmd._resolve_run_async('sync', 120, 60) is False

    @pytest.mark.blackbox_exempt('JWB: private _resolve_run_async decision helper; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_safe_never_async_via_this_helper(self):
        # 'safe' is dispatched separately; it must not be treated as async here.
        assert ShellCmd._resolve_run_async('safe', 120, 60) is False


# ────────────────────────────────────────────────────────────────────────────────
# Layer 2 — live read from pool.settings (constant fallback)
# ────────────────────────────────────────────────────────────────────────────────
class TestResolveThresholdLiveRead:
    """Threshold read from agent_pool.settings at call time; constant fallback."""

    @pytest.mark.blackbox_exempt('JWB: private _resolve_auto_async_threshold reader; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_reads_live_setting(self):
        tool = ShellCmd()
        tool.agent_pool = SimpleNamespace(settings=SimpleNamespace(auto_async_timeout_threshold=0))
        assert tool._resolve_auto_async_threshold() == 0

    @pytest.mark.blackbox_exempt('JWB: private _resolve_auto_async_threshold reader; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_reads_live_nonzero(self):
        tool = ShellCmd()
        tool.agent_pool = SimpleNamespace(settings=SimpleNamespace(auto_async_timeout_threshold=120))
        assert tool._resolve_auto_async_threshold() == 120

    @pytest.mark.blackbox_exempt('JWB: private _resolve_auto_async_threshold reader; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_no_pool_falls_back_to_constant(self):
        tool = ShellCmd()
        tool.agent_pool = None
        assert tool._resolve_auto_async_threshold() == AUTO_ASYNC_TIMEOUT_THRESHOLD

    @pytest.mark.blackbox_exempt('JWB: private _resolve_auto_async_threshold reader; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_pool_without_settings_falls_back(self):
        tool = ShellCmd()
        tool.agent_pool = SimpleNamespace()  # genuinely lacks .settings (NOT a MagicMock)
        assert tool._resolve_auto_async_threshold() == AUTO_ASYNC_TIMEOUT_THRESHOLD

    @pytest.mark.blackbox_exempt('JWB: private _resolve_auto_async_threshold reader; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_settings_without_field_falls_back(self):
        tool = ShellCmd()
        tool.agent_pool = SimpleNamespace(settings=SimpleNamespace())  # settings lacks the field
        assert tool._resolve_auto_async_threshold() == AUTO_ASYNC_TIMEOUT_THRESHOLD

    @pytest.mark.blackbox_exempt('JWB: constant default pin (AUTO_ASYNC_TIMEOUT_THRESHOLD == 60); no public observer for the settings constant')
    def test_constant_default_is_sixty(self):
        # The fallback must equal current (pre-fix) behavior so defaults are unchanged.
        assert AUTO_ASYNC_TIMEOUT_THRESHOLD == 60

    @pytest.mark.blackbox_exempt('JWB: private _resolve_auto_async_threshold reader; public consumer ShellCmd.call() covered by TestCallIntegration')
    def test_magicmock_pool_falls_back_to_constant(self):
        # The int(MagicMock()) == 1 trap: a plain MagicMock's auto-created settings field is
        # NOT an int, so the resolver must fall back to the constant rather than silently
        # resolve to 1 (which would async-ify every command with timeout > 1s). Mirrors the
        # bare-MagicMock pools in tests/test_async_shell_cmd.py.
        tool = ShellCmd()
        tool.agent_pool = MagicMock()
        assert tool._resolve_auto_async_threshold() == AUTO_ASYNC_TIMEOUT_THRESHOLD


# ────────────────────────────────────────────────────────────────────────────────
# Layer 3a — config handler (int coercion, clamp >= 0 since 0 = disabled)
# ────────────────────────────────────────────────────────────────────────────────
class TestHandler:
    def _handlers(self):
        from agent_cascade.config_handlers import CONFIG_HANDLERS
        return CONFIG_HANDLERS

    def test_handler_sets_zero(self):
        pool = SimpleNamespace(settings=SimpleNamespace(auto_async_timeout_threshold=60))
        self._handlers()[KEY]({'auto_async_timeout_threshold': 0}, pool, [])
        assert pool.settings.auto_async_timeout_threshold == 0

    def test_handler_coerces_string_to_int(self):
        pool = SimpleNamespace(settings=SimpleNamespace(auto_async_timeout_threshold=60))
        self._handlers()[KEY]({'auto_async_timeout_threshold': '45'}, pool, [])
        assert pool.settings.auto_async_timeout_threshold == 45

    def test_handler_clamps_negative_to_zero(self):
        pool = SimpleNamespace(settings=SimpleNamespace(auto_async_timeout_threshold=60))
        self._handlers()[KEY]({'auto_async_timeout_threshold': -10}, pool, [])
        assert pool.settings.auto_async_timeout_threshold == 0

    def test_handler_noop_without_settings(self):
        pool = SimpleNamespace()  # genuinely lacks .settings
        self._handlers()[KEY]({'auto_async_timeout_threshold': 30}, pool, [])
        assert not hasattr(pool, 'settings')

    def test_handler_none_pool_is_noop(self):
        self._handlers()[KEY]({'auto_async_timeout_threshold': 30}, None, [])


# ────────────────────────────────────────────────────────────────────────────────
# Layer 3b — wiring seams (SSoT chain)
# ────────────────────────────────────────────────────────────────────────────────
class TestWiringSeams:
    def test_pool_settings_field_default(self):
        from agent_cascade.agent_instance import PoolSettings
        assert PoolSettings().auto_async_timeout_threshold == 60

    def test_in_pool_settings_keys(self):
        from agent_cascade.config_handlers import POOL_SETTINGS_KEYS
        assert KEY in POOL_SETTINGS_KEYS, f"{KEY} missing from POOL_SETTINGS_KEYS (save trigger)"

    def test_in_non_llm_keys(self):
        from agent_cascade.constants import NON_LLM_KEYS
        assert KEY in NON_LLM_KEYS, f"{KEY} missing from NON_LLM_KEYS (would leak to LLM API)"

    def test_handler_registered(self):
        from agent_cascade.config_handlers import CONFIG_HANDLERS
        assert KEY in CONFIG_HANDLERS

    def test_emitted_by_shared_snapshot(self):
        from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot
        from agent_cascade.agent_instance import PoolSettings

        class _StubPool:
            settings = PoolSettings()
            llm_cfg = {}

        snapshot = build_pool_settings_snapshot(_StubPool())
        assert KEY in snapshot, f"{KEY} not emitted by the registry-driven snapshot"
        assert snapshot[KEY] == 60

    def test_validate_registry_passes(self):
        # Fails loudly on count drift (147→148 bump) or orphan/unregistered handler.
        from agent_cascade.settings_registry import validate_registry
        validate_registry()

    def test_ui_control_present_in_index_html(self):
        index_html = Path('web_ui/index.html').read_text(encoding='utf-8')
        assert 'id="setting-auto-async-timeout"' in index_html, \
            'missing #setting-auto-async-timeout input in index.html'

    @pytest.mark.blackbox_exempt('JWB: web_ui/app.js text pins are the shipped UI contract (hydration key + 0-preservation idiom); no runtime observer in Python tests')
    def test_ui_hydrated_and_sent_in_app_js(self):
        app_js = Path('web_ui/app.js').read_text(encoding='utf-8')
        # POOL_SETTINGS_MAP hydration entry (server → UI).
        assert "key: 'auto_async_timeout_threshold'" in app_js, \
            'missing POOL_SETTINGS_MAP entry for auto_async_timeout_threshold'
        # getGenerateCfg must send it.
        assert 'cfg.auto_async_timeout_threshold =' in app_js, \
            'getGenerateCfg must forward auto_async_timeout_threshold'
        # 0 = disabled must survive: the assignment must NOT use the `parseInt(...) || 60`
        # idiom, which would silently turn a legitimate 0 back into the default.
        assert 'cfg.auto_async_timeout_threshold = parseInt' not in app_js, \
            '0 must be preserved — parse then NaN-guard, not `parseInt(...) || 60`'


# ────────────────────────────────────────────────────────────────────────────────
# Layer 3c — call() integration (real dispatch, patched launchers)
# ────────────────────────────────────────────────────────────────────────────────
def _tool_with_threshold(threshold):
    """A real ShellCmd wired to a pool carrying a REAL settings object.

    ``pool.get_instance`` returns None so the caller instance is None and the AUTO
    RAM-floor probe is skipped — the only thing under test is the mode decision.
    """
    pool = MagicMock()
    pool.get_instance = lambda name: None
    pool.settings = SimpleNamespace(auto_async_timeout_threshold=threshold)
    tool = ShellCmd()
    tool.agent_pool = pool
    return tool


def _drive(tool, params):
    """Run call() with all three dispatchers patched; return which path executed."""
    with patch.object(tool, '_execute_safe', side_effect=lambda **k: 'SAFE') as safe, \
            patch.object(tool, '_execute_sync', side_effect=lambda **k: 'SYNC') as sync, \
            patch.object(tool, '_launch_async', side_effect=lambda **k: 'ASYNC') as async_:
        out = tool.call(params)
    return out, safe.called, sync.called, async_.called


class TestCallIntegration:
    @pytest.mark.blackbox_exempt('JWB: patch_private dispatch seams (_execute_safe/_execute_sync/_launch_async); returned ASYNC/SYNC/SAFE string is the observable')
    def test_default_threshold_auto_asyncs_at_120(self):
        # 60s default, auto mode, 120s timeout → backgrounds (unchanged old behavior).
        tool = _tool_with_threshold(60)
        out, s, sy, a = _drive(tool, {'command': 'python build.py', 'justification': 'build', 'timeout': 120})
        assert out == 'ASYNC' and a and not sy

    @pytest.mark.blackbox_exempt('JWB: patch_private dispatch seams (_execute_safe/_execute_sync/_launch_async); returned ASYNC/SYNC/SAFE string is the observable')
    def test_threshold_zero_runs_blocking_at_120(self):
        # 0 = disabled → the 120s timeout runs sync (the headline BUG_0723 fix).
        tool = _tool_with_threshold(0)
        out, s, sy, a = _drive(tool, {'command': 'pytest', 'justification': 'tests', 'timeout': 120})
        assert out == 'SYNC' and sy and not a

    @pytest.mark.blackbox_exempt('JWB: patch_private dispatch seams (_execute_safe/_execute_sync/_launch_async); returned ASYNC/SYNC/SAFE string is the observable')
    def test_explicit_sync_wins_at_120(self):
        # Explicit sync overrides even an auto-async-eligible threshold.
        tool = _tool_with_threshold(60)
        out, s, sy, a = _drive(tool, {'command': 'python build.py', 'justification': 'build',
                                      'timeout': 120, 'execution_mode': 'sync'})
        assert out == 'SYNC' and sy and not a

    @pytest.mark.blackbox_exempt('JWB: patch_private dispatch seams (_execute_safe/_execute_sync/_launch_async); returned ASYNC/SYNC/SAFE string is the observable')
    def test_explicit_async_wins_at_low_timeout(self):
        # Explicit async at timeout 10 with threshold 60 → still backgrounds.
        tool = _tool_with_threshold(60)
        out, s, sy, a = _drive(tool, {'command': 'sleep 5', 'justification': 'bg',
                                      'timeout': 10, 'execution_mode': 'async'})
        assert out == 'ASYNC' and a and not sy

    @pytest.mark.blackbox_exempt('JWB: patch_private dispatch seams (_execute_safe/_execute_sync/_launch_async); returned ASYNC/SYNC/SAFE string is the observable')
    def test_auto_at_exact_threshold_is_sync(self):
        # timeout == threshold → not >, stays sync (strict-greater boundary).
        tool = _tool_with_threshold(60)
        out, s, sy, a = _drive(tool, {'command': 'python build.py', 'justification': 'build', 'timeout': 60})
        assert out == 'SYNC' and sy and not a

    @pytest.mark.blackbox_exempt('JWB: patch_private dispatch seams (_execute_safe/_execute_sync/_launch_async); returned ASYNC/SYNC/SAFE string is the observable')
    def test_no_pool_uses_default_sixty(self):
        # No pool → constant fallback 60 → auto at 120 backgrounds.
        tool = ShellCmd()
        tool.agent_pool = None
        out, s, sy, a = _drive(tool, {'command': 'python build.py', 'justification': 'build', 'timeout': 120})
        assert out == 'ASYNC' and a and not sy
