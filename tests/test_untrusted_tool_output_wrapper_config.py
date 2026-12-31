"""Wiring + handler + persistence tests for the ``untrusted_tool_output_wrapper`` UI
toggle (BUG_0450).

This is the per-pool, WebUI-editable source of truth for the trust-boundary wrapper
(OWASP LLM01). The registry is the single source of truth for settings, so the key
must appear in every derived surface at once: ``_POOL_KEYS`` -> derived
``POOL_SETTINGS_KEYS`` save-trigger set -> ``SETTINGS_REGISTRY`` spec table, the
dataclass default (auto-seeded via ``_POOL_FIELD_DEFAULTS``), ``NON_LLM_KEYS`` (so the
value is stripped before it reaches the LLM API payload), and a registered config
handler. ``validate_registry()`` enforces the count drift-guard and bidirectional
handler coverage, so it must pass with the bumped count.

TRAP: the handler guard is ``hasattr(agent_pool, 'settings')``. A bare MagicMock pool
auto-creates ``settings``, making the guard vacuous — and ``getattr(mock.settings,
'untrusted_tool_output_wrapper', False)`` is a truthy MagicMock, not ``False``. Every
fake pool here is a plain object whose ``settings`` attribute (or absence) is asserted
explicitly. Runtime read/precedence behavior lives in test_untrusted_tool_output.py.
"""

from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cascade.agent_instance import PoolSettings
from agent_cascade.config_handlers import CONFIG_HANDLERS
from agent_cascade.constants import NON_LLM_KEYS
from agent_cascade.settings_registry import (
    POOL_SETTINGS_KEYS,
    SETTINGS_REGISTRY,
    _POOL_KEYS,
    _POOL_SETTINGS_KEY_COUNT,
    validate_registry,
)

KEY = 'untrusted_tool_output_wrapper'
DOM_ID = 'setting-untrusted-tool-output-wrapper'


class TestPoolSettingsField:
    """The new PoolSettings field exists with the correct (OFF) default."""

    def test_field_declared_on_dataclass(self):
        assert KEY in {f.name for f in fields(PoolSettings)}

    def test_default_is_false(self):
        """Off by default — opt-in, matching the env-var default in settings.py."""
        assert PoolSettings().untrusted_tool_output_wrapper is False
        assert SETTINGS_REGISTRY[KEY].default is False


class TestWiringSeams:
    """The key is present in every seam that carries it."""

    def test_in_source_key_list(self):
        assert KEY in _POOL_KEYS

    def test_in_derived_pool_settings_keys(self):
        assert KEY in POOL_SETTINGS_KEYS

    def test_in_registry_spec_table(self):
        assert KEY in SETTINGS_REGISTRY

    def test_spec_is_pool_kind_with_handler(self):
        spec = SETTINGS_REGISTRY[KEY]
        assert spec.kind == 'pool'
        assert spec.handler == KEY  # _make_specs assigns handler=key for pool keys

    def test_in_non_llm_keys(self):
        assert KEY in NON_LLM_KEYS, \
            f"{KEY} missing from NON_LLM_KEYS (would be forwarded as an LLM API param)"

    def test_handler_registered(self):
        assert KEY in CONFIG_HANDLERS

    def test_registry_drift_guard_bumped(self):
        assert _POOL_SETTINGS_KEY_COUNT == 152
        assert len(POOL_SETTINGS_KEYS) == _POOL_SETTINGS_KEY_COUNT
        validate_registry()

    def test_emitted_by_shared_snapshot(self):
        """Both state-builder payload paths share build_pool_settings_snapshot, which
        auto-emits every broadcast pool key; the shared seam cannot drift."""
        src = Path('agent_cascade/api_integration_pkg/state_builder.py').read_text(encoding='utf-8')
        assert src.count('pool_settings = build_pool_settings_snapshot(pool)') >= 2, \
            f"{KEY}: both state_builder paths must share build_pool_settings_snapshot"

        from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot

        class _StubPool:
            settings = PoolSettings()
            llm_cfg = {}

        assert KEY in build_pool_settings_snapshot(_StubPool()), \
            f"{KEY} not emitted by the registry-driven snapshot"

    def test_frontend_seams_reference_key(self):
        """app.js must reference the key in POOL_SETTINGS_MAP, saveSettings() and
        getGenerateCfg(); index.html must carry the checkbox input id."""
        app_js = Path('web_ui/app.js').read_text(encoding='utf-8')
        index_html = Path('web_ui/index.html').read_text(encoding='utf-8')

        assert "id: '#setting-untrusted-tool-output-wrapper'" in app_js, \
            f"{KEY}: missing POOL_SETTINGS_MAP entry for #{DOM_ID}"
        assert f"cfg.{KEY} = $('#{DOM_ID}').checked" in app_js, \
            f"{KEY}: missing getGenerateCfg() send"
        assert f"s['{KEY}']" in app_js, \
            f"{KEY}: missing saveSettings() localStorage mirror"
        assert f'id="{DOM_ID}"' in index_html, f"missing input id {DOM_ID} in index.html"


