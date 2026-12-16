"""Regression tests: 50%/90% turn-limit warnings are SEPARATE USER-role messages.

Background: the main loop in ``ExecutionEngine.run()`` emits three turn-limit
warnings — "Halfway" (50%), "Turn limit approaching" (90%) and "Final turn".
Historically the first two were stitched INLINE into the last message's content
via ``_append_system_notification()``, while only the final-turn warning was a
proper, distinct USER-role message. This change makes the 50%/90% warnings use
the SAME pattern as the final-turn warning:

    warn_user = self._make_user_message(warn_msg)
    self._append_and_log(instance, warn_user)   # -> instance.conversation + JSONL log
    llm_messages.append(warn_user)              # -> what actually goes to the LLM

These tests drive the REAL ``ExecutionEngine.run()`` generator with a scripted
fake LLM (same harness family as test_auto_continue_turn_budget.py) and assert:

1. The warning is present in the LLM messages (``llm.calls``) at the right turn.
2. The warning message has role == USER.
3. It appears as a SEPARATE message (a distinct Message whose OWN content holds
   the warning text — not stitched into a previous message's content).
4. No duplication: across the whole run each warning text appears exactly once
   in ``instance.conversation``.

A second group (``TestTurnLimitWarningAutoSkillReflection``) pins the stale-threshold
regression: when the in-loop auto-skill reflection trigger fires, the 50%/90% budget
warnings must be SUPPRESSED for the fresh reflection turns (see the section comment
near the bottom of this file for the exact mechanics and why).

Driving multiple turns: a clean assistant response with no tool call makes the
engine treat the agent as "complete" and break after 1 LLM call. To keep the loop
running for max_turns iterations, the fake LLM emits an assistant message carrying
a tool call. Because ``get_template()`` returns None in the fake pool, the real
tool-execution path takes its self-contained "auto-deny" branch (appends a
FUNCTION result, sets used_any_tool=True) — so every iteration is exactly one
real turn and no actual tool runs.

Threshold math (from core.py):
    turns_50pct = max(3, int(max_turns * 0.5))
    turns_90pct = max(2, int(max_turns * 0.1))

Run: pytest tests/test_turn_limit_warning_user_messages.py -v
"""

import asyncio
import threading
import time
from types import SimpleNamespace
from typing import List
from unittest.mock import MagicMock, patch

import pytest
from agent_cascade.agent_instance import AgentInstance, AgentState
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.llm.schema import ASSISTANT, USER, Message
from agent_cascade.settings import AUTO_SKILL_EXTRA_TURNS
from agent_cascade.ws_handlers import WsEnvelope, WsMessageHandler


class _FakeSkillManager:
    """Minimal stand-in for ``pool.skill_manager`` that makes the in-loop auto-skill
    trigger fire. Only ``auto_skill_qualifies`` is exercised by the gate chain; it returns
    a non-empty prompt so ``_try_auto_skill_extension`` reports a successful trigger."""

    def auto_skill_qualifies(self, instance, current_turn, loaded_skill_names=None, min_turns=None):
        # min_turns accepted to mirror the real SkillManager.auto_skill_qualifies signature
        # (core.py now passes the live pool.settings value); the fake ignores it.
        return '[AUTO-SKILL] Reflect on your completed task and propose any reusable skill.'

    def _cache_enabled(self):
        # core.py _consume_turn calls sm._cache_enabled(); the real method (skills/manager.py)
        # falls back to the compiled default (skill cache OFF) when no pool/config exists, so
        # the pool-less fake mirrors that by returning False.
        return False


# ── Harness (mirrors test_auto_continue_turn_budget.py) ──────────────────────


def _make_instance(max_turns: int) -> AgentInstance:
    """Minimal real AgentInstance with a pre-seeded conversation (so _setup_turn works)."""
    now = time.monotonic()
    inst = AgentInstance(
        instance_name='WarnAgent',
        agent_class='coder',
        conversation=[Message(role=USER, content='do the task')],
        created_at=now,
        last_activity=now,
        latest_marker_index=-1,
    )
    inst.max_turns = max_turns
    return inst


def _tool_call_msg(i: int) -> Message:
    """Assistant message with a tool call (unique name per turn).

    Each turn uses a distinct tool name so the conversation never contains two
    identical assistant calls (avoids tripping loop detection / confusing the
    "distinct message" assertions). The fake template's function_map includes every
    such name, so the real ``_execute_detected_tools`` dispatches through our stub
    dispatcher and appends a FUNCTION result — used_any_tool=True keeps the loop
    alive for one more turn. This is what lets us drive max_turns iterations of the
    real run().
    """
    return Message(role=ASSISTANT, content='', function_call={'name': f"noop_{i}", 'arguments': '{}'})


