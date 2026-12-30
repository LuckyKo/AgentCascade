"""
ConfigPersistMixin — pool settings persistence, live UI disabled_tools, and template/config refresh. Moved verbatim from agent_pool.py (Phase 2).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent_cascade.agents import Assistant
from agent_cascade.engine.system_prompt import (SECTION_SESSION_METADATA,
                                                _select_orchestrator_workflow_variant,
                                                build_instance_system_prompt, extract_section,
                                                parse_work_folders)
from agent_cascade.log import logger
from agent_cascade.settings import WARM_REUSE_INSTANCE_NAMES
from agent_cascade.settings_registry import LLM_CFG_PERSIST_KEYS
from agent_cascade.utils.atomic_json import atomic_write_json

from ..agent_instance import PoolSettings

# Sentinel key marking that the one-time class-defaults migration has been applied.
_CLASS_DEFAULTS_MIGRATED = '_class_defaults_migrated'


class ConfigPersistMixin:

    def _save_pool_settings(self):
        """Persist PoolSettings plus extra config (disabled_tools, work folders) to disk.

        Thread-safe via lock, fault-tolerant. Saves everything in a single file
        (pool_settings.json) with PoolSettings fields at the top level alongside
        extra keys like 'disabled_tools'.
        """
        try:
            with self._settings_save_lock:
                self._pool_settings_path.parent.mkdir(parents=True, exist_ok=True)

                # Start with PoolSettings data
                data = self.settings.to_dict()

                # Add disabled_tools config (under lock to ensure consistency)
                with self._ui_disabled_tools_lock:
                    if self._ui_disabled_tools:
                        data['disabled_tools'] = dict(self._ui_disabled_tools)

                # Add auto_load_skills (per-class always-load list). Same re-attach
                # discipline as disabled_tools: this is a top-level EXTRA key (not a
                # PoolSettings field), so the model-rebuild save must explicitly re-attach
                # it or every save would silently drop it. A non-empty top-level map is
                # always written; an empty map {} is dropped (means "no overrides").
                # A per-class empty list (e.g. {'writer': []}) lives INSIDE the map, so
                # "writer has nothing always-loaded" round-trips correctly.
                with self._ui_auto_load_skills_lock:
                    if self._ui_auto_load_skills:
                        data['auto_load_skills'] = dict(self._ui_auto_load_skills)

                with self._ui_delegator_workflow_lock:
                    if self._ui_delegator_workflow:
                        data['delegator_workflow'] = dict(self._ui_delegator_workflow)

                # Add work folders + default workspace from operation_manager.
                # An empty list is a VALID persisted value (an intentional clear must
                # round-trip), so always write both lists when operation_manager exists —
                # no truthiness gate that would drop a deliberate "no folders" state.
                if hasattr(self, 'operation_manager') and self.operation_manager:
                    om = self.operation_manager
                    data['work_access_folders_ro'] = [str(p) for p in om.extra_work_folders_ro]
                    data['work_access_folders_rw'] = [str(p) for p in om.extra_work_folders_rw]
                    data['default_workspace'] = str(om.base_dir)

                # Add auto_security: persist the LIVE pool flag — it is always
                # a real bool after __init__, so no shadow check needed.
                data['auto_security'] = bool(self.auto_security)

                # Add enable_stack_swap + stack_restore_on_boot
                from agent_cascade import settings as _ac_settings
                data['enable_stack_swap'] = bool(_ac_settings.ENABLE_STACK_SWAP)
                data['stack_restore_on_boot'] = bool(_ac_settings.STACK_RESTORE_ON_BOOT)

                # Add approval timeout settings (read from state directly)
                from agent_cascade.runtime_state import state as _runtime_state
                data['enable_approval_timeout'] = _runtime_state.enable_timeout
                data['approval_timeout_seconds'] = _runtime_state.approval_timeout_seconds

                # Add AFK settings (server-backed flag shared by WebUI + Telegram bridge)
                data['afk_enabled'] = bool(_runtime_state.afk_enabled)
                data['afk_message'] = _runtime_state.afk_message
                data['afk_mode'] = _runtime_state.afk_mode

                # Add async shell console window toggle
                data['enable_async_shell_console_window'] = bool(self._enable_async_shell_console_window)
                data['enable_async_shell_durable_registry'] = bool(self._enable_async_shell_durable_registry)

                # Add compression_fraction as percentage (read from live state)
                data['compression_fraction'] = round(_runtime_state.compression_fraction * 100, 1)

                # Preserve the one-time class-defaults migration sentinel across saves. This method
                # rebuilds `data` from settings.to_dict() + live state, which would otherwise drop a
                # disk-only key; carry it forward so _migrate_class_defaults_to_ui_config stays idempotent.
                if self._pool_settings_path.exists():
                    try:
                        with open(self._pool_settings_path, 'r', encoding='utf-8-sig') as f:
                            _existing = json.load(f)
                            if _existing.get(_CLASS_DEFAULTS_MIGRATED):
                                data[_CLASS_DEFAULTS_MIGRATED] = True
                    except (OSError, json.JSONDecodeError) as e:
                        logger.debug(f"[PoolSettings] Failed to read existing settings for key preservation: {e}")

                # Persist llm_cfg tool char limits and grep_spillover to pool_settings.json.
                # The key list is the registry's LLM_CFG_PERSIST_KEYS (single source of truth).
                if hasattr(self, 'llm_cfg') and isinstance(self.llm_cfg, dict):
                    for key in LLM_CFG_PERSIST_KEYS:
                        if key in self.llm_cfg:
                            data[key] = self.llm_cfg[key]

                # Attach media_gen settings (top-level shared-store key) so this
                # rebuild never drops them and a legacy media_gen.json migrates in.
                from agent_cascade import media_gen_config
                if isinstance(self._pool_settings_path, (str, Path)):
                    with media_gen_config.pool_settings_lock():
                        media_gen_cfg = media_gen_config.current_media_gen_for_save(
                            self._pool_settings_path)
                        if media_gen_cfg:
                            data[media_gen_config.MEDIA_GEN_KEY] = media_gen_cfg
                        else:
                            data.pop(media_gen_config.MEDIA_GEN_KEY, None)
                        # Atomic write (tmp + fsync + .bak + os.replace) so a reader never
                        # observes a partially written pool_settings.json.
                        atomic_write_json(self._pool_settings_path, data)
                else:
                    atomic_write_json(self._pool_settings_path, data)
                # Bump the shared settings revision (single counter for all persist paths).
                _runtime_state.bump_settings_revision()
        except Exception as e:
            logger.error(f"[PoolSettings] Failed to save settings: {e}")

    def persisted_pool_settings(self) -> Dict[str, Any]:
        """Return the on-disk ``pool_settings.json`` as a dict ({} if missing/unreadable).

        Public accessor so callers (e.g. the settings-migration handler, which needs to
        know which keys the server already has) do not reach into ``_pool_settings_path``
        and re-read the file themselves.
        """
        path = getattr(self, '_pool_settings_path', None)
        if not path or not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, json.JSONDecodeError) as e:
            logger.debug(f"[PoolSettings] Failed to read {path}: {e}")
            return {}
        return data if isinstance(data, dict) else {}

    def _load_pool_settings(self):
        """Load PoolSettings plus extra config from disk. Fault-tolerant.

        Handles backwards compatibility: silently ignores unknown fields and applies
        only valid settings. For disabled_tools, filters out references to tools
        that no longer exist in the registry.
        """
        # Migrate legacy media_gen/media_gen.json into the shared pool_settings file
        # on first load (also when pool_settings.json does not exist yet).
        try:
            from agent_cascade import media_gen_config
            media_gen_config.ensure_legacy_migrated(self._pool_settings_path)
        except Exception as e:
            logger.debug(f"[PoolSettings] media_gen legacy migration skipped: {e}")
        if not self._pool_settings_path.exists():
            return
        try:
            with open(self._pool_settings_path, 'r', encoding='utf-8-sig') as f:
                content = f.read().strip()
                if not content:
                    return
                data = json.loads(content)

            if not isinstance(data, dict):
                logger.warning(f"[PoolSettings] Config file is not a dictionary. Skipping.")
                return

            # Extract extra keys before passing to PoolSettings.from_dict (which filters unknowns)
            disabled_tools_raw = data.pop('disabled_tools', None)
            work_folders_ro_raw = data.pop('work_access_folders_ro', None)
            work_folders_rw_raw = data.pop('work_access_folders_rw', None)
            default_workspace_raw = data.pop('default_workspace', None)
            auto_security_raw = data.pop('auto_security', None)
            enable_approval_timeout_raw = data.pop('enable_approval_timeout', None)
            approval_timeout_seconds_raw = data.pop('approval_timeout_seconds', None)
            afk_enabled_raw = data.pop('afk_enabled', None)
            afk_message_raw = data.pop('afk_message', None)
            afk_mode_raw = data.pop('afk_mode', None)
            enable_async_shell_console_window_raw = data.pop('enable_async_shell_console_window', None)
            enable_async_shell_durable_registry_raw = data.pop('enable_async_shell_durable_registry', None)
            enable_stack_swap_raw = data.pop('enable_stack_swap', None)
            stack_restore_on_boot_raw = data.pop('stack_restore_on_boot', None)
            auto_load_skills_raw = data.pop('auto_load_skills', None)
            delegator_workflow_raw = data.pop('delegator_workflow', None)

            # Apply stack swap & boot restore settings to settings module
            from agent_cascade import settings as _ac_settings
            if enable_stack_swap_raw is not None and not _ac_settings.ENABLE_STACK_SWAP_FROM_ENV:
                _ac_settings.ENABLE_STACK_SWAP = bool(enable_stack_swap_raw)
            if stack_restore_on_boot_raw is not None:
                _ac_settings.STACK_RESTORE_ON_BOOT = bool(stack_restore_on_boot_raw)

            # Replace settings with loaded values (defaults fill gaps for new fields)
            self.settings = PoolSettings.from_dict(data)

            # Apply disabled_tools with backwards-compatible validation
            if disabled_tools_raw:
                self._apply_loaded_disabled_tools(disabled_tools_raw)

            # Apply auto_load_skills. Presence gate (is not None), NOT truthiness: a
            # deliberate {'writer': []} (a class with nothing always-loaded) must apply,
            # while an absent key means "no overrides yet" and leaves the default path.
            if auto_load_skills_raw is not None:
                self._apply_loaded_auto_load_skills(auto_load_skills_raw)
            if delegator_workflow_raw is not None:
                self._apply_loaded_delegator_workflow(delegator_workflow_raw)

            # Apply work folders after operation_manager is initialized
            # (This is called during __init__ before om exists, so defer to post-init).
            # Presence-based gate (not truthiness) so an intentional clear (empty lists)
            # round-trips: an explicit [] is a valid value, not "absent". The old
            # `hasattr(self, '_pending_work_folders')` guard was self-referential — this
            # load path was the only place that ever created the attribute — so it was
            # always False on a fresh pool and the folders were silently dropped at boot.
            if work_folders_ro_raw is not None or work_folders_rw_raw is not None:
                self._pending_work_folders = {
                    'ro': work_folders_ro_raw or [],
                    'rw': work_folders_rw_raw or [],
                }

            # Store default_workspace for later application
            if default_workspace_raw:
                self._pending_default_workspace = default_workspace_raw

            # Store auto_security: populate the LIVE pool flag AND keep the
            # persistence shadow so launchers can detect "persisted value present".
            if auto_security_raw is not None:
                self.auto_security = bool(auto_security_raw)
                self._loaded_auto_security = bool(auto_security_raw)

            # Store approval timeout settings for later application in _apply_pending_config
            if enable_approval_timeout_raw is not None:
                self._pending_enable_approval_timeout = bool(enable_approval_timeout_raw)
            if approval_timeout_seconds_raw is not None:
                try:
                    self._pending_approval_timeout_seconds = int(approval_timeout_seconds_raw)
                except (ValueError, TypeError):
                    logger.warning(f"[PoolSettings] Invalid approval_timeout_seconds value, ignoring.")

            # Store AFK settings for later application in _apply_pending_config.
            # NOTE: always assign (even when the key is absent) — unlike the approval-timeout
            # pair above, these attrs are not declared in __init__, so a stale value left on a
            # prior pool instance sharing this object's state would leak across restarts.
            self._pending_afk_enabled = bool(afk_enabled_raw) if afk_enabled_raw is not None else False
            self._pending_afk_message = str(afk_message_raw) if afk_message_raw is not None else ''
            from agent_cascade.settings import normalize_afk_mode
            self._pending_afk_mode = normalize_afk_mode(afk_mode_raw)

            # Apply async shell console window toggle from disk if present
            if enable_async_shell_console_window_raw is not None:
                self._enable_async_shell_console_window = bool(enable_async_shell_console_window_raw)
            if enable_async_shell_durable_registry_raw is not None:
                self._enable_async_shell_durable_registry = bool(enable_async_shell_durable_registry_raw)

            # Apply compression_fraction from disk if present (single writer)
            compression_fraction_raw = data.pop('compression_fraction', None)
            if compression_fraction_raw is not None:
                try:
                    from agent_cascade.runtime_state import state as _runtime_state
                    _runtime_state.set_compression_fraction(float(compression_fraction_raw))
                    logger.info(f"[PoolSettings] Loaded compression_fraction={compression_fraction_raw}%")
                except (ValueError, TypeError):
                    logger.warning(f"[PoolSettings] Invalid compression_fraction value, ignoring.")

            # Restore llm_cfg tool char limits and grep_spillover from disk
            if hasattr(self, 'llm_cfg') and isinstance(self.llm_cfg, dict):
                # tool_result_max_chars
                val = data.pop('tool_result_max_chars', None)
                if val is not None:
                    try:
                        self.llm_cfg['tool_result_max_chars'] = int(val)
                    except (ValueError, TypeError):
                        pass

                # wild_read_truncation_chars
                val = data.pop('wild_read_truncation_chars', None)
                if val is not None:
                    try:
                        self.llm_cfg['wild_read_truncation_chars'] = int(val)
                    except (ValueError, TypeError):
                        pass

                # Boot-time safety: the live-update clamping handlers (config_handlers.py) only run on
                # runtime changes, so a stale persisted pair can invert target > threshold. Clamp when
                # both keys are present; absent keys keep their code defaults.
                _tr = self.llm_cfg.get('tool_result_max_chars')
                _wc = self.llm_cfg.get('wild_read_truncation_chars')
                if _tr is not None and _wc is not None and _wc > _tr:
                    logger.warning(f"[PoolSettings] wild_read_truncation_chars ({_wc}) exceeds "
                                   f"tool_result_max_chars ({_tr}); clamping to {_tr} at boot.")
                    self.llm_cfg['wild_read_truncation_chars'] = _tr

                # grep_char_limit
                val = data.pop('grep_char_limit', None)
                if val is not None:
                    try:
                        self.llm_cfg['grep_char_limit'] = int(val)
                    except (ValueError, TypeError):
                        pass

                # grep_spillover
                val = data.pop('grep_spillover', None)
                if val is not None:
                    self.llm_cfg['grep_spillover'] = bool(val)

                # shell_char_limit
                val = data.pop('shell_char_limit', None)
                if val is not None:
                    try:
                        self.llm_cfg['shell_char_limit'] = int(val)
                    except (ValueError, TypeError):
                        pass

                # code_char_limit
                val = data.pop('code_char_limit', None)
                if val is not None:
                    try:
                        self.llm_cfg['code_char_limit'] = int(val)
                    except (ValueError, TypeError):
                        pass

                # list_dir_char_limit
                val = data.pop('list_dir_char_limit', None)
                if val is not None:
                    try:
                        self.llm_cfg['list_dir_char_limit'] = int(val)
                    except (ValueError, TypeError):
                        pass

                # max_images_for_llm
                val = data.pop('max_images_for_llm', None)
                if val is not None:
                    try:
                        self.llm_cfg['max_images_for_llm'] = int(val)
                    except (ValueError, TypeError):
                        pass

                # ── Memory-hint feature (plan §7) — restore 4 keys into llm_cfg ──
                val = data.pop('memory_hint_enabled', None)
                if val is not None:
                    self.llm_cfg['memory_hint_enabled'] = bool(val)

                val = data.pop('memory_hint_threshold', None)
                if val is not None:
                    try:
                        self.llm_cfg['memory_hint_threshold'] = min(max(0.0, float(val)), 1.0)
                    except (ValueError, TypeError):
                        pass

                val = data.pop('memory_hint_max_entries', None)
                if val is not None:
                    try:
                        self.llm_cfg['memory_hint_max_entries'] = min(max(1, int(val)), 4)
                    except (ValueError, TypeError):
                        pass

                val = data.pop('memory_hint_query_chars', None)
                if val is not None:
                    try:
                        self.llm_cfg['memory_hint_query_chars'] = min(max(100, int(val)), 4000)
                    except (ValueError, TypeError):
                        pass

                val = data.pop('memory_hint_skill_query_chars', None)
                if val is not None:
                    try:
                        self.llm_cfg['memory_hint_skill_query_chars'] = min(max(100, int(val)), 4000)
                    except (ValueError, TypeError):
                        pass

                val = data.pop('memory_hint_cooldown_seconds', None)
                if val is not None:
                    try:
                        self.llm_cfg['memory_hint_cooldown_seconds'] = min(max(0.0, float(val)), 86400.0)
                    except (ValueError, TypeError):
                        pass

                val = data.pop('memory_hint_skill_suggestions', None)
                if val is not None:
                    self.llm_cfg['memory_hint_skill_suggestions'] = bool(val)

                val = data.pop('memory_hint_skill_threshold', None)
                if val is not None:
                    try:
                        self.llm_cfg['memory_hint_skill_threshold'] = min(max(0.0, float(val)), 1.0)
                    except (ValueError, TypeError):
                        pass

                # ── Skill auto-load — restore 2 keys into llm_cfg ──
                # Coercion/clamp is byte-identical to the config handlers so the disk-restore
                # and UI-update paths can never disagree on a value.
                val = data.pop('memory_hint_skill_autoload_enabled', None)
                if val is not None:
                    self.llm_cfg['memory_hint_skill_autoload_enabled'] = bool(val)

                val = data.pop('memory_hint_skill_autoload_threshold', None)
                if val is not None:
                    try:
                        self.llm_cfg['memory_hint_skill_autoload_threshold'] = max(1, int(val))
                    except (ValueError, TypeError):
                        pass

                # BUG_0469: relevance/recency auto-load gate + band → restore into llm_cfg.
                val = data.pop('memory_hint_skill_relevance_gate', None)
                if val is not None:
                    self.llm_cfg['memory_hint_skill_relevance_gate'] = bool(val)

                val = data.pop('memory_hint_skill_relevance_band', None)
                if val is not None:
                    try:
                        self.llm_cfg['memory_hint_skill_relevance_band'] = max(0.0, min(1.0, float(val)))
                    except (ValueError, TypeError):
                        pass

                # ── Skill invalidation (adaptive count-cap) — restore 4 keys into llm_cfg ──
                val = data.pop('skill_auto_invalidate_enabled', None)
                if val is not None:
                    self.llm_cfg['skill_auto_invalidate_enabled'] = bool(val)

                val = data.pop('skill_active_target_k', None)
                if val is not None:
                    try:
                        self.llm_cfg['skill_active_target_k'] = min(max(0.1, float(val)), 5.0)
                    except (ValueError, TypeError):
                        pass

                val = data.pop('skill_active_min_cap', None)
                if val is not None:
                    try:
                        self.llm_cfg['skill_active_min_cap'] = min(max(1, int(val)), 200)
                    except (ValueError, TypeError):
                        pass

                val = data.pop('skill_active_max_cap', None)
                if val is not None:
                    try:
                        _min_cap = int(self.llm_cfg.get('skill_active_min_cap', 20) or 1)
                        self.llm_cfg['skill_active_max_cap'] = min(max(_min_cap, int(val)), 1000)
                    except (ValueError, TypeError):
                        pass

                # ── Skill-scoring constants (research §5/§7/§18 + D-SAFE) — restore into llm_cfg ──
                # Clamps come from the single source-of-truth table (settings.SKILL_SCORE_SETTINGS),
                # byte-identical to the config handlers / preview endpoint. Missing keys simply fall
                # through (pool/core.py reads .get() with defaults), so old files are safe. Unparseable
                # values are SKIPPED (key left unset) exactly as before — hence the explicit cast here:
                # clamp_skill_setting() swallows parse errors and returns the default, which would be a
                # behavior change for this restore path.
                from agent_cascade.settings import SKILL_SCORE_SETTINGS, clamp_skill_setting
                for _key in SKILL_SCORE_SETTINGS:
                    val = data.pop(_key, None)
                    if val is not None:
                        try:
                            self.llm_cfg[_key] = clamp_skill_setting(_key, SKILL_SCORE_SETTINGS[_key]['type'](val))
                        except (ValueError, TypeError):
                            pass

                # ── Always-protected (unremovable) meta-skill set — restore into llm_cfg ──
                # STRING setting: normalize to the canonical sorted comma-separated string
                # (case-insensitive, empty tokens ignored) so llm_cfg stays JSON-serializable for
                # _save_pool_settings(). A MISSING key leaves llm_cfg unset so the manager falls
                # back to the DEFAULT protected set (backward-compat, no crash); a blank value is
                # normalized by format_skill_always_protected() back to that same default.
                from agent_cascade.settings import format_skill_always_protected
                val = data.pop('skill_always_protected', None)
                if val is not None:
                    self.llm_cfg['skill_always_protected'] = format_skill_always_protected(val)

                # ── Candidate-promotion gate keys — restore into llm_cfg ──
                # WRITE/READ SYMMETRY: save is derived from LLM_CFG_PERSIST_KEYS, but this load
                # path is hand-enumerated, so a new key must be restored EXPLICITLY here or it is
                # written on Save and silently dropped at boot (PoolSettings.from_dict filters
                # unknowns — no crash, green CI). Numeric knobs re-clamp via the shared table;
                # unparseable values are SKIPPED (key left unset) exactly like the skill_score loop
                # above — clamp_candidate_setting() would swallow the error and change behavior.
                from agent_cascade.settings import CANDIDATE_GATE_SETTINGS, clamp_candidate_setting
                for _key in CANDIDATE_GATE_SETTINGS:
                    val = data.pop(_key, None)
                    if val is not None:
                        try:
                            self.llm_cfg[_key] = clamp_candidate_setting(_key, CANDIDATE_GATE_SETTINGS[_key]['type'](val))
                        except (ValueError, TypeError):
                            pass
                # candidate_expiry_policy is a STRING enum: normalize to {promote, discard}.
                from agent_cascade.settings import normalize_candidate_expiry_policy
                val = data.pop('candidate_expiry_policy', None)
                if val is not None:
                    self.llm_cfg['candidate_expiry_policy'] = normalize_candidate_expiry_policy(val)

                # ── Task-aware skill cache — restore both switches into llm_cfg ──
                # Booleans: a MISSING key leaves llm_cfg unset so the manager falls back to the
                # compiled SKILL_CACHE_* default (now ON); an explicit false persists the off state.
                val = data.pop('skill_cache_active_enabled', None)
                if val is not None:
                    self.llm_cfg['skill_cache_active_enabled'] = bool(val)
                val = data.pop('skill_cache_commit_enabled', None)
                if val is not None:
                    self.llm_cfg['skill_cache_commit_enabled'] = bool(val)

        except Exception as e:
            logger.error(
                f"[PoolSettings] Failed to load settings from {self._pool_settings_path}: {e}. Using defaults.")

    def _apply_loaded_disabled_tools(self, disabled_tools_raw):
        """Apply loaded disabled_tools config.

        Tool names are stored as-is (normalized only) WITHOUT filtering against the
        tool registry. Filtering unknown tools must happen at USE-time, not load-time:
        lazily-registered tools (send_message, media_gen, compress_context — registered
        by agent_factory.py) are not in the registry yet at boot, so load-time filtering
        would incorrectly drop them. The use-time resolver
        (utils.disabled_tools.resolve_disabled_tools_for_agent) filters against the fully
        populated registry once agents have been created.
        """
        from agent_cascade.utils.disabled_tools import normalize_disabled_tools

        try:
            if isinstance(disabled_tools_raw, dict):
                validated_dict = {}
                for agent_key, agent_tools in disabled_tools_raw.items():
                    # Store as a list (not a set): matches the migration's sorted-list format and
                    # keeps the value JSON-serializable for _save_pool_settings(). Downstream
                    # resolvers normalize either format via normalize_disabled_tools().
                    validated_dict[agent_key] = list(normalize_disabled_tools(agent_tools))
                self.set_ui_disabled_tools(validated_dict)
            elif isinstance(disabled_tools_raw, list):
                self.set_ui_disabled_tools(normalize_disabled_tools(disabled_tools_raw))
        except Exception as e:
            logger.warning(f"[disabled_tools] Failed to apply loaded disabled tools config: {e}")

    def _apply_loaded_auto_load_skills(self, auto_load_skills_raw):
        """Apply loaded auto_load_skills config (per-class always-load skill lists).

        Skill names are stored as-is (normalized to list[str]) WITHOUT filtering against
        the skill registry — the same load-time contract as _apply_loaded_disabled_tools.
        A skill removed between runs must not be dropped at load time; it simply no-ops at
        injection time (load_full_instructions returns None), so the class's explicit
        "these are my always-load skills" intent round-trips faithfully.
        """
        try:
            if isinstance(auto_load_skills_raw, dict):
                validated_dict = {}
                for agent_key, agent_skills in auto_load_skills_raw.items():
                    # Always store a list[str]: keeps the value JSON-serializable for
                    # _save_pool_settings() and the per-class empty-list case intact.
                    validated_dict[agent_key] = [
                        s for s in (agent_skills or []) if isinstance(s, str)
                    ]
                self.set_ui_auto_load_skills(validated_dict)
            else:
                logger.warning(
                    '[auto_load_skills] Loaded value is type %r (expected dict); ignoring',
                    type(auto_load_skills_raw).__name__,
                )
        except Exception as e:
            logger.warning(f"[auto_load_skills] Failed to apply loaded auto_load_skills config: {e}")

    def set_ui_auto_load_skills(self, auto_load_skills_dict: dict | None = None) -> None:
        """Update the live UI auto_load_skills config from the settings panel.

        Thread-safe write that replaces the entire cache atomically. Called by the
        auto_load_skills config handler when the user edits a class's always-load list.

        Args:
            auto_load_skills_dict: Per-agent always-load skill dict (or empty dict to clear).
        """
        if auto_load_skills_dict is None:
            auto_load_skills_dict = {}
        elif not isinstance(auto_load_skills_dict, dict):
            logger.warning(f"[auto_load_skills] set_ui_auto_load_skills called with non-dict type "
                           f"{type(auto_load_skills_dict).__name__}, ignoring")
            return
        with self._ui_auto_load_skills_lock:
            self._ui_auto_load_skills = dict(auto_load_skills_dict)

    def get_ui_auto_load_skills_for_agent(self, agent_class: str) -> list:
        """Get the always-load skill list for a specific agent class from live UI config.

        Single source of truth for the always-load injection decision (used by both
        engine/helpers._inject_self_augmentation_skill and system_agent's fresh-child path).

        Lookup mirrors the disabled_tools resolver's key chain so a map written by the UI
        (keyed by agent.name) matches whatever token the injector holds (agent_class may be
        'Coder', 'coder', etc.). Returns the stored list verbatim when the class is present
        (a present-but-empty list means "nothing always-loaded" and is NOT replaced by the
        default); returns DEFAULT_AUTO_LOAD_SKILLS only when the class is absent entirely.

        Args:
            agent_class: Agent class token (display/template name of the instance).

        Returns:
            A list of skill names to always-load for this class (a fresh copy).
        """
        from agent_cascade.settings import DEFAULT_AUTO_LOAD_SKILLS

        with self._ui_auto_load_skills_lock:
            m = self._ui_auto_load_skills
            if m and agent_class:
                # Try the exact token first, then the normalizations the disabled_tools
                # resolver accepts (lowercase, slugified, title-case). First match wins so
                # exact 'Coder' beats a co-existing 'coder' key.
                candidates = (
                    agent_class,
                    agent_class.lower(),
                    agent_class.lower().replace(' ', '_'),
                    agent_class.title(),
                )
                for key in candidates:
                    if key in m:
                        value = m[key]
                        return list(value) if isinstance(value, (list, tuple, set)) else []
        return list(DEFAULT_AUTO_LOAD_SKILLS)

    def _apply_loaded_delegator_workflow(self, delegator_workflow_raw):
        """Apply loaded delegator_workflow config (per-class workflow booleans)."""
        try:
            if isinstance(delegator_workflow_raw, dict):
                self.set_ui_delegator_workflow({
                    str(k): bool(v) for k, v in delegator_workflow_raw.items()
                })
            else:
                logger.warning(
                    '[delegator_workflow] Loaded value is type %r (expected dict); ignoring',
                    type(delegator_workflow_raw).__name__,
                )
        except Exception as e:
            logger.warning(f"[delegator_workflow] Failed to apply loaded config: {e}")

    def set_ui_delegator_workflow(self, delegator_workflow_dict: dict | None = None) -> None:
        """Update the live UI delegator_workflow config from the settings panel.

        Thread-safe write that replaces the entire cache atomically. An absent
        orchestrator means ON, absent other classes means OFF; a present value
        is an explicit per-class setting that wins over the default.
        """
        if delegator_workflow_dict is None:
            delegator_workflow_dict = {}
        elif not isinstance(delegator_workflow_dict, dict):
            logger.warning(f"[delegator_workflow] set_ui_delegator_workflow called with non-dict type "
                           f"{type(delegator_workflow_dict).__name__}, ignoring")
            return
        with self._ui_delegator_workflow_lock:
            self._ui_delegator_workflow = {
                str(k): bool(v) for k, v in delegator_workflow_dict.items()
            }

    def get_ui_delegator_workflow_enabled(self, agent_class: str) -> bool:
        """Whether the workflow family loads for a class.

        Explicit per-class entries win; absent entries default ON for
        orchestrator and OFF for all other classes. Lookup mirrors the
        auto_load_skills key chain so a map written by the UI (keyed by agent
        name) matches whatever token the selector holds.
        """
        with self._ui_delegator_workflow_lock:
            m = self._ui_delegator_workflow
            if m and agent_class:
                candidates = (
                    agent_class,
                    agent_class.lower(),
                    agent_class.lower().replace(' ', '_'),
                    agent_class.title(),
                )
                for key in candidates:
                    if key in m:
                        return bool(m[key])
        return str(agent_class or '').lower() == 'orchestrator'

    def _migrate_class_defaults_to_ui_config(self):
        """One-time migration: seed pool_settings.json with the old per-class tool defaults.

        Background: per-agent-class hardcoded tool defaults (resolver "Layer 3") were removed so
        the UI (pool_settings.json → _ui_disabled_tools) becomes the single source of truth. To
        avoid a behavior regression for users who never opened the UI, this migration seeds the
        user config with those same defaults on first run after upgrade.

        - Runs only if sentinel ``_class_defaults_migrated`` is absent from the saved file.
        - Never overrides an agent key the user already configured (``setdefault``).
        - For SYSTEM agents (Security, Compressor) we EXCLUDE ``shell_cmd`` so they keep read-only
          shell access via restricted_shell=True instead of losing the tool entirely.

        Called from AgentPool.__init__ after _load_pool_settings() (see pool/core.py), so it runs
        for BOTH fresh installs (no settings file yet) and existing installs (file present).
        """
        # Already migrated? Return early without touching anything.
        if self._pool_settings_path.exists():
            try:
                with open(self._pool_settings_path, 'r', encoding='utf-8-sig') as f:
                    if json.load(f).get(_CLASS_DEFAULTS_MIGRATED):
                        return  # already migrated
            except Exception:
                pass  # unreadable — proceed to migrate

        from agent_cascade.constants import (
            DEFAULT_SECURITY_DISABLED_TOOLS, DEFAULT_COMPRESSOR_DISABLED_TOOLS,
            DEFAULT_GENERALIST_DISABLED_TOOLS, DEFAULT_ORCHESTRATOR_DISABLED_TOOLS,
            DEFAULT_REVIEWER_DISABLED_TOOLS, DEFAULT_WRITER_DISABLED_TOOLS,
        )
        # System agents get restricted_shell=True via _create_system_agent — keep shell_cmd available.
        SYSTEM_CLASSES = {'Security', 'Compressor'}
        seed_full = {
            'Security': set(DEFAULT_SECURITY_DISABLED_TOOLS),
            'Compressor': set(DEFAULT_COMPRESSOR_DISABLED_TOOLS),
            'Generalist': set(DEFAULT_GENERALIST_DISABLED_TOOLS),
            'Orchestrator': set(DEFAULT_ORCHESTRATOR_DISABLED_TOOLS),
            'Reviewer': set(DEFAULT_REVIEWER_DISABLED_TOOLS),
            'Writer': set(DEFAULT_WRITER_DISABLED_TOOLS),
        }
        seed = {k: sorted(v - {'shell_cmd'} if k in SYSTEM_CLASSES else v) for k, v in seed_full.items()}

        # Seed into the live UI config; user's explicit entry always wins.
        with self._ui_disabled_tools_lock:
            existing = dict(self._ui_disabled_tools) if self._ui_disabled_tools else {}
        for agent_key, tools in seed.items():
            existing.setdefault(agent_key, tools)  # user's explicit entry wins
        self.set_ui_disabled_tools(existing)

        # Persist the sentinel as a top-level key (read-modify-write; NOT via _save_pool_settings,
        # which rebuilds its dict and would drop it). All other keys are preserved.
        # Best-effort: in tests with mocked api_router the path may not be a real Path object.
        try:
            from agent_cascade import media_gen_config
            with self._settings_save_lock:
                with media_gen_config.pool_settings_lock():
                    data = {}
                    if self._pool_settings_path.exists():
                        try:
                            with open(self._pool_settings_path, 'r', encoding='utf-8-sig') as f:
                                data = json.load(f)
                        except Exception:
                            data = {}
                    data[_CLASS_DEFAULTS_MIGRATED] = True
                    atomic_write_json(self._pool_settings_path, data)
        except (OSError, TypeError, AttributeError):
            logger.debug('[MIGRATION] Could not persist sentinel to disk (non-Path or I/O error); '
                         'in-memory seeding still applied.')

        logger.info(
            '[MIGRATION] Seeded class defaults into UI config for %d agents '
            '(shell_cmd kept available for system agents)', len(seed))

    def _apply_pending_config(self):
        """Apply configuration loaded from pool_settings.json that requires operation_manager.

        Called after __init__ completes and operation_manager is available.
        """
        # Apply pending work folders (attribute is initialized to None in AgentPool.__init__;
        # getattr hardens the mixin-standalone / test path where it may be absent).
        if getattr(self, '_pending_work_folders', None):
            om = getattr(self, 'operation_manager', None)
            if om:
                try:
                    ro_paths = self._pending_work_folders.get('ro', []) or []
                    rw_paths = self._pending_work_folders.get('rw', []) or []
                    om.set_extra_work_folders(ro_paths, rw_paths)
                    logger.info(f"[PoolSettings] Applied saved work folders: RO={len(ro_paths)}, RW={len(rw_paths)}")
                except Exception as e:
                    logger.warning(f"[PoolSettings] Failed to apply saved work folders: {e}")

        # Apply pending default workspace
        if hasattr(self, '_pending_default_workspace') and self._pending_default_workspace:
            om = getattr(self, 'operation_manager', None)
            if om:
                try:
                    ws_path = Path(self._pending_default_workspace).resolve()
                    if ws_path != om.base_dir:
                        om.set_base_dir(self._pending_default_workspace)
                        logger.info(f"[PoolSettings] Applied saved default workspace: {ws_path}")
                except Exception as e:
                    logger.warning(f"[PoolSettings] Failed to apply saved default workspace: {e}")

        # Restore approval timeout settings from pool_settings.json
        om = getattr(self, 'operation_manager', None)
        if om:
            try:
                if hasattr(self, '_pending_enable_approval_timeout'):
                    om.set_enable_timeout(self._pending_enable_approval_timeout)
                if hasattr(self, '_pending_approval_timeout_seconds'):
                    om.set_approval_timeout(self._pending_approval_timeout_seconds)
            except Exception as e:
                logger.warning(f"[PoolSettings] Failed to restore approval timeout settings: {e}")

        # Restore AFK flag (server-backed, shared by WebUI + Telegram bridge)
        if om:
            try:
                if hasattr(self, '_pending_afk_enabled'):
                    om.set_afk(
                        self._pending_afk_enabled,
                        getattr(self, '_pending_afk_message', None),
                        getattr(self, '_pending_afk_mode', None))
                elif hasattr(self, '_pending_afk_message'):
                    om.set_afk(getattr(om, 'afk_enabled', False), self._pending_afk_message)
            except Exception as e:
                logger.warning(f"[PoolSettings] Failed to restore AFK settings: {e}")

    def get_template(self, name: str) -> Optional[Assistant]:
        """Get template by name with case-insensitive fallback.

        This method provides robustness against case mismatches between the agent_class
        specified during instance creation and how templates are registered in the pool.
        Fallback chain: exact → lowercase → titlecase.
        For example, if 'Security' is passed but template is registered as 'security',
        or vice versa (e.g. tool_dispatcher lowercases to 'security' but key is 'Security'),
        this will still find it.

        Also performs mtime-based staleness detection: templates are a startup
        cache, so without this an on-disk soul edit is never served to agents spawned
        later in the same process. See _reload_template_if_stale() for the full design.

        Args:
            name: Template name to look up (e.g., 'Security', 'coder', etc.)

        Returns:
            The Assistant template if found, None otherwise.

        Example:
            >>> template = pool.get_template('Security')  # Works even if registered as 'security'
        """
        if not name or not isinstance(name, str):
            return None

        # Resolve the registered key through the case-insensitive fallback chain so the
        # soul bookkeeping lookups below hit the right entry regardless of caller casing
        # ('Security'/'security' → whichever key the template is actually registered under).
        template = self.templates.get(name)
        key = name
        if template is None:
            template = self.templates.get(name.lower())
            key = name.lower()
        if template is None:
            template = self.templates.get(name.title())
            key = name.title()
        if template is None:
            return None

        # Single os.stat staleness check. get_template is called at spawn and a
        # few times per turn (engine/run_loop.py, engine/llm_call.py) but never on the
        # tokenization hot path, so a ~1us stat syscall here is negligible.
        source_path = self._template_source.get(key)
        if source_path is None:
            # Synthetic/inline template — no on-disk soul to watch. Return as-is.
            return template

        try:
            current_mtime = os.path.getmtime(source_path)
        except OSError:
            # Soul deleted between loads: keep serving the cached template rather than
            # crashing a spawn (plan edge case). Debug-level — exceptional but not fatal.
            logger.debug('[BUG_0235] soul file for template %r is gone (%s); keeping cached',
                         key, source_path)
            return template

        recorded_mtime = self._template_mtime.get(key)
        if recorded_mtime is not None and current_mtime == recorded_mtime:
            # Hot path: file untouched since last load → byte-identical, return cached.
            return template

        # mtime differs: re-read just this soul. _reload_template_if_stale() confirms via
        # content hash whether the bytes actually changed before swapping and notifying,
        # so an mtime-only touch never rebuilds the shared prefix cache.
        return self._reload_template_if_stale(key, source_path, current_mtime)

    def _reload_template_if_stale(self, key: str, source_path: str, current_mtime: float) -> Optional[Assistant]:
        """Reload a single template after its soul file's mtime changed.

        Mirrors refresh_agents()'s before/after + conditional-notify pattern, but scoped
        to one template. The swap is committed and notify_config_changed() fired ONLY when
        the content hash actually changed — a bare touch (new mtime, identical bytes) just
        refreshes the recorded mtime with no notify, preserving the prefix-cache
        byte-stability design intent. load_agent_template() runs OUTSIDE _template_lock;
        the mutation itself is delegated to _register_template() (core.py), the shared
        single mutation point.
        """
        from agent_cascade.agent_factory import load_agent_template

        llm_cfg = (getattr(self.api_router, 'default_llm_cfg', {}) if self.api_router else {})
        old_hash = self._compute_template_hash(key)  # read the still-cached template

        try:
            new_template = load_agent_template(self, key, llm_cfg)
        except Exception as e:
            # Re-read failed (e.g. soul now malformed): keep serving the cached template,
            # but update the recorded mtime so we don't retry-load on every subsequent
            # lookup — a spawn must never crash because of a bad edit.
            logger.error('[BUG_0235] reload of template %r failed: %s; keeping cached', key, e)
            with self._template_lock:
                self._template_mtime[key] = current_mtime
            return self.templates.get(key)

        # Commit the reload, deduplicating concurrent staleness detections: if another
        # thread already registered this exact mtime while we were re-reading, it owns the
        # notify for this content — a second notify would bump _config_version twice for
        # one on-disk change (one spurious downstream prompt rebuild).
        with self._template_lock:
            first_to_apply = self._template_mtime.get(key) != current_mtime
            self._register_template(key, new_template, Path(source_path))
        new_hash = self._compute_template_hash(key)  # reads the freshly-registered template

        if first_to_apply and old_hash != new_hash:
            logger.info('[BUG_0235] template %r content changed on disk; triggering config update', key)
            self.notify_config_changed()
        else:
            logger.debug('[BUG_0235] template %r mtime changed but content identical; skipping notify', key)
        return new_template

    def set_ui_disabled_tools(self, disabled_tools_dict: dict | None = None) -> None:
        """Update the live UI disabled_tools config from the settings panel.

        Thread-safe write that replaces the entire cache atomically.
        Called by ws_handlers.handle_update_config() when user changes tool assignments.

        Args:
            disabled_tools_dict: Per-agent disabled tools dict from UI (or empty dict to clear).
        """
        if disabled_tools_dict is None:
            disabled_tools_dict = {}
        elif not isinstance(disabled_tools_dict, dict):
            from agent_cascade.log import logger
            logger.warning(f"[tool_assignment] set_ui_disabled_tools called with non-dict type "
                           f"{type(disabled_tools_dict).__name__}, ignoring")
            return
        with self._ui_disabled_tools_lock:
            self._ui_disabled_tools = dict(disabled_tools_dict)
        # Lazy-MCP all-disabled→off hook: if every tool of an MCP
        # server is now disabled for EVERY agent, turn that server off — suppress it so it
        # will not connect (and disconnect it if somehow live). Re-enabling any of its tools
        # restores connectability (handled inside apply_ui_disabled). Gated on
        # MCP_LAZY_CONNECT so the eager kill-switch stays byte-for-byte (the old eager path
        # never auto-disconnected a server on tool-disable). v1 scope = UI disables only
        # (Q5/H3): apply_ui_disabled reads the UI cache resolver, not template-config or
        # baseline disables (v2 hardening).
        from agent_cascade import settings
        if settings.MCP_LAZY_CONNECT:
            try:
                from agent_cascade.tools.mcp_manager import MCPManager
                MCPManager().apply_ui_disabled(self)
            except Exception as e:
                from agent_cascade.log import logger
                logger.debug('[tool_assignment] MCP all-disabled→off hook failed: %s', e)

    def get_ui_disabled_tools_for_agent(self, agent_name: str, agent_type: str = '') -> set:
        """Get current disabled tools for a specific agent class from live UI config.

        Thread-safe read that returns a snapshot of the disabled set for this agent.
        Used by execution_engine during each turn to apply real-time tool assignments.

        Reuses the centralized resolver from utils.disabled_tools for the lookup
        chain (name → slugified → agent_type → lowercase type) to avoid duplication.

        Args:
            agent_name: Display/template name of the agent class.
            agent_type: Agent type string for defense-in-depth lookups.

        Returns:
            Set of tool names that should be disabled for this agent.
        """
        from agent_cascade.utils.disabled_tools import resolve_disabled_tools_for_agent

        # Shallow copy inside lock to guard against concurrent mutation
        with self._ui_disabled_tools_lock:
            dt = dict(self._ui_disabled_tools)

        if not dt:
            return set()

        # Use the centralized resolver to extract per-agent tools from our live cache.
        # We pass it as instance_override (highest priority layer) with no template_cfg,
        # so it only reads from the live cache and applies the standard lookup chain.
        # Note: after Layer 3 removal the resolver no longer unions hardcoded per-class
        # defaults — the result is exactly the user's UI config for this agent (plus the
        # safe baseline only when the agent has no explicit config at all).
        return resolve_disabled_tools_for_agent(
            instance_override={'disabled_tools': dt},
            template_cfg=None,
            agent_name=agent_name,
            agent_type=agent_type,
        )

    def list_agents(self) -> List[str]:
        """Return all available agent template names."""
        return list(self.templates.keys())

    def get_agent_info(self, name: str) -> dict | None:
        """Return info dict for an agent template (name, tagline/description, tools).

        Used by the default prompt builder and internal lookups.
        Returns None if the template is not found.
        """
        template = self.get_template(name)
        if template is None:
            return None

        # Pass the pool (self) so the live per-agent UI disabled map (pool._ui_disabled_tools)
        # is applied — matching the runtime builders that read it only when pool is not None.
        # Without it the display would over-report UI-disabled tools as active.
        active_functions = getattr(template, '_get_active_functions', lambda pool=None: [])(pool=self)
        active_tool_names = [f['name'] for f in active_functions]

        return {
            'name': getattr(template, 'name', name),
            'tagline': getattr(template, 'description', ''),
            'tools': active_tool_names,  # Now filtered by disabled_tools config
        }

    def _compute_template_hash(self, template_name: str, instance=None) -> Optional[str]:
        """Compute a hash of the template's system message for change detection.

        Args:
            template_name: Name of the agent template
            instance: When given, fold the workflow variant currently selected
                for this instance (``_select_orchestrator_workflow_variant``)
                into the hash, so the instance-level staleness marker also
                catches a dial / auto-effort / delegator-toggle change with an
                unchanged soul body. When the selection is None (or no
                instance is given), the hash is soul-only — template-level
                callers and non-variant instances are unaffected.

        Returns:
            SHA256 hex digest of the template content, or None if template not found.

        Note: This method is NOT thread-safe. For thread-safety, callers should hold
              an appropriate lock when calling refresh_agents().
        """
        try:
            template = self.templates.get(template_name)
            if template is None:
                return None

            # system_message is a plain str (per agent.py line 69), not a Message object
            # So we access it directly, not via .content attribute
            system_msg = getattr(template, 'system_message', '')

            # Create a deterministic string representation for hashing
            content_str = f"{template_name}|{system_msg}"
            if instance is not None:
                variant = _select_orchestrator_workflow_variant(self, instance)
                if variant:
                    content_str += f"\0{variant}"
            return hashlib.sha256(content_str.encode('utf-8')).hexdigest()
        except Exception as e:
            logger.debug(f"Error computing hash for template {template_name}: {e}")
            return None

    def _get_template_state(self) -> Dict[str, Any]:
        """Get current state of templates for comparison.

        Returns:
            Dictionary mapping template names to their hashes
        """
        return {name: self._compute_template_hash(name) for name in self.templates.keys()}

    def refresh_agents(self):
        """Reload all agent souls and templates from disk.

        Compares before/after state (both template keys and content hashes).
        Only calls notify_config_changed() if something actually changed on disk.
        This prevents unnecessary cache invalidation when user clicks "Refresh Agents"
        but no files were modified.

        The whole reload runs under _template_lock so a concurrent on-demand reload
        (get_template → _reload_template_if_stale) can't interleave with the clear +
        re-discover. _discover_agents re-enters the RLock through _register_template.
        Note: the lock is intentionally held across the soul file I/O of
        load_agent_template() — refresh is a rare manual op, and a concurrent
        on-demand load of a not-yet-loaded agent simply waits for it to finish.
        """
        with self._template_lock:
            # Capture current state before reload
            old_template_keys = set(self.templates.keys())
            old_template_state = self._get_template_state()

            # Perform the reload. Clear the soul bookkeeping alongside templates so it
            # doesn't go stale — _discover_agents below repopulates it via
            # _register_template for whatever souls still exist on disk.
            self.templates.clear()
            self._template_source.clear()
            self._template_mtime.clear()
            self._discover_agents(str(self.agents_dir))

            # Capture new state after reload
            new_template_keys = set(self.templates.keys())
            new_template_state = self._get_template_state()

            # Compare keys (agents added/removed)
            keys_changed = old_template_keys != new_template_keys

            # Compare content hashes (agent system prompts edited)
            # Only compare templates that exist in BOTH old and new states (intersection)
            all_hashes_match = True
            common_keys = old_template_keys & new_template_keys  # templates present before AND after reload
            for key in common_keys:
                if old_template_state.get(key) != new_template_state.get(key):
                    all_hashes_match = False
                    logger.debug(f"[REFRESH] Template content changed: {key}")
                    break

            # Only notify if something actually changed
            change_detected = keys_changed or not all_hashes_match
            if change_detected:
                if keys_changed:
                    added = new_template_keys - old_template_keys
                    removed = old_template_keys - new_template_keys
                    logger.info(f"[REFRESH] Templates changed - Added: {added}, Removed: {removed}")
                else:
                    # Content modification triggers config update, log at info level for visibility
                    logger.info('[REFRESH] Template content modified, triggering config update')
                self.notify_config_changed()

            # Sync the reloaded soul body into conv[0] of every EXISTING instance on EVERY refresh,
            # decoupled from the template-change gate (see bug_soul_refresh_nochange_gate.md). The
            # gate on the in-memory-vs-reloaded template change detection was the original bug: when
            # the in-memory template is already fresh (kept current by startup + get_template
            # mtime-invalidation) the change branch never fires, yet an EXISTING instance can still
            # carry a stale soul body in conv[0] that needs updating. This call is idempotent via
            # each instance's _soul_body_hash marker — it rewrites only instances whose soul body is
            # actually stale and returns True iff it rewrote at least one.
            soul_body_rewritten = self._apply_soul_refresh_to_existing_instances()

            # Safety invariant (the original reviewer's BLOCKER): a conv[0] rewrite strips the
            # injected volatile sections (identity, AVAILABLE AGENTS, Session Metadata, OWASP trust
            # boundary), so it MUST be accompanied by a config bump — the bump forces a next-turn
            # cache-miss rebuild that re-injects them on top of the freshly-synced soul body. The
            # change branch already bumped above when change_detected is True; bump here ONLY when
            # the sync rewrote a stale soul body WITHOUT the change branch having fired (the
            # no-change-but-instance-stale case this fix targets). A truly-no-op refresh (neither
            # change detected nor soul body rewritten) leaves live instances byte-identical.
            if soul_body_rewritten and not change_detected:
                logger.info('[REFRESH] Soul body stale on existing instance(s), triggering config update')
                self.notify_config_changed()
            elif not change_detected:
                logger.debug('[REFRESH] No changes detected in agent templates, skipping notification')

    def _apply_soul_refresh_to_existing_instances(self) -> bool:
        """Re-compose the conv[0] system prompt of every EXISTING instance whose soul
        body is stale. Idempotent.

        Called on EVERY refresh_agents() call (decoupled from the template-change gate).
        Staleness is decided by each instance's `_soul_body_hash` marker — NOT by comparing
        conv[0].content to template.system_message, because conv[0].content is the soul body
        PLUS the injected sections and is never equal to the raw body. When the marker
        already equals the current `_compute_template_hash(agent_class, instance=instance)`
        the instance is up-to-date and is left byte-identical (a no-op refresh touches
        nothing); when it differs (None for restored instances, or an older hash) conv[0]
        is rewritten. The instance-level hash folds in the currently-selected workflow
        variant, so a dial / auto-effort / delegator-toggle change also re-mints even
        with a matching soul body.

        The rewrite rebuilds the FULL conv[0] from live sources via the single builder
        (:func:`agent_cascade.engine.system_prompt.build_instance_system_prompt`): the soul
        base (a bespoke base is preserved) plus every injected section — Session Metadata,
        AVAILABLE AGENTS, Active Skills and the trust boundary — are re-derived live, so a
        refresh also propagates base-portion changes, live skill bodies and registry changes
        to existing instances. Writing a raw soul body instead wiped the sections, and the
        per-turn refresh could not reproduce skill bodies (it never re-injects
        `## Active Skills`) or re-insert a missing Session Metadata block. The session's work
        folders are re-stashed on the instance BEFORE the rebuild so the next refresh rebuilds
        Session Metadata from THIS session's paths, not the (possibly narrowed) live
        OperationManager.

        The builder runs OUTSIDE each instance's `_compression_lock` so skill_manager's write
        lock never nests inside it; only the in-place conv[0] write and the marker/freeze
        updates are held under the lock (conv[1:] is never touched).

        The caller pairs every rewrite with a config bump (see refresh_agents), forcing a
        cache-miss rebuild on the next turn; the volatile sections are then refreshed with
        live data. The one-time KV-cache prefix invalidation (one re-prefill per rewritten
        instance) is the accepted cost of a real (not no-op) soul refresh.

        Returns:
            True if at least one instance's conv[0] was rewritten, False if every instance was
            already up-to-date (or there were no instances). The caller uses this to decide
            whether a config bump is required outside the template-change branch.
        """
        rewrote_any = False
        for inst_name, instance in list(self.instances.items()):
            agent_class = instance.agent_class
            template = self.templates.get(agent_class)
            if template is None:
                # Agent removed from disk; keep the old soul body (normal lifecycle cleans up).
                continue
            new_soul = getattr(template, 'system_message', '') or ''
            if not new_soul:
                continue
            current_hash = self._compute_template_hash(agent_class, instance=instance)
            # Up-to-date marker → conv[0] already carries this soul body and the
            # currently-selected workflow variant (folded into current_hash). Skip so a
            # no-op refresh leaves the instance byte-identical (no volatile strip, no
            # config bump). current_hash is always non-None here: the template is
            # confirmed non-None above and system_message is a str, so
            # _compute_template_hash cannot return None.
            if instance._soul_body_hash == current_hash:
                continue
            with instance._compression_lock:
                if not instance.conversation:
                    continue
                m0 = instance.conversation[0]
                old_content = (m0.get('content', '') if isinstance(m0, dict)
                               else (m0.content or ''))
            # Carry THIS session's work folders forward BEFORE the live rebuild so the next
            # refresh rebuilds Session Metadata from THIS session's paths, not a narrowed live
            # OperationManager. The Session Metadata block is the only source of those paths.
            folders = parse_work_folders(extract_section(old_content, SECTION_SESSION_METADATA))
            if folders:
                instance._saved_work_folders = folders
            # Rebuild the FULL conv[0] from live sources via the single builder, OUTSIDE the
            # compression lock so on this (refresh) path skill_manager's _write_lock never nests
            # inside it (BUG_0568; the chapter-rotation path in compression/core.py is the
            # documented bounded _compression_lock -> _write_lock nesting exception).
            # Every section is re-derived live (base — incl. a bespoke base — metadata,
            # resources, skills, trust), so a soul refresh propagates base-portion changes,
            # live skill bodies and registry changes to existing instances.
            new_content = build_instance_system_prompt(self, instance, template=template)
            if not new_content:
                # Empty rebuild (soul-less template with no bespoke base): leave conv[0] and its
                # marker untouched so the next refresh retries rather than blanking it out.
                continue
            with instance._compression_lock:
                if not instance.conversation:
                    continue
                m0 = instance.conversation[0]
                if isinstance(m0, dict):
                    m0['content'] = new_content
                else:
                    m0.content = new_content
                # Unfreeze so _refresh_system_prompt refreshes the volatile sections on
                # the next turn's forced rebuild. Warm-reuse system instances are the
                # exception: the reuse acquire gate requires a frozen prompt, and they
                # are never driven through a normal turn to re-freeze themselves, so
                # thawing would permanently disqualify them from reuse (BUG_0762). The
                # builder above already produced the full prompt from live sources.
                instance._system_prompt_frozen = inst_name in WARM_REUSE_INSTANCE_NAMES
                # Stamp the marker ONLY on a successful rewrite so it always reflects the
                # soul body actually embedded in conv[0] (the empty-conversation `continue`
                # above intentionally leaves it None, so the next refresh retries).
                instance._soul_body_hash = current_hash
            rewrote_any = True
            logger.debug(
                f"[SOUL_REFRESH] Recomposed system prompt for {inst_name} ({agent_class})"
            )
        return rewrote_any

    def notify_config_changed(self):
        """Signal that global configuration has changed (workspace dir, templates, etc).

        Increments _config_version, which triggers ExecutionEngine to rebuild system prompts.
        """
        self._config_version += 1
        logger.debug(f"[CONFIG] Global configuration version incremented to {self._config_version}")
