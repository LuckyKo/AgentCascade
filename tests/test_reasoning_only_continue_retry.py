"""Unit tests for reasoning-only soft "continue" (pure-resend) retry.

Covers the approved design in ``plans/reasoning_only_continue_retry_plan.md``:
for a reasoning-only end turn we do up to N pure-resend soft continues before
falling back to the existing full-retry behavior, all bounded by the shared
``MAX_AUTO_CONTINUE_ATTEMPTS`` cap.

Key invariants under test (from the review notes):
- N3: ``_reasoning_only_soft_attempts`` never resets mid-episode → once it hits N the
  soft path is permanently closed for that episode.
- N1: after a full-retry rollback pops nudges, only ``_reasoning_only_pending_nudges``
  is zeroed; subsequent full retries pop exactly ``len(turn_output)`` (no over-pop).
- N2: the ``pop_count += _reasoning_only_pending_nudges`` adjustment is guarded to
  reasoning-only, so broken-json / empty-output / truncation are unaffected.

Run: pytest tests/test_reasoning_only_continue_retry.py -v
"""

import time
from typing import List

import pytest

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.llm.schema import ASSISTANT, USER, Message
from agent_cascade.settings import MAX_AUTO_CONTINUE_ATTEMPTS, REASONING_ONLY_CONTINUE_ATTEMPTS

# ── Helpers ─────────────────────────────────────────────────────────────────


def _make_instance() -> AgentInstance:
    """Construct a minimal real AgentInstance for engine-method tests."""
    now = time.monotonic()
    return AgentInstance(
        instance_name='TestAgent',
        agent_class='coder',
        conversation=[],
        created_at=now,
        last_activity=now,
        latest_marker_index=-1,
    )


def _reasoning_only_msg() -> Message:
    """A reasoning-only assistant message (has reasoning, no content, no tool call)."""
    return Message(role=ASSISTANT, content='', reasoning_content='let me think about this carefully')


def _empty_output_msg() -> Message:
    """An empty-output assistant message (nothing at all)."""
    return Message(role=ASSISTANT, content='')


def _broken_json_msg() -> Message:
    """A broken-json assistant message using the live LLM-output shape.

    ``_is_incomplete_state`` must read ``function_call.arguments`` from both a plain
    dict and a pydantic ``FunctionCall``. Live streamed output uses the latter, so this
    is the shape that matters for preventing a truncated tool call from being committed.
    """
    return Message(role=ASSISTANT,
                   content='',
                   function_call={'name': 'some_tool', 'arguments': '{'})


def _broken_json_dict() -> dict:
    """The restored/hand-built dict shape, which must stay supported."""
    return {
        'role': ASSISTANT,
        'content': '',
        'function_call': {
            'name': 'some_tool',
            'arguments': '{"a": 1'
        },
    }


class _FakeLogger:

    def __init__(self):
        self.log_path = None

    def log_message(self, msg):
        pass


class _FakePool:
    """Minimal fake AgentPool exposing only what the engine methods under test touch."""

    def __init__(self, *, auto_continue=True, nudge_enabled=False):
        self.auto_continue = auto_continue
        self.nudge_enabled = nudge_enabled
        # tail_sync_check_enabled=False keeps _inject_soft_continue_nudge off the
        # real logger / tail-sync path (no shell windows, no filesystem).
        self.settings = type('Settings', (), {
            'auto_continue': auto_continue,
            'SOFT_CONTINUE_NUDGE_ENABLED': nudge_enabled,
            'tail_sync_check_enabled': False,
        })()
        self.stopped = False
        self._run_generation = 0
        self.telemetry = None
        self.rollback_calls: List[int] = []

    # ── pool API used by the engine methods under test ────────────────────
    def _rollback_instance(self, inst_name, pop_count):
        self.rollback_calls.append(pop_count)

    def _mark_activity(self, inst_name):
        pass

    def is_instance_terminated(self, inst_name):
        return False

    def get_logger(self, inst_name, agent_class):
        return _FakeLogger()


