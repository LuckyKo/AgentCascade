"""Integration tests for the AUTO Skill Advisor gate inside
``ExecutionEngine._create_and_run_agent()``.

Unlike ``test_skill_advisor.py`` (which unit-tests parsing / prompt building /
the advisor module in isolation), these tests drive the REAL gate block in
``core.py`` to verify the pieces are wired together in the right ORDER:

  1. recall check  →  (if new) run_skill_advisor  →  find_or_create_instance
  2. DENY         →  return error, NO instance allocated
  3. APPROVE      →  advisor's recommended skills injected into sys_msg
  4. ambiguous / exception →  fallback to basic keyword match (resolve_load_skill)
  5. basic mode   →  advisor never invoked
  6. recall path  →  advisor skipped, existing system message preserved

We mock at the LLM boundary (``run_skill_advisor``) and at instance allocation
(``find_or_create_instance``), but we do NOT mock:
  - the gate condition logic (should_run_advisor)
  - the early recall check
  - parse_advisor_output (the advisor module is real; only its LLM call is faked)

No real LLM calls, no network.

Run: python -m pytest tests/test_skill_advisor_integration.py --tb=short -q
"""

import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure the project root is on sys.path so imports resolve correctly.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from agent_cascade.agent_instance import AgentState
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, Message
from agent_cascade.skills.advisor import SkillAdvisorResult
from agent_cascade.settings import DEFAULT_AUTO_LOAD_SKILLS

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _hermetic_real_skill_managers(tmp_path):
    """Isolate every REAL SkillManager built in this file from production state.

    Most tests use FakeSkillManager (write-safe), but the gate-refresh test builds a real
    ``SkillManager()`` and calls discover()/invalidate_cache(). Those are read-only today, but any
    future flush would clobber the REAL production metrics file — the construction-before-redirect
    leak. This autouse fixture redirects every real manager's write roots to a per-test tmp tree and
    resets the __init__-loaded fields. See [[constructor-loads-state-before-redirect-leak]] and
    plans/test_isolation_AUDIT_PLAN.md §3.2 (Tier 1).
    """
    from agent_cascade.skills.manager import SkillManager

    def _hermetize(m):
        base = tmp_path / 'agents' / 'global'
        m._metrics_file = base / 'skills-metrics.json'
        m._pending_dir = base / 'pending-skills'
        m._candidates_dir = base / 'candidates'
        m._production_skills_dir = base / 'skills'
        with m._metrics_lock:
            m._metrics = {}
        from agent_cascade.settings import SKILLS_DISABLED
        m._disabled_names = set(SKILLS_DISABLED)
        m._global_activity_turns = 0

    orig_init = SkillManager.__init__

    def _patched_init(self, *a, **k):
        orig_init(self, *a, **k)
        _hermetize(self)

    with patch.object(SkillManager, '__init__', _patched_init):
        yield


# Sentinel for _run_gate(load_skill_value=...) meaning "omit the key from args"
# so the gate falls back to pool.settings.default_load_skill_mode.
_OMIT_LOAD_SKILL = object()

# ── Test doubles ──────────────────────────────────────────────────────────────


class FakeSkillManager:
    """Minimal stand-in for SkillManager covering the gate's surface.

    ``resolve_load_skill`` is a MagicMock so tests can assert the basic keyword-match
    fallback path actually ran (vs. advisor-recommended injection).
    """

    def __init__(self, names):
        self._names = list(names)
        # Basic keyword-match fallback — returns a distinctive (name, body) pair so tests
        # can tell the fallback path ran. Wrapped in MagicMock to record/inspect calls.
        # core.py's basic/AUTO + "none"-explicit branches call resolve_load_skill_pairs.
        self.resolve_load_skill_pairs = MagicMock(
            return_value=[('basic-keyword-match-skill', '# basic-keyword-match-skill\nresolved via basic matching')])

    def resolve_load_skill_names(self, load_skill_value, task_text='', context_text=''):
        # Mirrors the real SkillManager: returns the names backing resolve_load_skill's
        # bodies. The fake always resolves one skill when a body is produced, so echo a
        # matching name; empty when nothing loads (NONE/None).
        if load_skill_value is None:
            return []
        if isinstance(load_skill_value, str) and load_skill_value.strip().upper() == 'NONE':
            return []
        return ['basic-keyword-match-skill']

    def get_skill_names(self):
        return list(self._names)

    def get_advisor_candidate_names(self):
        # BUG_0408: advisor's cache-revivable surface. This fake has no disabled skills,
        # so the surface is the full name set.
        return set(self._names)

    def get_all_metadata(self, include_active_only=False):
        # Mock has no disabled skills, so the flag is a no-op; accepted to match the real signature.
        return [{'name': n, 'description': f"desc for {n}"} for n in self._names]

    def load_full_instructions(self, name, refresh_load_turn=False):
        # BUG_0648-0653: production (system_agent.py:303) calls this with
        # refresh_load_turn=True; accept it (unused here) so the fake matches the real signature.
        # "self-augmentation" is the meta-skill core.py always attempts to inject when
        # skills are globally enabled — serve a body so the init self-aug path runs.
        if str(name).lower() == 'self-augmentation':
            return '# self-augmentation\nmeta-skill instructions'
        for n in self._names:
            if n.lower() == str(name).lower():
                return f"# {n}\ninstructions for {n}"
        return None

    def _ensure_discovered(self):
        pass  # no-op for tests; real SkillManager refreshes registry here


