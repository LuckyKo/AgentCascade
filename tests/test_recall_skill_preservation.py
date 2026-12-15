"""Tests for todo.md:115 — skill / system-prompt handling on idle-agent recall.

Verifies the fix in ExecutionEngine._create_and_run_agent:
  * Recall (is_reuse=True) does NOT rebuild or modify the SYSTEM prompt and does
    NOT re-inject skills, even when load_skill="NONE".
  * New instance with load_skill="AUTO" still injects Self-Augmentation + matched
    skills (unchanged behavior).
  * New instance with load_skill="NONE" injects no skills (unchanged behavior).
  * External load (session_was_loaded=True) still injects Self-Augmentation.

All tests are self-contained — no LLM or API server required.
"""

import pytest
import threading
from unittest.mock import MagicMock, patch

from agent_cascade.llm.schema import SYSTEM, USER, Message

# ──────────────────────────────────────────────
# Test helpers
# ──────────────────────────────────────────────


def _make_mock_instance(instance_name='worker1', agent_class='test_agent', conversation=None):
    """Create a minimal AgentInstance mock."""
    inst = MagicMock()
    inst.instance_name = instance_name
    inst.agent_class = agent_class
    inst._generate_cfg_override = None
    inst.conversation = conversation if conversation is not None else []
    inst._compression_lock = threading.RLock()
    inst._last_token_count_conversation_length = -1
    return inst


def _make_engine(inst, is_reuse=False, session_was_loaded=False, global_mode='AUTO'):
    """Build an ExecutionEngine with lifecycle/stream publisher mocked out.

    global_mode sets pool.settings.default_load_skill_mode — the GLOBAL "Enable
    skills" toggle ('AUTO'=ON, 'NONE'=OFF) that gates Self-Augmentation.

    Returns (engine, mock_pool).
    """
    from agent_cascade.execution_engine import ExecutionEngine

    mock_pool = MagicMock()
    mock_pool.templates = {'test_agent': MagicMock()}
    mock_pool.stopped = False
    mock_pool.is_instance_terminated = MagicMock(return_value=False)
    # GLOBAL "Enable skills" setting (UI toggle → default_load_skill_mode).
    mock_pool.settings.default_load_skill_mode = global_mode
    # BUG_0572: the always-load path resolves skill names via this pool method; stub it to
    # the default (['self-augmentation']) so Self-Augmentation injects on a fresh instance.
    from agent_cascade.settings import DEFAULT_AUTO_LOAD_SKILLS
    mock_pool.get_ui_auto_load_skills_for_agent = MagicMock(return_value=list(DEFAULT_AUTO_LOAD_SKILLS))
    # No skill manager by default (skills disabled path). Tests that need skills
    # set mock_pool.skill_manager explicitly.

    mock_execution = MagicMock()
    mock_execution.active_stack = []
    mock_execution._state_lock = threading.RLock()
    mock_pool._execution = mock_execution

    engine = ExecutionEngine(mock_pool)

    engine.lifecycle = MagicMock()
    engine.lifecycle.find_or_create_instance = MagicMock(return_value=(inst, is_reuse, session_was_loaded))
    # BUG_0568: the build path no longer calls lifecycle.build_system_message — it builds
    # conv[0] via the single builder (engine.system_prompt.build_instance_system_prompt),
    # which _run() patches and exposes as engine._system_prompt_builder for the routing
    # assertions (recall must NOT call it; new/external-load must).
    engine.lifecycle.build_task_message = MagicMock(return_value=Message(role=USER, content='task'))
    engine.lifecycle.initialize_conversation = MagicMock(return_value=list(inst.conversation))
    engine.lifecycle.propagate_settings = MagicMock(return_value=None)
    engine.stream_publisher = MagicMock()

    return engine, mock_pool