class _Engine:
    """Bind the real engine methods under test to a fake pool.

    Uses ``__new__`` (no full ExecutionEngine construction) and binds only the
    collaborators the code paths touch, so tests stay deterministic and isolated.

    ``nudge_enabled`` must be passed explicitly for nudge-ON tests: the production code reads
    ``SOFT_CONTINUE_NUDGE_ENABLED`` as a module-level constant in ``core.py`` (evaluated at import
    time), so the test must monkeypatch that symbol — see the TestNudgeOnPath fixture.
    """

    def __init__(self, pool: _FakePool):
        self.pool = pool
        self._my_generation = 0
        # Bind the real implementations (not stubs) so we test production logic.
        self._check_and_handle_truncation = ExecutionEngine._check_and_handle_truncation.__get__(self, type(self))
        self._handle_reasoning_only_soft_continue = ExecutionEngine._handle_reasoning_only_soft_continue.__get__(
            self, type(self))
        self._handle_full_auto_continue_retry = ExecutionEngine._handle_full_auto_continue_retry.__get__(
            self, type(self))
        self._reset_auto_continue_state = ExecutionEngine._reset_auto_continue_state.__get__(self, type(self))
        self._is_terminal_stop = ExecutionEngine._is_terminal_stop.__get__(self, type(self))
        self._telemetry = lambda: None  # telemetry is optional (None → skipped) in the engine path
        self._inject_soft_continue_nudge = ExecutionEngine._inject_soft_continue_nudge.__get__(self, type(self))
        self._sync_conversation_log = ExecutionEngine._sync_conversation_log.__get__(self, type(self))
        self._reasoning_only_continue_text = ExecutionEngine._reasoning_only_continue_text
        self._make_user_message = ExecutionEngine._make_user_message  # staticmethod: returns Message(role=USER, content=text)
        self._rebuild_working_set = _Rebuilder()
        self._append_and_log = _Appender()
        # Real helper so _inject_soft_continue_nudge's _append_and_log_to_llm(...) resolves;
        # its internal self._append_and_log(...) hits the _Appender stub above. The harness's
        # fresh llm_messages diverges from instance._cached_llm_messages, so the helper mirrors
        # the nudge into it — reproducing the old explicit llm_messages.append behavior.
        self._append_and_log_to_llm = ExecutionEngine._append_and_log_to_llm.__get__(self, type(self))


class _Rebuilder:
    """Stand-in for ``_rebuild_working_set``: clears the working sets in place.

    Mirrors the production contract that after a rollback the messages/llm_messages
    lists are rebuilt (cleared here) and any injected nudges are gone from them.
    """

    def __call__(self, messages, llm_messages, inst_name):
        messages.clear()
        llm_messages.clear()


class _Appender:
    """Stand-in for ``_append_and_log`` (lock_held=True path).

    Appends to ``instance.conversation`` so the nudge-ON cleanup assertions can
    verify nudges are removed from conversation after a rollback.
    """

    def __call__(self, instance, msg, *, lock_held=False):
        instance.conversation.append(msg)


def _run(engine: _Engine, instance: AgentInstance, turn_output: List[Message], is_truncated: bool = False) -> bool:
    messages: List[Message] = []
    llm_messages: List[Message] = []
    response: List[Message] = list(turn_output)  # _process_response does response.extend(turn_output)
    return engine._check_and_handle_truncation(
        is_truncated,
        turn_output,
        instance,
        instance.instance_name,
        messages,
        llm_messages,
        response,
    )


# ── Incomplete-state classification, observed through _run ─────────────────


