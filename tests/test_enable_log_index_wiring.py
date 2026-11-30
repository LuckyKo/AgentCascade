"""Wiring regression for the ``enable_log_index`` pool setting.

The registry is the single source of truth for settings, so a new flag must appear
in every derived surface at once: the ``_POOL_KEYS`` source list, the derived
``POOL_SETTINGS_KEYS`` save-trigger set, the ``SETTINGS_REGISTRY`` spec table, the
dataclass default (auto-seeded via ``_POOL_FIELD_DEFAULTS``), and a registered config
handler. ``validate_registry()`` enforces the count drift-guard and bidirectional
handler coverage, so it must pass with the bumped count.
"""

from dataclasses import fields

import pytest

from agent_cascade.agent_instance import PoolSettings
from agent_cascade.config_handlers import CONFIG_HANDLERS
from agent_cascade.settings_registry import (
    POOL_SETTINGS_KEYS,
    SETTINGS_REGISTRY,
    _POOL_KEYS,
    _POOL_SETTINGS_KEY_COUNT,
    validate_registry,
)

KEY = 'enable_log_index'


class TestKeyPresentInEverySurface:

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


class TestDefault:

    def test_dataclass_default_is_true(self):
        """On by default — FTS5 index is zero-cost when idle (lazy build on search)."""
        assert getattr(PoolSettings, KEY, None) is True
        assert PoolSettings().enable_log_index is True

    def test_registry_default_matches_dataclass(self):
        spec = SETTINGS_REGISTRY[KEY]
        assert spec.default is True

    def test_field_declared_on_dataclass(self):
        assert KEY in {f.name for f in fields(PoolSettings)}


class TestHandler:

    def test_handler_registered(self):
        assert KEY in CONFIG_HANDLERS

    def test_handler_sets_flag_from_ui_cfg(self):
        """The handler writes the live pool.settings flag, coerced to bool."""
        class _Settings:
            enable_log_index = False

        class _Pool:
            settings = _Settings()

        pool = _Pool()
        CONFIG_HANDLERS[KEY]({'enable_log_index': True}, pool, [])
        assert pool.settings.enable_log_index is True
        CONFIG_HANDLERS[KEY]({'enable_log_index': 0}, pool, [])
        assert pool.settings.enable_log_index is False

    def test_handler_missing_key_raises(self):
        """Subscript access (matching siblings): a missing key is a wiring bug and
        must fail loudly, not be silently defaulted."""
        class _Settings:
            enable_log_index = True

        class _Pool:
            settings = _Settings()

        pool = _Pool()
        with pytest.raises(KeyError):
            CONFIG_HANDLERS[KEY]({}, pool, [])
        assert pool.settings.enable_log_index is True  # untouched on the raise


class TestRegistryIntegrity:

    def test_pinned_count_bumped_for_new_key(self):
        """The drift guard must have been raised for the newly added key."""
        assert _POOL_SETTINGS_KEY_COUNT == 119
        assert len(POOL_SETTINGS_KEYS) == _POOL_SETTINGS_KEY_COUNT

    def test_validate_registry_passes(self):
        # Fails loudly on count drift or orphan/unregistered handler.
        validate_registry()