class FakeSettings:

    def __init__(self, auto_skill_mode='advanced', default_load_skill_mode='AUTO'):
        self.auto_skill_mode = auto_skill_mode
        self.default_load_skill_mode = default_load_skill_mode


class FakeExecutionState:
    """Stand-in for pool._execution — exposes the state lock + active stack."""

    def __init__(self):
        self._state_lock = threading.RLock()
        self.active_stack = []


class FakePool:
    """Minimal fake AgentPool exposing only what the advisor gate touches.

    ``order`` is a shared list recording the sequence of key events (advisor run,
    allocation) so tests can assert the advisor runs BEFORE instance creation —
    the core invariant of the gate.
    """

    def __init__(self, skill_manager, auto_skill_mode='advanced', default_load_skill_mode='AUTO'):
        self.settings = FakeSettings(auto_skill_mode, default_load_skill_mode)
        self.skill_manager = skill_manager
        self._execution = FakeExecutionState()
        self.instances = {}  # name → instance (for the early recall check)
        self.order = []  # event sequence: "advisor" then "allocate"

    def is_instance_terminated(self, instance_name):
        return False

    def get_ui_auto_load_skills_for_agent(self, agent_class):
        # Mirror the real pool's default-when-class-absent behavior: the default
        # always-load list is DEFAULT_AUTO_LOAD_SKILLS (['self-augmentation']), so the
        # self-augmentation skill injects exactly once (asserted by the telemetry test).
        return list(DEFAULT_AUTO_LOAD_SKILLS)


class FakeInstance:
    """Minimal stand-in for AgentInstance used by the gate + lifecycle mocks."""

    def __init__(self, agent_class='coder', conversation=None):
        self.agent_class = agent_class
        self.conversation = conversation if conversation is not None else []
        self._state_lock = threading.RLock()
        self.state = AgentState.IDLE  # gate compares against AgentState.IDLE/TERMINATED
        self._nest_depth = 0  # used by active_stack tracking after allocation


class FakeLifecycle:
    """Stand-in for AgentLifecycleManager — records calls, returns fakes.

    ``find_or_create_instance`` is the allocation boundary we assert on. It
    registers the returned instance in ``pool.instances`` so that a subsequent
    recall check (or the real lifecycle reuse logic) would see it.
    """

    def __init__(self, pool):
        self.pool = pool
        self.find_or_create_instance = MagicMock(side_effect=self._find_or_create)
        self.build_system_message = MagicMock(return_value=Message(role=SYSTEM, content='SYS'))
        self.build_task_message = MagicMock(return_value=Message(role='user', content='TASK'))
        self.initialize_conversation = MagicMock(return_value=[Message(role=SYSTEM, content='SYS')])
        self.propagate_settings = MagicMock()
        # No-router fallback shape of the real resolver: (max_turns, effort_level,
        # token_budget, budget_unit); build_task_message is a mock so the cap is
        # only consumed as a kwarg.
        self._resolve_dispatch_budget = MagicMock(return_value=(None, 'medium', 0, 'turns'))

    def _find_or_create(self, agent_class, instance_name, caller, nest_depth, force_fresh, log_file=None):
        self.pool.order.append('allocate')  # record allocation for order assertions
        inst = FakeInstance(agent_class)
        self.pool.instances[instance_name] = inst
        return inst, False, False  # (inst, is_reuse=False, session_was_loaded=False)