class TestHandler:
    """Unit test for the factory-generated handler for config key 'untrusted_tool_output_wrapper' — live mutation, no restart."""

    def _pool(self, initial):
        return SimpleNamespace(settings=SimpleNamespace(**{KEY: initial}))

    def test_handler_sets_true(self):
        pool = self._pool(False)
        CONFIG_HANDLERS[KEY]({KEY: True}, pool, [])
        assert pool.settings.untrusted_tool_output_wrapper is True

    def test_handler_sets_false(self):
        pool = self._pool(True)
        CONFIG_HANDLERS[KEY]({KEY: False}, pool, [])
        assert pool.settings.untrusted_tool_output_wrapper is False

    def test_handler_coerces_to_bool(self):
        pool = self._pool(False)
        CONFIG_HANDLERS[KEY]({KEY: 1}, pool, [])
        assert pool.settings.untrusted_tool_output_wrapper is True  # and a real bool
        assert isinstance(pool.settings.untrusted_tool_output_wrapper, bool)

    def test_handler_defaults_missing_key_off(self):
        """Mirrors the factory-generated 'soft_turn_limit' handler (.get with False default):
        a missing key is a no-op, not a KeyError. This toggle is default-OFF, so the safe default is False."""
        pool = self._pool(True)
        CONFIG_HANDLERS[KEY]({}, pool, [])
        assert pool.settings.untrusted_tool_output_wrapper is False

    def test_handler_noop_without_settings(self):
        """A pool object without .settings must be skipped cleanly (no AttributeError)."""
        bare_pool = SimpleNamespace()  # no .settings attribute at all
        CONFIG_HANDLERS[KEY]({KEY: False}, bare_pool, [])
        assert not hasattr(bare_pool, 'settings')

    def test_handler_none_pool_is_noop(self):
        CONFIG_HANDLERS[KEY]({KEY: False}, None, [])


class TestPersistenceRoundTrip:
    """The value survives the pool_settings.json serializer in both directions."""

    def test_to_dict_carries_key(self):
        ps = PoolSettings()
        ps.untrusted_tool_output_wrapper = True
        assert ps.to_dict()[KEY] is True

    def test_from_dict_round_trip(self):
        ps = PoolSettings()
        ps.untrusted_tool_output_wrapper = True
        restored = PoolSettings.from_dict(ps.to_dict())
        assert restored.untrusted_tool_output_wrapper is True

    def test_from_dict_missing_key_uses_off_default(self):
        data = {'unrelated': 'ignored'}
        assert PoolSettings.from_dict(data).untrusted_tool_output_wrapper is False

    def test_handler_then_persist_then_reload(self):
        """Set via handler -> persist via to_dict -> reload -> value is preserved."""
        pool = SimpleNamespace(settings=PoolSettings())
        CONFIG_HANDLERS[KEY]({KEY: True}, pool, [])
        assert pool.settings.untrusted_tool_output_wrapper is True
        # config_persist writes pool.settings.to_dict() to pool_settings.json.
        disk = pool.settings.to_dict()
        assert disk[KEY] is True
        restored = PoolSettings.from_dict(disk)
        assert restored.untrusted_tool_output_wrapper is True


class TestRouterApply:
    """ConfigUpdateRouter.apply() mutates the live pool.settings without restart."""

    def test_router_apply_live_mutation(self):
        import asyncio
        from agent_cascade.config_handlers import ConfigUpdateRouter

        pool = SimpleNamespace(settings=SimpleNamespace(untrusted_tool_output_wrapper=False))
        router = ConfigUpdateRouter(pool, [])
        asyncio.new_event_loop().run_until_complete(
            router.apply({KEY: True}))
        assert pool.settings.untrusted_tool_output_wrapper is True
