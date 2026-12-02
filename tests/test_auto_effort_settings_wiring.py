"""BUG_0413 — auto-effort pool-setting wiring (registry, handlers, non-LLM, UI controls).

Mirrors the enable_log_index wiring test: a new pool key must be registered, have a config
handler, be excluded from the LLM payload, and be present in both Web UI files.
"""

from pathlib import Path

from agent_cascade.config_handlers import CONFIG_HANDLERS
from agent_cascade.constants import NON_LLM_KEYS
from agent_cascade.settings_registry import (POOL_SETTINGS_KEYS,
                                             _POOL_SETTINGS_KEY_COUNT)

_KEYS = ('auto_effort_enabled', 'auto_effort_estimator')
_ROOT = Path(__file__).resolve().parents[1]


class TestRegistry:
    def test_keys_registered(self):
        for k in _KEYS:
            assert k in POOL_SETTINGS_KEYS, f'{k} must be a pool setting key'

    def test_pinned_count_matches_the_registry(self):
        # Internal consistency only: the absolute pin is shared with every other feature
        # (a concurrent key addition legitimately moves it), so asserting a literal here
        # would make unrelated features break this test.
        assert len(POOL_SETTINGS_KEYS) == _POOL_SETTINGS_KEY_COUNT


class TestHandlers:
    def test_handlers_registered(self):
        for k in _KEYS:
            assert k in CONFIG_HANDLERS, f'{k} must have a config handler'


class TestNonLlm:
    def test_excluded_from_llm_payload(self):
        for k in _KEYS:
            assert k in NON_LLM_KEYS, f'{k} is execution-control only and must not reach the LLM'


class TestUiControls:
    def test_index_html_has_controls(self):
        html = (_ROOT / 'web_ui' / 'index.html').read_text(encoding='utf-8')
        assert 'id="setting-auto-effort-enabled"' in html
        assert 'id="setting-auto-effort-estimator"' in html

    def test_app_js_maps_controls(self):
        js = (_ROOT / 'web_ui' / 'app.js').read_text(encoding='utf-8')
        assert "'auto_effort_enabled'" in js
        assert "'auto_effort_estimator'" in js

    def test_effort_selector_offers_auto_option(self):
        # The sidebar Effort dial must expose the auto mode directly (not only the
        # settings-panel checkbox): <option value="auto"> + the hydration/change hooks.
        html = (_ROOT / 'web_ui' / 'index.html').read_text(encoding='utf-8')
        js = (_ROOT / 'web_ui' / 'app.js').read_text(encoding='utf-8')
        assert '<option value="auto">Auto</option>' in html
        assert 'function syncEffortSelectMode' in js
        assert "queueSettingChange('auto_effort_enabled', true)" in js
        assert "queueSettingChange('auto_effort_enabled', false)" in js