def _noop_run_generator(inst):
    """Yield nothing — the real LLM turn loop is irrelevant to the gate under test.

    Signature matches ``ExecutionEngine.run(instance)`` (called as ``self.run(inst)``).
    """
    return iter(())


def _build_engine(pool, lifecycle):
    """Real gate logic; only the LLM boundary + allocation are faked.

    Mirrors the ``ExecutionEngine.__new__`` pattern from
    test_auto_continue_turn_budget.py — we bypass __init__ (which would build
    real handlers against a fake pool) and inject just what _create_and_run_agent touches.

    The gate block runs BEFORE find_or_create_instance() and the system/skill
    injection happens right after; everything downstream of that (the real LLM
    turn loop via self.run) is irrelevant to integration wiring, so we short-circuit it.
    """
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.pool = pool
    engine.lifecycle = lifecycle
    engine.stream_publisher = MagicMock()
    engine._telemetry = lambda: None  # skip telemetry recording
    engine.run = _noop_run_generator  # short-circuit the real LLM loop
    return engine


def _run_gate(advisor_result,
              auto_skill_mode='advanced',
              default_load_skill_mode='AUTO',
              skill_names=('docker-best-practices', 'httpx-connection-pooling'),
              pre_existing_instance=None,
              advisor_raises=False,
              load_skill_value='AUTO',
              telemetry=None):
    """Drive the real gate block and return (engine, pool, lifecycle, result).

    ``advisor_result`` is returned by the patched run_skill_advisor unless
    ``advisor_raises`` is True (then it raises RuntimeError to exercise the
    exception → ambiguous fallback path).

    ``load_skill_value`` is placed in args["load_skill"]. Pass the sentinel
    ``_OMIT_LOAD_SKILL`` to omit the key entirely, so the gate falls back to
    ``pool.settings.default_load_skill_mode`` (exercises the None branch).

    ``telemetry`` — optional object attached as pool.telemetry so skill-usage
    recording calls can be observed (e.g. a MagicMock for invariant tests).
    """
    sm = FakeSkillManager(skill_names)
    pool = FakePool(sm, auto_skill_mode=auto_skill_mode, default_load_skill_mode=default_load_skill_mode)
    if telemetry is not None:
        pool.telemetry = telemetry
    if pre_existing_instance is not None:
        pool.instances['worker1'] = pre_existing_instance

    lifecycle = FakeLifecycle(pool)
    engine = _build_engine(pool, lifecycle)

    args = {
        'task': 'Set up a Docker deployment',
        'context': 'Use the docker skill',
    }
    if load_skill_value is not _OMIT_LOAD_SKILL:
        args['load_skill'] = load_skill_value

    def _fake_advisor(**kwargs):
        pool.order.append('advisor')  # record advisor run for order assertions
        if advisor_raises:
            raise RuntimeError('simulated LLM timeout')
        return advisor_result

    with patch('agent_cascade.skills.advisor.run_skill_advisor', side_effect=_fake_advisor) as mock_advisor:
        result = engine._create_and_run_agent(
            agent_class='coder',
            instance_name='worker1',
            args=args,
            caller='maine',
            nest_depth=0,
            force_fresh=False,
        )

    return engine, pool, lifecycle, mock_advisor, result


# ===========================================================================
# 1. Advanced mode + AUTO → advisor runs, skills injected
# ===========================================================================