class _FakeLogger:

    def __init__(self):
        self.log_path = None
        self.data = {'history': []}

    def log_message(self, msg):
        self.data['history'].append(msg)


class _FakeCompressionHandler:
    """No-op stand-in for CompressionHandler (rollback/compress commands never fire)."""

    def handle_rollback_command(self, instance, messages, llm_messages, response=None):
        return False

    def handle_compress_command(self, instance, messages, llm_messages, response=None):
        return False

    def _assemble_tool_result(self, *args, **kwargs):
        """Return the tool result unchanged (no spillover/truncation in tests)."""
        # args: (instance, tool_result, ...) — tool_result is the 2nd positional arg.
        return args[1] if len(args) > 1 else kwargs.get('tool_result', '')

    def _legacy_drain_tool_result(self, instance, tool_result):
        return tool_result


class _FakeToolDispatcher:
    """Stub dispatcher: returns a trivial result so no real tool ever executes."""

    def execute_tool(self, instance, tool_name, tool_args, llm_messages, function_id=None):
        return f"[stub] {tool_name} executed"


class _FakeTemplate:
    """Minimal template exposing a function_map that includes the 'noop' tool.

    Because 'noop' IS in function_map, the real ``_execute_detected_tools`` does NOT
    take the auto-deny branch; it dispatches through our stub dispatcher and appends
    a FUNCTION result — keeping used_any_tool=True so the loop runs one more turn.
    """

    def __init__(self, tool_names):
        self.name = 'coder'
        self.agent_type = 'coder'
        # Include every per-turn tool name so the real execution path treats each as
        # a valid (non-auto-denied) tool and dispatches through our stub dispatcher.
        self.function_map = {n: (lambda **kw: f"[stub] {n} executed") for n in tool_names}
        self.llm = type('LLM', (), {'generate_cfg': {}})()


class _FakePool:
    """Minimal fake AgentPool exposing only what ExecutionEngine.run() touches."""

    def __init__(self, max_turns: int):
        # Pre-build the template with every per-turn tool name (noop_0..noop_{max-1}).
        self._template = _FakeTemplate([f"noop_{i}" for i in range(max_turns)])
        self.settings = type(
            'Settings',
            (),
            {
                'auto_continue': True,
                'tail_sync_check_enabled': False,  # keep tail-sync off the filesystem path
                'compression_force_threshold': 96.0,
                'compression_warning_threshold': 90.0,
                'compression_context_reserve_tokens': 2048,
                'auto_rollback_on_loop':
                    False,  # disable loop-detection rollback (repetitive scripted output would trip it)
                'max_auto_rollbacks': 5,
                'cache_threshold_chars': 100000,  # tool-output cache threshold (large → never spillover)
            })()
        self.stopped = False
        self._run_generation = 0
        self._config_version = 0
        self._compression_halted = set()
        self._halted_instances = set()
        self.telemetry = None
        self.api_router = None
        self.llm_cfg = {}
        self.instances: dict = {}

    def get_template(self, agent_class):
        # A template whose function_map includes every per-turn tool name, so the real
        # tool-execution path dispatches through our stub dispatcher (used_any_tool=True
        # → loop continues one more turn).
        return self._template

    def get_instance(self, inst_name):
        return self.instances.get(inst_name)

    def get_conversation(self, inst_name):
        inst = self.instances.get(inst_name)
        return list(inst.conversation) if inst else []

    def get_logger(self, inst_name, agent_class):
        return _FakeLogger()

    def is_instance_terminated(self, inst_name):
        return False

    def has_pending(self, inst_name):
        return False

    def has_messages(self, inst_name):
        return False

    def drain_queue(self, inst_name):
        return []

    def enqueue_message(self, inst_name, text):
        pass

    def _mark_activity(self, inst_name):
        pass

    def is_paused(self):
        return False  # never paused in the fake — tool auto-deny path proceeds immediately

    def wait_if_paused(self, timeout=1.0):
        return None

    def slice_history_for_llm(self, conv):
        return list(conv)


class _ScriptedLLM:
    """Stands in for ``_call_llm_with_injection``: yields one scripted message per call.

    Records the llm_messages it received on every call (used to assert that a
    warning is present as a distinct USER message at the right turn).
    """

    def __init__(self, script: List[Message]):
        self._script = list(script)
        self.calls: List[List[Message]] = []  # llm_messages snapshot per LLM call

    def __call__(self, instance, llm_messages):
        """Signature matches ``_call_llm_with_injection(instance, llm_messages)``."""
        self.calls.append(list(llm_messages))
        if self._script:
            yield self._script.pop(0)
        else:
            raise AssertionError('LLM called more times than scripted')