class TestIsIncompleteStateRegression:
    """Classification is observable only via the continue behaviour it drives:
    reasoning-only -> soft continue (no rollback), other incomplete -> full
    retry (rollback), complete -> no continue. empty-output vs broken-json are
    behaviourally identical here, so both assert the full-retry outcome."""

    NUDGE_ENABLED = False

    def _run_once(self, turn_output):
        engine = _Engine(_FakePool(nudge_enabled=False))
        instance = _make_instance()
        return engine, _run(engine, instance, turn_output)

    def test_reasoning_only(self):
        engine, result = self._run_once([_reasoning_only_msg()])
        assert result is True
        assert engine.pool.rollback_calls == []

    def test_empty_output(self):
        engine, result = self._run_once([_empty_output_msg()])
        assert result is True
        assert engine.pool.rollback_calls == [1]

    def test_broken_json_message_object(self):
        """Live LLM output uses a pydantic FunctionCall; truncated args must be flagged."""
        engine, result = self._run_once([_broken_json_msg()])
        assert result is True
        assert engine.pool.rollback_calls == [1]

    def test_broken_json_dict_fixture(self):
        """Restored/hand-built dict histories must keep the same detection."""
        engine, result = self._run_once([_broken_json_dict()])
        assert result is True
        assert engine.pool.rollback_calls == [1]

    def test_valid_arguments_with_braces_in_string_not_flagged(self):
        """Structural characters inside JSON strings must not look like truncation."""
        msg = Message(role=ASSISTANT,
                      content='',
                      function_call={'name': 'shell_cmd', 'arguments': '{"command": "echo \\"{\\""}'})
        engine, result = self._run_once([msg])
        assert result is False
        assert engine.pool.rollback_calls == []

    def test_non_object_arguments_are_flagged(self):
        msg = Message(role=ASSISTANT,
                      content='',
                      function_call={'name': 'shell_cmd', 'arguments': '[]'})
        engine, result = self._run_once([msg])
        assert result is True
        assert engine.pool.rollback_calls == [1]

    def test_complete_content_is_none(self):
        engine, result = self._run_once([Message(role=ASSISTANT, content='here is the answer')])
        assert result is False
        assert engine.pool.rollback_calls == []


# ── Default pure-resend path (nudge OFF) ────────────────────────────────────


@pytest.fixture(autouse=True)
def _pin_soft_continue_nudge_gate(request, monkeypatch):
    """Honour a per-class NUDGE_ENABLED gate; the compiled settings default is now ON.

    SOFT_CONTINUE_NUDGE_ENABLED now defaults ON, so response_pipeline (which binds it as an
    import-time module constant) injects an escalating USER nudge on each reasoning-only soft
    continue. The pure-resend suites below pin NUDGE_ENABLED = False to keep asserting the
    non-nudge path; TestNudgeOnPath sets it True. Classes without the attribute (the
    malformed / normal-completion / auto-continue-off guards, whose subject never reaches the
    nudge branch) are left at the ON default. The symbol is patched in the consumer module
    (response_pipeline), not settings, because production reads the module-level constant.
    """
    gate = getattr(request.cls, 'NUDGE_ENABLED', None)
    if gate is None:
        return
    import agent_cascade.engine.response_pipeline as pipeline_mod
    monkeypatch.setattr(pipeline_mod, 'SOFT_CONTINUE_NUDGE_ENABLED', gate)


class TestPureResendDefault:
    """With SOFT_CONTINUE_NUDGE_ENABLED=False, soft continues append nothing and roll back nothing."""

    NUDGE_ENABLED = False

    def _engine(self):
        return _Engine(_FakePool(nudge_enabled=False))

    def test_first_reasoning_only_is_pure_resend(self):
        engine = self._engine()
        instance = _make_instance()
        result = _run(engine, instance, [_reasoning_only_msg()])

        assert result is True  # re-call the LLM
        assert engine.pool.rollback_calls == []  # NO rollback
        assert instance.conversation == []  # NO message appended to conversation

    def test_second_reasoning_only_is_pure_resend(self):
        engine = self._engine()
        instance = _make_instance()
        _run(engine, instance, [_reasoning_only_msg()])
        result = _run(engine, instance, [_reasoning_only_msg()])

        assert result is True
        assert engine.pool.rollback_calls == []  # still no rollback on the 2nd soft continue
        assert instance.conversation == []  # still nothing appended
        # Soft budget (N=2) is now exhausted: the next turn must be a full retry.
        assert _run(engine, instance, [_reasoning_only_msg()]) is True
        assert engine.pool.rollback_calls == [1]

    def test_soft_to_full_transition_pops_only_turn_output(self):
        """Turn #3 (N=2) → full retry pops exactly len(turn_output); soft counter stays at N."""
        engine = self._engine()
        instance = _make_instance()
        _run(engine, instance, [_reasoning_only_msg()])  # soft 1
        _run(engine, instance, [_reasoning_only_msg()])  # soft 2
        result = _run(engine, instance, [_reasoning_only_msg()])  # full retry

        assert result is True
        # pop_count == len(turn_output) ONLY (pending nudges are 0 with nudge OFF).
        assert engine.pool.rollback_calls == [1]
        # N3: soft path stays closed — the next turn is another full retry, not a soft one.
        assert _run(engine, instance, [_reasoning_only_msg()]) is True
        assert engine.pool.rollback_calls == [1, 1]


