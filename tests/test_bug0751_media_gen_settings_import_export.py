"""Regression tests for BUG_0751: media_gen settings must round-trip export/import.

media_gen settings are stored as the top-level ``media_gen`` object in the shared
``pool_settings.json`` file (see ``agent_cascade.media_gen_config``), registered in
``SETTINGS_REGISTRY`` and the export/import allowlist, and served/updated by the
media_gen tool, REST routes, and the ``media_gen`` config handler.
"""
import asyncio
import json
import threading

from agent_cascade.agent_instance import PoolSettings
from agent_cascade.pool.config_persist import ConfigPersistMixin


SAMPLE_MEDIA_GEN = {
    'timeout': 180,
    'comfyui': {
        'url': 'http://127.0.0.1:8188',
        'workflow_dir': 'C:/workflows',
        'media_types': {'image': ['wf_a'], 'video': [], 'audio': []},
    },
    'sdcpp': {'binary': 'C:/bin/sd-cli.exe', 'default_sdcpp_config': 'z_image_turbo'},
    'kobold_tts': {'binary': 'C:/bin/koboldcpp.exe'},
    'chatterbox': {'python': 'C:/py/python.exe'},
}


class _Pool(ConfigPersistMixin):
    """Minimal pool double wiring the real persistence mixin to the test config dir."""

    def __init__(self):
        from agent_cascade import media_gen_config
        self.settings = PoolSettings()
        self.instances = {}
        self.templates = {}
        self.llm_cfg = {}
        self.operation_manager = None
        self.auto_security = False
        self._enable_async_shell_console_window = False
        self._ui_disabled_tools = {}
        self._ui_disabled_tools_lock = threading.RLock()
        self._ui_auto_load_skills = {}
        self._ui_auto_load_skills_lock = threading.RLock()
        self._pool_settings_path = media_gen_config.pool_settings_path()
        self._settings_save_lock = threading.Lock()

    def set_auto_security(self, enabled):
        self.auto_security = bool(enabled)


def _run(coro):
    return asyncio.run(coro)


def _make_handler(pool, frames):
    from agent_cascade.ws_handlers import WsMessageHandler

    async def _broadcast(frame):
        frames.append(frame)

    return WsMessageHandler(
        session={}, agent_pool=pool, agents=[], send_queue=None,
        broadcast_fn=_broadcast, build_state_fn=lambda: {}, start_gen_fn=None,
        session_lock=threading.Lock(), app=None)


def test_registry_and_allowlist_include_media_gen():
    from agent_cascade.config_handlers import CONFIG_HANDLERS
    from agent_cascade.settings_registry import (
        EXPORT_IMPORT_ALLOWLIST,
        SETTINGS_REGISTRY,
    )

    spec = SETTINGS_REGISTRY['media_gen']
    assert spec.kind == 'extra'
    assert spec.persist is True
    assert spec.broadcast is False
    assert spec.default == {}
    assert 'media_gen' in EXPORT_IMPORT_ALLOWLIST
    assert 'media_gen' in CONFIG_HANDLERS


def test_media_gen_export_reset_import_roundtrip():
    from agent_cascade import media_gen_config
    from agent_cascade.tools.media_gen import (
        _get_media_gen_config,
        _invalidate_media_gen_config,
    )

    pool = _Pool()
    media_gen_config.save_media_gen_config(SAMPLE_MEDIA_GEN)
    # Persist the rest of pool_settings too, preserving the media_gen key.
    pool._save_pool_settings()
    on_disk = json.loads(pool._pool_settings_path.read_text(encoding='utf-8'))
    assert on_disk['media_gen'] == SAMPLE_MEDIA_GEN

    frames = []
    handler = _make_handler(pool, frames)

    async def _export():
        await handler.handle_export_settings({})

    _run(_export())
    exported_frame = frames[-1]
    assert exported_frame['type'] == 'export_settings'
    exported = exported_frame['settings']
    assert exported['media_gen'] == SAMPLE_MEDIA_GEN

    # Reset media_gen, then import the previously exported settings blob.
    media_gen_config.save_media_gen_config({})
    _invalidate_media_gen_config()
    assert media_gen_config.get_media_gen_config() == {}
    assert _get_media_gen_config() == {}

    frames.clear()
    _run(handler.handle_import_settings({'settings': exported}))
    assert any(f.get('type') == 'import_settings' and f.get('status') == 'success'
               for f in frames), frames

    assert media_gen_config.get_media_gen_config() == SAMPLE_MEDIA_GEN
    assert _get_media_gen_config() == SAMPLE_MEDIA_GEN
    on_disk = json.loads(pool._pool_settings_path.read_text(encoding='utf-8'))
    assert on_disk['media_gen'] == SAMPLE_MEDIA_GEN
    assert exported['max_turns'] == pool.settings.max_turns