def _build_engine(pool: _FakePool, instance: AgentInstance, llm: _ScriptedLLM) -> ExecutionEngine:
    """Real run() loop; only the LLM call is faked."""
    pool.instances[instance.instance_name] = instance
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.pool = pool
    engine._my_generation = 0
    engine.compression_handler = _FakeCompressionHandler()
    engine.tool_dispatcher = _FakeToolDispatcher()
    engine._call_llm_with_injection = llm
    return engine


def _run(max_turns: int):
    """Drive the real run() loop for max_turns turns; returns (llm, instance)."""
    pool = _FakePool(max_turns)
    # One unique tool-call response per turn keeps the loop alive for exactly max_turns calls.
    llm = _ScriptedLLM([_tool_call_msg(i) for i in range(max_turns)])
    instance = _make_instance(max_turns)
    engine = _build_engine(pool, instance, llm)
    list(engine.run(instance))  # exhaust the generator
    return llm, instance


# ── Assertion helpers ────────────────────────────────────────────────────────


def _find_warning_in_call(call_msgs: List[Message], text_fragment: str):
    """Return the distinct Message in a single LLM call whose OWN content holds the fragment.

    Returns None if no such standalone message exists (i.e. it was stitched into
    another message's content, or absent). A "standalone" match means a message
    whose content starts with the warning prefix — not merely contains the
    fragment as a substring of some other (larger) message.
    """
    for m in call_msgs:
        if not isinstance(m, Message):
            continue
        content = m.content
        if not isinstance(content, str):
            continue
        if text_fragment in content and content.strip().startswith('[SYSTEM WARNING:'):
            return m
    return None


def _count_in_conversation(instance: AgentInstance, text_fragment: str) -> int:
    """Count how many conversation messages contain the fragment in their own content."""
    count = 0
    for msg in instance.conversation:
        msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '')
        content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
        if isinstance(content, str) and text_fragment in content:
            count += 1
    return count


def _msg_role(m) -> str:
    return m.get('role') if isinstance(m, dict) else getattr(m, 'role', '')


# ── Tests ────────────────────────────────────────────────────────────────────