def _run(engine, load_skill):
    """Drive _create_and_run_agent with a stubbed run() and capture args."""
    captured = {}

    def fake_run(*args, **kwargs):
        captured['called'] = True
        return iter([])

    args = {'task': 'do something'}
    if load_skill is not None:
        args['load_skill'] = load_skill

    # No auto-skill neutralization needed: the stubbed run() returns iter([]) so the
    # loop effects zero turns, and the in-loop trigger gate (_current_turn >
    # AUTO_SKILL_MIN_TURNS=50) can never fire. (The old post-run helper patch was
    # removed with agent_cascade/auto_skill_helpers.py.)
    # Patch the single builder used by the rebuild path so the routing assertions can
    # distinguish a real rebuild (builder called) from a recall verbatim keep (not called).
    with patch.object(engine, 'run', side_effect=fake_run), \
         patch('agent_cascade.engine.system_agent.build_instance_system_prompt') as builder:
        engine._system_prompt_builder = builder
        engine._create_and_run_agent(
            agent_class='test_agent',
            instance_name='worker1',
            args=args,
            caller='main',
            nest_depth=0,
        )
    return captured


# ──────────────────────────────────────────────
# 1. Recall does NOT change system message / re-inject skills
# ──────────────────────────────────────────────


class TestRecallPreservesSystemPrompt:

    def test_recall_does_not_rebuild_system_message(self):
        """On recall, build_system_message must NOT be called (no fresh rebuild)."""
        existing_sys = Message(role=SYSTEM, content='ORIGINAL SYSTEM PROMPT')
        inst = _make_mock_instance(conversation=[existing_sys])
        engine, _ = _make_engine(inst, is_reuse=True)

        _run(engine, load_skill='NONE')

        # The recall path must not rebuild the system message at all.
        engine._system_prompt_builder.assert_not_called()
        # initialize_conversation must receive the EXISTING system message object.
        # Signature: (inst, sys_msg, task_msg, is_reuse, ...) -> sys_msg is arg index 1.
        init_positional = engine.lifecycle.initialize_conversation.call_args[0]
        assert init_positional[1] is existing_sys, 'recall must pass existing conversation[0] as sys_msg'

    def test_recall_keeps_skills_block_verbatim_when_global_on(self):
        """CONTRACT (todo.md:229 follow-up): on recall the system prompt is kept
        byte-for-byte verbatim — NO skill refresh, even when the global toggle is ON.

        The per-call load_skill arg is ignored AND no registry lookup happens at all:
        the LLM prefix cache must survive a recall as a cheap cache-hit. Skill updates
        are picked up only on a rebuild (new instance / external load). This replaces
        the old Fix A contract that asserted recall refreshed the Active Skills block.
        """
        # System prompt that already contains an Active Skills block with STALE content.
        original_content = ('You are worker1.\n## Active Skills\n### Skill 1\nSTALE SELF-AUG')
        existing_sys = Message(role=SYSTEM, content=original_content)
        inst = _make_mock_instance(conversation=[existing_sys])
        engine, mock_pool = _make_engine(inst, is_reuse=True, global_mode='AUTO')

        # Skill manager present with DIFFERENT (fresh) content — recall must NOT touch it.
        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill = MagicMock(return_value=[])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='NEW SELF-AUG')

        _run(engine, load_skill='NONE')  # per-call arg is ignored on recall

        # No skill lookup of any kind on recall — not even the self-augmentation refresh.
        mock_pool.skill_manager.resolve_load_skill.assert_not_called()
        mock_pool.skill_manager.load_full_instructions.assert_not_called()
        engine._system_prompt_builder.assert_not_called()
        # conversation[0] is byte-for-byte UNCHANGED (prefix cache preserved) and is the
        # SAME object — any mutation (even whitespace) fails this test.
        assert inst.conversation[0].content == original_content
        assert inst.conversation[0] is existing_sys

    def test_recall_noop_when_global_off(self):
        """NEW CONTRACT (Fix A): when the global toggle is OFF, recall leaves content
        byte-for-byte unchanged (no refresh) and never touches the skill manager.
        The per-call load_skill arg is still ignored either way."""
        existing_sys = Message(role=SYSTEM, content='ORIGINAL SYSTEM PROMPT')
        inst = _make_mock_instance(conversation=[existing_sys])
        engine, mock_pool = _make_engine(inst, is_reuse=True, global_mode='NONE')

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill = MagicMock(return_value=['some-skill'])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUG')

        _run(engine, load_skill='AUTO')  # per-call AUTO is ignored; global OFF wins

        # Global OFF → no refresh at all: neither resolve nor self-aug lookup.
        mock_pool.skill_manager.resolve_load_skill.assert_not_called()
        mock_pool.skill_manager.load_full_instructions.assert_not_called()
        engine._system_prompt_builder.assert_not_called()
        # System content unchanged byte-for-byte (KV cache preserved).
        assert inst.conversation[0].content == 'ORIGINAL SYSTEM PROMPT'

    def test_recall_empty_conversation_falls_back_to_build(self):
        """Defensive: recall where conversation is EMPTY must fall back to the build
        path (build_system_message called) rather than crash."""
        inst = _make_mock_instance(conversation=[])
        engine, mock_pool = _make_engine(inst, is_reuse=True, session_was_loaded=False)

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill = MagicMock(return_value=[])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUG')

        _run(engine, load_skill='NONE')

        # Empty conversation → not a recall → build path taken.
        engine._system_prompt_builder.assert_called_once()


