"""System-agent lifecycle helpers for the execution engine (Phase 3 split).

``SystemAgentMixin`` owns fresh/reused system-agent creation, reuse eligibility
and reset, and WebUI state updates. Method bodies are moved VERBATIM from
:mod:`agent_cascade.engine.core`; the mixin is composed into ``ExecutionEngine``
there so class-method lookups and instance patch points remain unchanged.
"""

from __future__ import annotations

import time
from typing import Any, List, Optional, Tuple

from agent_cascade.agent_identity import display_label
from agent_cascade.agent_instance import AgentInstance, AgentState
from agent_cascade.exceptions import LogFileNotFoundError
from agent_cascade.engine.helpers import (_always_load_source_label, _collect_always_load_skills,
                                         _merge_loaded_skill_names, _with_run_identity)
from agent_cascade.engine.system_prompt import build_instance_system_prompt
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, SYSTEM, Message
from agent_cascade.log import logger
from agent_cascade.settings import (AUTO_SKILL_MODE_NONE, DEFAULT_LOAD_SKILL_MODE, LOAD_SKILL_AUTO,
                                    LOAD_SKILL_NONE, effective_turn_cap)
from agent_cascade.utils.streaming import instance_llm_in_flight
from agent_cascade.reuse_reason import ReuseRejectReason
from agent_cascade.utils.utils import msg_field

# Security instance reuse (BUG_0029 Phase 3): min settle gap before warm instance reset.
# Performance-only heuristic, NOT a correctness guard - an in-flight call is caught by Gate 5a
# (`_llm_call_active`), which is cleared synchronously at the 'end' stamp before any slot handoff.
# This margin just keeps back-to-back serialized checks from touching the instance in the instant
# after its last activity; real inter-check gaps run ~0.1-1s, so 0.1s lets them reuse while leaving
# a minimal tail buffer. (plan 3.4 item 5 / R1.)
_REUSE_IDLE_EPSILON = 0.1

# Canonical "explicit skill list" predicate lives in skills/manager.py (BUG_0356) so the
# advisor gate and the ledger's agent-selected-load counting share ONE definition. engine->skills
# is the allowed import direction (no skills module imports engine).
from agent_cascade.skills.manager import _is_explicit_skill_list


def _conversation_head_is_system(messages) -> bool:
    """True if *messages* is a non-empty list whose first element has role == SYSTEM."""
    return bool(messages) and getattr(messages[0], 'role', None) == SYSTEM


def _classify_load_skill_mode(value) -> str:
    """Classify a ``load_skill`` value into a gate-mode token.

    Handles every shape an LLM may emit:
      * JSON-encoded list string (``'["NONE"]'``) → decoded then classified
      * list → contains AUTO? → AUTO; contains NONE? → NONE; else EXPLICIT
      * plain string → upper-cased (e.g. ``'none'`` → ``'NONE'``)
      * anything else → AUTO (safe default)
    """
    if isinstance(value, str) and value.strip().startswith('['):
        import json as _json_gate
        try:
            _decoded = _json_gate.loads(value)
        except (ValueError, TypeError):
            _decoded = None
        if isinstance(_decoded, list):
            value = _decoded
    if isinstance(value, list):
        _tokens = [str(x).strip().upper() for x in value]
        if LOAD_SKILL_AUTO in _tokens:
            return LOAD_SKILL_AUTO
        if LOAD_SKILL_NONE in _tokens:
            return LOAD_SKILL_NONE
        return 'EXPLICIT'
    if isinstance(value, str):
        return value.strip().upper()
    return LOAD_SKILL_AUTO