class TestTurnLimitWarningUserMessages:
    """50%/90% warnings are distinct USER-role messages, not inline-stitched."""

    def test_50pct_warning_is_separate_user_message(self):
        """max_turns=6 → turns_50pct=max(3,int(3))=3. The "Halfway" warning fires when
        turns_available==3 (4th LLM call) and must be a distinct USER-role message that is
        also a clean standalone message (not stitched onto a prior message's content)."""
        max_turns = 6
        llm, instance = _run(max_turns)

        # Computed from the threshold math: turns_available==turns_50pct → LLM call index max_turns - turns_50pct.
        turns_50pct = max(3, int(max_turns * 0.5))
        halfway_call = llm.calls[max_turns - turns_50pct]
        warn = _find_warning_in_call(halfway_call, 'Halfway through your turn budget')
        assert warn is not None, ("50% 'Halfway' warning not found as a standalone message in the LLM call "
                                  f"where turns_available=={turns_50pct}")
        # It must be a USER-role message.
        assert _msg_role(warn) == USER, f"50% warning role is {_msg_role(warn)!r}, expected USER"
        # Standalone message contains ONLY the warning text (not stitched onto a prior msg).
        content = warn.content if isinstance(warn, Message) else warn.get('content', '')
        assert content.strip().startswith('[SYSTEM WARNING: Halfway'), (
            f"50% warning is not a clean standalone message; content={content[:80]!r}")

    def test_90pct_warning_is_separate_user_message(self):
        """max_turns=6 → turns_90pct=max(2,int(0.6))=2. The 90% warning fires when
        turns_available==2 (5th LLM call) and must be a distinct USER-role message."""
        max_turns = 6
        llm, instance = _run(max_turns)

        # Computed from the threshold math: turns_available==turns_90pct → LLM call index max_turns - turns_90pct.
        turns_90pct = max(2, int(max_turns * 0.1))
        ninety_call = llm.calls[max_turns - turns_90pct]
        warn = _find_warning_in_call(ninety_call, 'Turn limit approaching')
        assert warn is not None, ("90% 'Turn limit approaching' warning not found as a standalone message in the "
                                  f"LLM call where turns_available=={turns_90pct}")
        assert _msg_role(warn) == USER, f"90% warning role is {_msg_role(warn)!r}, expected USER"

    def test_no_duplication_in_conversation(self):
        """Across the whole run each warning text appears EXACTLY once in instance.conversation."""
        max_turns = 6
        llm, instance = _run(max_turns)

        halfway_count = _count_in_conversation(instance, 'Halfway through your turn budget')
        ninety_count = _count_in_conversation(instance, 'Turn limit approaching')
        final_count = _count_in_conversation(instance, 'Final turn.')

        assert halfway_count == 1, f"50% warning appears {halfway_count}x in conversation (expected 1)"
        assert ninety_count == 1, f"90% warning appears {ninety_count}x in conversation (expected 1)"
        assert final_count == 1, f"final-turn warning appears {final_count}x in conversation (expected 1)"

    def test_max_turns_4_both_warnings_fire_once(self):
        """max_turns=4 → turns_50pct=max(3,int(2))=3, turns_90pct=max(2,int(0.4))=2.

        Exercises a smaller budget where both thresholds are reachable and distinct
        from the final turn (turns_available==1). Both warnings must fire exactly once.
        """
        max_turns = 4
        llm, instance = _run(max_turns)

        # Computed from the threshold math: turns_available==turn → LLM call index max_turns - turn.
        turns_50pct = max(3, int(max_turns * 0.5))
        turns_90pct = max(2, int(max_turns * 0.1))
        assert _find_warning_in_call(llm.calls[max_turns - turns_50pct], 'Halfway through your turn budget') is not None, \
            f"50% warning missing on the turns_available=={turns_50pct} call"
        assert _find_warning_in_call(llm.calls[max_turns - turns_90pct], 'Turn limit approaching') is not None, \
            f"90% warning missing on the turns_available=={turns_90pct} call"

        assert _count_in_conversation(instance, 'Halfway through your turn budget') == 1
        assert _count_in_conversation(instance, 'Turn limit approaching') == 1

    def test_warning_texts_unchanged(self):
        """The exact warning text (incl. [SYSTEM WARNING: ...] prefixes) is preserved."""
        max_turns = 6
        llm, instance = _run(max_turns)

        # Gather all standalone USER messages across the whole conversation.
        user_msgs = []
        for msg in instance.conversation:
            role = _msg_role(msg)
            content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
            if role == USER and isinstance(content, str):
                user_msgs.append(content)

        expected_halfway = ('[SYSTEM WARNING: Halfway through your turn budget. '
                            f"You have 3 turn(s) remaining out of {max_turns} total. "
                            'Assess your progress and plan remaining steps.]')
        expected_ninety = ('[SYSTEM WARNING: Turn limit approaching. '
                           f"You have 2 turn(s) remaining out of {max_turns} total. "
                           'Plan your remaining steps carefully.]')
        assert expected_halfway in user_msgs, 'exact 50% warning text not preserved'
        assert expected_ninety in user_msgs, 'exact 90% warning text not preserved'

    def test_warning_present_in_conversation_and_llm_messages(self):
        """REGRESSION: pin the observable guarantees of the USER-message pattern.

        After a run where the 50% warning fired, assert that the SAME warning message
        object is (a) present EXACTLY once in ``instance.conversation`` and (b) present
        as a distinct USER message in the LLM messages of the call it was injected into
        (``llm.calls[...]``). Object identity between the two proves the LLM actually
        saw the very message that lives in conversation — i.e. "the LLM sees it" is not
        an accidental content match but the same Message instance.

        NOTE on the local ``messages`` working set: it is NOT directly observable from
        this harness (``run()`` keeps it as a local var and it is consumed internally by
        loop detection / compression). We therefore pin only the two guarantees that ARE
        observable — conversation (exactly once) and llm_messages (present at the right
        turn). The known consequence that ``messages`` will NOT include these warnings for
        the rest of the run (because ``_setup_turn()`` runs once per run, not per
        iteration) is documented in core.py above the warning block; it is bounded (<=2
        messages) and does not affect the LLM context.
        """
        max_turns = 6
        llm, instance = _run(max_turns)

        # (a) Present exactly once in conversation.
        conv_warning = None
        for msg in instance.conversation:
            role = _msg_role(msg)
            content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
            if role == USER and isinstance(content, str) and 'Halfway through your turn budget' in content:
                assert conv_warning is None, '50% warning appears more than once in conversation'
                conv_warning = msg
        assert conv_warning is not None, '50% warning missing from instance.conversation'

        # (b) Present as a distinct USER message in the LLM call where it fired.
        # Computed from the threshold math: turns_available==turns_50pct → LLM call index max_turns - turns_50pct.
        turns_50pct = max(3, int(max_turns * 0.5))
        halfway_call = llm.calls[max_turns - turns_50pct]
        llm_warning = _find_warning_in_call(halfway_call, 'Halfway through your turn budget')
        assert llm_warning is not None, '50% warning missing from the LLM messages at its injection turn'
        assert _msg_role(llm_warning) == USER

        # Object identity: the message the LLM saw IS the one stored in conversation.
        assert llm_warning is conv_warning, (
            'the 50% warning message seen by the LLM is not the same object as the one '
            'stored in instance.conversation')


