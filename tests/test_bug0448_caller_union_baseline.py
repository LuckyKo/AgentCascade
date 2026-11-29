# ============================================================================
# AgentCascade — Reviewer caller-baseline-leak regression tests
# ============================================================================
# A configured child (e.g. Reviewer) must resolve its disabled-tool set from
# ITS OWN UI/pool config. The 2026-09-26 fix guarded only the CHILD-resolution
# term of propagate_settings: a live pool entry for the child flips the
# resolver's has_explicit_config so the read-only DEFAULT_NEW_AGENT_DISABLED_TOOLS
# baseline is not attached to a configured child. The symmetric CALLER-union
# term was left unguarded. When the caller is a baseline-NON-excluded type
# (coder / researcher / ponytail / ...) that resolves with no explicit
# 'disabled_tools' (unwarmed override, reuse-nulled override), caller_disabled
# falls back to the read-only baseline — and was OR'd into the child
# unconditionally, so a Reviewer spawned from such a caller lost
# shell_cmd / code_interpreter / write_file / edit_file despite its UI list
# explicitly enabling them.
#
# Fix under test (agent_cascade/lifecycle_manager.py, propagate_settings):
# when the child has a live pool entry (explicit config), strip the caller's
# baseline-by-absence contribution from caller_disabled before unioning, so a
# caller can only propagate disables it was EXPLICITLY configured with. A
# caller's genuinely intended disables must still propagate.
#
# ── SCOPE LIMITATION ────────────────────────────────────────────────────────
# These 3 tests assert ONLY on propagate_settings' carrier output
# (child._generate_cfg_override['disabled_tools']) and never invoke the
# downstream enforcement gates. They are therefore structurally blind to the
# REVIEWER_CLASS_READ_ONLY_DISABLED_TOOLS floor (constants.py:172, SEC-03 /
# BUG_0420), which re-unions the read-only set at 3 independent sites AFTER
# propagate_settings:
#   1. engine/system_agent.py:420-433  (_initialize_child_run, create+reuse)
#   2. engine/helpers.py:251-255       (_get_active_functions_from_template,
#                                      every LLM turn)
#   3. engine/tool_execution.py:622-631 (_resolve_tool_policy, every tool call)
# A passing test here does NOT prove the exec tools reach a live Reviewer.
# See BUG_0448_report.md §"Why the regression tests pass but live behavior
# is wrong" and the policy decision (Option A vs B).
# ============================================================================

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.lifecycle_manager import AgentLifecycleManager


# The tools that must stay ENABLED on a Reviewer (a subset of the read-only
# baseline). Their presence in the child override proves the leak.
EXEC4 = frozenset({'shell_cmd', 'write_file', 'edit_file', 'code_interpreter'})

# Real UI/pool 'Reviewer' entry from config/pool_settings.json. None of these
# are in EXEC4, so a configured Reviewer must end up with EXACTLY this set.
# (re_indent is shared with the read-only baseline but legitimately belongs to
# the Reviewer's own config, so it stays — it is re-added via pool_entry.)
UI_REVIEWER = frozenset({
    'compress_context', 'call_agent', 'image_gen', 're_indent',
    'media_gen', 'call_cli_agent', 'forget_last', 'dismiss_agent',
})


def _make_template(name, agent_type, generate_cfg=None):
    """Minimal template double: .name, .agent_type, .llm.generate_cfg."""
    return SimpleNamespace(
        name=name,
        agent_type=agent_type,
        llm=SimpleNamespace(generate_cfg=generate_cfg),
    )


def _make_caller(override=None):
    """Caller instance double with only the attributes propagate_settings reads."""
    return SimpleNamespace(
        agent_class='caller_cls',
        _generate_cfg_override=override,
        max_turns=50,
    )


def _make_child(instance_name='reviewer1'):
    return AgentInstance(
        instance_name=instance_name,
        agent_class='child_cls',
        conversation=[],
        max_turns=None,
        parent_instance='main',
        created_at=0.0,
        last_activity=0.0,
        compression_summary=None,
        latest_marker_index=-1,
    )