# ── N3 — soft path stays closed after full retry ────────────────────────────


class TestSoftPathStaysClosedAfterFullRetry:

    NUDGE_ENABLED = False

    def _engine(self):
        return _Engine(_FakePool(nudge_enabled=False))

    def test_full_retries_keep_firing_after_soft_budget_exhausted(self):
        engine = self._engine()
        instance = _make_instance()
        # One episode: N=2 soft continues, then full retries until the cap is hit.
        results = [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(MAX_AUTO_CONTINUE_ATTEMPTS)]

        # The cap uses `>= MAX_AUTO_CONTINUE_ATTEMPTS`, so it fires on attempt #5:
        # attempts 1-2 soft (True), attempts 3-4 full retries (True), attempt 5 hits cap → False.
        assert results == [True, True, True, True, False]
        # Soft path was used exactly N times; the remaining were full retries before the cap.
        n_full = MAX_AUTO_CONTINUE_ATTEMPTS - REASONING_ONLY_CONTINUE_ATTEMPTS - 1
        assert len(engine.pool.rollback_calls) == n_full
        # Every full retry popped exactly len(turn_output) (N1: no over-pop, pending_nudges=0).
        assert engine.pool.rollback_calls == [1] * n_full
        # After the cap-hit reset a fresh episode opens: soft continues (no rollback) resume.
        assert [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(REASONING_ONLY_CONTINUE_ATTEMPTS)] == [True] * REASONING_ONLY_CONTINUE_ATTEMPTS
        assert engine.pool.rollback_calls == [1] * n_full

    def test_total_attempts_never_exceeds_cap(self):
        """A single episode may not exceed the cap: attempts 1..(cap-1) True, attempt #cap → False.

        The cap-hit reset zeroes ALL counters, so a *subsequent* reasoning-only turn starts a fresh
        episode and continues again — that is correct (bounded per-episode), not an over-run.
        """
        engine = self._engine()
        instance = _make_instance()
        results = [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(MAX_AUTO_CONTINUE_ATTEMPTS)]
        # Exactly (cap - 1) continue attempts succeeded; the cap-th attempt gave up.
        assert results.count(True) == MAX_AUTO_CONTINUE_ATTEMPTS - 1
        assert results[-1] is False
        # N soft continues + (cap-1-N) full retries = cap-1 total attempts before give-up.
        assert len(engine.pool.rollback_calls) == MAX_AUTO_CONTINUE_ATTEMPTS - REASONING_ONLY_CONTINUE_ATTEMPTS - 1
        # The next reasoning-only turn opens a fresh episode (counters were reset by the cap-hit).
        assert _run(engine, instance, [_reasoning_only_msg()]) is True


# ── N1 — no over-pop across consecutive full retries ────────────────────────


class TestNoOverPop:

    NUDGE_ENABLED = False

    def test_consecutive_full_retries_pop_exactly_turn_output(self):
        engine = _Engine(_FakePool(nudge_enabled=False))
        instance = _make_instance()
        # Exhaust the soft budget first.
        for _ in range(REASONING_ONLY_CONTINUE_ATTEMPTS):
            _run(engine, instance, [_reasoning_only_msg()])
        # Two consecutive full retries: each must pop exactly len(turn_output)=1.
        _run(engine, instance, [_reasoning_only_msg()])
        _run(engine, instance, [_reasoning_only_msg()])
        assert engine.pool.rollback_calls == [1, 1]