# ── Regression: stale-threshold bug during auto-skill reflection ─────────────
#
# When the in-loop auto-skill reflection trigger fires (Phase 5), run() mutates the
# running budget: max_turns becomes _current_turn + AUTO_SKILL_EXTRA_TURNS while
# turns_available is reset to exactly AUTO_SKILL_EXTRA_TURNS. The 50%/90% thresholds
# were computed ONCE at loop start from the ORIGINAL max_turns, so a STALE threshold
# (e.g. turns_90pct=8 for max_turns=80) can be crossed during the reflection and fire a
# misleading warning such as "You have 8 turn(s) remaining out of 105 total." — only ~8%
# of the extended budget, yet labelled "approaching". These warnings are about the
# ORIGINAL task budget (already exhausted at trigger time), so the stale-threshold firing
# must be SUPPRESSED for the reflection turns.
#
# Important: the ORIGINAL task phase legitimately fires its own 50%/90% warnings with the
# ORIGINAL budget ("out of 80 total") BEFORE the trigger — that is correct and MUST still
# happen. The bug is ONLY the extended-budget ("out of 105 total") firing during the
# reflection, so the assertions key on that phrasing, not on the mere absence of any
# warning text.
#
# Two harness facts that shaped the assertions (verified by tracing a real run()):
#   * The original task phase runs all max_turns tool-call turns (it never completes
#     early), so its legitimate 50%/90% warnings fire before the trigger; the reflection
#     then consumes exactly AUTO_SKILL_EXTRA_TURNS LLM calls and ends on a tool result.
#   * run() restores instance.max_turns to its pre-trigger snapshot in a finally block,
#     so it must NOT be asserted on after the run; _auto_skill_proposed (set once at
#     trigger time) is the reliable "the reflection actually fired" signal.


def _run_with_auto_skill_reflection(max_turns: int):
    """Drive the real run() loop where auto-skill reflection triggers at natural
    completion, then runs AUTO_SKILL_EXTRA_TURNS fresh reflection turns.

    Setup to make ``_try_auto_skill_extension`` fire (all gates must pass):
      * pool.skill_manager present and its auto_skill_qualifies returns a prompt;
      * settings.auto_skill_enabled True; default_load_skill_mode != "NONE";
      * instance._current_turn > AUTO_SKILL_MIN_TURNS (satisfied because max_turns is
        large, so the triggering turn number = max_turns exceeds the min gate);
      * a genuine-completion assistant turn (text, no tool call) — reached only after
        _post_turn_checks reports completion.

    Script: max_turns-1 tool-call turns keep the loop alive; turn #max_turns is a text
    answer that completes the task and triggers the reflection; then AUTO_SKILL_EXTRA_TURNS
    fresh reflection turns, all tool calls (the reflection ends on a tool result with no
    final text answer — which is exactly how a real bounded reflection run terminates).
    Returns (llm, instance).
    """
    reflection_turns = AUTO_SKILL_EXTRA_TURNS
    # Cover every tool name used across BOTH phases (original + reflection) so the real
    # tool-execution path dispatches each through our stub dispatcher (used_any_tool=True,
    # a genuine FUNCTION result). If a reflection tool were missing from function_map it
    # would hit the auto-deny branch and _post_turn_checks would report completion on that
    # turn — re-firing the trigger logic instead of running a clean reflection.
    pool = _FakePool(max_turns)
    pool._template.function_map.update(
        {f"noop_{1000 + i}": (lambda n=f"noop_{1000 + i}", **kw: f"[stub] {n} executed")
         for i in range(reflection_turns)})
    # Enable the auto-skill gate chain.
    pool.settings.auto_skill_enabled = True
    pool.settings.default_load_skill_mode = 'AUTO'  # != LOAD_SKILL_NONE ("NONE")
    pool.skill_manager = _FakeSkillManager()

    script: List[Message] = []
    # Phase A: original task turns — tool calls keep the loop alive.
    for i in range(max_turns - 1):
        script.append(_tool_call_msg(i))
    # Triggering turn: genuine completion (text, no tool call) → reflection fires here.
    script.append(Message(role=ASSISTANT, content='Task complete. Here is the result.'))
    # Phase B: fresh reflection turns — all tool calls. The reflection runs exactly
    # AUTO_SKILL_EXTRA_TURNS LLM calls and ends on a tool result with no final text answer
    # (a bounded phase that never reaches turns_available == 1).
    for i in range(reflection_turns):
        script.append(_tool_call_msg(1000 + i))

    llm = _ScriptedLLM(script)
    instance = _make_instance(max_turns)
    engine = _build_engine(pool, instance, llm)
    list(engine.run(instance))  # exhaust the generator
    return llm, instance


