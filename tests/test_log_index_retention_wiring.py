"""Wiring regression for the BUG_0470 log_index retention pool settings.

Two keys, both scalar ``PoolSettings`` fields mirroring the ``enable_log_index``
neighbor:

* ``log_index_prune_dead_files`` (bool, default True) — drop index rows for
  source files that no longer exist.
* ``log_index_max_db_mb`` (int, default 0 = disabled) — opt-in DB size cap.

Each must appear in every derived registry surface at once (source ``_POOL_KEYS``,
the derived ``POOL_SETTINGS_KEYS`` save-trigger set, the ``SETTINGS_REGISTRY`` spec
table, the auto-seeded dataclass default, and a registered config handler).
``validate_registry()`` enforces the count drift-guard (130) and bidirectional
handler coverage, so it must pass.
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

# (key, default) — defaults are behavior-preserving: prune ON, cap OFF.
KEYS = [('log_index_prune_dead_files', True), ('log_index_max_db_mb', 0)]


@pytest.mark.parametrize('key,default', KEYS)
class TestKeyPresentInEverySurface:

    def test_in_source_key_list(self, key, default):
        assert key in _POOL_KEYS

    def test_in_derived_pool_settings_keys(self, key, default):
        assert key in POOL_SETTINGS_KEYS

    def test_in_registry_spec_table(self, key, default):
        assert key in SETTINGS_REGISTRY

    def test_spec_is_pool_kind_with_handler(self, key, default):
        spec = SETTINGS_REGISTRY[key]
        assert spec.kind == 'pool'
        assert spec.handler == key  # _make_specs assigns handler=key for pool keys


@pytest.mark.parametrize('key,default', KEYS)
class TestDefault:

    def test_dataclass_default(self, key, default):
        """Behavior-preserving defaults: prune dead files ON, size cap OFF (0)."""
        assert getattr(PoolSettings, key, None) == default
        assert getattr(PoolSettings(), key) == default

    def test_registry_default_matches_dataclass(self, key, default):
        assert SETTINGS_REGISTRY[key].default == default

    def test_field_declared_on_dataclass(self, key, default):
        assert key in {f.name for f in fields(PoolSettings)}


class TestHandlerCoercion:

    def test_prune_dead_files_coerces_to_bool(self):
        """Bool field: the handler writes a real bool from the raw UI value."""
        class _Settings:
            log_index_prune_dead_files = True

        class _Pool:
            settings = _Settings()

        pool = _Pool()
        h = CONFIG_HANDLERS['log_index_prune_dead_files']
        h({'log_index_prune_dead_files': False}, pool, [])
        assert pool.settings.log_index_prune_dead_files is False
        h({'log_index_prune_dead_files': 1}, pool, [])
        assert pool.settings.log_index_prune_dead_files is True

    def test_max_db_mb_clamps_to_nonnegative_int(self):
        """Int field with a 0 floor: negative → 0 (disabled), coerced to int."""
        class _Settings:
            log_index_max_db_mb = 0

        class _Pool:
            settings = _Settings()

        pool = _Pool()
        h = CONFIG_HANDLERS['log_index_max_db_mb']
        h({'log_index_max_db_mb': '50'}, pool, [])
        assert pool.settings.log_index_max_db_mb == 50
        h({'log_index_max_db_mb': -7}, pool, [])
        assert pool.settings.log_index_max_db_mb == 0  # floor at disabled
        assert isinstance(pool.settings.log_index_max_db_mb, int)


@pytest.mark.parametrize('key', [k for k, _ in KEYS])
class TestHandlerMissingKey:

    def test_handler_missing_key_raises(self, key):
        """Subscript access (matching siblings): a missing key is a wiring bug and
        must fail loudly, not be silently defaulted."""
        class _Settings:
            log_index_prune_dead_files = True
            log_index_max_db_mb = 5

        class _Pool:
            settings = _Settings()

        pool = _Pool()
        with pytest.raises(KeyError):
            CONFIG_HANDLERS[key]({}, pool, [])


class TestRegistryIntegrity:

    def test_pinned_count_bumped_for_two_new_keys(self):
        """The drift guard must have been raised to 148 for the newly added key."""
        assert _POOL_SETTINGS_KEY_COUNT == 148
        assert len(POOL_SETTINGS_KEYS) == _POOL_SETTINGS_KEY_COUNT

    def test_validate_registry_passes(self):
        # Fails loudly on count drift or orphan/unregistered handler.
        validate_registry()