class TestAdvisorApprove:

    def test_advisor_called_and_skills_injected(self):
        advisor_result = SkillAdvisorResult(
            verdict='approve',
            reason='looks like a docker task',
            recommended_skills=['docker-best-practices'],
            task_notes='Use Docker for this',
        )
        _, pool, lifecycle, mock_advisor, result = _run_gate(advisor_result)

        # Advisor was invoked exactly once with the right params.
        assert mock_advisor.call_count == 1
        call = mock_advisor.call_args.kwargs
        assert call['task_text'] == 'Set up a Docker deployment'
        assert call['context_text'] == 'Use the docker skill'
        assert call['agent_class'] == 'coder'
        assert call['caller_name'] == 'maine'

        # Instance was allocated AFTER the advisor approved — order is the core
        # invariant: the gate must run BEFORE find_or_create_instance so a DENY
        # never allocates. pool.order records ["advisor", "allocate"].
        lifecycle.find_or_create_instance.assert_called_once()
        assert pool.order == ['advisor', 'allocate']

        # Recommended skill body was injected into the system message (advisor's
        # semantic recommendation, NOT basic keyword match).
        sys_msg = lifecycle.initialize_conversation.call_args.args[1]
        assert '# docker-best-practices' in sys_msg.content
        assert 'instructions for docker-best-practices' in sys_msg.content
        # Basic fallback must NOT have been used on the approve path.
        assert '# basic-keyword-match-skill' not in sys_msg.content
        pool.skill_manager.resolve_load_skill_pairs.assert_not_called()

    def test_advisor_notes_propagated_to_task_message(self):
        """Advisor task_notes must be appended to args['context'] so
        build_task_message includes them in the child's task message."""
        advisor_result = SkillAdvisorResult(
            verdict='approve',
            reason='docker task',
            recommended_skills=['docker-best-practices'],
            task_notes='Prefer compose over raw docker run; check .env first.',
        )
        _, pool, lifecycle, mock_advisor, result = _run_gate(advisor_result)

        # build_task_message received the augmented context
        btm_call = lifecycle.build_task_message.call_args
        args_passed = btm_call.args[0]  # first positional arg is `args`
        assert '[Skill Advisor notes]' in args_passed['context']
        assert 'Prefer compose over raw docker run' in args_passed['context']
        # Original context preserved
        assert 'Use the docker skill' in args_passed['context']


# ===========================================================================
# 2. Advanced mode + DENY → no instance created, error returned
# ===========================================================================


class TestAdvisorDeny:

    def test_deny_prevents_allocation(self):
        advisor_result = SkillAdvisorResult(
            verdict='deny',
            reason='trivial task',
            recommended_skills=[],
            task_notes='',
        )
        _, pool, lifecycle, mock_advisor, result = _run_gate(advisor_result)

        # Advisor ran and returned deny.
        assert mock_advisor.call_count == 1

        # No instance was allocated — the whole point of gating BEFORE creation.
        lifecycle.find_or_create_instance.assert_not_called()
        # Order proves the gate ran first and short-circuited before allocation.
        assert pool.order == ['advisor']  # "allocate" never recorded

        # Return shape: (None, [Message]) with denial text from the advisor gate.
        assert isinstance(result, tuple) and len(result) == 2
        inst, msgs = result
        assert inst is None
        assert len(msgs) == 1
        # ASSISTANT role (not FUNCTION) so extract_instance_output surfaces the text
        assert msgs[0].role == ASSISTANT
        assert '[SKILL-ADVISOR DENIED]' in msgs[0].content
        assert 'trivial task' in msgs[0].content
        # BUG_0058: even with no advisor suggestion, the denial carries an explicit,
        # machine-readable action token plus the legacy next-step prose.
        assert '[SKILL-ADVISOR SUGGESTION] action=unspecified' in msgs[0].content

    def test_deny_propagates_structured_suggestion_and_retry_task(self):
        """BUG_0058: the action token, hint, and paste-ready retry task must survive
        the gate and reach the caller's Message verbatim."""
        advisor_result = SkillAdvisorResult(
            verdict='deny',
            reason='context too thin',
            recommended_skills=[],
            task_notes='',
            suggestion_action='add_context',
            suggestion_hint='name the failing test module',
            retry_task='Run tests/test_skill_advisor.py and list every failing assertion.',
        )
        _, pool, lifecycle, mock_advisor, result = _run_gate(advisor_result)

        lifecycle.find_or_create_instance.assert_not_called()
        inst, msgs = result
        assert inst is None
        content = msgs[0].content
        assert content.split('\n')[0].startswith('[SKILL-ADVISOR DENIED] ')
        assert '[SKILL-ADVISOR SUGGESTION] action=add_context' in content
        assert 'hint: name the failing test module' in content
        assert 'retry_task: Run tests/test_skill_advisor.py and list every failing assertion.' in content
        # child_runner treats a leading '[SYSTEM ERROR' as a failed child — never that.
        assert not content.lstrip().startswith('[SYSTEM ERROR')