class TestTurnLimitWarningAutoSkillReflection:
    """50%/90% budget warnings must NOT fire during the auto-skill reflection extension."""

    @pytest.mark.parametrize('max_turns', [80, 50], ids=['budget_80', 'budget_50'])
    def test_no_stale_budget_warning_during_reflection(self, max_turns):
        """The original task phase runs all ``max_turns`` tool-call turns (it never completes
        early), so it legitimately fires the "Halfway" and "Turn limit approaching" warnings
        with the ORIGINAL budget — that is correct behavior, NOT the bug.

        The BUG: after the trigger, max_turns becomes ``max_turns + AUTO_SKILL_EXTRA_TURNS``
        (e.g. 80→105, 50→75) and turns_available resets to AUTO_SKILL_EXTRA_TURNS=25, counting
        down 25→1. The STALE turns_90pct (computed from the original budget: int(80*0.1)=8 /
        int(50*0.1)=5) is crossed on a reflection turn, which pre-fix fired a misleading
        "You have N turn(s) remaining out of {extended_total} total." warning right after the
        auto-skill prompt. Post-fix that stale-threshold firing is suppressed, so NO budget
        warning carries the EXTENDED budget.

        The assertion keys on the misleading extended-budget phrasing — not on the mere absence
        of any "Turn limit approaching" text (a legitimate original-budget one would be fine).
        Parametrized over two budgets to guard that the fix is not specific to a single size.
        """
        llm, instance = _run_with_auto_skill_reflection(max_turns)

        # Sanity: the reflection actually fired (one-shot flag set at trigger time). We do
        # NOT assert on instance.max_turns here — run() restores it to its pre-trigger
        # snapshot in a finally block, so it is not a reliable post-run signal.
        assert getattr(instance, '_auto_skill_proposed', False) is True, \
            'auto-skill reflection did not trigger — test harness misconfigured'

        extended_total = max_turns + AUTO_SKILL_EXTRA_TURNS

        # (a) NO budget warning anywhere in the conversation carries the EXTENDED budget.
        for msg in instance.conversation:
            if _msg_role(msg) != USER:
                continue
            content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
            if not isinstance(content, str):
                continue
            assert f'out of {extended_total} total' not in content, \
                (f"misleading extended-budget budget warning leaked into conversation "
                 f"(stale threshold fired during reflection): {content[:120]!r}")

        # (b) The original task phase's legitimate warnings are UNCHANGED: exactly one
        #     "Halfway" and one "Turn limit approaching", both with the ORIGINAL budget.
        assert _count_in_conversation(instance, 'Halfway through your turn budget') == 1, \
            f"original-phase 'Halfway' warning should fire exactly once (out of {max_turns} total)"
        assert _count_in_conversation(instance, 'Turn limit approaching') == 1, \
            f"original-phase 'Turn limit approaching' warning should fire exactly once (out of {max_turns} total)"

    def test_reflection_phase_llm_context_has_no_extended_budget_warning(self):
        """The reflection phase (the AUTO_SKILL_EXTRA_TURNS LLM calls AFTER the triggering
        completion turn) must contain NO budget warning carrying the EXTENDED budget in its
        LLM context. The legitimate original-budget warnings fired before the trigger persist
        in llm_messages, so we assert specifically against the extended-budget phrasing — not
        against any 'Turn limit approaching' text at all."""
        max_turns = 80
        llm, instance = _run_with_auto_skill_reflection(max_turns)

        # The triggering completion turn is LLM call index (max_turns - 1); the reflection
        # phase is every call strictly after it.
        trigger_idx = max_turns - 1
        assert len(llm.calls) == max_turns + AUTO_SKILL_EXTRA_TURNS, \
            f"expected {max_turns + AUTO_SKILL_EXTRA_TURNS} LLM calls (task+reflection), got {len(llm.calls)}"

        extended_total = max_turns + AUTO_SKILL_EXTRA_TURNS  # 105
        for call in llm.calls[trigger_idx + 1:]:
            for m in call:
                if not isinstance(m, Message):
                    continue
                content = m.content
                if not isinstance(content, str):
                    continue
                assert f'out of {extended_total} total' not in content, \
                    (f"misleading extended-budget budget warning present in the reflection "
                     f"phase LLM context: {content[:120]!r}")

    def test_normal_path_warnings_still_fire(self):
        """Guard against over-suppression: with auto-skill DISABLED (the default), the
        normal run path must still emit the 50%/90% warnings exactly once each. This is the
        same guarantee the existing tests cover, re-asserted here to prove the new flag does
        not leak into non-reflection runs."""
        max_turns = 6
        llm, instance = _run(max_turns)  # auto-skill disabled by default in this harness

        assert _count_in_conversation(instance, 'Halfway through your turn budget') == 1
        assert _count_in_conversation(instance, 'Turn limit approaching') == 1