# ──────────────────────────────────────────────
# 1b. Recall defensive fallbacks (non-system first message) + external-load edge
# ──────────────────────────────────────────────


class TestRecallFallbacks:

    def test_recall_non_system_first_message_falls_back_to_build(self):
        """Defensive: recall where conversation[0] is NOT a SYSTEM message must fall
        back to the build path rather than crash."""
        first_msg = Message(role=USER, content='some user message')
        inst = _make_mock_instance(conversation=[first_msg])
        engine, mock_pool = _make_engine(inst, is_reuse=True, session_was_loaded=False)

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill = MagicMock(return_value=[])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUG')

        _run(engine, load_skill='NONE')

        # conversation[0] is not SYSTEM → not a recall → build path taken.
        engine._system_prompt_builder.assert_called_once()

    def test_external_load_with_existing_idle_instance_not_treated_as_recall(self):
        """FIX 1: when an idle instance exists AND a log_file restore happened,
        find_or_create_instance returns is_reuse=True AND session_was_loaded=True.
        That is a RESTORED session, NOT a recall — it must build a fresh system
        message and inject Self-Augmentation (global ON)."""
        # Restored session: existing instance with a populated conversation.
        existing_sys = Message(role=SYSTEM, content='RESTORED SYSTEM PROMPT')
        inst = _make_mock_instance(conversation=[existing_sys])
        engine, mock_pool = _make_engine(inst, is_reuse=True, session_was_loaded=True, global_mode='AUTO')

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill = MagicMock(return_value=[])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUGMENTATION-TEXT')

        _run(engine, load_skill='NONE')

        # NOT a recall → fresh system message built...
        engine._system_prompt_builder.assert_called_once()
        # ...and Self-Augmentation injected (global ON), despite per-call NONE.
        assert 'self-augmentation' in [c.args[0] for c in mock_pool.skill_manager.load_full_instructions.call_args_list]


# ──────────────────────────────────────────────
# 2. New instance with AUTO still injects Self-Augmentation + matched skills
# ──────────────────────────────────────────────


class TestNewInstanceAutoInjectsSkills:

    def test_new_instance_auto_injects_self_augmentation(self):
        """New instance (empty conversation) with load_skill='AUTO' injects skills."""
        inst = _make_mock_instance(conversation=[])
        engine, mock_pool = _make_engine(inst, is_reuse=False)

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill_pairs = MagicMock(return_value=[('matched-skill', 'MATCHED-BODY')])
        # load_full_instructions returns the Self-Augmentation instructions.
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUGMENTATION-TEXT')

        _run(engine, load_skill='AUTO')

        # Skills were resolved (as name/body pairs) and self-augmentation looked up.
        mock_pool.skill_manager.resolve_load_skill_pairs.assert_called_once()
        assert 'self-augmentation' in [c.args[0] for c in mock_pool.skill_manager.load_full_instructions.call_args_list]
        # A fresh system message was built (new-instance path).
        engine._system_prompt_builder.assert_called_once()


