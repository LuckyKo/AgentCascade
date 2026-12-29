"""Shared persistence for media_gen settings.

media_gen settings live as a top-level ``media_gen`` object inside the common
``pool_settings.json`` file so there is one settings file / source of truth:
export/import, pool saves, the REST routes (``/api/media_gen``), and the
media_gen tool all read and write the same key.

A legacy standalone ``<config dir>/media_gen/media_gen.json`` file is read only
as a one-time migration source: when ``pool_settings.json`` has no ``media_gen``
key and the legacy file exists, the legacy value is moved into
``pool_settings.json`` on first load/read and the legacy file is removed. After
migration ``pool_settings.json`` is the only media_gen settings file.
"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from agent_cascade import settings
from agent_cascade.instance_id import instance_scoped_filename
from agent_cascade.log import logger
from agent_cascade.utils.atomic_json import atomic_write_json

#: Top-level key in ``pool_settings.json`` holding the media_gen settings object.
MEDIA_GEN_KEY = 'media_gen'

#: Serializes read-modify-write cycles on the shared pool_settings file between
#: media_gen writes, legacy migration, and AgentPool._save_pool_settings().
_POOL_SETTINGS_LOCK = threading.RLock()


def pool_settings_lock() -> threading.RLock:
    """Return the shared reentrant lock guarding pool_settings read-modify-write."""
    return _POOL_SETTINGS_LOCK


def resolve_config_dir() -> Path:
    """Resolve the config directory for media_gen settings at call time.

    ``AGENT_CASCADE_TEST_CONFIG_DIR`` (the test-only redirect set per test by
    conftest) wins so tests never touch the production ``config/`` directory;
    otherwise the production resolver honors ``AGENT_CASCADE_CONFIG_DIR`` and
    falls back to the project ``config/`` directory.
    """
    test_dir = os.getenv('AGENT_CASCADE_TEST_CONFIG_DIR')
    if test_dir:
        return Path(test_dir)
    return settings.resolve_config_dir()


def pool_settings_path() -> Path:
    """Return the instance-scoped shared ``pool_settings.json`` path."""
    return resolve_config_dir() / instance_scoped_filename('pool_settings')


def legacy_media_gen_config_path() -> Path:
    """Return the legacy standalone ``media_gen/media_gen.json`` path."""
    return resolve_config_dir() / 'media_gen' / 'media_gen.json'


def media_gen_config_path() -> Path:
    """Return the file that stores media_gen settings (the shared pool settings file)."""
    return pool_settings_path()


def _read_json_object(path: Path) -> Optional[dict]:
    """Read ``path`` as a JSON object; return None when missing/invalid/non-dict."""
    try:
        with open(path, 'r', encoding='utf-8-sig') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_legacy_media_gen(legacy_path: Path) -> Optional[dict]:
    """Read a legacy media_gen JSON file, dropping the read-only project_root key."""
    data = _read_json_object(legacy_path)
    if data is None:
        return None
    data = copy.deepcopy(data)
    data.pop('project_root', None)
    return data


def _sanitize(config: Any) -> dict:
    """Return a deep copy of a media_gen config without the read-only project_root key."""
    cfg = copy.deepcopy(config) if isinstance(config, dict) else {}
    cfg.pop('project_root', None)
    return cfg


def _invalidate_tools_cache() -> None:
    """Bust the media_gen tool's TTL cache after a store mutation."""
    try:
        from agent_cascade.tools.media_gen import _invalidate_media_gen_config
        _invalidate_media_gen_config()
    except Exception as exc:  # pragma: no cover - defensive against import cycles
        logger.debug('media_gen cache invalidation skipped: %s', exc)