# ===========================================================================
# 3. Advanced mode + timeout/error → fallback to basic keyword match
# ===========================================================================


class TestAdvisorFallback:

    def test_exception_falls_back_to_basic_match(self):
        # run_skill_advisor raises → gate catches and treats as ambiguous.
        _, pool, lifecycle, mock_advisor, result = _run_gate(advisor_result=None, advisor_raises=True)

        # Advisor was attempted (raised), so it WAS called.
        assert mock_advisor.call_count == 1

        # Instance still allocated (fallback proceeds as if basic mode).
        lifecycle.find_or_create_instance.assert_called_once()

        # Fallback path: resolve_load_skill_pairs (basic keyword match) was ACTUALLY called,
        # NOT the advisor's recommendations. The injected skill body is the basic one.
        pool.skill_manager.resolve_load_skill_pairs.assert_called_once()
        sys_msg = lifecycle.initialize_conversation.call_args.args[1]
        assert '# basic-keyword-match-skill' in sys_msg.content

    def test_ambiguous_verdict_falls_back_to_basic_match(self):
        advisor_result = SkillAdvisorResult(
            verdict='ambiguous',
            reason='no [VERDICT] marker found',
            recommended_skills=[],
            task_notes='',
        )
        _, pool, lifecycle, mock_advisor, result = _run_gate(advisor_result)

        assert mock_advisor.call_count == 1
        lifecycle.find_or_create_instance.assert_called_once()
        # Fallback used basic keyword match (resolve_load_skill_pairs), not advisor skills.
        pool.skill_manager.resolve_load_skill_pairs.assert_called_once()
        sys_msg = lifecycle.initialize_conversation.call_args.args[1]
        assert '# basic-keyword-match-skill' in sys_msg.content


# ===========================================================================
# 4. Basic mode → advisor never called
# ===========================================================================


class TestBasicModeSkipsAdvisor:

    def test_basic_mode_never_invokes_advisor(self):
        advisor_result = SkillAdvisorResult(verdict='approve')
        _, pool, lifecycle, mock_advisor, result = _run_gate(advisor_result, auto_skill_mode='basic')

        # The gate condition (auto_skill_mode == "advanced") is False → no advisor.
        assert mock_advisor.call_count == 0

        # Still allocates and uses basic keyword matching (resolve_load_skill_pairs).
        lifecycle.find_or_create_instance.assert_called_once()
        pool.skill_manager.resolve_load_skill_pairs.assert_called_once()
        sys_msg = lifecycle.initialize_conversation.call_args.args[1]
        assert '# basic-keyword-match-skill' in sys_msg.content


# ===========================================================================
# 4b. None mode → no auto-matched skills; Self-Augmentation + explicit lists preserved
# ===========================================================================