# ──────────────────────────────────────────────
# 3. New instance with per-call NONE: matched suppressed, Self-Aug kept (global ON)
# ──────────────────────────────────────────────


class TestNewInstancePerCallNone:

    def test_per_call_none_still_injects_self_augmentation_when_global_on(self):
        """CORRECTED RULE: new instance + per-call load_skill='NONE' with the GLOBAL
        'Enable skills' toggle ON must STILL inject Self-Augmentation; only matched/
        auto skills are suppressed (resolve_load_skill NOT called)."""
        inst = _make_mock_instance(conversation=[])
        engine, mock_pool = _make_engine(inst, is_reuse=False, global_mode='AUTO')

        mock_pool.skill_manager = MagicMock()
        # If resolve were (wrongly) called it would return a matched skill — assert it isn't.
        mock_pool.skill_manager.resolve_load_skill = MagicMock(return_value=['should-not-run'])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUGMENTATION-TEXT')

        _run(engine, load_skill='NONE')

        # Per-call NONE suppresses matched-skill resolution...
        mock_pool.skill_manager.resolve_load_skill.assert_not_called()
        # ...but Self-Augmentation is still looked up (global toggle ON).
        assert 'self-augmentation' in [c.args[0] for c in mock_pool.skill_manager.load_full_instructions.call_args_list]
        engine._system_prompt_builder.assert_called_once()

    def test_global_off_injects_nothing_even_if_per_call_auto(self):
        """CORRECTED RULE: when the GLOBAL 'Enable skills' toggle is OFF (mode NONE),
        NOTHING is injected — even if the per-call load_skill arg is AUTO."""
        inst = _make_mock_instance(conversation=[])
        engine, mock_pool = _make_engine(inst, is_reuse=False, global_mode='NONE')

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill = MagicMock(return_value=['should-not-run'])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUGMENTATION-TEXT')

        _run(engine, load_skill='AUTO')

        # Global OFF gates the whole skill block — neither resolve nor self-aug lookup.
        mock_pool.skill_manager.resolve_load_skill.assert_not_called()
        mock_pool.skill_manager.load_full_instructions.assert_not_called()
        engine._system_prompt_builder.assert_called_once()


# ──────────────────────────────────────────────
# 4. External load still injects Self-Augmentation
# ──────────────────────────────────────────────


class TestExternalLoadInjectsSelfAugmentation:

    def test_external_load_injects_self_augmentation(self):
        """session_was_loaded=True (fresh instance restored from log) builds fresh
        system message and injects skills (Self-Augmentation included)."""
        # External load produces a FRESH instance with empty conversation.
        inst = _make_mock_instance(conversation=[])
        engine, mock_pool = _make_engine(inst, is_reuse=False, session_was_loaded=True)

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill = MagicMock(return_value=[])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUGMENTATION-TEXT')

        _run(engine, load_skill='AUTO')

        # Fresh system message built + self-augmentation looked up and injected.
        engine._system_prompt_builder.assert_called_once()
        assert 'self-augmentation' in [c.args[0] for c in mock_pool.skill_manager.load_full_instructions.call_args_list]


# ──────────────────────────────────────────────
# 5. NEW CONTRACT (todo.md:229 follow-up) — recall keeps conversation[0] verbatim;
#    skill refresh happens ONLY on rebuild (new instance / external load)
# ──────────────────────────────────────────────