def test_legacy_media_gen_file_migrates_into_pool_settings():
    from agent_cascade import media_gen_config
    from agent_cascade.tools.media_gen import (
        _get_media_gen_config,
        _invalidate_media_gen_config,
    )

    legacy_path = media_gen_config.legacy_media_gen_config_path()
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps({**SAMPLE_MEDIA_GEN, 'project_root': 'C:/old'}),
                           encoding='utf-8')
    pool_path = media_gen_config.pool_settings_path()
    assert not pool_path.exists()

    _invalidate_media_gen_config()
    loaded = _get_media_gen_config()
    assert loaded == SAMPLE_MEDIA_GEN
    assert 'project_root' not in loaded

    # Moved into the shared settings file on first read; the old file is removed.
    assert pool_path.exists()
    on_disk = json.loads(pool_path.read_text(encoding='utf-8'))
    assert on_disk['media_gen'] == SAMPLE_MEDIA_GEN
    assert not legacy_path.exists()

    # pool_settings is authoritative once migrated; a later store write wins over legacy.
    updated = {'timeout': 42, 'comfyui': {'url': 'http://new:1'}}
    media_gen_config.save_media_gen_config(updated)
    assert media_gen_config.get_media_gen_config() == updated
    _invalidate_media_gen_config()
    assert _get_media_gen_config() == updated


def test_pool_load_migrates_legacy_media_gen_without_pool_settings_file():
    from agent_cascade import media_gen_config

    legacy_path = media_gen_config.legacy_media_gen_config_path()
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps(SAMPLE_MEDIA_GEN), encoding='utf-8')

    pool = _Pool()
    assert not pool._pool_settings_path.exists()
    pool._load_pool_settings()
    assert pool._pool_settings_path.exists()
    on_disk = json.loads(pool._pool_settings_path.read_text(encoding='utf-8'))
    assert on_disk['media_gen'] == SAMPLE_MEDIA_GEN
    assert not legacy_path.exists()
    assert pool.settings == PoolSettings()


def test_legacy_file_left_by_earlier_migration_is_removed():
    """A stale media_gen.json is cleaned up once pool_settings owns the key."""
    from agent_cascade import media_gen_config

    pool_path = media_gen_config.pool_settings_path()
    pool_path.parent.mkdir(parents=True, exist_ok=True)
    pool_path.write_text(json.dumps({'media_gen': SAMPLE_MEDIA_GEN, 'max_turns': 55}),
                         encoding='utf-8')
    legacy_path = media_gen_config.legacy_media_gen_config_path()
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps({'timeout': 1}), encoding='utf-8')

    assert media_gen_config.get_media_gen_config() == SAMPLE_MEDIA_GEN
    assert not legacy_path.exists()
    # The pool_settings value wins; unrelated keys are untouched.
    on_disk = json.loads(pool_path.read_text(encoding='utf-8'))
    assert on_disk['max_turns'] == 55
    assert on_disk['media_gen'] == SAMPLE_MEDIA_GEN


def test_media_gen_applies_through_settings_delta_and_persists_once():
    from agent_cascade import media_gen_config
    from agent_cascade.settings_delta import apply_settings_changes

    pool = _Pool()
    saves = []
    original_save = pool._save_pool_settings

    def _counting_save():
        saves.append(1)
        original_save()

    pool._save_pool_settings = _counting_save

    applied, rejected, changes_out, _rev = _run(
        apply_settings_changes(pool, [], {'media_gen': SAMPLE_MEDIA_GEN}))
    assert applied == ['media_gen']
    assert rejected == {}
    assert changes_out['media_gen'] == SAMPLE_MEDIA_GEN
    assert media_gen_config.get_media_gen_config() == SAMPLE_MEDIA_GEN
    assert len(saves) == 1
    on_disk = json.loads(pool._pool_settings_path.read_text(encoding='utf-8'))
    assert on_disk['media_gen'] == SAMPLE_MEDIA_GEN