# ── Normal completion resets counters ───────────────────────────────────────


class TestNormalCompletionResets:

    NUDGE_ENABLED = False

    def test_clean_turn_resets_both_counters(self):
        engine = _Engine(_FakePool(nudge_enabled=False))
        instance = _make_instance()
        # Drive a soft episode (soft budget exhausted, auto-continue count at N).
        for _ in range(REASONING_ONLY_CONTINUE_ATTEMPTS):
            assert _run(engine, instance, [_reasoning_only_msg()]) is True
        assert engine.pool.rollback_calls == []

        result = _run(engine, instance, [Message(role=ASSISTANT, content='done')])

        assert result is False  # no continue injected for a complete turn
        assert engine.pool.rollback_calls == []
        # Both counters were reset: a fresh episode runs the full cap sequence
        # (N soft + full retries), not a truncated one from the pre-clean state.
        results = [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(MAX_AUTO_CONTINUE_ATTEMPTS)]
        assert results == [True] * (MAX_AUTO_CONTINUE_ATTEMPTS - 1) + [False]
        assert engine.pool.rollback_calls == [1] * (MAX_AUTO_CONTINUE_ATTEMPTS - REASONING_ONLY_CONTINUE_ATTEMPTS - 1)


# ── auto_continue=False regression guard ────────────────────────────────────


class TestAutoContinueDisabled:

    def test_reasoning_only_left_untouched(self):
        engine = _Engine(_FakePool(auto_continue=False))
        instance = _make_instance()
        for _ in range(MAX_AUTO_CONTINUE_ATTEMPTS):
            assert _run(engine, instance, [_reasoning_only_msg()]) is False
        assert engine.pool.rollback_calls == []
        assert instance.conversation == []
        # Counters stayed zero while disabled: enabling resumes a full episode.
        engine.pool.auto_continue = True
        engine.pool.settings.auto_continue = True
        results = [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(MAX_AUTO_CONTINUE_ATTEMPTS)]
        assert results == [True] * (MAX_AUTO_CONTINUE_ATTEMPTS - 1) + [False]


# ── Other malformed cases unchanged (N2) ────────────────────────────────────


class TestOtherMalformedCasesUnchanged:

    def test_empty_output_is_immediate_full_retry(self):
        engine = _Engine(_FakePool(nudge_enabled=False))
        instance = _make_instance()
        result = _run(engine, instance, [_empty_output_msg()])

        assert result is True
        assert engine.pool.rollback_calls == [1]  # immediate full retry, no soft continue
        # N2: reasoning-only budget untouched — two soft continues still follow.
        assert [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(REASONING_ONLY_CONTINUE_ATTEMPTS)] == [True] * REASONING_ONLY_CONTINUE_ATTEMPTS
        assert engine.pool.rollback_calls == [1]

    def test_broken_json_is_immediate_full_retry(self):
        engine = _Engine(_FakePool(nudge_enabled=False))
        instance = _make_instance()
        result = _run(engine, instance, [_broken_json_msg()])

        assert result is True
        assert engine.pool.rollback_calls == [1]
        # N2: reasoning-only budget untouched — two soft continues still follow.
        assert [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(REASONING_ONLY_CONTINUE_ATTEMPTS)] == [True] * REASONING_ONLY_CONTINUE_ATTEMPTS
        assert engine.pool.rollback_calls == [1]

    def test_truncation_is_immediate_full_retry(self):
        engine = _Engine(_FakePool(nudge_enabled=False))
        instance = _make_instance()
        # A complete message that is also flagged truncated → truncation path.
        result = _run(engine, instance, [Message(role=ASSISTANT, content='partial')], is_truncated=True)

        assert result is True
        assert engine.pool.rollback_calls == [1]
        # N2: reasoning-only budget untouched — two soft continues still follow.
        assert [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(REASONING_ONLY_CONTINUE_ATTEMPTS)] == [True] * REASONING_ONLY_CONTINUE_ATTEMPTS
        assert engine.pool.rollback_calls == [1]