class TestRecallKeepsSkillsVerbatim:

    def test_recall_does_not_pick_up_edited_skill(self):
        """REGRESSION (todo.md:229 follow-up): a skill edited since instance creation is
        NOT picked up on a plain idle recall — the system prompt is kept byte-for-byte
        verbatim. The registry may return different content; recall must not touch it.
        Skill updates are deferred to a rebuild (new instance / external load)."""
        original_content = ('You are worker1.\n\n## AVAILABLE AGENTS\n- coder\n\n'
                            '## Active Skills\n\n### Skill 1\nOLD SELF-AUG CONTENT')
        existing_sys = Message(role=SYSTEM, content=original_content)
        inst = _make_mock_instance(conversation=[existing_sys])
        engine, mock_pool = _make_engine(inst, is_reuse=True, global_mode='AUTO')

        # Registry returns EDITED content — recall must ignore it entirely.
        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager._ensure_discovered = MagicMock()
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='NEW SELF-AUG CONTENT (edited)')

        _run(engine, load_skill='AUTO')

        # Recall performs NO skill lookup — the edited body is never fetched. (The
        # one-off _ensure_discovered at core.py:2770 is the Skill Advisor gate and runs
        # for every delegation regardless of recall; it does NOT fetch/rewrite content.)
        mock_pool.skill_manager.load_full_instructions.assert_not_called()
        engine._system_prompt_builder.assert_not_called()
        # The edited skill is NOT picked up — prompt unchanged byte-for-byte.
        assert inst.conversation[0].content == original_content
        assert 'NEW SELF-AUG CONTENT (edited)' not in inst.conversation[0].content
        assert inst.conversation[0] is existing_sys

    def test_recall_keeps_prompt_verbatim_when_registry_changed(self):
        """CORE PIN for the new contract: recall of an idle instance leaves
        conversation[0].content byte-for-byte identical even when the skill registry has
        changed (mock load_full_instructions to return DIFFERENT content). This is a real
        pin — it FAILS if the old _refresh_active_skills_block call were re-added, because
        that call would rewrite the block with the new content."""
        original_content = ('You are worker1.\n\n## AVAILABLE AGENTS\n- coder\n\n'
                            '## Active Skills\n\n### Skill testing-best-practices\nOLD-MATCHED-BODY\n\n'
                            '### Skill self-augmentation\nOLD-SELF-AUG-BODY')
        existing_sys = Message(role=SYSTEM, content=original_content)
        inst = _make_mock_instance(conversation=[existing_sys])
        engine, mock_pool = _make_engine(inst, is_reuse=True, global_mode='AUTO')

        # Registry now returns DIFFERENT bodies for both skills (registry changed).
        mock_pool.skill_manager._ensure_discovered = MagicMock()
        mock_pool.skill_manager.load_full_instructions = MagicMock(side_effect=lambda name, count_load=True: {
            'testing-best-practices': 'NEW-MATCHED-BODY',
            'self-augmentation': 'NEW-SELF-AUG-BODY',
        }.get(name),
                                                                  )

        _run(engine, load_skill='AUTO')

        # Recall never fetches skill bodies and never rebuilds the system message.
        # (The one-off _ensure_discovered at core.py:2770 is the Skill Advisor gate and
        # runs for every delegation regardless of recall; it does NOT fetch/rewrite.)
        mock_pool.skill_manager.load_full_instructions.assert_not_called()
        engine._system_prompt_builder.assert_not_called()
        # EXACT equality — any mutation (even whitespace) fails this test.
        assert inst.conversation[0].content == original_content
        assert 'NEW-MATCHED-BODY' not in inst.conversation[0].content
        assert 'NEW-SELF-AUG-BODY' not in inst.conversation[0].content
        # Same object, untouched.
        assert inst.conversation[0] is existing_sys