class TestNoneMode:
    """auto_skill_mode == "none" disables system-injected auto-matched skills:
    no Basic keyword match, no Advanced advisor — while preserving the
    Self-Augmentation meta-skill (global toggle) and caller-explicit skill lists."""

    def _approve(self):
        return SkillAdvisorResult(verdict='approve',
                                  reason='ok',
                                  recommended_skills=['docker-best-practices'],
                                  task_notes='')

    def test_none_auto_no_matched_skills(self):
        # "none" + AUTO (default) → no auto-matched skills at all.
        _, pool, lifecycle, mock_advisor, _ = _run_gate(self._approve(),
                                                        auto_skill_mode='none',
                                                        load_skill_value='AUTO')

        # Advisor never runs in none mode.
        assert mock_advisor.call_count == 0
        # Basic keyword match (resolve_load_skill_pairs) must NOT run for AUTO under none mode —
        # that is the observable distinguishing "none" from "basic".
        pool.skill_manager.resolve_load_skill_pairs.assert_not_called()

        sys_msg = lifecycle.initialize_conversation.call_args.args[1]
        # No matched/auto skill body injected (neither advisor nor basic fallback).
        assert '# basic-keyword-match-skill' not in sys_msg.content

    def test_none_explicit_list_still_resolves(self):
        # "none" + explicit list → caller-set skills are still resolved (preserved),
        # unlike the AUTO case above. The FakeSkillManager's resolve_load_skill_pairs is a
        # MagicMock returning a fixed (name, body) pair, so we assert it was invoked with the list.
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(),
            auto_skill_mode='none',
            load_skill_value=['docker-best-practices'],
        )

        # Advisor never runs in none mode.
        assert mock_advisor.call_count == 0
        # The explicit list is resolved literally by name (caller skills preserved).
        pool.skill_manager.resolve_load_skill_pairs.assert_called_once()
        call_args = pool.skill_manager.resolve_load_skill_pairs.call_args.args
        assert call_args[0] == ['docker-best-practices']

        sys_msg = lifecycle.initialize_conversation.call_args.args[1]
        # The resolved skill body was injected into the system message.
        assert '# basic-keyword-match-skill' in sys_msg.content

    def test_none_json_string_list_still_resolves(self):
        # "none" + JSON-encoded list string (e.g. '["docker"]', which LLMs sometimes
        # emit) → must be treated as an explicit list and resolved, NOT dropped. This
        # is the regression guard for the isinstance(list)-only bug: the value is a
        # str here, so only _is_explicit_skill_list() (JSON-decode check) can catch it.
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(),
            auto_skill_mode='none',
            load_skill_value='["docker-best-practices"]',
        )

        # Advisor never runs in none mode.
        assert mock_advisor.call_count == 0
        # The JSON-string list is resolved (passed through to resolve_load_skill_pairs, which
        # decodes it internally — same as the Basic path).
        pool.skill_manager.resolve_load_skill_pairs.assert_called_once()
        call_args = pool.skill_manager.resolve_load_skill_pairs.call_args.args
        assert call_args[0] == '["docker-best-practices"]'

        sys_msg = lifecycle.initialize_conversation.call_args.args[1]
        # The resolved skill body was injected into the system message.
        assert '# basic-keyword-match-skill' in sys_msg.content


# ===========================================================================
# 5. Recall path → advisor skipped, existing system message preserved
# ===========================================================================


class TestRecallSkipsAdvisor:

    def test_recall_of_idle_instance_skips_advisor(self):
        # Pre-existing idle instance with a valid SYSTEM conversation[0].
        existing = FakeInstance(
            agent_class='coder',
            conversation=[Message(role=SYSTEM, content='ORIGINAL SYS')],
        )
        SkillAdvisorResult(verdict='approve', recommended_skills=['docker-best-practices'])

        # The early recall check looks up pool.instances BEFORE find_or_create_instance,
        # so the existing instance MUST be registered there for the advisor to be skipped.
        sm = FakeSkillManager(['docker-best-practices'])
        pool = FakePool(sm, auto_skill_mode='advanced')
        pool.instances['worker1'] = existing

        lifecycle = FakeLifecycle(pool)
        # Recall: reuse=True, session_was_loaded=False → _is_recall True (real logic at line 2903).
        # NOTE: side_effect already set in FakeLifecycle; a plain return_value does NOT override it.
        # Reconfigure the mock to return the existing instance as a recall (no side_effect).
        lifecycle.find_or_create_instance = MagicMock(return_value=(existing, True, False))

        engine = _build_engine(pool, lifecycle)
        args = {'task': 'do it', 'context': '', 'load_skill': 'AUTO'}

        def _record_advisor(*a, **kw):
            pool.order.append('advisor')
            return SkillAdvisorResult(verdict='approve')

        with patch('agent_cascade.skills.advisor.run_skill_advisor', side_effect=_record_advisor) as mock_advisor:
            engine._create_and_run_agent(
                agent_class='coder',
                instance_name='worker1',
                args=args,
                caller='maine',
                nest_depth=0,
                force_fresh=False,
            )

        # Recall detected BEFORE the advisor → advisor never invoked.
        assert mock_advisor.call_count == 0

        # The recall path still allocates (reuses) but NEVER runs the advisor.
        lifecycle.find_or_create_instance.assert_called_once()
        # No "advisor" event recorded — the early recall check skipped it.
        assert 'advisor' not in pool.order

        # The existing system message is preserved verbatim (no rebuild, no skill injection).
        sys_msg = lifecycle.initialize_conversation.call_args.args[1]
        assert sys_msg is existing.conversation[0]
        assert sys_msg.content == 'ORIGINAL SYS'


# ===========================================================================
# 6. load_skill value normalization (regression: LLM passes '["AUTO"]' string)
# ===========================================================================