class SystemAgentMixin:
    """Create, reuse, launch, and surface system agents."""

    def _resolve_and_record_skills(self, skill_manager, load_skill_value, task_text,
                                   context_text, instance_name, inst, mode=None):
        """Resolve load_skill pairs and record telemetry. Returns the loaded_skills list.

        *mode*: 'auto', 'explicit', or None (auto-detect via _is_explicit_skill_list).
        """
        try:
            loaded_skills = skill_manager.resolve_load_skill_pairs(load_skill_value, task_text,
                                                                   context_text)
        except Exception as e:
            logger.warning('[SKILLS] Failed to resolve skills for %s: %s', instance_name, e)
            loaded_skills = []
        _resolved_names = [name for name, _body in loaded_skills]
        if _resolved_names:
            _tel = getattr(self.pool, 'telemetry', None)
            if _tel is not None:
                if mode is None:
                    mode = 'explicit' if _is_explicit_skill_list(load_skill_value) else 'auto'
                _tel.record_skills_loaded(inst.agent_class, _resolved_names, mode)
        return loaded_skills

    def _run_skill_advisor_gate(self, agent_class: str, instance_name: str, args: dict,
                                caller: str, force_fresh: bool,
                                log_file: Any) -> Tuple[Optional[List[str]], str, Optional[tuple]]:
        """Run the Skill Advisor gate before any child instance is allocated.

        Returns ``(recommended_skills, task_notes, denied_result)``. When the
        advisor denies, ``denied_result`` is the exact ``(None, [Message])`` tuple
        the caller returns; otherwise it is None.
        """
        _advisor_recommended_skills: Optional[List[str]] = None  # names, or None -> use resolve_load_skill
        _advisor_task_notes: str = ''

        load_skill_value = args.get('load_skill')
        if load_skill_value is None:
            load_skill_value = getattr(self.pool.settings, 'default_load_skill_mode', DEFAULT_LOAD_SKILL_MODE)
        # Normalize every shape an LLM may emit into ONE gate-mode token. INVARIANT:
        # the advisor only runs in AUTO mode. A list of explicit skill names (native
        # or JSON-encoded) is EXPLICIT and skips the advisor; a list that CONTAINS
        # the AUTO token means "auto + extras" and still runs it.
        load_skill_mode_upper = _classify_load_skill_mode(load_skill_value)
        auto_skill_mode = getattr(self.pool.settings, 'auto_skill_mode', 'basic')
        _skill_mgr_gate = getattr(self.pool, 'skill_manager', None)

        # Refresh skill list once (cache-respecting) so the gate's count check is fresh.
        try:
            if _skill_mgr_gate is not None:
                _skill_mgr_gate._ensure_discovered()
        except Exception as e:  # noqa: BLE001 - never block delegation on a discovery hiccup
            logger.debug('[SKILL-ADVISOR] gate _ensure_discovered failed: %s', e)

        # NOTE: auto_skill_mode == "none" never runs the advisor. The `== "advanced"`
        # check below already excludes it (only "advanced" passes), so no extra guard
        # is required - this comment documents that intent explicitly.
        should_run_advisor = (
            load_skill_mode_upper == LOAD_SKILL_AUTO and auto_skill_mode == 'advanced' and not force_fresh and
            log_file is None  # external load -> skip advisor (needs fresh skills)
            and _skill_mgr_gate is not None and len(_skill_mgr_gate.get_skill_names()) > 0  # nothing to recommend
        )
        logger.debug(
            '[SKILL-ADVISOR] gate check: mode=%s, auto_skill_mode=%s, force_fresh=%s, '
            'log_file=%s, skill_mgr=%s, skills_count=%d -> should_run=%s',
            load_skill_mode_upper,
            auto_skill_mode,
            force_fresh,
            log_file,
            _skill_mgr_gate is not None,
            len(_skill_mgr_gate.get_skill_names()) if _skill_mgr_gate else 0,
            should_run_advisor,
        )

        if should_run_advisor:
            # Early recall check replicates _is_recall below WITHOUT calling
            # find_or_create_instance(), since that would allocate a child before
            # we know whether to deny. Locks are released BEFORE the advisor's LLM
            # call. On failure we treat it as "new" - worst case the advisor runs
            # once for a recall, which is harmless.
            _is_early_recall = False
            try:
                with self.pool._execution._state_lock:
                    _existing_inst = self.pool.instances.get(instance_name)
                if _existing_inst is not None:
                    with _existing_inst._state_lock:
                        _early_state = _existing_inst.state
                    if _early_state in (AgentState.IDLE, AgentState.TERMINATED):
                        if _conversation_head_is_system(_existing_inst.conversation):
                            _is_early_recall = True
            except Exception as e:  # noqa: BLE001 - never block delegation on a check failure
                logger.debug('[SKILL-ADVISOR] Early recall check failed (treating as new): %s', e)

            if not _is_early_recall:
                from agent_cascade.skills.advisor import (SkillAdvisorResult, format_denial_message,
                                                          run_skill_advisor)
                _task_text = args.get('task', '')
                _context_text = args.get('context', '')
                try:
                    _advisor_result = run_skill_advisor(
                        pool=self.pool,
                        skill_manager=_skill_mgr_gate,
                        task_text=_task_text,
                        context_text=_context_text,
                        agent_class=agent_class,
                        caller_name=caller,
                    )
                except Exception as e:  # noqa: BLE001 - advisor must never break delegation
                    logger.error('[SKILL-ADVISOR] Unexpected error; falling back to basic match: %s', e)
                    _advisor_result = SkillAdvisorResult(verdict='ambiguous', reason=f"unexpected: {e}")

                # Telemetry (best-effort, non-blocking)
                try:
                    tel = self._telemetry()
                    if tel is not None and hasattr(tel, 'record_skill_advisor_decision'):
                        tel.record_skill_advisor_decision(
                            instance_name=instance_name,
                            verdict=_advisor_result.verdict,
                            skill_count=len(_advisor_result.recommended_skills),
                            latency_ms=_advisor_result.latency_ms,
                            was_fallback=not _advisor_result.is_usable,
                        )
                except Exception:  # noqa: BLE001
                    pass

                if _advisor_result.verdict == 'deny':
                    logger.warning(
                        '[SKILL-ADVISOR] DENIED delegation to %s (action=%s): %s',
                        instance_name,
                        _advisor_result.suggestion_action or 'unspecified',
                        _advisor_result.reason,
                    )
                    # No child instance is created - return an error the caller can surface.
                    # Use ASSISTANT role so extract_instance_output() picks up the text
                    # (FUNCTION role triggers the "terminated with tool result" guard).
                    # format_denial_message (BUG_0058) adds the structured action/hint/
                    # retry-task block so the caller can act without re-parsing prose.
                    return None, '', (None, [Message(role=ASSISTANT, content=format_denial_message(_advisor_result))])

                if _advisor_result.verdict == 'approve':
                    _advisor_recommended_skills = list(_advisor_result.recommended_skills)
                    _advisor_task_notes = _advisor_result.task_notes or ''
                    logger.info(
                        '[SKILL-ADVISOR] APPROVED delegation to %s (skills=%s, notes=%d chars)',
                        instance_name,
                        _advisor_recommended_skills,
                        len(_advisor_task_notes),
                    )
                else:  # "ambiguous" -> fall back to basic keyword match below
                    logger.warning(
                        '[SKILL-ADVISOR] Ambiguous result for %s (%s) - falling back to basic match',
                        instance_name,
                        _advisor_result.reason,
                    )

        return _advisor_recommended_skills, _advisor_task_notes, None

    def _prepare_child_system_message(self, inst: AgentInstance, instance_name: str, args: dict,
                                      is_reuse: bool, session_was_loaded: bool,
                                      advisor_recommended_skills: Optional[List[str]],
                                      advisor_task_notes: str) -> Tuple[Any, dict]:
        """Build or preserve the child system message and resolve/inject skills."""
        _is_recall = is_reuse and not session_was_loaded \
            and _conversation_head_is_system(inst.conversation)
        task_text = args.get('task', '')
        skill_manager = getattr(self.pool, 'skill_manager', None)
        context_text = args.get('context', '')  # only used in else branch for resolve_load_skill
        # Skills resolved/injected this run (name, body) pairs. Initialized here so it is always
        # bound even on the recall path (which skips resolution and keeps the system prompt
        # verbatim) - the auto-skill call site below reads it to build the reflection prompt.
        loaded_skills = []
        # Skill Advisor (Advanced mode): append its improved notes to the context so
        # they reach the child agent via build_task_message. Only on fresh instances -
        # recall preserves conversation[0] verbatim and never rebuilds the task message.
        if advisor_task_notes and not _is_recall:
            context_text = f"{context_text}\n\n[Skill Advisor notes] {advisor_task_notes}".strip()
        if _is_recall:
            # Reuse path (active-but-IDLE instance): keep conversation[0] EXACTLY as-is -
            # byte-for-byte, no skill refresh, no mutation of any kind. This preserves the
            # LLM prefix cache so a recall is a cheap cache-hit, not a full reprocess.
            # Skill updates are picked up only on a rebuild: a NEW instance or an external
            # load (reload-from-file after termination) - both handled in the else branch
            # below, which rebuilds conv[0] via the single system-prompt builder.
            # The per-call load_skill arg is still ignored on recall.
            sys_msg = inst.conversation[0]
            logger.debug(
                '[SKILLS] Recall of %s: system prompt kept verbatim (no skill refresh; '
                'load_skill ignored on recall)',
                instance_name,
            )
        else:
            # New instance OR external load (session restored from log_file) OR a
            # defensive fallback when a reused instance has no valid system message.
            # Build a fresh system message and resolve/inject skills.
            # Use inst.agent_class (may differ from caller's agent_class if session
            # was loaded from log file)
            # conv[0] is built by the single builder AFTER skills are resolved below, so the
            # full canonical prompt (base + metadata + resources + skills + trust) is produced
            # in one pass and is byte-identical to the soul-refresh / rotation / turn-1 rebuild.

            # GLOBAL "Enable skills" setting (UI toggle -> pool.settings.
            # default_load_skill_mode: 'AUTO'=ON, 'NONE'=OFF). This is the single
            # source of truth for whether Self-Augmentation is present.
            global_skills_enabled = \
                getattr(self.pool.settings, 'default_load_skill_mode', DEFAULT_LOAD_SKILL_MODE) != LOAD_SKILL_NONE

            # Per-call load_skill controls ONLY which MATCHED/auto skills load.
            # It never removes Self-Augmentation while the global toggle is ON.
            load_skill_value = args.get('load_skill')
            if load_skill_value is None:
                # No explicit per-call arg -> fall back to the global setting.
                load_skill_value = getattr(self.pool.settings, 'default_load_skill_mode', DEFAULT_LOAD_SKILL_MODE)

            auto_skill_mode = getattr(self.pool.settings, 'auto_skill_mode', 'basic')
            loaded_skills = []
            if skill_manager and global_skills_enabled:
                # (1) Matched/auto skills - gated by the PER-CALL load_skill arg.
                #     NONE -> no matched skills; otherwise resolve as before.
                load_skill_mode_upper = _classify_load_skill_mode(load_skill_value)
                if load_skill_mode_upper != LOAD_SKILL_NONE and auto_skill_mode != AUTO_SKILL_MODE_NONE:
                    # Basic ("basic") / Advanced ("advanced") behavior - unchanged.
                    if advisor_recommended_skills is not None:
                        # Skill Advisor (Advanced mode) APPROVED - use its semantic
                        # recommendations instead of basic keyword matching. Names were
                        # already validated against the registry by the advisor.
                        _advisor_loaded_names = []
                        for _name in advisor_recommended_skills:
                            _body = skill_manager.load_full_instructions(_name, refresh_load_turn=True)
                            if _body is None:
                                # Skill was removed from the registry between the advisor
                                # run and injection - skip it (Self-Augmentation still loads).
                                logger.warning(
                                    "[SKILL-ADVISOR] Recommended skill '%s' no longer available; skipping",
                                    _name,
                                )
                            elif (_name, _body) not in loaded_skills:
                                loaded_skills.append((_name, _body))
                                _advisor_loaded_names.append(_name)
                        # Telemetry: capture advisor-approved skills (init path only).
                        if _advisor_loaded_names:
                            _tel = getattr(self.pool, 'telemetry', None)
                            if _tel is not None:
                                _tel.record_skills_loaded(inst.agent_class, _advisor_loaded_names, 'advisor')
                    else:
                        loaded_skills = self._resolve_and_record_skills(
                            skill_manager, load_skill_value, task_text, context_text,
                            instance_name, inst)
                elif auto_skill_mode == AUTO_SKILL_MODE_NONE and _is_explicit_skill_list(load_skill_value):
                    # "none" mode: skip system auto-matching entirely (no Basic keyword
                    # match, no Advanced advisor). Caller-explicit skill lists are still
                    # honored. We delegate to resolve_load_skill() so it handles every
                    # explicit form consistently with the Basic path - native lists AND
                    # JSON-encoded list strings like '["docker"]' (which LLMs sometimes
                    # emit). _is_explicit_skill_list() is True only for those two shapes,
                    # so a bare "AUTO"/"NONE"/None never reaches here and no auto-matching
                    # leaks. A literal "AUTO" token inside an explicit list is resolved by
                    # name and silently skipped (it won't match a real skill) - existing
                    # resolve_load_skill behavior, preserved so it isn't surprising later.
                    loaded_skills = self._resolve_and_record_skills(
                        skill_manager, load_skill_value, task_text, context_text,
                        instance_name, inst, mode='explicit')
                # else: "none" mode + AUTO/default -> no auto-matched skills (loaded_skills stays [])

                # (2) Always-load skills for THIS class (Self-Augmentation is now just a
                #     member; per-class on/off). Gated by the GLOBAL "Enable skills" toggle
                #     (global_skills_enabled), INDEPENDENT of the per-call load_skill arg —
                #     same as the old unconditional self-augmentation seed. Resolved through
                #     the SAME accessor as the runner/restore injector (single source of
                #     truth); appended AFTER auto/explicit resolution so dedup-by-(name, body)
                #     is handled here and the always-load list is never subject to the AUTO cap.
                for _name, _body in _collect_always_load_skills(self.pool, skill_manager, inst.agent_class):
                    if (_name, _body) not in loaded_skills:
                        loaded_skills.append((_name, _body))
                        # Telemetry: label self-augmentation specifically (so the existing
                        # action-rate / evolution exclusion keyed on that name stays correct);
                        # any other always-load member is 'auto-load' (shared label helper).
                        # The restore/runner paths record these in _inject_self_augmentation_skill
                        # instead — mutually exclusive, so each injection is counted exactly once.
                        _tel = getattr(self.pool, 'telemetry', None)
                        if _tel is not None:
                            _tel.record_skills_loaded(inst.agent_class, [_name],
                                                      _always_load_source_label(_name))

            # Build the full canonical conv[0] via the single builder, passing this run's
            # resolved (name, body) pairs so the skill section is ordered/capped identically
            # to the reference path. No skills -> the builder resolves from live sources (None
            # here for a fresh child), matching the creation-vs-refresh byte-identity contract.
            sys_msg = Message(
                role=SYSTEM,
                content=build_instance_system_prompt(
                    self.pool, inst, skills=loaded_skills if loaded_skills else None))

            # Record this run's resolved skill names on the instance so the
            # in-loop auto-skill trigger can render them in the reflection prompt
            # (plan 2.3). Recall path leaves it unset -> prompt renders "(none)".
            # Merge prior (conversation-derived) names with this run's resolved skills so a
            # restored / externally-loaded instance - whose conversation already holds prior
            # runtime-injected skill user-messages - doesn't lose them on overwrite. A
            # brand-new instance has an empty conversation -> prior == [] -> byte-identical to
            # before this change (resolved only, or None when nothing resolved). The merge is a
            # shared helper so the exact expression is unit-testable in isolation.
            inst._loaded_skill_names = _merge_loaded_skill_names(
                inst.conversation, [name for name, _body in loaded_skills])

        # Write augmented context (with advisor notes) into a COPY of args so
        # build_task_message picks it up without mutating the caller's dict.
        # Only on fresh instances - recall preserves the original task message verbatim.
        if advisor_task_notes and not _is_recall:
            args = dict(args)
            args['context'] = context_text

        return sys_msg, args

    def _build_system_task_message(self, inst: AgentInstance, task_args: dict, caller: str):
        """Build a system-agent task message and apply Security run identity."""
        task_msg = self.lifecycle.build_task_message(task_args, caller)
        if inst.agent_class == 'Security':
            task_msg = _with_run_identity(self.pool, task_msg, caller)
        return task_msg

    def _boot_system_agent(self, inst: AgentInstance, instance_name: str, agent_class: str,
                           caller: str, conv: list, nest_depth: int = 0) -> None:
        """Shared active-stack, WebUI, and stream boot for system agents."""
        append = getattr(self.pool, 'active_stack_append', None)
        if append is not None:
            append(instance_name, nest_depth)
        else:
            # Minimal test doubles expose only the raw stack; the real pool always
            # has active_stack_append. Same lock/append semantics either way.
            with self.pool._execution._state_lock:
                self.pool._execution.active_stack.append((instance_name, nest_depth))
        self._update_webui_state(instance_name, agent_class, inst, conv, final_resp=[], is_initial=True)
        self.stream_publisher.push_initial_state(inst, caller)

    def _initialize_child_run(self, inst: AgentInstance, instance_name: str, args: dict,
                              caller: str, sys_msg, is_reuse: bool, session_was_loaded: bool,
                              agent_class: str) -> list:
        """Build the task message, initialize conversation, and boot the child."""
        # Generic call_agent children keep the original builder call (no Security
        # run-identity relocation here; that gate belongs to the system-agent paths).
        # BUG_0740: resolve the budget BEFORE the builder so the turn notice
        # states the enforced cap; propagate_settings reuses the same tuple
        # (apply_auto_effort fires once). No-router fallback resolves to None
        # -> effective_turn_cap(None, ...) = notch-capped DEFAULT_MAX_TURNS,
        # matching run_loop enforcement.
        resolved_budget = self.lifecycle._resolve_dispatch_budget(
            inst, caller, inst.agent_class, call_agent_args=args)
        task_msg = self.lifecycle.build_task_message(
            args, caller,
            effective_turn_cap=effective_turn_cap(resolved_budget[0], resolved_budget[1]),
            effort_level=resolved_budget[1])
        conv = self.lifecycle.initialize_conversation(inst,
                                                     sys_msg,
                                                     task_msg,
                                                     is_reuse,
                                                     instance_name,
                                                     inst.agent_class,
                                                     from_external_load=session_was_loaded)
        self.lifecycle.propagate_settings(inst, caller, inst.agent_class, call_agent_args=args,
                                          resolved_budget=resolved_budget)
        # Read-only oversight classes must never inherit write capability from the caller.
        # restricted_shell is set only on the system-agent spawn path, never on call_agent;
        # and propagate_settings always writes a (possibly empty) disabled_tools into the
        # override, which suppresses the resolver's read-only baseline. Merge the read-only
        # oversight set (Admin, Reviewer) here so the display/legacy resolvers
        # (_get_disabled_tool_names, system_info) see the correct set. Enforcement is
        # guaranteed independently at the offered-schema gate (engine/helpers.py) and the
        # use-time denial gate (engine/tool_execution.py), both of which re-apply the floor
        # on every call — so this carrier write is NOT load-bearing for enforcement.
        # This re-runs on every create AND reuse — so a warm, session-continuing AFK Admin
        # stays consistent (initialize_conversation nulls the override, propagate_settings
        # re-bakes it, and this merge follows).
        from agent_cascade.utils.disabled_tools import (
            apply_class_read_only_floor,
            normalize_disabled_tools,
        )
        cfg = getattr(inst, '_generate_cfg_override', None) or {}
        _base = normalize_disabled_tools(cfg.get('disabled_tools'))
        _floored = apply_class_read_only_floor(_base, agent_class)
        if _floored != _base:
            cfg['disabled_tools'] = list(_floored)
            inst._generate_cfg_override = cfg
        self._boot_system_agent(inst, instance_name, agent_class, caller, conv,
                                nest_depth=getattr(inst, '_nest_depth', 0))
        return conv

    def _stream_child_run(self, inst: AgentInstance, instance_name: str, conv: list) -> Tuple[list, Optional[tuple]]:
        """Run the child loop and stream throttled updates; return final response + state."""
        final_resp = []
        _update_counter = 0
        _last_sub_send = 0.0
        _sub_last_resp_len = 0
        _last_tick_suppressed = False  # FIX A: True if the most recent loop tick was throttled out (its state never reached the UI)
        _tick_num = 0

        if self.pool.is_instance_terminated(instance_name):
            logger.info('instance %s terminated before execution - skipping', instance_name)
            # Clear leftover queued messages to prevent accumulation
            q = self.pool.message_queues.get(instance_name)
            if q:
                q.clear()
            return [], None

        # Hoisted from the loop below: importing at module level would create a
        # circular dependency (api_integration_pkg.runner -> execution_engine facade
        # -> engine.core, which is still mid-load). Importing once here - outside the
        # per-tick loop - avoids re-executing the import on every iteration while
        # staying cycle-safe. Imports directly from streaming.py to skip the
        # api_integration facade re-export chain.
        from agent_cascade.api_integration_pkg.streaming import broadcast_stream_update

        _run_gen = self.run(inst)
        try:
            for resp in _run_gen:
                now_mono = time.monotonic()  # Single clock read per tick (probe timing + throttle)
                # Inner run() loop handles compression-halt via cooperative wait at Site 3.
                # Only break here on terminal stops (which cause run() to yield final state and end).
                if self._is_terminal_stop(instance_name):
                    break

                # FIX BOOL_LEAK: Unpack (messages, is_streaming) tuple from
                # engine.run()
                # engine.run() yields tuples like (List[Message], bool), but we
                # only need the message list
                if isinstance(resp, tuple) and len(resp) == 2:
                    final_resp, is_streaming_tick = resp
                else:
                    final_resp, is_streaming_tick = resp, False

                # Item 12: Throttled sub-agent WebUI state update (every 5
                # turns) - Fix
                _update_counter += 1
                if _update_counter % 5 == 0:
                    # Issue Y2: Use shared helper method instead of duplicated
                    # logic
                    self._update_webui_state(instance_name, inst.agent_class, inst,
                                             list(inst.conversation), final_resp)

                # -- Push stream_update to frontend during sub-agent execution --
                _last_sub_send, _sub_last_resp_len = broadcast_stream_update(
                    pool=self.pool,
                    instance_name=instance_name,
                    turn_output=final_resp,
                    is_streaming_tick=is_streaming_tick,
                    tick_num=_tick_num,
                    now_sec=now_mono,
                    last_send=_last_sub_send,
                    last_resp_len=_sub_last_resp_len,
                    yield_time=now_mono,
                )
                # FIX A: a suppressed tick returns its (stale) last_send unchanged, while a real
                # broadcast returns now_sec (= now_mono). Compare against the current tick's own
                # timestamp so detection is robust even if two consecutive sends land on the same
                # monotonic resolution tick (avoids a false "suppressed" -> spurious extra frame).
                _last_tick_suppressed = (_last_sub_send != now_mono)
                _tick_num += 1
        finally:
            # Deterministic generator cleanup: close() forces the suspended
            # run() generator to unwind its exit finally (RUNNING->IDLE), so
            # the child instance is never left in RUNNING state. Idempotent.
            # Guard with hasattr: engine.run() may be mocked in tests to return a
            # plain iterator (no .close()); only real generators need closing.
            try:
                if hasattr(_run_gen, 'close'):
                    _run_gen.close()
            except RuntimeError:
                pass  # Already closed/exhausted

        return final_resp, (_last_sub_send, _sub_last_resp_len, _last_tick_suppressed, _tick_num)

    def _finalize_child_run(self, inst: AgentInstance, instance_name: str, conv: list,
                            final_resp: list, stream_state: tuple, caller: str) -> None:
        """Emit final WebUI/stream state and refresh the caller panel."""
        from agent_cascade.api_integration_pkg.streaming import broadcast_stream_update

        _last_sub_send, _sub_last_resp_len, _last_tick_suppressed, _tick_num = stream_state
        self._create_completed = True  # Mark for finally-block EXIT log reason tracking

        # Item 12: Always emit final sub-agent state after loop completes
        # (Fix
        # Ensures even short-lived agents (<5 turns) appear in the WebUI
        # Issue Y2: Use shared helper method instead of duplicated logic
        self._update_webui_state(instance_name, inst.agent_class, inst,
                                 list(inst.conversation), final_resp)

        # -- Push final stream_update after sub-agent completes ---------------
        # FIX A (turn-end frame dedup): the old code forced last_send=0.0 so the
        # throttle check `(now - 0.0 > 0.1)` was ALWAYS true -> an unconditional
        # full frame even when the last loop tick had just delivered one <100ms ago.
        # That produced a same-timestamp duplicate of the final committed state.
        #
        # Safe conditional: only emit a final sub-agent frame when it is NOT already
        # covered by the most recent loop broadcast. need_final is True when ANY of:
        #   (a) the last loop tick was SUPPRESSED (_last_tick_suppressed) - its committed
        #       state never reached the UI, so we MUST deliver it now even if <100ms have
        #       passed since the previous actual send (guards the message-loss regression
        #       on fast turns that finish right after a throttled tick), OR
        #   (b) >=100ms elapsed since the last ACTUAL send - the throttle window has opened,
        #       so the current state is fresh enough to warrant a frame, OR
        #   (c) the response length changed vs. what the last tick reported - a new committed
        #       message not yet broadcast.
        # When need_final is False the loop already delivered an equivalent final state <100ms
        # ago and nothing has changed since, so we skip to avoid the spurious duplicate frame.
        #
        # We pass the REAL tracked values (_last_sub_send / _sub_last_resp_len), NOT 0.0:
        # if the last tick JUST sent (<100ms) and len is unchanged and it was not suppressed,
        # need_final is False -> skip; if it was suppressed or throttled out, we send.
        # (broadcast_stream_update re-evaluates the same condition internally with these real
        # values, so no double-send can occur.)
        now_mono = time.monotonic()
        need_final = (_last_tick_suppressed or ((now_mono - _last_sub_send) > 0.1) or
                      (len(final_resp) != _sub_last_resp_len))
        if need_final:
            broadcast_stream_update(
                pool=self.pool,
                instance_name=instance_name,
                turn_output=final_resp,
                is_streaming_tick=False,
                tick_num=_tick_num,
                now_sec=now_mono,
                last_send=_last_sub_send,
                last_resp_len=_sub_last_resp_len,
            )

        # Root/caller panel refresh - KEEP (do NOT remove). While the parent is
        # suspended inside the child's tool call it has no other immediate update path,
        # so this is the only thing that refreshes the ROOT panel after the child completes.
        # NOTE: push_final_state targets a DIFFERENT instance (instance_name=caller, full
        # pool snapshot) than the sub-agent final frame above (instance_name=<sub>), so it
        # is NOT a same-timestamp duplicate of that frame - no stagger needed. The measured
        # "same timestamp" pair was queue-level; per-instance there is never a collision.
        self.stream_publisher.push_final_state(inst, caller)

    def _create_and_run_agent(self,
                              agent_class: str,
                              instance_name: str,
                              args: dict,
                              caller: str,
                              nest_depth: int = 0,
                              force_fresh: bool = False) -> tuple:
        """Create an AgentInstance and run it through the unified loop.

        Shared helper used by both sync and parallel call_agent paths.
        Creates the instance, builds system + task messages, logs them,
        tracks in active_stack, and runs engine.run(inst).

        Returns:
            Tuple of (AgentInstance, conversation history).

        Args:
            nest_depth: Depth in the agent call chain (0 = root). Used to enforce max_nesting_depth.
            force_fresh: If True, always create new instance even if inactive one exists.
                        Used for Security/Compressor agents that should start fresh each time.
        """
        self._create_completed = False  # Reset for this execution cycle

        logger.debug(
            '[CALL_AGENT_DEBUG] _create_and_run_agent ENTRY - target=%s, class=%s, caller=%s, '
            'nest_depth=%d, force_fresh=%s', instance_name, agent_class, caller, nest_depth, force_fresh)

        # BUG FIX (Bug 2): Extract log_file from args and pass through the
        # chain
        log_file = args.get('log_file')

        # -- Skill Advisor gate (AUTO Skill Helper - Advanced mode) -----------
        # Runs BEFORE find_or_create_instance() so a DENY never allocates a child.
        advisor_recommended_skills, advisor_task_notes, denied = self._run_skill_advisor_gate(
            agent_class, instance_name, args, caller, force_fresh, log_file)
        if denied is not None:
            return denied

        # Phase 4.1: Delegate to lifecycle manager for instance creation/reuse
        try:
            inst, is_reuse, session_was_loaded = self.lifecycle.find_or_create_instance(agent_class,
                                                                                        instance_name,
                                                                                        caller,
                                                                                        nest_depth,
                                                                                        force_fresh,
                                                                                        log_file=log_file)
        except LogFileNotFoundError:
            # BUG_0207: a missing log file is a structured rejection — no instance was
            # created. Reused by run_child_core's [Agent 'X' Rejected] formatting.
            return (None, [Message(role=ASSISTANT,
                                   content=f"Error: Log file not found: {log_file}. No instance was created; "
                                           f"verify the path and retry.")])

        # -- System message + skills handling ---------------------------------
        sys_msg, args = self._prepare_child_system_message(
            inst, instance_name, args, is_reuse, session_was_loaded,
            advisor_recommended_skills, advisor_task_notes)

        conv = self._initialize_child_run(inst, instance_name, args, caller, sys_msg,
                                          is_reuse, session_was_loaded, inst.agent_class)

        final_resp = []
        try:
            # Telemetry: track sub-agent call latency (non-blocking)
            _call_start = time.perf_counter()

            # Execute through unified loop - push stream_update events so the
            # frontend sees sub-agent tab updates independently of main agent
            # flow.
            # Without this, the main streaming loop is blocked during tool
            # execution
            # and no WebSocket events arrive until the sub-agent finishes.
            logger.debug('starting engine.run() for %s', instance_name)

            final_resp, stream_state = self._stream_child_run(inst, instance_name, conv)
            if stream_state is None:
                return inst, []

            # FIX MSG_COUNT_BUG: Removed conv.extend(final_resp) to prevent
            # duplicate messages.
            # Messages are already added to instance.conversation during
            # engine.run() via _process_response().
            # Note: For new instances, rebuild_conversation() creates a copy of
            # conv, so they are NOT the same
            # reference - only reused instances share the same list. Extending
            # again would cause duplication
            # regardless. See: .agent_lessons/lessons_msg_count_bug.md for
            # detailed analysis.
            self._finalize_child_run(inst, instance_name, conv, final_resp, stream_state, caller)

        finally:
            # Telemetry: record agent instance call (non-blocking, fires in
            # finally so failed delegations are counted too)
            _call_latency_ms = (time.perf_counter() - _call_start) * 1000
            if (tel := self._telemetry()) is not None:
                try:
                    tel.record_agent_instance_call(
                        instance_name,
                        agent_class,
                        caller,
                        latency_ms=_call_latency_ms,
                    )
                except Exception:
                    pass

            # Always clean up active stack - even on halt or error
            with self.pool._execution._state_lock:
                for i, (name, _depth) in enumerate(self.pool._execution.active_stack):
                    if name == instance_name:
                        self.pool._execution.active_stack.pop(i)
                        break

            # Determine exit reason for debugging
            _completed = getattr(self, '_create_completed', False)
            logger.debug(
                '[CALL_AGENT_DEBUG] _create_and_run_agent EXIT - target=%s, reason=%s, '
                'inst_type=%s, conv_len=%d, final_resp_len=%d', instance_name, 'completed' if _completed else 'aborted',
                type(inst).__name__, len(conv),
                len(final_resp) if 'final_resp' in locals() else 0)

        # FIX: Return a copy of the actual instance conversation, not the stale
        # `conv` variable.
        # For new instances, rebuild_conversation() creates a COPY of conv via
        # list(new_messages),
        # so the original `conv` from initialize_conversation never receives
        # appended messages.
        # For reused instances, they happen to be the same reference - but
        # using inst.conversation
        # is correct in both cases. See: investigation report for sub-agent
        # response propagation bug.
        return inst, list(inst.conversation)

    def _create_system_agent(self,
                             agent_class: str,
                             instance_name: str,
                             task: str,
                             caller: str,
                             context: str = '') -> 'AgentInstance':
        """Create a fresh AgentInstance for system-invoked agents (Security, Compressor).

        Unlike _create_and_run_agent(), this always creates a NEW instance even if one
        with the same name exists. This is needed for agents that should start fresh
        each time they're invoked (no conversation history carryover).

        This method:
        - Creates new AgentInstance (never reuses existing)
        - Adds to pool.instances
        - Initializes pool.instance_state for UI visibility
        - Sets up active_stack tracking
        - Returns the instance ready for engine.run() execution

        Args:
            agent_class: The agent class name (e.g., 'Security', 'Compressor')
            instance_name: The instance name (usually same as agent_class for system agents)
            task: The task prompt to give the agent
            caller: The parent/caller instance name
            context: Optional context to prepend to task

        Returns:
            AgentInstance ready for execution via engine.run()
        """
        # FIX

        # Use lifecycle manager with force_fresh=True for system agents
        inst, is_reuse, session_was_loaded = self.lifecycle.find_or_create_instance(agent_class,
                                                                                    instance_name,
                                                                                    caller,
                                                                                    nest_depth=0,
                                                                                    force_fresh=True)

        # Build the full canonical conv[0] via the single builder (base + metadata + resources
        # + trust; skills hard-filtered for these stable oversight classes) so it is
        # byte-identical to the turn-1 rebuild.
        sys_msg = Message(
            role=SYSTEM,
            content=build_instance_system_prompt(self.pool, inst))

        # Build the task message via the shared lifecycle builder (H1 — no image scanning; it
        # does not forward caller images). For Security only, inline the supervisor's full log path
        # into the Context line (see _with_run_identity) so its soul's "read caller's logs directly"
        # capability is preserved (V2 metadata fix).
        # NOTE: build_task_message lives on the ENGINE's lifecycle manager (self.lifecycle, set in
        # __init__), NOT on the pool — a real AgentPool has no `lifecycle` attribute. (An earlier
        # v2 draft called self.pool.lifecycle here and crashed at runtime on a real shell_cmd
        # security check; test fixtures masked it by stubbing pool.lifecycle.)
        task_msg = self._build_system_task_message(inst, {'task': task, 'context': context}, caller)

        # Initialize conversation using lifecycle manager (pass actual is_reuse
        # value)
        conv = self.lifecycle.initialize_conversation(inst,
                                                      sys_msg,
                                                      task_msg,
                                                      is_reuse=is_reuse,
                                                      instance_name=instance_name,
                                                      agent_class=inst.agent_class,
                                                      from_external_load=session_was_loaded)

        # Phase 4.1: Propagate settings from caller to system agent
        self.lifecycle.propagate_settings(inst, caller, inst.agent_class)

        # Shared active-stack / WebUI / stream boot (mirrors the fresh and reuse paths)
        self._boot_system_agent(inst, instance_name, inst.agent_class, caller, conv, nest_depth=0)

        # System-invoked agents have no human in the loop for shell approval. Keep shell_cmd
        # AVAILABLE but restrict it to read-only/auto-approved commands: safe commands
        # (git status, dir, …) run without a prompt; anything else is hard-REJECTED (never
        # prompted). See ShellMixin.execute_shell_command / ShellCmd._launch_async gates.
        inst.restricted_shell = True

        return inst

    def _reset_warm_instance_to_prefix(self, inst, caller: str) -> bool:
        """Trim a reused warm system instance to its byte-identical system prefix and clear
        per-run state, so the next task starts from a clean ``[system]`` conversation.

        BUG_0386: extracted verbatim from the reuse-hit block of
        ``_acquire_reusable_system_agent`` to become the SINGLE source of truth for
        "trim a warm system instance to its stable prefix". It is now called by BOTH that
        acquire reuse path AND ``WarmCompressorSession.begin_task`` — the L1→L2 boundary that
        previously appended the L2 consolidation task on top of the prior L1 task+summary
        residue. The acquire path's behavior is byte-for-byte unchanged by this extraction.

        Keeps ``conversation[0]`` as the SAME Message object (the KV-cache prefix win) and
        restores ``_system_prompt_frozen = True`` (``reset_conversation()`` clears it) so the
        volatile run-identity sections of ``_setup_turn`` do not re-stamp the prefix.
        Idempotent: calling it on an already-clean ``[system]`` instance returns the same
        ``[system]`` unchanged and never raises. Returns False (no mutation) if the instance
        has no conversation or its head is not SYSTEM (ineligible — the caller degrades).

        Locking: acquires ``inst._compression_lock`` (RLock) so the trim + DELTA block is
        atomic; it re-nests safely under an already-held compression lock (the acquire reuse
        path acquires it non-blocking as gate 10 before calling here).

        ``restricted_shell`` is deliberately NOT set here — it is an acquire/role-specific
        field (set once on Security's acquire) that this reset never clears, so it persists
        across reuse. The auto-skill block, ``_tg_*`` stream-push flags and
        ``_streaming_responses`` are cleared by ``lifecycle._prepare_instance_for_reuse``
        below and are intentionally NOT duplicated here (single source of truth).
        """
        conv = inst.conversation
        if not _conversation_head_is_system(conv):
            return False
        # Hold the reference FIRST: reset_conversation() clears the list, so sys_msg must be
        # captured before it. rebuild_conversation([sys_msg]) then re-sets conversation to
        # [sys_msg] with the SAME Message object → byte-identical serialized prefix.
        sys_msg = conv[0]
        with inst._compression_lock:
            # Bulk per-run reset (turn, tool warnings, cache notifications, memory-hint block,
            # conversation.clear()). Its one side effect we must undo is
            # _system_prompt_frozen=False, restored immediately below. RLock, so this nests
            # safely under a compression lock the caller may already hold.
            inst.reset_conversation()
            inst.rebuild_conversation([sys_msg])
            # THE one field reset_conversation() clears that must be restored: the freeze gates
            # the VOLATILE sections of the _setup_turn M1 rewrite (session metadata / resources /
            # trust boundary in _refresh_system_prompt), so conversation[0] is not re-stamped with
            # volatile run-identity on a reused turn and the KV prefix is preserved. The identity
            # rewrite still runs but is a no-op (reused instances had identity stamped at creation).
            inst._system_prompt_frozen = True

            # ── DELTA resets — fields reset_conversation() does NOT touch ──────────────────────
            inst.compression_summary = None
            inst.latest_marker_index = -1
            inst.max_turns = None  # caller re-sets immediately after (SECURITY/COMPRESSOR_MAX_TURNS)
            inst._generate_cfg_override = None  # caller re-sets immediately after (UI cfg)
            inst._turn_consumed = False
            inst._loop_rollback_count = 0
            inst._compression_suspended_at = 0.0
            inst._suppress_loop_detection_next_turn = False
            inst.is_terminated = False
            inst.sleeping_since = None
            inst._continue_saved_msg = None
            # CRITICAL (R5): a stale _state_label makes _setup_turn do a state/load that
            # destroys the warm KV cache. Clear it + the endpoint config snapshot.
            inst._state_label = None
            inst._last_endpoint_config = None

        # ── H3: child relationship + ownership re-pointing (shared with find_or_create) ────────
        # This also clears the auto-skill block, the _tg_* stream-push flags and
        # _streaming_responses, so those are intentionally NOT duplicated in the block above.
        self.lifecycle._prepare_instance_for_reuse(inst, caller, nest_depth=0)
        return True

    def _acquire_reusable_system_agent(self,
                                       agent_class: str,
                                       instance_name: str,
                                       task: str,
                                       caller: str,
                                       rid: str = '',
                                        context: str = '',
                                        reject_reason_out: Optional[list] = None) -> Optional[Tuple[Any, bool, str]]:
        """Acquire a *warm* system agent for reuse, resetting its conversation to [system].

        BUG_0029 Phase 3 (Security instance reuse). Instead of spawning a fresh
        ``Security_<rid>`` per check (which makes the LLM prompt prefix cold every time), this
        reuses one long-lived warm instance under a FIXED name so the system message stays
        byte-identical and hits the server-side KV cache. The conversation is reset to
        ``[system]`` + the new task; ``conversation[0]`` is kept as the SAME object (never
        rebuilt) so the serialized prefix is unchanged.

        This method:
          * Takes a process-level claim on ``instance_name`` FIRST (security_reuse.try_claim).
            If another check already owns it, returns None — the caller falls back to the
            untouched legacy ``_create_system_agent`` path.
          * Runs the full eligibility predicate (plan §3.4) with read-only checks BEFORE any
            mutation. If ANY fails → returns None (fresh-spawn fallback). Never raises.
          * On success, under a NON-BLOCKING ``inst._compression_lock``, keeps
            ``conversation[0]`` as the same object, calls ``rebuild_conversation([sys_msg])``
            and applies every manual reset from plan §6 (the CRITICAL callout: rebuild does NOT
            reset _tool_warnings / _cache_notifications / memory-hint / auto-skill / stream-push
            flags — those are assigned explicitly). Keeps ``_system_prompt_frozen=True`` (does
            NOT call ``reset_conversation()``).

        Returns ``(inst, is_reuse, name)``:
          * ``(inst, True, instance_name)``  — reused an existing warm instance
          * ``(inst, False, instance_name)`` — SEEDED: no instance existed under ``instance_name``,
            so one was created under that fixed name (the caller still runs it this check; the NEXT
            check can reuse it)
          * ``None`` — an existing instance was found but is INELIGIBLE, or the claim is held, or an
            exception occurred. The caller falls back to a fresh per-rid spawn and MUST NOT clobber
            the existing instance.

        Claim ownership hand-off: on SUCCESS (reuse OR seed) the claim is left HELD — the caller's
        ``finally`` releases it (after ``_cleanup()``) so it covers the whole run. On every FAILURE /
        early-return / exception path the claim is released HERE (via a finally), otherwise the name
        would be wedged for the process lifetime and reuse would silently stop after the first
        eligibility miss.

        Note: the seed branch (BUG_0029 Phase 3 bootstrap fix) creates the warm instance under the
        FIXED name when the slot is empty, so the NEXT check can reuse it — this restores the
        create-or-reuse contract. It deliberately does NOT reach into ``lifecycle_manager`` for the
        REUSE path (no find_or_create_instance / initialize_conversation there); only the seed branch
        calls ``_create_system_agent``.
        """
        # Registry selection (BUG_0330): Compressor warm instances use the sibling compressor_reuse
        # registry so a held Compressor claim never interacts with Security's warm instances (and
        # vice versa). The claim/release CONTRACT is identical — exactly one owner at a time.
        if (agent_class or '').lower() == 'compressor':
            from agent_cascade.compressor_reuse import try_claim, release_claim
        else:
            from agent_cascade.security_reuse import try_claim, release_claim
        from agent_cascade.shared_init import STABLE_SYSTEM_PROMPT_CLASSES

        def _reject(reason: ReuseRejectReason) -> None:
            """Record why the warm acquire missed, into the caller's out-param sink (if any).

            Keeps the shared Security caller's signature/return type unchanged (it passes no
            sink and ignores the result); only the Compressor bounded-wait consumes it. The
            return type of this gate stays ``Optional[Tuple]`` — the reason is a side-channel."""
            if reject_reason_out is not None:
                reject_reason_out.append(reason)
            return None

        # Gate 1 — claim. The single atomic safety property: exactly one owner at a time.
        # If another check owns this name we must NOT touch its instance → fall back.
        if not try_claim(instance_name, rid):
            return _reject(ReuseRejectReason.CLAIM_HELD)

        # We now OWN the claim. Ownership hand-off rule:
        #   * SUCCESS path  → do NOT release here; the caller's finally releases it AFTER the run
        #     so the claim covers the whole LLM call (a concurrent check must not reuse mid-run).
        #   * EVERY failure / early-return / exception path → release HERE, or the name is wedged
        #     for the process lifetime and reuse silently stops after the first eligibility miss.
        # _success_returned flips True only on the success return; the finally below releases on
        # every other exit (early returns AND exceptions), because a `finally` still runs when a
        # `return` is hit inside the try body.
        _success_returned = False
        try:
            pool = self.pool

            # Gate 2 — a warm instance of the right class must exist under this fixed name.
            inst = pool.instances.get(instance_name) if getattr(pool, 'instances', None) else None
            if inst is not None and inst.agent_class != agent_class:
                # A DIFFERENT class owns this name — do NOT clobber it; treat as ineligible.
                return _reject(ReuseRejectReason.CLASS_MISMATCH)

            if inst is None:
                # ── SEED-ON-MISS (the create-or-reuse contract the v2 BUILD dropped) ──────────
                # The slot under the fixed name is provably empty: we HOLD the claim for this
                # name (the `try_claim` above succeeded and is not reentrant), so no other
                # check can be seeding it concurrently. Create here, under the FIXED name, so the
                # NEXT check can reuse it. is_reuse=False because this check reused nothing — the
                # caller must not treat it as a cache hit.
                #
                # Clean by construction: the instance was JUST built by _create_system_agent, so
                # every field the reuse path normally clears is already at its dataclass default
                # (_auto_skill_task_output=None, _auto_skill_proposed=False,
                # _auto_skill_dirty_stop=False, _tg_first_pushed=False,
                # _tg_final_pushed_phase=None, _tg_final_pushed_text=None,
                # compression_summary=None, _state_label=None, _last_endpoint_config=None).
                # Hence NO reset block runs here — do not "helpfully" add one.
                try:
                    inst = self._create_system_agent(
                        agent_class=agent_class, instance_name=instance_name,
                        task=task, caller=caller)
                except Exception as e:  # noqa: BLE001
                    logger.warning('[SECURITY_REUSE] seed failed for %s (rid=%s): %s '
                                   '— falling back to fresh spawn', instance_name, rid, e)
                    return _reject(ReuseRejectReason.SEED_FAILED)  # the finally below releases the claim

                # Freeze now, or the NEXT check fails Gate 8b and the seed is wasted. Non-stable
                # classes keep the normal end-of-_setup_turn freeze lifecycle. `inst` was just built
                # by _create_system_agent(agent_class=agent_class, …) above, so use the param directly.
                if agent_class.lower() in STABLE_SYSTEM_PROMPT_CLASSES:
                    inst._system_prompt_frozen = True

                # Hand the claim to the caller's finally, exactly as the reuse path does.
                _success_returned = True
                return (inst, False, instance_name)

            # ── Eligibility predicate (plan §3.4) — all read-only, BEFORE any mutation ────────

            # 3. State must be IDLE. Not TERMINATED (terminal in the transition matrix) and not
            #    RUNNING/SLEEPING/COMPLETING — engine.run() would raise at the L1 guard otherwise.
            with inst._state_lock:
                if inst.state != AgentState.IDLE:
                    logger.warning('[SECURITY_REUSE] %s ineligible (gate=state_not_idle, rid=%s): state=%s',
                                 instance_name, rid, inst.state)
                    return _reject(ReuseRejectReason.STATE_NOT_IDLE)

            # 4. A leaked endpoint permit (the slot-permit-leak program). Gate 3 already
            #    proved state == IDLE, so NO live run of this instance holds a permit — a set
            #    _slot_release here is by definition a leaked (orphaned) permit from an
            #    abandoned run. Release it (idempotent, atomic) instead of rejecting, so the
            #    warm instance can be reused. If a live holder still owns the pool entry for
            #    this name, the release no-ops on the pool (acquisition_id mismatch,
            #    slot_queue.py) and we stay conservative: re-check and reject only if it is
            #    still set. (Insurance only — the primary leak leaves state=RUNNING, so Gate 3
            #    rejects before Gate 4 is ever reached; see plan Fix 3 / R1.)
            #
            # BUG_0344 (Fix B1): a deferred drop-exit deliberately leaves the permit held
            # while the abandoned run's LLM reader is still reading the endpoint. The single
            # source of truth for "still reading" is ``inst._stream_reader_done`` (the
            # watch_stream reader-completion Event, attached by _defer_drop_exit_release).
            # While it is UNSET the endpoint is BUSY: Gate 4 must NOT reclaim the held permit
            # and Gate 5 must reject reuse, so a fresh spawn's scheduler.acquire blocks instead
            # of re-hitting the still-reading endpoint. Inert for a genuine leaked permit (no
            # such attribute, or the Event is already set) — reclaim proceeds exactly as before.
            _inflight = instance_llm_in_flight(inst)
            if (inst._slot_release is not None or inst._slot_key is not None) \
                    and not _inflight:
                cleared = self._discard_stale_permit(
                    inst, instance_name,
                    context='reuse-gate4-stale-permit', action='drop-stale-reuse')
                if not cleared and (inst._slot_release is not None or inst._slot_key is not None):
                    logger.warning('[SECURITY_REUSE] %s ineligible (gate=slot_permit_leaked, rid=%s): slot_release=%r slot_key=%r',
                                 instance_name, rid, inst._slot_release, inst._slot_key)
                    return _reject(ReuseRejectReason.SLOT_PERMIT_LEAKED)
                logger.warning('[SECURITY_REUSE] %s recovered a leaked permit at reuse-gate4 '
                               '(rid=%s) — cleared and proceeding.', instance_name, rid)

            # 5. No live LLM call, and the last activity is older than a small epsilon — guards
            #    against a generator abandoned by `break` without close() still mid-flight. Also
            #    rejects a warm instance whose LLM reader is still in flight (BUG_0344 B1), which
            #    sends the retry to a fresh spawn rather than reusing the still-BUSY instance.
            if _inflight:
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=live_llm_stream, rid=%s): '
                             'reader/flag in flight (llm_call_active=%s)',
                             instance_name, rid, getattr(inst, '_llm_call_active', False))
                return _reject(ReuseRejectReason.LIVE_LLM_STREAM)
            _last_llm = getattr(inst, '_last_llm_activity', 0.0) or 0.0
            if _last_llm and (time.monotonic() - _last_llm) < _REUSE_IDLE_EPSILON:
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=llm_recent_activity, rid=%s): age=%.3fs eps=%.2fs',
                             instance_name, rid, time.monotonic() - _last_llm, _REUSE_IDLE_EPSILON)
                return _reject(ReuseRejectReason.LLM_RECENT_ACTIVITY)

            # 6. Not genuinely halted (compression-halt / manual stop).
            if getattr(pool, 'is_instance_halted', None) is not None and pool.is_instance_halted(instance_name):
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=halted, rid=%s): instance halted',
                             instance_name, rid)
                return _reject(ReuseRejectReason.HALTED)

            # 7. Not terminated (pool-level set or per-instance flag).
            if getattr(pool, 'is_instance_terminated', None) is not None and pool.is_instance_terminated(instance_name):
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=terminated_pool, rid=%s): pool-level termination set',
                             instance_name, rid)
                return _reject(ReuseRejectReason.TERMINATED_POOL)
            if inst.is_terminated:
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=terminated_flag, rid=%s): instance flag is_terminated',
                             instance_name, rid)
                return _reject(ReuseRejectReason.TERMINATED_FLAG)

            # 8. Conversation present and starting with a SYSTEM message (the prefix we keep).
            conv = inst.conversation
            if not _conversation_head_is_system(conv):
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=bad_conversation_head, rid=%s): len=%d head_role=%r',
                             instance_name, rid, len(conv), getattr(conv[0], 'role', None) if conv else None)
                return _reject(ReuseRejectReason.BAD_CONVERSATION_HEAD)

            # 8b. The system prompt must already be FROZEN. An unfrozen instance would re-run the
            #     _setup_turn M1 rewrite on its next turn and inject volatile run-identity lines,
            #     silently killing the byte-identical prefix — so it must fall back to a fresh spawn.
            if inst._system_prompt_frozen is not True:
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=prompt_not_frozen, rid=%s): system prompt not frozen',
                             instance_name, rid)
                return _reject(ReuseRejectReason.PROMPT_NOT_FROZEN)

            # 9. No pending queued messages for this instance.
            mq = getattr(pool, 'message_queues', None)
            if mq and mq.get(instance_name):
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=queued_messages, rid=%s): count=%d',
                             instance_name, rid, len(mq.get(instance_name)))
                return _reject(ReuseRejectReason.QUEUED_MESSAGES)

            # 10. Not currently on the active stack (a live run would be mid-conversation).
            with pool._execution._state_lock:
                if any(n == instance_name for n, _d in pool._execution.active_stack):
                    logger.warning('[SECURITY_REUSE] %s ineligible (gate=on_active_stack, rid=%s): instance on active stack',
                                 instance_name, rid)
                    return _reject(ReuseRejectReason.ON_ACTIVE_STACK)

            # 11. Compression lock must be acquirable WITHOUT blocking — a live compressor or
            #     rollback holding it means the instance is not quiescent (plan R3). Non-blocking
            #     acquire guarantees we never stall here (test asserts < 0.5s wall time).
            if not inst._compression_lock.acquire(blocking=False):
                logger.warning('[SECURITY_REUSE] %s ineligible (gate=compression_lock_busy, rid=%s): compression lock held',
                             instance_name, rid)
                return _reject(ReuseRejectReason.COMPRESSION_LOCK_BUSY)

            try:
                # Single source of truth (BUG_0386): trim to the byte-identical [system] prefix and
                # clear per-run state via the shared helper (extracted from this block). Gate 8
                # already guaranteed a valid SYSTEM head before this lock was acquired; a False
                # return means the head was lost in the narrow window between gate 8 and the
                # non-blocking compression-lock acquire — conservatively reject (the original
                # in-line code assumed a valid head here). The outer finally releases the claim.
                if not self._reset_warm_instance_to_prefix(inst, caller):
                    logger.warning('[SECURITY_REUSE] %s ineligible (gate=bad_conversation_head, rid=%s): '
                                 'head lost during reset', instance_name, rid)
                    return _reject(ReuseRejectReason.BAD_CONVERSATION_HEAD)
                # acquire-specific (NOT in the shared helper): a reused Security instance must run
                # its read-only shell checks without prompting. The lifecycle reuse branch does not
                # set this, so it is applied here to preserve v1's acquire behaviour exactly.
                inst.restricted_shell = True

            finally:
                # We acquired the compression lock non-blocking above; always release it here.
                inst._compression_lock.release()

            # ── Append the new task message (outside the compression-lock block) ──────────────
            # H1: same shared builder as the fresh path + Security-only run-identity relocation, so
            # a fresh and a reused Security instance get an identical conversation[1] shape.
            # build_task_message is on the engine's lifecycle (self.lifecycle), not the pool — see
            # the matching NOTE in _create_system_agent above.
            task_msg = self._build_system_task_message(inst, {'task': task, 'context': context}, caller)
            inst.append_message(task_msg)

            # ── UI / stream bookkeeping (mirrors _create_system_agent) ────────────────────────
            self._boot_system_agent(inst, instance_name, agent_class, caller, inst.conversation, nest_depth=0)

            # Drop the warm instance's cached serialization/version so the first frame of the new
            # run re-serializes from the freshly-reset conversation (stale tail / version otherwise
            # survives reuse). Paired eviction — one extra full re-serialization per reuse is cheap.
            from agent_cascade.api_integration_pkg.cache import _cache_mgr
            _cache_mgr.evict_instance(instance_name)

            logger.info('[SECURITY_REUSE] reusing warm %s (rid=%s, caller=%s)', instance_name, rid, caller)
            _success_returned = True  # hand the claim to the caller's finally — do NOT release here
            return (inst, True, instance_name)

        except Exception as e:  # noqa: BLE001 — reuse is best-effort; NEVER let it break the check
            logger.warning('[SECURITY_REUSE] acquire failed for %s (rid=%s): %s — falling back to fresh spawn',
                           instance_name, rid, e)
            return _reject(ReuseRejectReason.ACQUIRE_EXCEPTION)

        finally:
            # Release the claim on EVERY non-success exit. A `finally` runs even when a `return`
            # is hit inside the try body, so this covers all early-return eligibility misses AND
            # the except-Exception path. On success we leave it held for the caller's finally.
            if not _success_returned:
                release_claim(instance_name, rid)

    def _continue_reusable_system_agent_turn(self, inst, task: str, caller: str,
                                             context: str = '', rid: str = '') -> Optional[bool]:
        """Append-only continuation turn on an already-acquired warm system instance (BUG_0330 §3f).

        Used by the warm consolidation session's re-interrogation: the same instance — still
        holding system prefix + original task + the summary under review — must be asked to
        re-issue with the reviewer-flagged items retained. A reset-based re-acquire would destroy
        exactly that carried context (and the warm KV), so this method performs NO reset.

        Preconditions, all required (else returns None, caller degrades gracefully):
          * ``rid`` matches the current claim holder for ``inst.instance_name`` — a session that
            lost its claim must never mutate a now-foreign instance.
          * instance state is IDLE — a running instance gets no new turn.

        Deliberately absent (load-bearing): reset_conversation / rebuild_conversation, the
        DELTA/config-reset block, _boot_system_agent, any claim take/release, restricted_shell.
        The claim stays with the session across every refine() turn.
        """
        from agent_cascade.compressor_reuse import claim_holder
        name = inst.instance_name
        if not rid or claim_holder(name) != rid:
            logger.warning('[COMPRESSOR_REUSE] continuation turn refused for %s: claim not held by rid=%s',
                           name, rid)
            return None
        with inst._state_lock:
            if inst.state != AgentState.IDLE:
                logger.warning('[COMPRESSOR_REUSE] continuation turn skipped for %s: state=%s',
                               name, inst.state)
                return None
            # Same shared task-message builder as every warm append (conversation[1] shape parity).
            task_msg = self._build_system_task_message(inst, {'task': task, 'context': context}, caller)
        # append_message updates cached lists atomically on its own; outside the state lock.
        inst.append_message(task_msg)
        # Drop the stale cached serialization/version so the next run re-serializes the grown
        # conversation (paired eviction, same rationale as the acquire path).
        from agent_cascade.api_integration_pkg.cache import _cache_mgr
        _cache_mgr.evict_instance(name)
        return True

    def _update_webui_state(self,
                            instance_name: str,
                            agent_class: str,
                            inst: AgentInstance,
                            conv: list,
                            final_resp: list = None,
                            is_initial: bool = False) -> None:
        """Update WebUI state for an agent instance (shared helper to eliminate duplication).

        Extracted from duplicated logic in _create_and_run_agent and _create_system_agent.
        Handles initial, periodic, and final state updates with thread-safe operations.

        Args:
            instance_name: The agent instance name
            agent_class: The agent class type
            inst: The AgentInstance object
            conv: Current conversation list
            final_resp: Optional final response for message summary extraction
            is_initial: If True, use empty summary (initial state); otherwise extract from final_resp
        """
        try:
            # Build lightweight summary of latest message (or empty for initial
            # state)
            latest_summary = ''
            if not is_initial and final_resp:
                last_msg = final_resp[-1]
                role = msg_field(last_msg, 'role', '')
                content = msg_field(last_msg, 'content', '')
                # For FUNCTION role (tool results), include tool name in
                # summary
                if role == FUNCTION:
                    from agent_cascade.utils.utils import format_tool_result_preview
                    tool_name = msg_field(last_msg, 'name', '')
                    latest_summary = format_tool_result_preview(tool_name, content, max_len=450)
                else:
                    latest_summary = str(content)[:500] if content else ''

            # Thread-safe state read - snapshot under lock before building dict
            with inst._state_lock:
                current_state = inst.state

            state = {
                'active': current_state in (AgentState.RUNNING, AgentState.SLEEPING),
                'agent_state': current_state.name,  # Send actual state name for activity indicator coloring
                'agent_name': f"{display_label(inst, dict(self.pool.instances))} ({agent_class})",
                'message_count': len(conv),
                'latest_message_summary': latest_summary,
                'conversation_length_tokens': getattr(inst, '_cached_token_count', 0),
            }

            # Update pool state (thread-safe)
            with self.pool._execution._state_lock:
                self.pool.instance_state[instance_name] = state

        except Exception as e:
            logger.debug(f"WebUI state update for {instance_name} failed (non-critical): {e}")