class TestRebuildPathStillRefreshesSkills:

    def test_new_instance_builds_fresh_system_message_with_current_skills(self):
        """Guard against breaking the rebuild path while removing the recall refresh: a
        NEW instance (empty conversation) still builds a fresh system message and injects
        current skills (Self-Augmentation + matched)."""
        inst = _make_mock_instance(conversation=[])
        engine, mock_pool = _make_engine(inst, is_reuse=False, global_mode='AUTO')

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill_pairs = MagicMock(return_value=[('matched-skill', 'MATCHED-BODY')])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUGMENTATION-TEXT')

        _run(engine, load_skill='AUTO')

        # Rebuild path: fresh system message built + skills resolved and self-aug looked up.
        engine._system_prompt_builder.assert_called_once()
        mock_pool.skill_manager.resolve_load_skill_pairs.assert_called_once()
        assert 'self-augmentation' in [c.args[0] for c in mock_pool.skill_manager.load_full_instructions.call_args_list]

    def test_external_load_builds_fresh_system_message_with_current_skills(self):
        """Guard: an external load (session_was_loaded=True, reload-from-file after
        termination) goes to the rebuild path — it builds a fresh system message and
        injects current skills, so updated skills ARE picked up there."""
        # External load produces a FRESH instance with empty conversation.
        inst = _make_mock_instance(conversation=[])
        engine, mock_pool = _make_engine(inst, is_reuse=False, session_was_loaded=True, global_mode='AUTO')

        mock_pool.skill_manager = MagicMock()
        mock_pool.skill_manager.resolve_load_skill_pairs = MagicMock(return_value=[('matched-skill', 'MATCHED-BODY')])
        mock_pool.skill_manager.load_full_instructions = MagicMock(return_value='SELF-AUGMENTATION-TEXT')

        _run(engine, load_skill='AUTO')

        # Rebuild path taken: fresh system message built + self-augmentation injected.
        engine._system_prompt_builder.assert_called_once()
        assert 'self-augmentation' in [c.args[0] for c in mock_pool.skill_manager.load_full_instructions.call_args_list]


# ──────────────────────────────────────────────
# 6. BUG_0009 — skills block with internal ## headings refreshes cleanly
# ──────────────────────────────────────────────


class TestSkillsBlockInternalHeadings:
    """Regression for BUG_0009: skill content contains its own level-2 (##)
    markdown headings (e.g. "## WHEN TO ACT", "## TOOL REFERENCE"). The
    idempotency guard in _inject_skills_to_system_message must detect heading
    variants so a malformed or user-edited '## Active Skills' heading can't
    bypass it and cause duplicate injection."""

    @pytest.mark.skill_cache_enable_gate
    def test_inject_guard_tolerates_heading_variants(self):
        """BUG_0009 refinement: the idempotency guard must detect heading variants
        (case, whitespace, trailing text) so they can't bypass it and cause
        duplicate injection."""
        from agent_cascade.engine.helpers import _inject_skills_to_system_message

        pool = MagicMock()
        skill_text = '## Goal\nSome skill instructions.'

        # Variant headings that the old substring check caught — the new regex
        # must also catch all of them (guard returns False, no injection).
        variant_headings = [
            '## Active Skills',  # canonical
            '##  Active   Skills',  # extra whitespace
            '## active skills',  # lowercase
            '## ACTIVE SKILLS',  # uppercase
            '## Active Skills: note',  # trailing text on same line
        ]
        for heading in variant_headings:
            sys_msg = Message(
                role=SYSTEM,
                content=f"You are worker1.\n\n{heading}\n### Skill 1\nold skill body",
            )
            injected = _inject_skills_to_system_message(pool, sys_msg, [skill_text])
            assert injected is False, f"Guard failed to detect heading variant: {heading!r}"
            # Content must be untouched — no duplicate injection.
            assert 'Some skill instructions.' not in sys_msg.content

        # Control: no heading at all → injection proceeds.
        sys_msg = Message(role=SYSTEM, content='You are worker1.\n\n## AVAILABLE AGENTS\n- coder')
        injected = _inject_skills_to_system_message(pool, sys_msg, [skill_text])
        assert injected is True
        assert '## Active Skills' in sys_msg.content