class TestLoadSkillNormalization:
    """The gate must normalize the many shapes an LLM can emit for load_skill
    into ONE gate-mode token (AUTO / NONE / EXPLICIT) before comparing modes. The
    original bug: a JSON-encoded list string like '["AUTO"]' failed the old
    ``== "AUTO"`` comparison, so the advisor silently never ran. The fix must not
    over-correct: a list of explicit skill names is EXPLICIT and must NOT trigger
    the advisor. Each scenario asserts only whether the advisor was invoked (the
    single observable that distinguishes AUTO from NONE/EXPLICIT)."""

    def _approve(self):
        return SkillAdvisorResult(verdict='approve', reason='ok', recommended_skills=[], task_notes='')

    # ── AUTO variants → advisor runs ────────────────────────────────────────

    def test_plain_auto_string_runs_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(self._approve(), load_skill_value='AUTO')
        assert mock_advisor.call_count == 1

    def test_json_encoded_auto_list_string_runs_advisor(self):
        # The actual bug: LLM emitted the JSON string '["AUTO"]'.
        _, pool, lifecycle, mock_advisor, _ = _run_gate(self._approve(), load_skill_value='["AUTO"]')
        assert mock_advisor.call_count == 1

    def test_python_auto_list_runs_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(self._approve(), load_skill_value=['AUTO'])
        assert mock_advisor.call_count == 1

    def test_explicit_skill_list_skips_advisor(self):
        # A multi-element list of skill names is EXPLICIT, not a mode. The advisor
        # must NOT run — the caller already named the skills it wants.
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(),
            load_skill_value=['docker-best-practices', 'httpx-connection-pooling'],
        )
        assert mock_advisor.call_count == 0

    def test_single_element_explicit_list_skips_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(), load_skill_value=['docker-best-practices'])
        assert mock_advisor.call_count == 0

    def test_json_string_explicit_list_skips_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(), load_skill_value='["docker-best-practices"]')
        assert mock_advisor.call_count == 0

    def test_auto_plus_extras_list_runs_advisor(self):
        # A list CONTAINING the AUTO token means "auto + extras" → advisor runs.
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(), load_skill_value=['AUTO', 'docker-best-practices'])
        assert mock_advisor.call_count == 1

    def test_json_string_auto_plus_extras_runs_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(), load_skill_value='["AUTO", "docker-best-practices"]')
        assert mock_advisor.call_count == 1

    # ── NONE variants → advisor does NOT run ────────────────────────────────

    def test_plain_none_string_skips_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(self._approve(), load_skill_value='NONE')
        assert mock_advisor.call_count == 0

    def test_json_encoded_none_list_string_skips_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(self._approve(), load_skill_value='["NONE"]')
        assert mock_advisor.call_count == 0

    def test_python_none_list_skips_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(self._approve(), load_skill_value=['NONE'])
        assert mock_advisor.call_count == 0


# ===========================================================================
# 7. load_skill omitted → falls back to default_load_skill_mode
# ===========================================================================


class TestLoadSkillDefaultFallback:
    """When args has no 'load_skill' key, the gate uses
    pool.settings.default_load_skill_mode as the value."""

    def _approve(self):
        return SkillAdvisorResult(verdict='approve', reason='ok', recommended_skills=[], task_notes='')

    def test_default_auto_runs_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(),
            default_load_skill_mode='AUTO',
            load_skill_value=_OMIT_LOAD_SKILL,
        )
        assert mock_advisor.call_count == 1

    def test_default_none_skips_advisor(self):
        _, pool, lifecycle, mock_advisor, _ = _run_gate(
            self._approve(),
            default_load_skill_mode='NONE',
            load_skill_value=_OMIT_LOAD_SKILL,
        )
        assert mock_advisor.call_count == 0


# ===========================================================================
# 8. Skill-usage telemetry invariants (init vs recall; no double-count)
# ===========================================================================