# ── Nudge-ON path (deferred feature behind the flag) ────────────────────────


class TestNudgeOnPath:
    """With SOFT_CONTINUE_NUDGE_ENABLED=True, soft continues append an escalating USER nudge.

    Production reads ``SOFT_CONTINUE_NUDGE_ENABLED`` as an import-time module constant in
    ``response_pipeline.py``; the module-level _pin_soft_continue_nudge_gate fixture patches that
    symbol here via NUDGE_ENABLED = True below.
    """

    NUDGE_ENABLED = True

    @pytest.fixture(autouse=True)
    def _raise_soft_budget(self, monkeypatch):
        import agent_cascade.engine.response_pipeline as pipeline_mod

        # Raise N to 3 so the soft→full transition is reachable under cap=5 (with the default
        # N=2 the cap fires on attempt 3 before any full retry occurs). The nudge gate itself is
        # pinned ON via NUDGE_ENABLED (handled by the module fixture).
        monkeypatch.setattr(pipeline_mod, 'REASONING_ONLY_CONTINUE_ATTEMPTS', 3)
        yield

    def _engine(self):
        return _Engine(_FakePool(nudge_enabled=True))

    def test_first_nudge_appended_and_counters_advance(self):
        engine = self._engine()
        instance = _make_instance()
        result = _run(engine, instance, [_reasoning_only_msg()])

        assert result is True
        assert engine.pool.rollback_calls == []  # no rollback on a soft continue
        # A USER nudge was appended to conversation (via _append_and_log).
        assert len(instance.conversation) == 1
        assert instance.conversation[0].role == USER

    def test_second_nudge_escalates(self):
        engine = self._engine()
        instance = _make_instance()
        _run(engine, instance, [_reasoning_only_msg()])  # attempt 1
        result = _run(engine, instance, [_reasoning_only_msg()])  # attempt 2

        assert result is True
        assert len(instance.conversation) == 2
        # The two nudges must differ (escalating text).
        assert instance.conversation[0].content != instance.conversation[1].content
        # Soft budget (N=3) not yet exhausted: a third soft continue appends a third nudge.
        assert _run(engine, instance, [_reasoning_only_msg()]) is True
        assert engine.pool.rollback_calls == []
        assert len(instance.conversation) == 3

    def test_first_full_retry_pops_turn_output_plus_all_nudges(self):
        """F1/N1: the FIRST full retry pops turn_output + all N nudges, then zeros pending_nudges only.

        With N=3 (monkeypatched above): attempts 1-3 are soft continues (3 nudges in context);
        attempt 4 is the first full retry → pops len(turn_output) + 3 = 4 messages, and the
        pending-nudge counter is reset to 0 so later retries can't over-pop.
        """
        engine = self._engine()
        instance = _make_instance()
        for _ in range(3):
            _run(engine, instance, [_reasoning_only_msg()])  # 3 soft continues → 3 nudges
        result = _run(engine, instance, [_reasoning_only_msg()])  # first full retry

        assert result is True
        # pop_count == len(turn_output) + pending_nudges = 1 + 3 = 4 (turn_output + all N nudges)
        assert engine.pool.rollback_calls == [4]
        # N1: next retry pops only turn output (pending zeroed); it is the cap-th
        # attempt, so it gives up and resets the episode.
        assert _run(engine, instance, [_reasoning_only_msg()]) is False
        assert engine.pool.rollback_calls == [4]  # cap-hit: no rollback
        # Fresh episode: soft continues resume with no rollback.
        assert _run(engine, instance, [_reasoning_only_msg()]) is True
        assert engine.pool.rollback_calls == [4]

    def test_no_over_pop_after_nudge_cleanup(self):
        """N1 with nudge ON: once the full retry pops all N nudges, pending_nudges is 0 → no over-pop.

        Distinct from the first-full-retry test above (which checks the pop *amount*): this one proves
        the cleanup actually prevents a double-count. With N=3 under cap=5 the episode runs 3 soft +
        exactly ONE full retry before the cap fires on attempt #5, so that single rollback must pop
        len(turn_output)+nudges = 4 — and afterwards pending_nudges is 0, so no further nudge can ever
        be re-popped (the over-pop guard). The two-consecutive-full-retry variant lives in TestNoOverPop.
        """
        engine = self._engine()
        instance = _make_instance()
        results = [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(MAX_AUTO_CONTINUE_ATTEMPTS)]
        # 3 soft (True), the single full retry (True, pops 1+3=4), attempt 5 hits cap → False.
        assert results == [True, True, True, True, False]
        # The one full retry popped turn_output + all N nudges — and nothing more (no over-pop).
        assert engine.pool.rollback_calls == [4]
        # After the cap-hit reset a fresh soft episode opens (no rollback).
        assert _run(engine, instance, [_reasoning_only_msg()]) is True
        assert engine.pool.rollback_calls == [4]
        assert len(instance.conversation) == 4

    def test_default_n_cap_hit_leaves_pending_nudge(self):
        """Documented edge: with default N=2 < cap, the cap fires on attempt #5 (a full retry), so a
        full retry DID occur and its rollback popped the reasoning message + both nudges. Counters
        are zeroed by the cap-hit reset. This matches the plan's documented behavior — do not 'fix'
        it into a behavior change."""
        import agent_cascade.engine.response_pipeline as pipeline_mod

        # Restore default N (the autouse fixture set it to 3 above).
        pipeline_mod.REASONING_ONLY_CONTINUE_ATTEMPTS = REASONING_ONLY_CONTINUE_ATTEMPTS
        engine = self._engine()
        instance = _make_instance()
        results = [_run(engine, instance, [_reasoning_only_msg()]) for _ in range(MAX_AUTO_CONTINUE_ATTEMPTS)]

        # Attempts 1-2 soft (nudges appended), attempts 3-4 full retries, attempt 5 hits cap → False.
        assert results == [True, True, True, True, False]
        # Full retry #1 pops len(turn_output)+pending_nudges = 1+2 = 3, then zeros pending_nudges (N1).
        # Full retry #2 therefore pops exactly len(turn_output) = 1 — no over-pop. This is N1 with nudge ON.
        assert engine.pool.rollback_calls == [3, 1]
        # Cap-hit reset zeroes the counters: a fresh soft episode opens.
        assert _run(engine, instance, [_reasoning_only_msg()]) is True
        assert engine.pool.rollback_calls == [3, 1]
        assert len(instance.conversation) == 3


# ── Deterministic nudge text (F4) ───────────────────────────────────────────


class TestReasoningOnlyContinueText:
    """Nudge text is observed as the USER message appended on the nudge-ON path."""

    NUDGE_ENABLED = True

    @pytest.fixture(autouse=True)
    def _raise_soft_budget(self, monkeypatch):
        import agent_cascade.engine.response_pipeline as pipeline_mod
        monkeypatch.setattr(pipeline_mod, 'REASONING_ONLY_CONTINUE_ATTEMPTS', 3)
        yield

    def nudges(self, count):
        engine = _Engine(_FakePool(nudge_enabled=True))
        instance = _make_instance()
        for _ in range(count):
            assert _run(engine, instance, [_reasoning_only_msg()]) is True
        return [msg.content for msg in instance.conversation]

    def test_attempt_one_text(self):
        first = self.nudges(1)[0]
        assert 'continue' in first.lower()
        assert 'STOP thinking' not in first

    def test_attempt_two_escalates(self):
        assert 'STOP thinking' in self.nudges(2)[1]

    def test_deterministic(self):
        assert self.nudges(1)[0] == self.nudges(1)[0]
        nudges = self.nudges(3)
        assert nudges[2] == nudges[1]