def _remove_legacy_file(legacy_path: Path) -> None:
    """Delete the legacy standalone media_gen file after it has been migrated."""
    try:
        legacy_path.unlink()
        logger.info('[media_gen] Removed migrated legacy file %s', legacy_path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning('[media_gen] Failed to remove migrated legacy %s: %s', legacy_path, exc)


def _write_pool_settings_media_gen(pool_file: Path, config: dict) -> None:
    """Set the media_gen key in ``pool_file`` (preserving every other key) atomically.

    Caller must hold ``_POOL_SETTINGS_LOCK``. Invalidates the tool cache.
    """
    data = _read_json_object(pool_file) or {}
    data[MEDIA_GEN_KEY] = _sanitize(config)
    atomic_write_json(pool_file, data)
    _invalidate_tools_cache()


def _get_for_file_locked(pool_file: Path) -> dict:
    """Read media_gen settings for ``pool_file``; migrate legacy if absent.

    Caller must hold ``_POOL_SETTINGS_LOCK``.
    """
    legacy_path = pool_file.parent / 'media_gen' / 'media_gen.json'
    data = _read_json_object(pool_file)
    if data is not None and MEDIA_GEN_KEY in data:
        value = data.get(MEDIA_GEN_KEY)
        if isinstance(value, dict):
            # pool_settings owns media_gen now; drop any legacy file left behind
            # by an earlier migration so there is only one settings file.
            if legacy_path.exists():
                _remove_legacy_file(legacy_path)
            return _sanitize(value)
        logger.warning('[media_gen] Ignoring non-dict %s key in %s', MEDIA_GEN_KEY, pool_file)

    legacy = _read_legacy_media_gen(legacy_path)
    if legacy:
        try:
            _write_pool_settings_media_gen(pool_file, legacy)
            _remove_legacy_file(legacy_path)
            logger.info('[media_gen] Migrated legacy %s into %s', legacy_path, pool_file)
        except OSError as exc:
            logger.warning('[media_gen] Failed to migrate legacy %s into %s: %s',
                           legacy_path, pool_file, exc)
        return legacy
    return {}


def get_media_gen_config() -> dict:
    """Return the current media_gen settings object (copy).

    Reads the ``media_gen`` key from ``pool_settings.json``; if absent, falls back
    to the legacy ``media_gen/media_gen.json`` file and migrates it in place.
    Returns ``{}`` when neither exists or the value is unreadable.
    """
    with _POOL_SETTINGS_LOCK:
        return _get_for_file_locked(pool_settings_path())


def save_media_gen_config(config: dict) -> None:
    """Persist ``config`` as the ``media_gen`` key in ``pool_settings.json``.

    Preserves every other key in the shared file (read-modify-write under the
    shared lock) and invalidates the media_gen tool cache.
    """
    if not isinstance(config, dict):
        raise TypeError('media_gen config must be a dict')
    with _POOL_SETTINGS_LOCK:
        _write_pool_settings_media_gen(pool_settings_path(), config)


def validate_media_gen_config(config: Any) -> Optional[str]:
    """Validate a media_gen settings object; return an error message or None.

    Each registered backend block must be a JSON object so the tool's ``.get()``
    calls stay safe. The validation set is the data-driven backend manifest, so a
    newly registered backend validates automatically.
    """
    if not isinstance(config, dict):
        return 'Body must be a JSON object'
    from agent_cascade.tools.media_backends import manifest_ids
    for block_key in manifest_ids():
        if block_key in config and not isinstance(config[block_key], dict):
            return f'Invalid {block_key} block'
    return None


def ensure_legacy_migrated(pool_file: Optional[Path] = None) -> None:
    """Migrate legacy media_gen settings into ``pool_file`` when not yet present.

    Called from the pool-settings load path so an existing installation picks up
    legacy media_gen settings on first boot (also covers a missing pool_settings
    file, where ``_load_pool_settings`` otherwise returns early).
    """
    try:
        target = Path(pool_file) if pool_file is not None else pool_settings_path()
        with _POOL_SETTINGS_LOCK:
            legacy_path = target.parent / 'media_gen' / 'media_gen.json'
            data = _read_json_object(target)
            if data is not None and isinstance(data.get(MEDIA_GEN_KEY), dict):
                if legacy_path.exists():
                    _remove_legacy_file(legacy_path)
                return
            legacy = _read_legacy_media_gen(legacy_path)
            if not legacy:
                return
            _write_pool_settings_media_gen(target, legacy)
            _remove_legacy_file(legacy_path)
            logger.info('[media_gen] Migrated legacy media_gen settings into %s', target)
    except (OSError, TypeError, AttributeError) as exc:
        logger.debug('[media_gen] Legacy migration skipped: %s', exc)


def current_media_gen_for_save(pool_file: Path) -> dict:
    """Return the media_gen settings to attach to a pool_settings save.

    For the shared store file this is the authoritative store read (including
    legacy migration). For a pool bound to a different file path, preserve that
    file's own media_gen key (or migrate its sibling legacy file).
    """
    target = Path(pool_file)
    with _POOL_SETTINGS_LOCK:
        if target == pool_settings_path():
            return _get_for_file_locked(target)
        legacy_path = target.parent / 'media_gen' / 'media_gen.json'
        data = _read_json_object(target)
        if data is not None and isinstance(data.get(MEDIA_GEN_KEY), dict):
            if legacy_path.exists():
                _remove_legacy_file(legacy_path)
            return _sanitize(data[MEDIA_GEN_KEY])
        legacy = _read_legacy_media_gen(legacy_path)
        if legacy:
            try:
                _write_pool_settings_media_gen(target, legacy)
                _remove_legacy_file(legacy_path)
            except OSError as exc:
                logger.debug('[media_gen] Failed to migrate legacy config for %s: %s', target, exc)
            return legacy
        return {}