class TestSkillUsageTelemetryInvariants:
    """Guard the skill-usage recording invariants: init path records, recall does not,
    and self-augmentation is counted exactly once per instance."""

    def _approve(self):
        return SkillAdvisorResult(verdict='approve', reason='ok', recommended_skills=[], task_notes='')

    def test_init_path_records_self_augmentation_once(self):
        """Fresh init: core records self-aug; the restore/runner helper does NOT re-run,
        so the instance's self-aug is counted exactly once."""
        tel = MagicMock()
        _, pool, lifecycle, _, _ = _run_gate(
            self._approve(),
            load_skill_value='AUTO',
            telemetry=tel,
        )
        # Self-augmentation recorded exactly once on the init path.
        self_aug_calls = [
            c for c in tel.record_skills_loaded.call_args_list
            if list(c.args[1]) == ['self-augmentation'] and c.args[2] == 'self-augmentation'
        ]
        assert len(self_aug_calls) == 1, f"expected exactly 1 self-aug record, got {len(self_aug_calls)}"

    def test_recall_path_never_records_skills(self):
        """Recall of an idle instance must NOT call record_skills_loaded at all."""
        existing = FakeInstance(
            agent_class='coder',
            conversation=[Message(role=SYSTEM, content='ORIGINAL SYS')],
        )
        sm = FakeSkillManager(['docker-best-practices'])
        pool = FakePool(sm)
        tel = MagicMock()
        pool.telemetry = tel
        pool.instances['worker1'] = existing

        lifecycle = FakeLifecycle(pool)
        # Recall: reuse=True, session_was_loaded=False → _is_recall True.
        lifecycle.find_or_create_instance = MagicMock(return_value=(existing, True, False))
        engine = _build_engine(pool, lifecycle)
        args = {'task': 'do it', 'context': '', 'load_skill': 'AUTO'}

        with patch('agent_cascade.skills.advisor.run_skill_advisor',
                   side_effect=lambda **kw: SkillAdvisorResult(verdict='approve')) as mock_advisor:
            engine._create_and_run_agent(
                agent_class='coder',
                instance_name='worker1',
                args=args,
                caller='maine',
                nest_depth=0,
                force_fresh=False,
            )

        # Recall detected before the advisor → advisor never invoked.
        assert mock_advisor.call_count == 0
        # No skill-usage recording on the recall path.
        tel.record_skills_loaded.assert_not_called()


# ===========================================================================
# 9. Gate freshness — the gate's count check uses a fresh skill list at run time
# ===========================================================================


class TestGateFreshness:
    """The gate must refresh the skill list (cache-respecting) BEFORE computing
    should_run_advisor, so its ``len(get_skill_names()) > 0`` "nothing to recommend"
    short-circuit sees FRESH data. Regression guard for the case where the registry
    is empty at gate time but a new skill was added on disk + cache invalidated:
    the advisor must NOT be skipped."""

    def _approve(self):
        return SkillAdvisorResult(verdict='approve', reason='ok', recommended_skills=[], task_notes='')

    def test_gate_refreshes_before_count_check(self, tmp_path):
        """Registry empty at gate time (fresh install / cleared cache) but a new skill is
        on disk with the cache invalidated → _ensure_discovered() re-scans, the count check
        sees the fresh skill, and the advisor is NOT skipped."""
        from agent_cascade.skills.manager import SkillManager

        # New skill exists on disk.
        b_dir = tmp_path / 'skill-b'
        b_dir.mkdir()
        (b_dir / 'SKILL.md').write_text('---\nname: skill-b\ndescription: second skill\n---\nbody B\n',
                                        encoding='utf-8')

        # Real SkillManager with an EMPTY registry at gate time, cache invalidated so a
        # re-scan is forced (simulates fresh install / cleared cache).
        sm = SkillManager()
        sm._skill_paths = [tmp_path]  # _ensure_discovered() needs paths to scan
        sm.invalidate_cache()
        assert sm.get_skill_names() == []  # registry is empty before the gate runs

        pool = FakePool(sm, auto_skill_mode='advanced', default_load_skill_mode='AUTO')
        lifecycle = FakeLifecycle(pool)
        engine = _build_engine(pool, lifecycle)
        args = {'task': 'do it', 'context': '', 'load_skill': 'AUTO'}

        with patch('agent_cascade.skills.advisor.run_skill_advisor',
                   side_effect=lambda **kw: self._approve()) as mock_advisor:
            engine._create_and_run_agent(
                agent_class='coder',
                instance_name='worker1',
                args=args,
                caller='maine',
                nest_depth=0,
                force_fresh=False,
            )

        # The gate's refresh re-scanned disk → registry now has the fresh skill.
        assert 'skill-b' in sm.get_skill_names()
        # Because the count check saw a fresh non-empty list, the advisor was NOT skipped.
        assert mock_advisor.call_count == 1