# Caller is a non-excluded 'coder' type; child is a Reviewer whose UI list is
# UI_REVIEWER. Caller template carries no generate_cfg disabled_tools.
CALLER_TMPL = _make_template('Main', 'coder', generate_cfg=None)
REVIEWER_TMPL = _make_template('Reviewer', 'Reviewer', generate_cfg=None)


def _make_pool(caller_inst, ui_disabled):
    """Pool double covering the attributes propagate_settings touches."""
    pool = MagicMock()
    pool.api_router = MagicMock()
    pool.settings = MagicMock(enable_agent_budgeting=False, tail_sync_check_enabled=False)
    pool._state_lock = threading.RLock()
    pool.get_instance = lambda name: caller_inst if name == 'main' else None
    pool.get_template = lambda agent_class: {
        'caller_cls': CALLER_TMPL,
        'child_cls': REVIEWER_TMPL,
    }.get(agent_class)

    def ui_disabled_for(agent_name='', agent_type=''):
        out = set()
        for key in (agent_name, agent_type):
            if key:
                out |= set(ui_disabled.get(key, ()))
        return out

    pool.get_ui_disabled_tools_for_agent = ui_disabled_for
    return pool


def _propagate(caller, ui_disabled, child_instance='reviewer1'):
    pool = _make_pool(caller, ui_disabled)
    child = _make_child(child_instance)
    AgentLifecycleManager(pool).propagate_settings(child, 'main', 'child_cls')
    return child


def _child_disabled(child):
    """The raw disabled_tools baked into the child override (as the enforcement
    gates would read it, but without re-resolving so the assertion targets
    propagate_settings' union output directly)."""
    return set(child._generate_cfg_override.get('disabled_tools', ()))


# ---------------------------------------------------------------------------
# 1. Core set-equality invariant: a configured Reviewer resolves to EXACTLY the
#    UI Reviewer set (not a superset) when spawned from an unwarmed, non-excluded
#    caller. The 4 execution tools stay ENABLED. Fails before the fix because the
#    caller baseline was unioned unconditionally, making the set a strict superset.
# ---------------------------------------------------------------------------
def test_reviewer_from_unwarmed_coder_resolves_exactly_to_ui_set():
    caller = _make_caller(override=None)  # unwarmed, reuse-nulled
    child = _propagate(caller, ui_disabled={'Reviewer': sorted(UI_REVIEWER)})

    assert child._generate_cfg_override is not None
    resolved = _child_disabled(child)
    assert resolved == set(UI_REVIEWER)  # set-equality, not subset
    assert not (resolved & EXEC4)        # exec tools explicitly enabled by UI


# ---------------------------------------------------------------------------
# 2. Direct leak assertion, no LLM. Same scenario as (1) stated as the bug
#    symptom. Must FAIL on the pre-fix code (caller baseline leaked the 4 exec
#    tools) and PASS after the fix.
# ---------------------------------------------------------------------------
def test_reviewer_from_unwarmed_coder_keeps_execution_tools():
    caller = _make_caller(override=None)
    child = _propagate(caller, ui_disabled={'Reviewer': sorted(UI_REVIEWER)})

    resolved = _child_disabled(child)
    # The leak: these 4 came only from the caller's baseline-by-absence and must
    # not be present in a configured Reviewer's disabled set.
    assert EXEC4.isdisjoint(resolved)


# ---------------------------------------------------------------------------
# 3. Guard against over-correction: a caller's INTENDED (explicit) disable must
#    STILL propagate to the child even when the child has its own UI config.
# ---------------------------------------------------------------------------
def test_caller_explicit_disable_still_propagates_to_configured_child():
    # 'web_search' is in the read-only baseline and in the real tool registry,
    # but is NOT part of the Reviewer's UI set — so its presence proves the
    # caller's explicit intent propagated rather than being blanket-dropped.
    caller = _make_caller(override={'disabled_tools': ['web_search']})
    child = _propagate(caller, ui_disabled={'Reviewer': sorted(UI_REVIEWER)})

    resolved = _child_disabled(child)
    assert 'web_search' in resolved                # caller-intended disable propagates
    assert not (resolved & (EXEC4 - {'web_search'}))  # baseline-by-absence did not leak
    # The child's own UI config still applies on top of the caller's intent.
    assert UI_REVIEWER <= resolved