# ── BUG_0140: single-turn run must not get last-turn messages after extension ──
def _run_single_turn_with_one_reflection_turn():
    """max_turns=1 run; reflection grants exactly 1 extra turn.

    Pre-fix, the extension rewrote ``max_turns`` to 2, so the reflection's last turn
    looked "multi-turn" to the ``max_turns != 1`` / ``max_turns > 1`` guards and the
    run got both a "Final turn" warning and a "Turn limit reached" notice despite
    only ever having 1 turn available. Post-fix both gates use the run-start
    ``turns_available`` snapshot and stay silent.
    """
    pool = _FakePool(1)
    pool._template.function_map['noop_1000'] = lambda **kw: '[stub] noop_1000 executed'
    pool.settings.auto_skill_enabled = True
    pool.settings.default_load_skill_mode = 'AUTO'  # != LOAD_SKILL_NONE
    pool.settings.auto_skill_min_turns = 0          # single-turn run may reflect
    pool.settings.auto_skill_extra_turns = 1        # fresh budget is exactly 1 turn
    pool.skill_manager = _FakeSkillManager()

    script = [
        Message(role=ASSISTANT, content='Task complete. Here is the result.'),
        _tool_call_msg(1000),  # one reflection turn, ends on a tool result
    ]
    llm = _ScriptedLLM(script)
    instance = _make_instance(1)
    engine = _build_engine(pool, instance, llm)
    list(engine.run(instance))
    return llm, instance


class TestSingleTurnRunSuppressesBudgetMessages:
    """BUG_0140: `turns_available` was 1 for the whole run → no last-turn noise."""

    def test_no_final_turn_warning_or_turn_limit_notice_after_extension(self):
        llm, instance = _run_single_turn_with_one_reflection_turn()

        # Sanity: the reflection actually fired, so max_turns WAS extended mid-run.
        assert getattr(instance, '_auto_skill_proposed', False) is True, \
            'auto-skill reflection did not trigger — test harness misconfigured'
        assert len(llm.calls) == 2, f'expected the task turn + 1 reflection turn, got {len(llm.calls)}'

        assert _count_in_conversation(instance, '[SYSTEM WARNING: Final turn') == 0, \
            'single-turn run must not receive the final-turn warning after a mid-run extension'
        assert _count_in_conversation(instance, 'Turn limit reached') == 0, \
            'single-turn run must not receive the turn-limit notice after a mid-run extension'

    def test_multi_turn_control_still_gets_turn_limit_notice(self):
        """Control: an ordinary 2-turn run that exhausts its budget must still get the
        notice (the BUG_0140 gate must not over-suppress)."""
        pool = _FakePool(2)
        llm = _ScriptedLLM([_tool_call_msg(0), _tool_call_msg(1)])
        instance = _make_instance(2)
        engine = _build_engine(pool, instance, llm)
        list(engine.run(instance))
        assert _count_in_conversation(instance, 'Turn limit reached') == 1


# ── BUG_0604: user termination notifies the parent via the tool-warning channel ──
#
# Background: ``WsMessageHandler.handle_terminate`` used to deliver termination
# feedback to the spawner as a USER-role message via
# ``pool.enqueue_message(parent, "[SYSTEM]: Agent '<name>' has been terminated by
# user.")``. That put a system notice on the user channel. The t174 dismissal
# cascade inside ``LifecycleMixin.dismiss_instance`` (which ``handle_terminate``
# calls unconditionally) already notifies the parent on the ``_tool_warnings`` /
# ``<system-notification>`` channel for EVERY non-system child that has a parent —
# including user terminations — so the enqueue_message block was both redundant and
# on the wrong channel, and has been removed. These tests pin the invariant:
#
#   (a) a user termination enqueues NO ``[SYSTEM]: ... terminated by user.``
#       USER-role message to the parent, and
#   (b) the dismissal notice IS delivered on the tool-warning channel
#       (``_queue_tool_warning``), the single source of truth.
#
# Kept deterministic: no LLM, no threads (``has_pending`` False skips the relaunch
# tail; ``abandon_child`` returns resolved=False so the async result-message path
# stays silent and ``_queue_tool_warning`` is the only parent-facing notification).


def _termination_child(name='child1', parent='Maine', state=AgentState.RUNNING,
                       agent_class='coder'):
    """Duck-typed child instance carrying the surface the handler / dismissal touch."""
    inst = SimpleNamespace(
        instance_name=name,
        parent_instance=parent,
        agent_class=agent_class,
        state=state,
        _state_lock=threading.RLock(),
        is_terminated=False,
    )
    inst.terminate = lambda: setattr(inst, 'is_terminated', True)
    return inst


