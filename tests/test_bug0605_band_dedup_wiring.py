"""BUG_0605 wiring for the context-warning band-dedup knobs.

Two pool-backed, UI-editable settings that gate the context-window warning banner:
- ``compression_warning_band_dedup`` (bool, default OFF): ON dedups the banner to once per
  escalation band; OFF (default) re-fires it every turn the context stays over the threshold.
- ``compression_warning_band_size`` (int, default 10): the band width (pct points) used by the
  limiter above; only consulted when band dedup is ON, clamped to a minimum of 1.

The registry is the single source of truth for pool settings, so each key must appear in every
derived surface at once (``_POOL_KEYS``, ``POOL_SETTINGS_KEYS``, ``SETTINGS_REGISTRY``, the
dataclass default auto-seeded via ``_POOL_FIELD_DEFAULTS``) with a registered config handler.
``validate_registry()`` enforces the count drift-guard and bidirectional handler coverage.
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

BOOL_KEY = 'compression_warning_band_dedup'
SIZE_KEY = 'compression_warning_band_size'
KEYS = (BOOL_KEY, SIZE_KEY)


class TestKeysPresentInEverySurface:

    @pytest.mark.parametrize('key', KEYS)
    def test_in_source_key_list(self, key):
        assert key in _POOL_KEYS

    @pytest.mark.parametrize('key', KEYS)
    def test_in_derived_pool_settings_keys(self, key):
        assert key in POOL_SETTINGS_KEYS

    @pytest.mark.parametrize('key', KEYS)
    def test_in_registry_spec_table(self, key):
        assert key in SETTINGS_REGISTRY

    @pytest.mark.parametrize('key', KEYS)
    def test_spec_is_pool_kind_with_handler(self, key):
        spec = SETTINGS_REGISTRY[key]
        assert spec.kind == 'pool'
        assert spec.handler == key  # _make_specs assigns handler=key for pool keys

    @pytest.mark.parametrize('key', KEYS)
    def test_field_declared_on_dataclass(self, key):
        assert key in {f.name for f in fields(PoolSettings)}


class TestDefaults:

    def test_band_dedup_dataclass_default_is_false(self):
        """OFF by default: the banner re-fires every turn unless the limiter is explicitly enabled."""
        assert PoolSettings().compression_warning_band_dedup is False

    def test_band_dedup_registry_default_matches_dataclass(self):
        assert SETTINGS_REGISTRY[BOOL_KEY].default is False

    def test_band_size_dataclass_default_is_ten(self):
        assert PoolSettings().compression_warning_band_size == 10

    def test_band_size_registry_default_matches_dataclass(self):
        assert SETTINGS_REGISTRY[SIZE_KEY].default == 10


class TestHandlers:

    @pytest.mark.parametrize('key', KEYS)
    def test_handler_registered(self, key):
        assert key in CONFIG_HANDLERS

    def test_band_dedup_handler_coerces_bool(self):
        """The handler writes the live pool.settings flag, coerced to bool."""
        class _Settings:
            compression_warning_band_dedup = False

        class _Pool:
            settings = _Settings()

        pool = _Pool()
        CONFIG_HANDLERS[BOOL_KEY]({BOOL_KEY: True}, pool, [])
        assert pool.settings.compression_warning_band_dedup is True
        CONFIG_HANDLERS[BOOL_KEY]({BOOL_KEY: 0}, pool, [])
        assert pool.settings.compression_warning_band_dedup is False

    def test_band_size_handler_clamps_min_one(self):
        """The handler coerces to int and clamps to >=1 so a zero/negative band never zeroes the modulo."""
        class _Settings:
            compression_warning_band_size = 10

        class _Pool:
            settings = _Settings()

        pool = _Pool()
        CONFIG_HANDLERS[SIZE_KEY]({SIZE_KEY: '20'}, pool, [])
        assert pool.settings.compression_warning_band_size == 20
        CONFIG_HANDLERS[SIZE_KEY]({SIZE_KEY: 0}, pool, [])
        assert pool.settings.compression_warning_band_size == 1
        CONFIG_HANDLERS[SIZE_KEY]({SIZE_KEY: -5}, pool, [])
        assert pool.settings.compression_warning_band_size == 1

    @pytest.mark.parametrize('key', KEYS)
    def test_handler_missing_key_raises(self, key):
        """Subscript access (matching siblings): a missing key is a wiring bug, not a silent default."""
        class _Settings:
            compression_warning_band_dedup = True
            compression_warning_band_size = 99

        class _Pool:
            settings = _Settings()

        pool = _Pool()
        with pytest.raises(KeyError):
            CONFIG_HANDLERS[key]({}, pool, [])


class TestRegistryIntegrity:

    def test_pinned_count_bumped_for_two_new_keys(self):
        """The drift guard must have been raised by 2 for the two newly added keys."""
        assert _POOL_SETTINGS_KEY_COUNT == 139
        assert len(POOL_SETTINGS_KEYS) == _POOL_SETTINGS_KEY_COUNT

    def test_validate_registry_passes(self):
        # Fails loudly on count drift or orphan/unregistered handler.
        validate_registry()