class TestUserTerminationNoticeChannel:
    """BUG_0604: user termination must not put a [SYSTEM] notice on the user channel;
    the parent learns of it from the t174 dismiss_instance tool-warning path instead."""

    @staticmethod
    def _fake_handler(pool):
        """Minimal ``WsMessageHandler`` surface needed by ``handle_terminate``.
        ``session_name`` differs from the child so the non-root path runs."""
        async def _noop_broadcast(*args, **kwargs):
            return None
        return SimpleNamespace(
            agent_pool=pool,
            session={'session_name': 'Maine'},
            _session_lock=threading.RLock(),
            _broadcast=_noop_broadcast,
        )

    def test_handle_terminate_does_not_enqueue_user_message(self):
        """(a) handle_terminate no longer calls enqueue_message with the
        '[SYSTEM]: ... terminated by user.' USER-role message."""
        child = _termination_child(state=AgentState.RUNNING)
        pool = SimpleNamespace(
            get_instance=lambda name: child,
            enqueue_message=MagicMock(),
            dismiss_instance=MagicMock(),
        )
        handler = self._fake_handler(pool)

        asyncio.run(WsMessageHandler.handle_terminate(handler,
                                                      {WsEnvelope.INSTANCE_NAME: 'child1'}))

        for call in pool.enqueue_message.call_args_list:
            assert 'terminated by user' not in call[0][1], \
                'BUG_0604: user termination must not enqueue a [SYSTEM] notice on the user channel'
        # Termination still routes through dismiss_instance — the real notice path.
        pool.dismiss_instance.assert_called_once_with('child1')

    def test_dismiss_notifies_parent_via_tool_warning_channel(self):
        """(b) The single notice goes to the parent on the tool-warning channel via the
        t174 ``_queue_tool_warning`` path, never as a '[SYSTEM]: ... terminated by user.'
        message. Drives the real ``LifecycleMixin.dismiss_instance`` for a parented
        non-system child (``coder``), mirroring the ``test_idle_wakeup_relaunch`` pool
        stub."""
        from agent_cascade.pool.lifecycle import LifecycleMixin

        child = _termination_child(state=AgentState.IDLE)
        parent = SimpleNamespace(
            instance_name='Maine', state=AgentState.IDLE, _state_lock=threading.RLock())

        pool = SimpleNamespace()
        pool.children = {}
        pool._children_lock = threading.RLock()
        pool.instances = {'child1': child, 'Maine': parent}
        pool._pool_lock = threading.RLock()
        pool.terminated_instances = set()
        pool._instance_threads = {}
        pool._instance_threads_lock = threading.Lock()
        pool.settings = SimpleNamespace(dismiss_thread_join_timeout=0.1)
        pool.stopped = False
        pool.get_instance = lambda name: pool.instances.get(name)
        pool.enqueue_message = MagicMock()
        pool.is_instance_terminated = lambda name: False
        # resolved=False → child's worker already delivered → async result-message path
        # stays silent, so _queue_tool_warning is the only parent-facing notification.
        pool._async_registry = SimpleNamespace(
            abandon_child=MagicMock(return_value=('Maine', 'call_1', False)))
        pool.api_router = None
        pool.remove_instance = MagicMock()
        pool.has_pending = lambda name: False

        mixin = LifecycleMixin.__new__(LifecycleMixin)
        for attr in ('children', '_children_lock', 'instances', '_pool_lock',
                     'terminated_instances', '_instance_threads', '_instance_threads_lock',
                     'settings', 'get_instance', 'enqueue_message', 'is_instance_terminated',
                     '_async_registry', 'api_router', 'remove_instance', 'has_pending'):
            setattr(mixin, attr, getattr(pool, attr))
        mixin._clear_state_label = lambda inst: None

        with patch('agent_cascade.operation_manager.path_security._queue_tool_warning') as mock_qtw:
            LifecycleMixin.dismiss_instance(mixin, 'child1')

        # The dismissal notice is issued to the parent on the tool-warning channel.
        mock_qtw.assert_called_once()
        _qtw_pool, qtw_target, qtw_text = mock_qtw.call_args[0]
        assert qtw_target == 'Maine'
        assert 'child1' in qtw_text and 'dismissed' in qtw_text.lower()
        # ...and no '[SYSTEM]: ... terminated by user.' message reached the user channel.
        for call in pool.enqueue_message.call_args_list:
            assert 'terminated by user' not in call[0][1], \
                'BUG_0604: dismissal must not fall back to a user-role [SYSTEM] notice'
