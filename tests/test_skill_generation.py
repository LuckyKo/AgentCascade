"""Comprehensive test suite for auto-skill generation (Phase 3).

Covers:
  - Unit: validation (valid, invalid, edge cases)
  - Unit: registration (new skill, duplicate, triggers in registry)
  - Unit: self-match (pass at 0.3, fail below 0.3)
  - Unit: matcher trigger indexing
  - Integration: full propose → validate → promote flow
  - Integration: rate limiting
  - Integration: hot-reload (new skill discoverable after registration)
"""

import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

# Ensure the project root is on sys.path so imports resolve correctly
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from agent_cascade.agent_instance import AgentState
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, USER, Message
from agent_cascade.settings import (AUTO_SKILL_EXTRA_TURNS, AUTO_SKILL_MIN_TURNS, AUTO_SKILL_PROMOTION_THRESHOLD,
                                    CANDIDATE_MIN_RATINGS, DEFAULT_LOAD_SKILL_MODE, LOAD_SKILL_NONE)
from agent_cascade.skills.manager import SkillManager
from agent_cascade.skills.matcher import SkillMatcher, skill_frontmatter_text
from agent_cascade.skills.parser import parse_frontmatter
from agent_cascade.skills.validator import validate_skill

# ===========================================================================
# S6 (BUG_0345) flipped ENABLE_STACK_SWAP to True by default, which turns on the
# run-loop turn-boundary identity gate (engine/run_loop.py:137-143). This suite's
# pool doubles (MagicMock) lack the real .instances mapping that gate reads, so the
# gate's `instance is not pool.instances.get(name)` check is always True and the run
# breaks before the in-loop auto-skill trigger fires. Disable the flag (read live) to
# take the pre-S6 code path — matches the _disable_stack_swap_gate fixture in the 9
# other pool-double test files. (S6 sweep missed this file; see BUG_0345 S6 note.)
# ===========================================================================


@pytest.fixture(autouse=True)
def _disable_stack_swap_gate(monkeypatch):
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)


# ===========================================================================
# Helpers — skill content factory
# ===========================================================================


def _uid():
    """Generate a short unique suffix for parallel test isolation."""
    return uuid.uuid4().hex[:8]


def _make_skill_content(
    name: str = 'test-skill',
    description: str = 'A skill for testing purposes with enough characters',
    triggers: list = None,
    body: str = None,
    source: str = 'auto-generated',
    generated_by: str = 'coder',
    generated_from_task: str = 'Write a test skill',
):
    """Build a valid SKILL.md content string."""
    if triggers is None:
        triggers = ['test', 'skill']
    if body is None:
        body = ('## Instructions\n\n'
                'Follow these steps carefully to complete the task. '
                'This body has enough characters to pass validation.\n\n'
                '1. Step one\n2. Step two\n3. Step three\n')
    fm = {
        'name': name,
        'description': description,
        'source': source,
        'triggers': triggers,
        'generated_by': generated_by,
        'generated_from_task': generated_from_task,
    }
    yaml_block = yaml.dump(fm, default_flow_style=False)
    return f"---\n{yaml_block}---\n\n{body}"


def _isolate_metrics(manager, tmp_path, reset=False):
    """Point a manager's metrics file at a temp path (avoid clobbering production).

    When ``reset`` is True the in-memory metrics dict is also emptied so the
    production skills-metrics.json (loaded at __init__) cannot leak real ratings
    into tests. Intended as the body of an autouse fixture: call it, then ``yield``.
    """
    manager._metrics_file = tmp_path / 'skills-metrics.json'
    if reset:
        with manager._metrics_lock:
            manager._metrics = {}


def _cleanup_test_artifacts():
    """No-op legacy sweep of shared test artifacts (kept for backward compatibility).

    Historically this blanket-deleted the SHARED CWD-relative trees
    ``agents/global/pending-skills/``, ``candidates/`` and ``skills/``. That was an xdist
    race: a sibling worker (or Defender) could hold a freshly-written file → WinError 32 /
    Permission denied, while the manager's own writes were already redirected to a unique
    per-test ``tmp_path`` (see ``fresh_manager``). Since every write root is now isolated to
    ``tmp_path`` (auto-cleaned by pytest), there is nothing production to sweep — so this is
    intentionally empty. See [[xdist-shared-tree-test-isolation]] and
    plans/test_isolation_AUDIT_PLAN.md §3.3.
    """
    return


# ===========================================================================
# Shared fixture: fresh SkillManager with guaranteed cleanup
# ===========================================================================


@pytest.fixture(autouse=True)
def fresh_manager(tmp_path):
    """Create a fresh SkillManager and clean up test artifacts after each test.

    CRITICAL: redirect ``_metrics_file`` to a temp path. ``SkillManager.__init__`` loads the
    REAL agents/global/skills-metrics.json into memory and defaults ``_metrics_file`` to it, so
    any test that triggers a metrics flush (load counts, ratings, or prune_stale_metrics via
    evaluate_candidates) would otherwise clobber the production file. Tests that need their own
    isolated path still set ``manager._metrics_file`` explicitly (which simply overrides this);
    tests that derive a tree from ``Path(manager._metrics_file).parent`` now get a temp dir,
    which is the intended isolation behavior.
    """
    _cleanup_test_artifacts()                      # legacy sweep of any pre-existing shared artifacts (harmless)
    manager = SkillManager()
    manager._metrics_file = tmp_path / 'skills-metrics.json'
    # Isolate ALL THREE skill roots to a unique per-test tmp dir. tmp_path is function-scoped and
    # unique even across xdist workers, so no two tests share a tree → the shared-tree race disappears.
    base = tmp_path / 'agents' / 'global'
    manager._pending_dir = base / 'pending-skills'
    manager._candidates_dir = base / 'candidates'
    manager._production_skills_dir = base / 'skills'
    yield manager
    _cleanup_test_artifacts()


# ===========================================================================
# 1. Unit: Validation — agent_cascade.skills.validator
# ===========================================================================


class TestValidation:
    """Tier 1 structural validation and Tier 2 self-match."""

    def test_valid_skill_passes(self):
        content = _make_skill_content()
        passed, errors = validate_skill(content, 'test-skill', set())
        assert passed, f"Expected pass, got errors: {errors}"

    def test_valid_skill_with_task_text_passes(self):
        content = _make_skill_content(generated_from_task='Write a test skill for validation')
        passed, errors = validate_skill(content, 'test-skill', set(), task_text='Write a test skill')
        assert passed, f"Expected pass, got errors: {errors}"

    def test_invalid_name_uppercase(self):
        content = _make_skill_content(name='TestSkill')
        passed, errors = validate_skill(content, 'TestSkill', set())
        assert not passed
        assert len(errors) > 0

    def test_invalid_name_starts_with_digit(self):
        content = _make_skill_content(name='1test-skill')
        passed, errors = validate_skill(content, '1test-skill', set())
        assert not passed
        assert len(errors) > 0

    def test_invalid_name_empty(self):
        content = _make_skill_content(name='')
        passed, errors = validate_skill(content, '', set())
        assert not passed
        assert len(errors) > 0

    def test_missing_description(self):
        content = _make_skill_content(description='')
        passed, errors = validate_skill(content, 'test-skill', set())
        assert not passed
        assert len(errors) > 0

    def test_short_description(self):
        content = _make_skill_content(description='Short')
        passed, errors = validate_skill(content, 'test-skill', set())
        assert not passed
        assert len(errors) > 0

    def test_empty_triggers(self):
        content = _make_skill_content(triggers=[])
        passed, errors = validate_skill(content, 'test-skill', set())
        assert not passed
        assert len(errors) > 0

    def test_missing_triggers(self):
        raw = ('---\n'
               'name: test-skill\n'
               'description: A skill for testing purposes with enough characters\n'
               '---\n\n'
               '## Instructions\n\n'
               'Follow these steps carefully to complete the task. '
               'This body has enough characters to pass validation.\n\n'
               '1. Step one\n2. Step two\n3. Step three\n')
        passed, errors = validate_skill(raw, 'test-skill', set())
        assert not passed
        assert len(errors) > 0

    def test_frontmatter_error_is_actionable(self):
        """The validator error for a frontmatter that both strict AND lenient parsing reject must
        surface the YAML reason / actionable guidance instead of the bare 'No valid YAML frontmatter
        found'. (BUG_0018: the original unescaped-colon input now parses via the lenient fallback —
        see test_colon_in_value_now_parses; this test keeps covering the still-invalid case with a
        block the tolerant fallback recovers NOTHING from — a tab-started garbage line that strict
        rejects and lenient skips as unrecognized, yielding {}.)"""
        raw = ('---\n'
               '\tgarbage with no colon at all\n'
               '---\n\n'
               '## Instructions\n\n'
               'Follow these steps carefully to complete the task. '
               'This body has enough characters to pass validation.\n\n'
               '1. Step one\n2. Step two\n3. Step three\n')
        passed, errors = validate_skill(raw, 'test-skill', set())
        assert not passed
        fm_errors = [e for e in errors if 'No valid YAML frontmatter found' in e]
        assert fm_errors, f"expected frontmatter error, got: {errors}"
        msg = fm_errors[0]
        # The actionable hint must always be present...
        assert 'unescaped' in msg, f"frontmatter error should carry the quoting hint, got: {msg!r}"
        # ...AND the underlying YAML reason must actually be surfaced (not just the static hint).
        # Without this check the test would pass even if _frontmatter_failure_reason regressed to ''.
        # PyYAML's exact wording for a tab-started line drifts across versions ("cannot start any
        # token" in 6.x, "could not start any token" in 5.x), so assert on the stable core substring
        # 'token' — still fails if the reason is empty or regresses to a non-YAML string.
        assert 'token' in msg, \
            f"frontmatter error should include the YAML reason, got: {msg!r}"

    def test_colon_in_value_now_parses(self):
        """BUG_0018 positive: the BUG_0017 trigger input (unescaped colon in generated_from_task)
        now parses via the lenient fallback with the value intact."""
        raw = ('---\n'
               'name: test-skill\n'
               'generated_from_task: Fix X: do Y properly\n'
               'description: A skill for testing purposes with enough characters\n'
               '---\n\nBody text here.\n')
        fm, body = parse_frontmatter(raw)
        assert fm.get('generated_from_task') == 'Fix X: do Y properly'
        assert fm.get('name') == 'test-skill'

    def test_validate_skill_accepts_colon_in_generated_from_task(self):
        """BUG_0018 integration: a fully valid skill whose generated_from_task contains colons must
        pass the frontmatter stage (no 'No valid YAML frontmatter found' error)."""
        raw = ('---\n'
               'name: test-skill\n'
               'description: A skill for testing purposes with enough characters\n'
               'triggers:\n'
               '  - test\n'
               '  - skill\n'
               'generated_from_task: Fix X: do Y properly (todo.md:125)\n'
               '---\n\n'
               '## Instructions\n\n'
               'Follow these steps carefully to complete the task. '
               'This body has enough characters to pass validation.\n\n'
               '1. Step one\n2. Step two\n3. Step three\n')
        passed, errors = validate_skill(raw, 'test-skill', set())
        assert passed, f"expected pass, got errors: {errors}"
        assert 'No valid YAML frontmatter found' not in str(errors)

    def test_colon_in_value_does_not_emit_matcher_dict_garbage(self):
        """BUG_0018 guard for plan §7: when the fallback recovers frontmatter (colon in a scalar
        field), triggers must be list[str] so the matcher's ' '.join never renders dict reprs."""
        raw = ('---\n'
               'name: test-skill\n'
               'description: A skill for testing purposes with enough characters\n'
               'triggers:\n'
               '  - trigger one\n'
               '  - plain item\n'
               'generated_from_task: Fix X: do Y properly\n'
               '---\n\nBody text here.\n')
        fm, _ = parse_frontmatter(raw)
        triggers = fm.get('triggers')
        assert isinstance(triggers, list), f"expected list of str, got {type(triggers)}: {triggers!r}"
        assert all(isinstance(t, str) for t in triggers), f"non-str trigger leaked: {triggers!r}"
        text = skill_frontmatter_text(
            fm.get('name', ''), fm.get('description', ''), triggers)
        assert '{' not in text, f"dict repr leaked into matcher text: {text!r}"

    def test_duplicate_name(self):
        content = _make_skill_content(name='test-skill')
        passed, errors = validate_skill(content, 'test-skill', {'test-skill'})
        assert not passed
        assert len(errors) > 0

    def test_body_too_short(self):
        content = _make_skill_content(body='Short body')
        passed, errors = validate_skill(content, 'test-skill', set())
        assert not passed
        assert len(errors) > 0

    def test_file_too_large(self):
        content = _make_skill_content(body='X ' * 20000)
        passed, errors = validate_skill(content, 'test-skill', set())
        assert not passed
        assert len(errors) > 0


# ===========================================================================
# 1b. Unit: Triggers item types (BUG_0019)
# ===========================================================================

# Raw-string fixture: a block-list item with an unescaped colon parses SUCCESSFULLY into a
# one-key dict ('- fix parser: do Y' -> {'fix parser': 'do Y'}), so safe_load never raises and
# the BUG_0018 lenient fallback never sees it. Built as a raw string (NOT via _make_skill_content,
# which yaml.dumps and would quote the value, defeating the repro).
_COLON_TRIGGER_SKILL = (
    '---\n'
    'name: colon-trigger-skill\n'
    'description: A skill whose trigger list contains an unescaped colon item\n'
    'source: auto-generated\n'
    'triggers:\n'
    '  - fix parser: do Y\n'
    '  - plain item\n'
    '---\n'
    '\n'
    '## Instructions\n\n'
    'Follow these steps carefully to complete the task. '
    'This body has enough characters to pass validation.\n'
)


class TestTriggersItemTypes:
    """BUG_0019 (root-caused): a colon trigger item parses as a one-key dict under strict YAML;
    _normalize_frontmatter now coerces it to the 'key: value' string, so validation accepts it."""

    def test_block_list_colon_trigger_coerced_and_accepted(self):
        passed, errors = validate_skill(_COLON_TRIGGER_SKILL, 'colon-trigger-skill', set())
        assert passed, f"coerced colon trigger must be accepted, got: {errors}"
        assert not [e for e in errors if 'must be strings' in e]

    def test_colon_trigger_coerced_validates_without_crash(self):
        # Exercises the Tier 2 self-match join (validator.py) with task_text non-empty.
        # Pre-BUG_0019 this raised TypeError inside validate_skill; post-fix it coerces and passes.
        passed, errors = validate_skill(
            _COLON_TRIGGER_SKILL, 'colon-trigger-skill', set(), task_text='fix the parser to do Y')
        assert passed is True, f"expected pass after coercion, got: {errors}"


# ===========================================================================
# 2. Unit: Registration — SkillManager.register_skill_from_content
# ===========================================================================


class TestRegistration:
    """Test dynamic skill registration from content."""

    def test_new_skill_registers_successfully(self, fresh_manager):
        name = f"new-test-skill-{_uid()}"
        content = _make_skill_content(name=name)
        success, errors = fresh_manager.register_skill_from_content(content)
        assert success, f"Registration failed: {errors}"
        assert name in fresh_manager._skills_registry

    def test_duplicate_skill_becomes_candidate(self, fresh_manager):
        """Re-proposing an existing name is an upgrade proposal: it registers as a
        live-serving candidate (agents/global/candidates/), not a hard duplicate failure."""
        name = f"duplicate-test-skill-{_uid()}"
        content = _make_skill_content(name=name)
        success1, _ = fresh_manager.register_skill_from_content(content)
        assert success1
        content2 = _make_skill_content(name=name)
        success2, errors = fresh_manager.register_skill_from_content(content2)
        assert success2, f'upgrade proposal should register as candidate: {errors}'
        reg = fresh_manager._skills_registry.get(name)
        assert reg is not None and 'candidates' in reg['file_path']

    def test_triggers_stored_in_registry(self, fresh_manager):
        triggers = ['pytest', 'unit-test', 'mocking']
        name = f"triggers-test-skill-{_uid()}"
        content = _make_skill_content(name=name, triggers=triggers)
        fresh_manager.register_skill_from_content(content)
        reg = fresh_manager._skills_registry.get(name)
        assert reg is not None
        assert reg.get('triggers') == triggers

    def test_triggers_returned_by_get_all_metadata(self, fresh_manager):
        triggers = ['pytest', 'unit-test', 'mocking']
        name = f"test-metadata-triggers-skill-{_uid()}"
        content = _make_skill_content(name=name, triggers=triggers)
        fresh_manager.register_skill_from_content(content)
        all_meta = fresh_manager.get_all_metadata()
        found = [m for m in all_meta if m['name'] == name]
        assert len(found) == 1
        assert found[0].get('triggers') == triggers

    def test_register_returns_advisory_warnings_on_success(self, fresh_manager):
        """BUG_0017: register_skill_from_content must propagate validate_skill's
        non-blocking warnings on success (previously dropped via `return True, []`)."""
        name = f"warn-prop-test-skill-{_uid()}"
        # Generic triggers sharing only a couple tokens with the wordy task → advisory band.
        content = _make_skill_content(
            name=name,
            description='Generic workflow for handling queued message delivery',
            triggers=['queue processing', 'message batching', 'push'],
            generated_from_task=('Finish the Telegram bridge push-model implementation (todo.md:125): '
                                 'engine/core.py pre-reflection push + run_agent_unified.py post-run push '
                                 'deduped by instance._tg_pushed, via TelegramBridgeSupervisor.notify_user.'),
        )
        success, messages = fresh_manager.register_skill_from_content(content)
        assert success, f"registration should succeed: {messages}"
        self_match_msgs = [m for m in messages if 'Self-match score' in m]
        assert len(self_match_msgs) == 1, f"expected one advisory self-match warning, got: {messages}"
        assert 'advisory, non-blocking' in self_match_msgs[0]


# ===========================================================================
# 3. Unit: Self-Match — Tier 2 validation via SkillMatcher
# ===========================================================================


class TestSelfMatch:
    """Validate that self-match scoring works correctly."""

    def test_matching_skill_scores_above_threshold(self):
        content = _make_skill_content(
            name='pytest-testing',
            description='Writing pytest unit tests with fixtures and mocking',
            triggers=['pytest', 'unit test', 'test fixture', 'mock'],
            generated_from_task='Write pytest unit tests for the parser',
        )
        passed, errors = validate_skill(content,
                                        'pytest-testing',
                                        set(),
                                        task_text='Write pytest unit tests for the parser module')
        assert passed, f"Self-match should pass: {errors}"

    def test_non_matching_skill_scores_below_threshold(self):
        """BUG_0183: a zero-overlap skill now registers with an advisory warning,
        not a hard-reject. The gate still fires (warning present), it just no longer blocks."""
        content = _make_skill_content(
            name='docker-containers',
            description='Managing Docker containers and orchestration',
            triggers=['docker', 'container', 'kubernetes', 'pod'],
            generated_from_task='Write pytest unit tests for the parser',
        )
        passed, messages = validate_skill(content,
                                        'docker-containers',
                                        set(),
                                        task_text='Write pytest unit tests for the parser module')
        assert passed, f"zero-overlap skill must now register (advisory), got: {messages}"
        assert any('shares NO vocabulary' in m for m in messages), \
            f"expected zero-overlap advisory warning, got: {messages}"

    def test_self_match_threshold_is_0_3(self):
        assert AUTO_SKILL_PROMOTION_THRESHOLD == 0.3

    def test_generalized_skill_passes_with_advisory_warning(self):
        """BUG_0017 repro: a valid, on-topic skill with generic triggers that shares only a
        couple of tokens with a wordy generating task must PASS (advisory warning), not be
        hard-rejected. Verified score band: overlap=1, new score ~0.077 < 0.3 → advisory."""
        content = _make_skill_content(
            name='dedup-flag',
            description='Deliver push notifications once per run using an idempotent delivery flag',
            triggers=['dedup flag', 'push once per run', 'idempotent delivery'],
            generated_from_task=(
                'Finish the Telegram bridge push-model implementation (todo.md:125): engine/core.py '
                'pre-reflection push + run_agent_unified.py post-run push deduped by '
                'instance._tg_pushed, via TelegramBridgeSupervisor.notify_user.'),
        )
        passed, messages = validate_skill(content, 'dedup-flag', set(), task_text=(
            'Finish the Telegram bridge push-model implementation (todo.md:125): engine/core.py '
            'pre-reflection push + run_agent_unified.py post-run push deduped by '
            'instance._tg_pushed, via TelegramBridgeSupervisor.notify_user.'))
        assert passed, f"Generalized skill must pass with advisory warning, got: {messages}"
        # No self-match entry in the (returned) messages — only warnings are returned on pass.
        assert not any('Self-match' in m and 'NO vocabulary' in m for m in messages), \
            f"self-match hard-reject leaked into pass path: {messages}"
        # The advisory warning IS present (validate_skill returns warnings on pass).
        assert any('Self-match score' in m and 'advisory, non-blocking' in m for m in messages), \
            f"expected advisory self-match warning, got: {messages}"

    def test_zero_overlap_now_advisory(self):
        """BUG_0183: a genuinely unrelated skill (ZERO shared tokens with the task)
        now registers with an advisory warning, not a hard-reject."""
        content = _make_skill_content(
            name='docker-containers',
            description='Managing Docker containers and orchestration',
            triggers=['docker', 'container', 'kubernetes', 'pod'],
            generated_from_task='Write pytest unit tests for the parser module',
        )
        passed, messages = validate_skill(content, 'docker-containers', set(),
                                          task_text='Write pytest unit tests for the parser module')
        assert passed, f"zero-overlap skill must now register (advisory), got: {messages}"
        assert any('shares NO vocabulary' in m for m in messages), \
            f"expected zero-overlap advisory message, got: {messages}"
        assert any('advisory, non-blocking' in m for m in messages), \
            f"warning must be marked advisory/non-blocking, got: {messages}"

    def test_advisory_message_lists_missing_task_terms(self):
        """The advisory warning must name at least one actually-missing task token (actionable)."""
        task = ('Finish the Telegram bridge push-model implementation (todo.md:125): engine/core.py '
                'pre-reflection push + run_agent_unified.py post-run push deduped by '
                'instance._tg_pushed, via TelegramBridgeSupervisor.notify_user.')
        content = _make_skill_content(
            name='dedup-flag',
            description='Deliver push notifications once per run using an idempotent delivery flag',
            triggers=['dedup flag', 'push once per run', 'idempotent delivery'],
            generated_from_task=task,
        )
        passed, messages = validate_skill(content, 'dedup-flag', set(), task_text=task)
        assert passed, f"Expected pass (advisory band), got: {messages}"
        advisory = [m for m in messages if 'advisory, non-blocking' in m]
        assert advisory, f"expected an advisory self-match warning, got: {messages}"
        # At least one actually-missing task token must be named (verified missing set is non-empty).
        import re as _re
        _token_re = _re.compile(r'[a-zA-Z0-9_]+(?:[-][a-zA-Z0-9_]+)*')
        query_tokens = set(_token_re.findall(task.lower()))
        skill_text = 'dedup-flag Deliver push notifications once per run using an idempotent delivery flag dedup flag push once per run idempotent delivery'
        skill_keywords = set(_token_re.findall(skill_text.lower()))
        missing = query_tokens - skill_keywords
        assert missing, 'fixture must have missing task tokens for this assertion to be meaningful'
        assert any(tok in advisory[0] for tok in sorted(missing)[:8]), \
            f"advisory warning should list a missing task token; missing={sorted(missing)[:8]}, msg={advisory[0]!r}"


# ===========================================================================
# 4. Unit: Matcher trigger indexing
# ===========================================================================


class TestMatcherTriggerIndexing:
    """Verify that triggers are tokenized and indexed by SkillMatcher."""

    def test_triggers_are_tokenized_and_indexed(self):
        matcher = SkillMatcher()
        meta = [
            {
                'name': 'pytest-testing',
                'description': 'Writing pytest unit tests',
                'triggers': ['pytest', 'unit test', 'mock', 'fixture'],
            },
        ]
        matcher.build_index(meta)
        assert 'pytest' in matcher._field_index
        assert 'mock' in matcher._field_index
        assert 'fixture' in matcher._field_index

    def test_trigger_keywords_enable_matching(self):
        matcher = SkillMatcher()
        meta = [
            {
                'name': 'unique-skill-name',
                'description': 'Something unrelated to the query',
                'triggers': ['quantum', 'physics', 'particles'],
            },
        ]
        matcher.build_index(meta)
        results = matcher.match('quantum physics particles')
        assert len(results) > 0
        assert results[0][0] == 'unique-skill-name'

    def test_triggers_included_with_name_and_description(self):
        matcher = SkillMatcher()
        meta = [
            {
                'name': 'only-triggers-match',
                'description': 'xyz abc',
                'triggers': ['hello', 'world'],
            },
        ]
        matcher.build_index(meta)
        results = matcher.match('hello world')
        assert len(results) > 0
        assert results[0][0] == 'only-triggers-match'

    def test_build_index_ignores_non_string_trigger_items(self):
        """BUG_0019: a dict trigger item must be dropped, not str()-ed or joined (TypeError)."""
        matcher = SkillMatcher()
        meta = [
            {
                'name': 'colon-trigger-skill',
                'description': 'd',
                'triggers': [{'fix parser': 'do Y'}, 'plain item'],
            },
        ]
        matcher.build_index(meta)  # must not raise TypeError pre-fix
        assert 'plain' in matcher._field_index
        for key in matcher._field_index:
            assert '{' not in key and "'" not in key and '}' not in key, (
                f"index key {key!r} looks like str()-coerced dict repr; sanitisation must drop "
                f"non-string items, not coerce them")

    def test_one_bad_skill_does_not_abort_index_build(self):
        """BUG_0019: one corrupt skill must not truncate the whole index (pre-fix TypeError
        aborted build_index mid-loop, silently killing matching for every later skill)."""
        matcher = SkillMatcher()
        meta = [
            {'name': 'first-good', 'description': 'zzz alpha', 'triggers': ['alpha', 'beta']},
            {'name': 'bad-skill', 'description': 'd',
             'triggers': [{'fix parser': 'do Y'}, 'plain item']},
            {'name': 'last-good', 'description': 'www omega', 'triggers': ['omega', 'delta']},
        ]
        matcher.build_index(meta)  # must not raise pre-fix
        assert 'alpha' in matcher._field_index, "first good skill's keywords missing"
        assert 'omega' in matcher._field_index, (
            "last good skill's keywords missing — index build aborted before completing the loop")

    def test_quoted_colon_trigger_still_passes_and_indexes(self):
        """BUG_0019 over-rejection guard: a well-formed quoted-colon trigger (the form the error
        message recommends) must still pass validation and still be indexed."""
        content = (
            '---\n'
            'name: quoted-colon-skill\n'
            'description: A skill with a properly quoted colon trigger\n'
            'source: auto-generated\n'
            'triggers:\n'
            '  - "fix parser: do Y"\n'
            '---\n'
            '\n'
            '## Instructions\n\n'
            'Follow these steps carefully to complete the task. '
            'This body has enough characters to pass validation.\n'
        )
        passed, errors = validate_skill(content, 'quoted-colon-skill', set())
        assert passed, f"quoted colon trigger must not be over-rejected: {errors}"

        matcher = SkillMatcher()
        meta = [
            {'name': 'quoted-colon-skill', 'description': 'd',
             'triggers': ['fix parser: do Y']},
        ]
        matcher.build_index(meta)
        assert 'fix' in matcher._field_index
        assert 'parser' in matcher._field_index

    def test_build_index_clean_list_str_triggers(self):
        """§7.4 guard: build_index on metadata whose triggers is list[str] produces the expected
        inverted index (the normalization contract the bandage deletion relies on)."""
        matcher = SkillMatcher()
        meta = [
            {'name': 'clean-skill', 'description': 'does things', 'triggers': ['alpha', 'beta']},
        ]
        matcher.build_index(meta)
        # G+C3 field index: keyword -> {skill_name: frozenset(fields)}; a trigger-only
        # match records the 'trig' field.
        assert set(matcher._field_index.get('alpha', {})) == {'clean-skill'}
        assert matcher._field_index['alpha']['clean-skill'] == frozenset({'trig'})
        assert set(matcher._field_index.get('beta', {})) == {'clean-skill'}
        assert matcher._field_index['beta']['clean-skill'] == frozenset({'trig'})

    def test_build_index_atomic_swap_on_failure(self, caplog):
        """BUG_0020: a build failure must leave the PREVIOUS index intact (atomic swap),
        not a cleared/partial one that silently disables all skill matching.

        Pre-fix, build_index cleared self._inverted_index at the top and filled it in
        place — a mid-build exception left a partial index (or empty on first build).
        This test injects a metadata entry whose .get() raises (the per-skill try/except
        inside the loop cannot see this: the failure is outside its protection scope),
        so the exception propagates to the caller and the swap never happens.
        FAILS pre-fix (index left partial/empty); passes post-fix (old index untouched).
        """
        import logging as _logging

        matcher = SkillMatcher()
        # Seed a known-good previous index.
        matcher.build_index([{'name': 'prev-skill', 'description': 'gamma delta',
                              'triggers': ['gamma', 'delta']}])
        assert set(matcher._field_index.get('gamma', {})) == {'prev-skill'}

        class _ExplodingMeta(dict):
            def get(self, key, default=None):
                if key == 'name' and self:  # first call inside the loop body
                    raise RuntimeError('simulated metadata corruption')
                return super().get(key, default)

        with caplog.at_level(_logging.WARNING, logger='agent_cascade_logger'):
            try:
                matcher.build_index([_ExplodingMeta({'name': 'poison', 'description': 'x'})])
            except RuntimeError:
                pass  # expected — the backstop in _rebuild_index would catch it there

        # Atomic contract: the previous index must be fully intact after the failed build.
        assert set(matcher._field_index.get('gamma', {})) == {'prev-skill'}, \
            'failed build corrupted/replaced the previous index (non-atomic clear-then-fill)'
        assert 'poison' not in str(matcher._field_index), \
            'partial data from a failed build leaked into the shared index'

    def test_rebuild_index_unexpected_failure_logged_at_warning(self, caplog):
        """BUG_0020: _rebuild_index's backstop catch must log at >= WARNING, not DEBUG.

        The per-skill isolation inside build_index handles malformed entries; a failure
        OUTSIDE that scope (here: get_all_metadata itself raising) is caught by the
        backstop in SkillManager._rebuild_index. Pre-fix that catch logged at DEBUG —
        disabled in normal operation — so every index-build failure was invisible and
        the 30s safety-net timer repeated the silent failure forever.
        FAILS pre-fix (no WARNING record); passes post-fix.
        """
        import logging as _logging

        from agent_cascade.skills.manager import SkillManager

        sm = SkillManager()
        # Force the backstop path: metadata retrieval fails before build_index runs.
        with patch.object(SkillManager, 'get_all_metadata',
                          side_effect=RuntimeError('simulated metadata corruption')):
            with caplog.at_level(_logging.WARNING, logger='agent_cascade_logger'):
                sm._rebuild_index()  # must NOT raise — the backstop swallows + logs

        warnings = [r for r in caplog.records if r.levelno >= _logging.WARNING
                    and 'Failed to rebuild matcher index' in r.getMessage()]
        assert warnings, \
            'expected a WARNING-level log from _rebuild_index on build failure (DEBUG-only is invisible)'

    def test_skill_frontmatter_text_clean_triggers(self):
        """§7.4 guard: skill_frontmatter_text on list[str] triggers is the plain 'name desc a b'."""
        assert skill_frontmatter_text('my-name', 'my desc', ['a', 'b']) == 'my-name my desc a b'


# ===========================================================================
# 5. Integration: Full propose → validate → promote flow
# ===========================================================================


class TestProposeValidatePromote:
    """End-to-end flow: create skill content → register → validate → promote."""

    def test_full_flow_with_promotion(self, fresh_manager):
        name = f"integration-test-skill-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Integration test skill for the auto-skill generation system',
            triggers=['integration', 'test', 'auto-skill'],
            generated_from_task='Test the full skill generation pipeline',
        )

        success, errors = fresh_manager.register_skill_from_content(
            content,
            source='auto-generated',
            task_text='Test the full skill generation pipeline',
            auto_promote=True,
        )
        assert success, f"Flow failed: {errors}"

        assert name in fresh_manager._skills_registry

        # Assert against the manager's isolated production root (set by fresh_manager), NOT the
        # CWD-relative shared tree — under xdist that tree is no longer where this test promotes.
        target = fresh_manager._production_skills_dir / name / 'SKILL.md'
        assert target.exists(), f"Skill was not promoted to {target.parent}/"

        reg = fresh_manager._skills_registry[name]
        assert name in reg['file_path']

    def test_full_flow_without_promotion(self, fresh_manager):
        name = f"integration-test-skill-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Integration test skill for the auto-skill generation system',
            triggers=['integration', 'test', 'auto-skill'],
            generated_from_task='Test the full skill generation pipeline',
        )

        success, _ = fresh_manager.register_skill_from_content(
            content,
            source='auto-generated',
            task_text='Test the full skill generation pipeline',
            auto_promote=False,
        )
        assert success

        assert name in fresh_manager._skills_registry

        reg = fresh_manager._skills_registry[name]
        assert 'pending-skills' in reg['file_path']

    def test_duplicate_in_full_flow(self, fresh_manager):
        """Re-proposing an existing skill name is now an UPGRADE proposal (candidate flow),
        not a hard duplicate failure: it registers as a live-serving candidate in
        agents/global/candidates/ and triggers the decision gate immediately."""
        name = f"integration-test-skill-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Integration test skill for the auto-skill generation system',
            triggers=['integration', 'test', 'auto-skill'],
            generated_from_task='Test the full skill generation pipeline',
        )

        success1, _ = fresh_manager.register_skill_from_content(content, auto_promote=True)
        assert success1

        content2 = _make_skill_content(
            name=name,
            description='Duplicate integration test skill',
            triggers=['integration', 'test'],
            generated_from_task='Test again',
        )
        success2, errors = fresh_manager.register_skill_from_content(content2, auto_promote=True)
        assert success2, f'Upgrade proposal should register as candidate: {errors}'
        reg = fresh_manager._skills_registry[name]
        assert 'candidates' in reg['file_path'], 'second registration must land in the candidates dir'


# ===========================================================================
# 6. Integration: Rate limiting
# ===========================================================================


class TestRateLimiting:
    """Rate limiting: second proposal in same session rejected."""

    def test_second_proposal_flag_mechanism(self, fresh_manager):
        """First proposal sets flag, second checks flag."""
        name1 = f"test-rate-limit-skill-1-{_uid()}"
        name2 = f"test-rate-limit-skill-2-{_uid()}"
        content1 = _make_skill_content(
            name=name1,
            description='First skill for rate limiting test',
            triggers=['rate', 'limit', 'first'],
            generated_from_task='Create first skill',
        )
        content2 = _make_skill_content(
            name=name2,
            description='Second skill for rate limiting test',
            triggers=['rate', 'limit', 'second'],
            generated_from_task='Create second skill',
        )

        success1, _ = fresh_manager.register_skill_from_content(content1, task_text='Create first skill')
        assert success1

        success2, _ = fresh_manager.register_skill_from_content(content2, task_text='Create second skill')
        assert success2

        assert name1 in fresh_manager._skills_registry
        assert name2 in fresh_manager._skills_registry

    def test_rate_limit_flag_on_agent_instance(self):
        """BUG_0318 A3: the one-shot ``_auto_skill_proposed`` flag must block the gate.

        The old body only round-tripped a MagicMock attribute and asserted nothing about
        production, leaving the True -> blocked path (the one-shot guard at
        ``engine/auto_skill.py:53-54``) untested. This drives the REAL ``_auto_skill_gates_met``
        helper: with every other gate satisfied, a flagged instance must return ``False``.
        The positive control (identical instance, flag False -> ``True``) proves the block is
        the sole decider, so the assertion is not vacuous.
        """
        import threading
        from unittest.mock import MagicMock

        from agent_cascade.agent_instance import PoolSettings
        from agent_cascade.execution_engine import ExecutionEngine

        pool = MagicMock()
        pool.skill_manager = MagicMock()                       # gate 1: not None
        ps = PoolSettings()
        ps.auto_skill_enabled = True                           # gate 2: enabled
        ps.default_load_skill_mode = 'AUTO'                    # gate 3: not LOAD_SKILL_NONE
        ps.auto_skill_min_turns = 5                            # gate 4: current_turn 6 > 5
        pool.settings = ps

        engine = MagicMock(spec=ExecutionEngine)
        engine.pool = pool
        # Bind the REAL gate: a bare spec-MagicMock would auto-mock it truthy and bypass
        # the gate entirely (see .agent_lessons/magicmock-spec-hides-new-methods.md).
        engine._auto_skill_gates_met = ExecutionEngine._auto_skill_gates_met.__get__(engine, ExecutionEngine)

        class _Inst:
            def __init__(self, proposed):
                self._current_turn = 6
                self._compression_lock = threading.RLock()
                self._auto_skill_proposed = proposed

        # One-shot guard: a flagged instance blocks the gate.
        assert engine._auto_skill_gates_met(_Inst(True)) is False
        # Control: identical instance with the flag clear passes, proving the flag is what blocks.
        assert engine._auto_skill_gates_met(_Inst(False)) is True

    def test_pending_file_cleaned_on_validation_failure(self, fresh_manager):
        """Pending file should be removed when validation fails."""
        name = f"test-rate-limit-skill-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='x',
            triggers=['test'],
            generated_from_task='Create skill',
        )
        success, _ = fresh_manager.register_skill_from_content(content)
        assert not success

        # Assert against the isolated pending dir where register_skill_from_content actually
        # wrote/cleaned up (set by fresh_manager), NOT the CWD-relative shared tree.
        pending_root = fresh_manager._pending_dir
        if pending_root.exists():
            for entry in list(pending_root.iterdir()):
                skill_file = entry / 'SKILL.md'
                if skill_file.exists():
                    fm, _ = parse_frontmatter(skill_file.read_text())
                    assert fm.get('name') != name


# ===========================================================================
# 7. Integration: Hot-reload
# ===========================================================================


class TestHotReload:
    """New skill discoverable after registration without restart."""

    def test_new_skill_discoverable_after_registration(self, fresh_manager):
        name = f"test-hot-reload-skill-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Skill for testing hot-reload discovery',
            triggers=['hot-reload', 'discovery', 'dynamic'],
            generated_from_task='Test hot-reload skill discovery',
        )

        success, _ = fresh_manager.register_skill_from_content(
            content,
            task_text='Test hot-reload skill discovery',
        )
        assert success

        results = fresh_manager.match_skills('hot-reload discovery dynamic')
        assert len(results) > 0
        assert any(n == name for n, _ in results)

        all_meta = fresh_manager.get_all_metadata()
        names = [m['name'] for m in all_meta]
        assert name in names

    def test_index_rebuilt_after_registration(self, fresh_manager):
        name = f"test-hot-reload-skill-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Skill for testing hot-reload discovery',
            triggers=['hot-reload', 'discovery', 'dynamic'],
            generated_from_task='Test hot-reload skill discovery',
        )

        fresh_manager.register_skill_from_content(
            content,
            task_text='Test hot-reload skill discovery',
        )

        assert name in fresh_manager._matcher._field_index
        assert 'discovery' in fresh_manager._matcher._field_index

    def test_promoted_skill_matchable_via_manager(self, fresh_manager):
        name = f"test-hot-reload-skill-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Skill for testing hot-reload discovery',
            triggers=['hot-reload', 'discovery', 'dynamic'],
            generated_from_task='Test hot-reload skill discovery',
        )

        fresh_manager.register_skill_from_content(
            content,
            task_text='Test hot-reload skill discovery',
            auto_promote=True,
        )

        results = fresh_manager.match_skills('hot-reload discovery')
        assert len(results) > 0
        top_name = results[0][0]
        assert top_name == name


# ===========================================================================
# 8. Integration: call_agent return path — rollback + notice injection
# ===========================================================================


class TestCallAgentReturn:
    """Verify that auto-skill rollback and notice injection work correctly
    on the call_agent return path (execution_engine._create_and_run_agent)."""

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _make_conversation(self, length: int):
        """Build a conversation list of *length* dict messages."""
        return [{'role': 'assistant' if i % 2 else 'user', 'content': f"msg {i}"} for i in range(length)]

    def _make_inst(self, fresh_manager, conv_len: int = 5):
        """Create a mock instance and preload skill-creator in the manager."""
        inst = MagicMock()
        inst.conversation = self._make_conversation(conv_len)
        inst._auto_skill_proposed = False
        inst.state = 'IDLE'
        fresh_manager._skills_registry['skill-creator'] = {
            'name': 'skill-creator',
            'file_path': 'agents/global/skills/skill-creator/SKILL.md',
            '_parsed_data': {
                'body': 'Create a reusable skill.'
            },
        }
        return inst

    # ------------------------------------------------------------------ #
    # Qualification gates (pure method: no conversation/flag mutation)
    # ------------------------------------------------------------------ #

    def test_returns_none_when_auto_skill_proposed(self, fresh_manager):
        """_auto_skill_proposed flag set → qualification returns None (one-shot)."""
        inst = self._make_inst(fresh_manager)
        inst._auto_skill_proposed = True
        prompt = fresh_manager.auto_skill_qualifies(inst, AUTO_SKILL_MIN_TURNS + 1)
        assert prompt is None

    def test_returns_none_when_turns_below_threshold(self, fresh_manager):
        """Turns effectuated <= AUTO_SKILL_MIN_TURNS → None (gate is turns-based)."""
        inst = self._make_inst(fresh_manager)
        prompt = fresh_manager.auto_skill_qualifies(inst, AUTO_SKILL_MIN_TURNS)
        assert prompt is None

    def test_fires_on_turns_not_tool_calls(self, fresh_manager):
        """Gate fires on turns > N (tool-call gate removed). The pure method
        returns the built prompt and does NOT set the one-shot flag — that is
        core.py's job after a successful trigger."""
        inst = self._make_inst(fresh_manager)
        prompt = fresh_manager.auto_skill_qualifies(inst, AUTO_SKILL_MIN_TURNS + 1)
        assert isinstance(prompt, str) and prompt
        # Pure method: flag must NOT be set by the qualification itself.
        assert not inst._auto_skill_proposed

    def test_gate_independent_of_match_score(self, fresh_manager):
        """A strong keyword match no longer blocks the gate (match condition removed)."""
        inst = self._make_inst(fresh_manager)
        # Register a skill that will strongly match "Write a test"
        fresh_manager._skills_registry['test-writing'] = {
            'name': 'test-writing',
            'file_path': 'agents/global/skills/test-writing/SKILL.md',
            'triggers': ['test', 'write'],
        }
        fresh_manager._matcher.build_index(list(fresh_manager._skills_registry.values()))
        prompt = fresh_manager.auto_skill_qualifies(inst, AUTO_SKILL_MIN_TURNS + 1)
        # The match must NOT prevent firing — the prompt is built.
        assert isinstance(prompt, str) and prompt

    def test_returns_none_when_skill_creator_missing(self, fresh_manager):
        """skill-creator not in registry → None."""
        inst = self._make_inst(fresh_manager)
        del fresh_manager._skills_registry['skill-creator']
        prompt = fresh_manager.auto_skill_qualifies(inst, AUTO_SKILL_MIN_TURNS + 1)
        assert prompt is None

    def test_qualification_does_not_mutate_conversation(self, fresh_manager):
        """Pure contract: qualifying does not append anything to the conversation."""
        inst = self._make_inst(fresh_manager)
        original_len = len(inst.conversation)
        prompt = fresh_manager.auto_skill_qualifies(inst, AUTO_SKILL_MIN_TURNS + 1)
        assert isinstance(prompt, str) and prompt
        assert len(inst.conversation) == original_len


# ===========================================================================
# Rollback Tail Sync — pool/JSONL consistency after rollback
# ===========================================================================


class TestRollbackTailSync:
    """Verify that _rollback_instance keeps pool conversation and JSONL logger
    in sync — both in the simple case and after compression markers exist.

    Covers the auto-skill rollback flow:
      1. Build conversation of known length  →  snapshot
      2. Append extra messages               →  more turns
      3. Rollback to snapshot                →  truncation
      4. Inject notice into last message     →  content-only modification
    """

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _build_conv(self, n: int):
        """Build a conversation with SYSTEM + n alternating USER/ASSISTANT pairs."""
        from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message

        conv = [Message(role=SYSTEM, content='You are a test agent')]
        for i in range(n):
            conv.append(Message(role=USER, content=f"User message {i}"))
            conv.append(Message(role=ASSISTANT, content=f"Assistant reply {i}"))
        return conv

    def _write_jsonl(self, path: str, messages):
        """Write a JSONL file with metadata header + message lines."""
        import json
        with open(path, 'w', encoding='utf-8') as f:
            f.write(
                json.dumps({
                    'metadata': {
                        'agent_class': 'coder',
                        'instance_name': 'test-sync',
                        'start_timestamp': '2026-01-01T00:00:00',
                        'current_log_path': path,
                    }
                }) + '\n')
            for m in messages:
                d = m.model_dump() if hasattr(m, 'model_dump') else dict(role=m.role, content=m.content)
                f.write(json.dumps(d, ensure_ascii=False) + '\n')

    def _read_jsonl_messages(self, path: str) -> list:
        """Read message dicts from a JSONL file (skip metadata/events)."""
        import json
        msgs = []
        with open(path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and 'metadata' not in item and 'event' not in item:
                    msgs.append(item)
        return msgs

    def _count_jsonl_tail(self, path: str) -> int:
        """Count messages after the last compression marker in a JSONL file."""
        from agent_cascade.logger.tail_sync_check import _count_jsonl_tail
        tail_count, _, _ = _count_jsonl_tail(path)
        return tail_count

    def _count_pool_tail(self, conv: list) -> int:
        """Count messages after the last compression marker in a pool conversation."""
        from agent_cascade.agent_pool import AgentPool
        from agent_cascade.logger.tail_sync_check import _count_pool_tail
        last_marker = AgentPool.find_last_marker(conv)
        return _count_pool_tail(conv, last_marker)

    # ------------------------------------------------------------------ #
    # Tests
    # ------------------------------------------------------------------ #

    def test_rollback_truncates_jsonl_logger(self, tmp_path):
        """Rollback with sync_logger=True truncates JSONL to match pool length.

        Flow:
          1. Create pool + logger with known conversation
          2. Append extra messages to both pool and JSONL
          3. Rollback to original length
          4. Verify JSONL message count == pool conversation count
        """
        from agent_cascade.agent_pool import AgentPool
        from agent_cascade.llm.schema import ASSISTANT, USER, Message

        # Step 1: Build initial conversation (SYS + 4 pairs = 9 messages)
        conv = self._build_conv(4)  # 9 messages
        assert len(conv) == 9

        # Create a real AgentPool (minimal)
        pool = AgentPool(llm_cfg={})
        inst = pool.create_instance('test-sync', 'coder')
        inst.conversation = list(conv)

        # Get logger and sync it
        log_inst = pool.get_logger('test-sync', 'coder')
        assert log_inst.log_path

        # Use the actual logger path (not our temp one) for the test
        test_jsonl = log_inst.log_path

        # Write initial state to logger
        self._write_jsonl(test_jsonl, conv)

        # Load history into logger's internal state so truncate_to works correctly
        log_inst.load_history_from_file()

        # Step 2: Append 3 extra messages to pool
        extra = [
            Message(role=USER, content='Extra user 1'),
            Message(role=ASSISTANT, content='Extra assistant 1'),
            Message(role=USER, content='Extra user 2'),
        ]
        inst.conversation.extend(extra)
        assert len(inst.conversation) == 12

        # Append same to JSONL logger
        log_inst.update_history(extra)

        # Verify JSONL has 12 messages
        jsonl_msgs = self._read_jsonl_messages(test_jsonl)
        assert len(jsonl_msgs) == 12

        # Step 3: Rollback to original length (9)
        removed = pool._rollback_instance(
            'test-sync',
            target_length=9,
            sync_logger=True,
            tail_sync_check=True,
        )
        assert removed == 3, f"Expected 3 removed, got {removed}"

        # Step 4: Verify pool has 9 messages
        assert len(inst.conversation) == 9

        # Step 5: Verify JSONL also has 9 messages
        jsonl_msgs_after = self._read_jsonl_messages(test_jsonl)
        assert len(jsonl_msgs_after) == 9, \
            f"JSONL has {len(jsonl_msgs_after)} messages, expected 9"

        # Step 6: Verify tail sync holds
        from agent_cascade.logger.tail_sync_check import check_tail_sync
        in_sync, pool_tail, jsonl_tail = check_tail_sync('test-sync', inst.conversation, test_jsonl)
        assert in_sync, f"Tail sync failed: pool_tail={pool_tail}, jsonl_tail={jsonl_tail}"

    def test_rollback_noop_paths_log_reason_and_return_zero(self, tmp_path):
        """BUG_0466: the silent no-op rollback paths must log a reason AND return 0.

        Guards the reliability fix without changing behavior:
          - Part A: a real rollback trims the JSONL logger by N and clears the
            stale working-set caches (_cached_messages / _cached_llm_messages).
          - Part B: an empty-conversation no-op returns 0 for a logged reason.
          - Part C: a pop_count<=0 / at-floor no-op returns 0 for a logged reason.

        Uses a direct log-capture handler on agent_cascade.log.logger. A fresh
        agent_cascade_logger carries NOTSET level, so under pytest its effective
        level follows the (usually WARNING) root and logger.info() would be
        filtered before reaching any handler — hence we lower its level for the
        capture window and restore it in finally.
        """
        import logging

        from agent_cascade.agent_pool import AgentPool
        from agent_cascade.llm.schema import ASSISTANT, USER, Message
        from agent_cascade.log import logger as ac_logger

        class _Capture(logging.Handler):
            def __init__(self):
                super().__init__(level=logging.DEBUG)
                self.records = []

            def emit(self, record):
                self.records.append(record)

        cap = _Capture()
        _orig_level = ac_logger.level
        ac_logger.addHandler(cap)
        ac_logger.setLevel(logging.DEBUG)
        try:
            # ---------- Part A: real rollback trims JSONL by N + clears caches ----------
            conv = self._build_conv(4)  # SYSTEM + 4 USER/ASSISTANT pairs = 9 messages
            assert len(conv) == 9

            pool = AgentPool(llm_cfg={})
            inst = pool.create_instance('test-sync', 'coder')
            inst.conversation = list(conv)

            log_inst = pool.get_logger('test-sync', 'coder')
            assert log_inst.log_path
            test_jsonl = log_inst.log_path

            self._write_jsonl(test_jsonl, conv)
            log_inst.load_history_from_file()

            extra = [
                Message(role=USER, content='Extra user 1'),
                Message(role=ASSISTANT, content='Extra assistant 1'),
                Message(role=USER, content='Extra user 2'),
            ]
            inst.conversation.extend(extra)
            assert len(inst.conversation) == 12
            log_inst.update_history(extra)

            # Seed the working-set caches with stale content so the post-rollback
            # "cleared" assertions are non-vacuous: they prove the rollback cleared
            # them rather than them being empty to begin with.
            inst._cached_messages = list(inst.conversation)
            inst._cached_llm_messages = list(inst.conversation)
            assert len(inst._cached_messages) == 12
            assert len(inst._cached_llm_messages) == 12

            removed = pool._rollback_instance(
                'test-sync',
                target_length=9,
                sync_logger=True,
                tail_sync_check=True,
            )
            assert removed == 3, f"Expected 3 removed, got {removed}"
            assert len(inst.conversation) == 9

            jsonl_msgs_after = self._read_jsonl_messages(test_jsonl)
            assert len(jsonl_msgs_after) == 9, \
                f"JSONL has {len(jsonl_msgs_after)} messages, expected 9"

            # Real rollback must drop the stale working-set caches.
            assert len(inst._cached_messages) == 0, \
                '_cached_messages not cleared after a real rollback'
            assert len(inst._cached_llm_messages) == 0, \
                '_cached_llm_messages not cleared after a real rollback'

            # ---------- Part B: empty-conversation no-op -> 0, reason logged ----------
            cap.records.clear()  # isolate the reason assertion to this call
            inst.conversation = []
            removed = pool._rollback_instance('test-sync', pop_count=3)
            assert removed == 0, f"Empty-conversation no-op should return 0, got {removed}"
            assert any(
                'no-op' in r.getMessage() and 'empty' in r.getMessage()
                for r in cap.records
            ), 'empty-conversation no-op reason was not logged'

            # ---------- Part C: pop_count<=0 / at-floor no-op -> 0, reason logged ----------
            cap.records.clear()  # isolate the reason assertion to this call
            inst.conversation = self._build_conv(4)  # non-empty, but nothing to remove
            removed = pool._rollback_instance('test-sync', pop_count=0)
            assert removed == 0, f"pop_count<=0 no-op should return 0, got {removed}"
            assert any(
                'no-op' in r.getMessage() and 'nothing to remove' in r.getMessage()
                for r in cap.records
            ), 'nothing-to-remove no-op reason was not logged'
        finally:
            ac_logger.removeHandler(cap)
            ac_logger.setLevel(_orig_level)

    def test_rollback_tail_sync_after_compression(self, tmp_path):
        """Rollback after compression: tail counts match between pool and JSONL.

        Flow:
          1. Build conversation with a compression marker
          2. Append extra messages past the marker
          3. Rollback to before the extra messages
          4. Verify pool tail == JSONL tail (both count messages after marker)
        """
        from agent_cascade.agent_pool import AgentPool
        from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message
        from agent_cascade.prompts.dna import COMPRESSION_MARKER

        jsonl_path = str(tmp_path / 'test_rollback_comp.jsonl')

        # Step 1: Build conversation with compression marker
        # SYS + COMP + 3 pairs + 2 extra pairs = 10 messages
        conv = [
            Message(role=SYSTEM, content='You are a test agent'),
            Message(role=USER, content=COMPRESSION_MARKER + ' [compressed]'),
            Message(role=USER, content='User 0'),
            Message(role=ASSISTANT, content='Reply 0'),
            Message(role=USER, content='User 1'),
            Message(role=ASSISTANT, content='Reply 1'),
            Message(role=USER, content='User 2'),
            Message(role=ASSISTANT, content='Reply 2'),
            # Extra messages to be rolled back
            Message(role=USER, content='Extra 1'),
            Message(role=ASSISTANT, content='Extra reply 1'),
        ]
        assert len(conv) == 10

        # Write JSONL
        self._write_jsonl(jsonl_path, conv)

        # Create pool + instance
        pool = AgentPool(llm_cfg={})
        inst = pool.create_instance('test-sync-comp', 'coder')
        inst.conversation = list(conv)

        # Get logger
        log_inst = pool.get_logger('test-sync-comp', 'coder')
        test_jsonl = log_inst.log_path

        # Write initial state
        self._write_jsonl(test_jsonl, conv)

        # Load history into logger's internal state so truncate_to works correctly
        log_inst.load_history_from_file()

        # Verify: pool tail (after marker) = 8, JSONL tail = 8
        pool_tail_before = self._count_pool_tail(inst.conversation)
        jsonl_tail_before = self._count_jsonl_tail(test_jsonl)
        assert pool_tail_before == 8, f"pool_tail_before={pool_tail_before}"
        assert jsonl_tail_before == 8, f"jsonl_tail_before={jsonl_tail_before}"

        # Step 2: Rollback to remove the 2 extra messages (target_length=8)
        removed = pool._rollback_instance(
            'test-sync-comp',
            target_length=8,
            sync_logger=True,
            tail_sync_check=True,
        )
        assert removed == 2, f"Expected 2 removed, got {removed}"

        # Step 3: Verify pool has 8 messages
        assert len(inst.conversation) == 8

        # Step 4: Verify JSONL has 8 messages and marker is preserved
        jsonl_msgs = self._read_jsonl_messages(test_jsonl)
        assert len(jsonl_msgs) == 8, f"JSONL has {len(jsonl_msgs)}, expected 8"
        marker_present = any(
            isinstance(m.get('content', ''), str) and m['content'].startswith(COMPRESSION_MARKER) for m in jsonl_msgs)
        assert marker_present, 'Compression marker missing from JSONL after rollback'

        # Step 5: Verify tail counts match (both should be 6 = 8 - 1 marker - 1 SYS)
        pool_tail_after = self._count_pool_tail(inst.conversation)
        jsonl_tail_after = self._count_jsonl_tail(test_jsonl)
        assert pool_tail_after == 6, f"pool_tail_after={pool_tail_after}"
        assert jsonl_tail_after == 6, f"jsonl_tail_after={jsonl_tail_after}"

        # Step 6: Tail sync check passes
        from agent_cascade.logger.tail_sync_check import check_tail_sync
        in_sync, pt, jt = check_tail_sync('test-sync-comp', inst.conversation, test_jsonl)
        assert in_sync, f"Tail sync failed: pool_tail={pt}, jsonl_tail={jt}"


# ===========================================================================
# 8b. In-loop auto-skill trigger — engine loop integration (plan §5.3)
# ===========================================================================


class TestInLoopTrigger:
    """The in-loop trigger replaces the post-run two-run helper: at NATURAL
    COMPLETION (an assistant turn with no tool call, reported by _post_turn_checks)
    it qualifies, snapshots the task output, injects the reflection prompt into
    BOTH conversation targets (R3), and resets the loop budget. Tests drive the
    REAL ExecutionEngine.run() with a stubbed LLM; settings AUTO_SKILL_MIN_TURNS /
    AUTO_SKILL_EXTRA_TURNS are patched per test so runs stay short."""

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _make_inst(max_turns, conv_len=1):
        from agent_cascade.agent_instance import AgentInstance
        inst = AgentInstance.__new__(AgentInstance)
        inst.instance_name = 'w'
        inst.agent_class = 'test_agent'
        # Single fixed task message: the real _setup_turn would prepend a system
        # message (insert_message_at_head), but our stub returns the conversation
        # as-is, so the conv stays exactly [task] until messages are committed.
        inst.conversation = [Message(role=USER, content='task')]
        inst._cached_messages = list(inst.conversation)
        inst._cached_llm_messages = list(inst.conversation)
        inst.max_turns = max_turns
        # run() transitions IDLE→RUNNING itself; starting in RUNNING trips the
        # L1 race guard (core.py raises "[BUG] ... should be IDLE").
        inst.state = AgentState.IDLE
        inst._compression_lock = threading.RLock()
        inst._state_lock = threading.RLock()
        inst._generate_cfg_override = None
        inst._turn_consumed = False
        inst._slot_release = None
        inst._slot_key = None
        inst._compression_suspended_at = 0.0
        inst._last_config_version = -1
        inst._last_token_count_conversation_length = -1
        inst._continue_saved_msg = None
        inst._auto_skill_proposed = False
        # Explicitly present for assertions: AgentInstance.__new__ bypasses the dataclass
        # default, so set it here (todo149 Change 3) rather than relying on the field default.
        inst._auto_skill_dirty_stop = False
        # run()'s Phase 3 streaming-tick path reads this (core.py:806).
        inst._streaming_responses = []
        return inst

    @staticmethod
    def _make_pool(fresh_manager,
                   tmp_path,
                   max_turns=3,
                   min_turns=2,
                   extra_turns=5,
                   auto_skill_enabled=True,
                   load_mode='AUTO',
                   with_creator=True,
                   natural_end_at=None,
                   exhaust_at=None,
                   tool_call_at=None):
        """Build an engine + instance that drives the REAL ExecutionEngine.run().

        ``natural_end_at`` controls when _post_turn_checks reports a genuine natural
        end (returns False → run() breaks). It defaults to ``max_turns`` so the agent
        "completes" on its last turn — mirroring how real agents end naturally well
        before their large max_turns budget. Callers may pass a smaller value to make
        the agent finish earlier.

        ``tool_call_at`` (default None) drives a TOOL CALL on a chosen LLM call: when set,
        on LLM call #``tool_call_at`` ``fake_llm`` yields an assistant message carrying a tool
        call and ``_execute_detected_tools`` returns True for exactly that call (False otherwise),
        so _process_response returns True → Phase 4 `continue`s (no Phase 5 that iteration). Used
        to exercise the todo149 last-turn-tool-call trigger path. For dirty-stop runs pass a large
        ``natural_end_at`` (e.g. 99) so the reflection tail exhausts its EXTRA budget and ends on a
        clean final answer (messages[-1] = last reflection reply + turn-limit notice).

        ``exhaust_at`` (default None) instead makes the run break by BUDGET EXHAUSTION at
        that turn: _post_turn_checks returns True for checks 1..(exhaust_at-1) and False
        on check exhaust_at, so no *natural* end is reported — the loop runs out of turns.
        Used to force a reflection tail's last turn to be a real final turn (final-turn
        warning + tool disable).

        The natural-end driver is a side_effect LIST: after it is exhausted (the
        reflection turns), MagicMock raises StopIteration, which run() re-raises (it only
        catches Exception) so the run generator terminates cleanly and its exit finally
        runs. See the _post_turn_checks setup below for details."""
        from agent_cascade.execution_engine import ExecutionEngine

        template = MagicMock()
        template.function_map = {'tool_a': None, 'tool_b': None}

        pool = MagicMock()
        pool.settings.auto_skill_enabled = auto_skill_enabled
        # The live-read turn gate (core.py::_try_auto_skill_extension) reads this from
        # pool.settings, not the patched module constant — set it explicitly so a bare
        # MagicMock doesn't auto-create a child mock that breaks the int comparison.
        pool.settings.auto_skill_min_turns = min_turns
        pool.settings.auto_skill_extra_turns = extra_turns
        pool.settings.default_load_skill_mode = load_mode
        pool.settings.tail_sync_check_enabled = False
        # token_budget is a new default-OFF pool setting read via _get_pool_setting; a
        # bare MagicMock auto-creates a truthy child → the token path would silently run.
        # Pin to the production default (DEFAULT_TOKEN_BUDGET=0) so turns-mode is unchanged.
        pool.settings.token_budget = 0
        # BUG_0141 follow-up: soft_turn_limit must be set explicitly. A bare MagicMock
        # auto-creates a TRUTHY child mock, which the engine reads as soft-mode ON and
        # runs the turn loop to the absolute cap (1000) instead of hard-stopping —
        # this is what broke TestInLoopTrigger after the soft turn limit landed.
        pool.settings.soft_turn_limit = False
        pool.get_template.return_value = template
        pool.is_instance_terminated.return_value = False
        pool.has_pending.return_value = False
        pool.has_messages.return_value = False
        pool.drain_queue.return_value = []
        # Real logger object (not a MagicMock): _log_messages_to_jsonl's count-based
        # delta sync reads len(log.data['history']) and appends on every
        # log_message() call. A MagicMock auto-attribute would stay truthy, making
        # the delta look non-empty every pass and double-logging committed messages.
        # tmp_path keeps the JSONL metadata write off the repo tree (test isolation).
        from agent_cascade.logger import AgentInstanceLogger
        log_inst = AgentInstanceLogger('test_agent', 'w', str(tmp_path), log_path=str(tmp_path / 'w.jsonl'))
        pool.get_logger.return_value = log_inst

        if with_creator:
            # Populate the registry via REAL discovery, not hand-registration.
            # load_full_instructions() does a direct _skills_registry.get() lookup and
            # never calls _ensure_discovered(), so a bare SkillManager() (empty registry)
            # returns None for 'skill-creator' and the trigger gate silently fails.
            # discover() scans agents/global/skills (contains skill-creator/SKILL.md,
            # relative to cwd N:\work\WD\AgentCascade). _cache_ttl=0.0 forces a scan on
            # this fresh manager so TTL/signature cache cannot short-circuit it — the
            # same pattern as test_candidate_tier_discovered_with_highest_priority.
            fresh_manager._cache_ttl = 0.0
            fresh_manager.discover([Path('agents/global/skills')])
        pool.skill_manager = fresh_manager

        engine = ExecutionEngine(pool)
        inst = TestInLoopTrigger._make_inst(max_turns)

        # Stub the turn machinery: one assistant message per LLM call, no tools.
        def fake_setup_turn(instance):
            return list(instance.conversation), [Message(role=USER, content='task')], []

        engine._setup_turn = MagicMock(side_effect=fake_setup_turn)
        engine._pre_llm_checks = MagicMock(return_value=False)
        engine._check_stop_conditions = MagicMock(return_value=False)
        engine._is_suspended_by_compression = MagicMock(return_value=False)
        # Stub the un-stubbed path pieces that would otherwise hit the real pool:
        # terminal-stop guards (MagicMock pool attrs are truthy → early exit),
        # slot acquire (auto-attribute _acquire_slot would be "present"), and the
        # stream-termination check inside the Phase 3 yield loop.
        engine._is_terminal_stop = MagicMock(return_value=False)
        engine._acquire_slot_with_logging = MagicMock(return_value=None)
        engine._check_stream_termination = MagicMock(return_value=None)
        # A generator (not a bare iterator) so run()'s `finally: gen.close()`
        # works — list_iterator has no .close().
        # Number replies by a per-call counter, NOT len(msgs): the turn-limit
        # warnings are now full user-message insertions into llm_messages, so
        # len(msgs) drifts from the iteration number. A counter keeps "reply N"
        # == "Nth LLM call" (== iteration N), which is what the snapshot/tail
        # assertions below reason about (e.g. trigger at iter 3 → last committed
        # assistant text is 'reply 2').
        _llm_call_count = {'n': 0}

        def fake_llm(inst, msgs):
            # None first = streaming tick (drives the yield path), then the turn's
            # assistant message. Mirrors a real LLM stream; run()'s Phase 3 loop
            # only appends Message/dict items to turn_output.
            _llm_call_count['n'] += 1
            n = _llm_call_count['n']
            yield None
            if tool_call_at is not None and n == tool_call_at:
                # todo149: emit a tool-call assistant message on the chosen LLM call so
                # _process_response returns True (Phase 4 `continue`s, skipping Phase 5).
                yield Message(role=ASSISTANT, content='', function_call={'name': 'tool_a', 'arguments': '{}'})
            else:
                yield Message(role=ASSISTANT, content=f"reply {n}")

        engine._call_llm_with_injection = MagicMock(side_effect=lambda inst, msgs: fake_llm(inst, msgs))
        # REAL _process_response (commits turn_output via _append_and_log_batch); its
        # tool-execution sub-path is stubbed to a no-tool answer so the loop exits
        # each iteration at Phase 5. With ``tool_call_at`` set, return True for exactly that
        # call (so _process_response → True → Phase 4 `continue`) and False otherwise — this
        # drives the todo149 last-turn-tool-call trigger path without running a real tool.
        if tool_call_at is None:
            engine._execute_detected_tools = MagicMock(return_value=False)
        else:
            _tool_exec_calls = {'n': 0}

            def _exec_tool_driver(*a, **k):
                _tool_exec_calls['n'] += 1
                return _tool_exec_calls['n'] == tool_call_at

            engine._execute_detected_tools = MagicMock(side_effect=_exec_tool_driver)
        # Natural-end driver via a COUNTER FUNCTION (not a side_effect list). Design:
        #   - Return False on check N (natural_end_at) → the agent's genuine natural
        #     completion. Because turns_available is still > 0 at that point, run() takes
        #     the `if not completed:` branch and tries the auto-skill trigger there.
        #   - Return True for EVERY check after N. This is deliberate: once the trigger
        #     fires it resets the budget to AUTO_SKILL_EXTRA_TURNS fresh turns, so the
        #     reflection tail keeps looping (completed=True) until its budget runs out —
        #     run() then terminates by normal budget exhaustion (turns_available == 0),
        #     NOT by an exception. This is important because core.py's `except Exception`
        #     CATCHES StopIteration, so a side_effect list that exhausts would be swallowed
        #     (logged + error-yielded) and the tail would die after one turn. A function
        #     that keeps returning True avoids that entirely: the tail effects exactly
        #     AUTO_SKILL_EXTRA_TURNS LLM calls before the budget-exhaustion break.
        #   - When NO trigger fires (gate failure / stop / stall / short run), the False at
        #     check N causes a plain `break` — no extension, as those tests assert.
        # ``exhaust_at`` is accepted for API symmetry but the natural-end path already ends
        # by budget exhaustion; it is unused in the current test set.
        _nend = max_turns if natural_end_at is None else natural_end_at
        _ptc_calls = {'n': 0}

        def _post_turn_checks_driver(*a, **k):
            _ptc_calls['n'] += 1
            # False only on the natural-end check; True (keep looping) everywhere else so a
            # triggered reflection tail runs its full EXTRA budget before exhausting.
            return _ptc_calls['n'] != _nend

        engine._post_turn_checks = MagicMock(side_effect=_post_turn_checks_driver)

        # CRITICAL: the AUTO_SKILL_* constants are module-level names imported into BOTH
        # core.py and skills/manager.py (independent copies). They must be patched for the
        # ENTIRE duration of the run — including every reflection turn. A generator cannot
        # hold a `with patch(...)` context across its yield, so instead we return a drain
        # callable that runs engine.run(inst) INSIDE its own patch context. The test calls
        # this once; it drives the run to completion and returns the (exhausted) generator
        # so tests can inspect state. This guarantees the min-turns gate sees `min_turns`
        # (not the default 50) on every turn, natural-end or reflection.
        def _run():
            with patch('agent_cascade.engine.auto_skill.AUTO_SKILL_MIN_TURNS', min_turns), \
                    patch('agent_cascade.engine.auto_skill.AUTO_SKILL_EXTRA_TURNS', extra_turns), \
                    patch('agent_cascade.skills.manager.AUTO_SKILL_MIN_TURNS', min_turns):
                gen = engine.run(inst)
                for _ in gen:
                    pass
                return gen

        yield engine, inst, pool, _run

    @staticmethod
    def _conv_contents(conv):
        return [m.content if isinstance(m, Message) else m.get('content', '') for m in conv]

    # ------------------------------------------------------------------ #
    # 1-4: budget reset, snapshot, no-rollback, one-shot flag
    # ------------------------------------------------------------------ #

    def test_budget_reset_off_by_one(self, fresh_manager, tmp_path):
        """Natural end at turn N resets BOTH loop locals; the run then effects exactly
        AUTO_SKILL_EXTRA_TURNS further iterations (the +1 in turns_available is
        consumed by _consume_turn before the next loop check).

        max_turns=5, natural_end_at=3 → the agent completes on iteration 3 (LLM call #3),
        the trigger fires there, and exactly EXTRA=5 reflection turns follow. Total LLM
        calls = 3 + 5 = 8."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True, 'trigger should have fired'
        # Exactly 3 (up to and including the natural-end turn) + 5 (extra) LLM calls.
        assert engine._call_llm_with_injection.call_count == 3 + 5

    def test_trigger_stashes_source_task_for_propose_skill(self, fresh_manager, tmp_path):
        """BUG_0123: the run task is stashed before the reflection prompt is injected."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        assert inst._auto_skill_source_task == 'task', (
            'source task must be captured from the conversation, not the reflection prompt')

    def test_source_task_extraction_skips_engine_notices(self):
        """Engine-injected USER messages (budget warnings, results) are not the task."""
        from agent_cascade.engine.core import ExecutionEngine

        conversation = [
            Message(role=USER, content='real task text'),
            Message(role=ASSISTANT, content='working on it'),
            Message(role=USER, content='[SYSTEM WARNING: Halfway through your turn budget. 3 left.]'),
        ]
        inst = type('I', (), {'conversation': conversation})()
        assert ExecutionEngine._last_user_task_text(inst) == 'real task text'

        only_notices = [Message(role=USER, content='[SYSTEM WARNING: Final turn.]')]
        inst2 = type('I', (), {'conversation': only_notices})()
        assert ExecutionEngine._last_user_task_text(inst2) is None

    def test_snapshot_captures_last_assistant_text(self, fresh_manager, tmp_path):
        """Snapshot is the last ASSISTANT text in the conversation at trigger time.

        At natural completion the final answer is already committed (per-iteration
        order: LLM → _process_response commits → _post_turn_checks), so the snapshot
        captures the just-completed reply — NOT a previous turn's. With max_turns=5,
        natural_end_at=3 the trigger fires after iteration 3 commits 'reply 3', so the
        snapshot must be 'reply 3' (the old budget-exhaustion design captured 'reply 2').
        """
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        assert inst._auto_skill_task_output == 'reply 3'

    def test_no_rollback_and_conversation_grows(self, fresh_manager, tmp_path):
        """No rollback: the reflection prompt + extended turns all stay in the
        conversation; pool._rollback_instance is never called."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        # No rollback: every message stays in the conversation. Natural end at turn 3 of
        # max_turns=5; the trigger resets the budget to EXTRA=5 fresh turns and the harness
        # driver keeps the tail looping until it exhausts them, so the extended last turn is
        # a real final turn. Exact layout (verified):
        #   [0] task
        #   [1] reply 1            (original)
        #   [2] reply 2            (original)
        #   [3] halfway warning    (original budget, iter1)
        #   [4] reply 3            (natural-end turn; trigger fires here)
        #   [5] reflection prompt  (injected at trigger)
        #   [6] reply 4            (extended)
        #   [7] reply 5            (extended)
        #   [8] reply 6            (extended)
        #   [9] reply 7            (extended)
        #   [10] final-turn warning (iter7 — the extended tail's last turn)
        #   [11] reply 8 + 'Turn limit reached' notice (tail exhausted its budget)
        # = 12 messages. NOTE: the 50%/90% budget warnings are SUPPRESSED during the
        # reflection extension (stale-threshold fix — they describe the already-exhausted
        # ORIGINAL budget and would otherwise print a misleading "N remaining out of
        # {extended}" text). The original-budget halfway warning at [3] still fires; only the
        # two extended-budget warnings that previously sat between replies 5/6 and 6/7 are
        # gone. We assert the exact count so a regression that drops/loses any of these real
        # messages (the rollback this test guards against) is caught.
        assert len(inst.conversation) == 12
        pool._rollback_instance.assert_not_called()

    def test_one_shot_flag(self, fresh_manager, tmp_path):
        """Trigger sets _auto_skill_proposed; a second qualification returns None."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        prompt = fresh_manager.auto_skill_qualifies(inst, AUTO_SKILL_MIN_TURNS + 1)
        assert prompt is None

    # ------------------------------------------------------------------ #
    # 5-6: tools stay enabled on the triggering turn; output return path
    # ------------------------------------------------------------------ #

    def test_tools_enabled_on_triggering_turn(self, fresh_manager, tmp_path):
        """At natural end the TRIGGERING turn is NOT a final turn: we `continue` into the
        reflection turns (we do not break), so no disabled_tools override is set on that
        turn and NO [SYSTEM WARNING: Final turn] message appears for the ORIGINAL budget.

        The harness's _post_turn_checks driver returns True after the natural end, so the
        reflection tail runs until it EXHAUSTS its EXTRA budget — meaning the extended last
        turn IS a real final turn (one final-turn warning, on the tail only). This test
        asserts that single warning is attributable to the extended tail, not the triggering
        turn: the key behavioural difference from the old budget-exhaustion design, where
        the triggering turn itself was the last one."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        # The triggering turn did not set a tool-disable override (it continued, not broke).
        override = getattr(inst, '_generate_cfg_override', None)
        if isinstance(override, dict):
            assert 'disabled_tools' not in override
        # Exactly ONE final-turn warning exists — on the extended tail's last turn (the
        # tail exhausts its budget under this harness), NOT on the triggering/original turn.
        contents = self._conv_contents(inst.conversation)
        final_warnings = [c for c in contents if '[SYSTEM WARNING: Final turn' in str(c)]
        assert len(final_warnings) == 1, \
            f'expected exactly one final-turn warning (extended tail last turn), got {len(final_warnings)}'

    def test_output_return_path(self, fresh_manager, tmp_path):
        """extract_instance_output with instance= returns the pre-reflection snapshot;
        without it, the reflection tail (last message).

        CHOOSE: assert the tail WITH a turn-limit notice. Rationale — under this harness the
        _post_turn_checks driver returns True after the natural end, so the reflection tail
        runs until it EXHAUSTS its EXTRA budget; run() then appends the 'Turn limit reached'
        notice at exit (a harness artifact of forcing budget exhaustion). The test's intent —
        the snapshot-vs-tail distinction — is preserved by asserting instance= returns the
        pre-reflection snapshot ('reply 3') while the bare call returns the extended tail
        ('reply 8', the last assistant reply) plus the turn-limit notice."""
        from agent_cascade.compression.helpers import extract_instance_output
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        with_snap = extract_instance_output(list(inst.conversation), 'w', instance=inst)
        # Snapshot taken at natural end (turn 3): the just-completed final answer.
        assert with_snap == 'reply 3'
        without_snap = extract_instance_output(list(inst.conversation), 'w')
        # Tail is the last assistant reply of the extended (reflection) turns: reply 8,
        # followed by the turn-limit notice appended when the tail exhausted its budget.
        assert without_snap.startswith('reply 8')
        assert 'Turn limit reached' in without_snap
        # The two must differ — that is the snapshot-vs-tail distinction this test guards.
        assert with_snap != without_snap

    # ------------------------------------------------------------------ #
    # 7: gate failures → no trigger, normal break (no extension)
    # ------------------------------------------------------------------ #

    def _assert_no_trigger_normal_break(self, fresh_manager, tmp_path, **kw):
        """Gate failure at natural end → no trigger, no extension, plain break.

        With max_turns=3, min_turns=2 the agent would qualify on turns but a gate blocks
        it; it still ends naturally (natural_end_at=max_turns) so the run breaks with NO
        reflection turns. We assert no trigger + no extension; the exact warning layout
        is not the point of a gate test."""
        engine, inst, pool, _run = self._make_pool(fresh_manager,
                                                   tmp_path,
                                                   max_turns=3,
                                                   min_turns=2,
                                                   extra_turns=5,
                                                   **kw).__next__()
        _run()
        assert not getattr(inst, '_auto_skill_proposed', False), 'trigger must NOT fire'
        assert engine._call_llm_with_injection.call_count == 3, 'no extension on gate failure'

    def test_gate_auto_skill_disabled(self, fresh_manager, tmp_path):
        """auto_skill_enabled=False → no trigger; normal break (no extension)."""
        self._assert_no_trigger_normal_break(fresh_manager, tmp_path, auto_skill_enabled=False)

    def test_gate_load_skill_none(self, fresh_manager, tmp_path):
        """default_load_skill_mode='NONE' → no trigger; normal break (no extension)."""
        self._assert_no_trigger_normal_break(fresh_manager, tmp_path, load_mode=LOAD_SKILL_NONE)

    def test_gate_skill_creator_missing(self, fresh_manager, tmp_path):
        """skill-creator absent from registry → no trigger; normal break (no extension)."""
        self._assert_no_trigger_normal_break(fresh_manager, tmp_path, with_creator=False)

    # ------------------------------------------------------------------ #
    # 8: the extended tail's last turn; R6 restore
    # ------------------------------------------------------------------ #

    def test_final_extended_turn_behaves_like_normal_last_turn(self, fresh_manager, tmp_path):
        """The LAST turn of the extension (turn N+EXTRA) must behave exactly like a
        normal last turn: tools disabled via _generate_cfg_override, final-turn warning
        appended, and the loop exits with turns_available == 0.

        CHOOSE: force the extra budget to exhaust. The agent naturally ends at turn 3
        (trigger fires and resets the budget to EXTRA=3 fresh turns); the harness's
        _post_turn_checks driver then returns True for every subsequent check, so the
        reflection tail keeps looping until its 3-turn budget runs out — making the extended
        last turn a REAL final turn (final-turn warning + tool disable). This is the ONLY way
        to exercise the real final-turn block on the extended last turn; if the tail ended
        naturally there would be no final-turn warning at all (see
        test_tools_enabled_on_triggering_turn)."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=3, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        assert engine._call_llm_with_injection.call_count == 3 + 3
        # Final-turn warning present exactly once (on the extended last turn only).
        contents = self._conv_contents(inst.conversation)
        warnings = [c for c in contents if '[SYSTEM WARNING: Final turn' in str(c)]
        assert len(warnings) == 1, f'expected exactly one final-turn warning, got {len(warnings)}'
        # Tool-disable override was set and then cleaned up (popped after the call).
        override = inst._generate_cfg_override
        assert isinstance(override, dict) and 'disabled_tools' not in override

    def test_max_turns_restored_after_run(self, fresh_manager, tmp_path):
        """R6: after a triggered run completes, instance.max_turns is restored to
        the pre-trigger value (no leak into the next run)."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=5, min_turns=2,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        assert inst.max_turns == 5, f'max_turns leaked: {inst.max_turns} != 5'

    # ------------------------------------------------------------------ #
    # NEW: natural-end triggering + exclusion paths + min-turns gate
    # ------------------------------------------------------------------ #

    def test_natural_end_triggers_extension(self, fresh_manager, tmp_path):
        """Agent ends at turn N (< max_turns) with no tool call → extension fires and
        the run effects exactly AUTO_SKILL_EXTRA_TURNS further LLM calls."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=50, min_turns=2,
                                                   extra_turns=5, natural_end_at=7).__next__()
        _run()
        assert inst._auto_skill_proposed is True, 'natural end must trigger the extension'
        # 7 (up to and including the natural-end turn) + 5 (extra) LLM calls.
        assert engine._call_llm_with_injection.call_count == 7 + 5

    def test_stop_exit_does_not_trigger(self, fresh_manager, tmp_path):
        """A terminal stop exit must NOT trigger the extension — even AFTER more than
        AUTO_SKILL_MIN_TURNS turns have run and Phase 5 is reached (guards the
        _is_genuine_completion terminal-stop exclusion).

        The old version of this test was tautological: it broke at the pre-LLM stop check
        before ANY turn ran, so Phase 5 (the trigger point) was never reached and the test
        passed even with the bug present. This version drives a REAL run where the agent
        completes 7 turns (> min_turns=2), then a terminal stop is set for turn 8. On turn 8
        _post_turn_checks returns False via the STOP path (line 2271); run() reaches the
        `if not completed:` branch, and _is_genuine_completion must return False there so the
        trigger is skipped. We spy on _try_auto_skill_extension to assert it was NEVER called —
        this would FAIL if the stop exclusion regressed (the spy would be called once)."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=50, min_turns=2,
                                                   extra_turns=5).__next__()
        # Drive a REAL run where the agent completes 7 turns (> min_turns=2), then on turn 8
        # _post_turn_checks reports a break via the STOP path. We mock _post_turn_checks to
        # return True for checks 1-7 (keep looping) and False on check 8 — this is the faithful
        # stand-in for "the real method took its stop path". Crucially, we ALSO set
        # _is_terminal_stop=True so that run()'s Phase-5 gate (_is_genuine_completion) sees a
        # terminal stop and EXCLUDES the trigger. The pre-LLM stop check is already stubbed to
        # False by the harness (so turns 1-7 proceed), and the post-LLM stop check at line 854
        # must not fire early — so _is_terminal_stop is a counter that flips True only after 7
        # LLM calls have completed, i.e. exactly when turn 8's Phase-5 gate runs.
        _ptc_calls = {'n': 0}

        def _stop_on_eighth(*a, **k):
            _ptc_calls['n'] += 1
            return _ptc_calls['n'] != 8  # False on check 8 → break (the stop path)

        engine._post_turn_checks = MagicMock(side_effect=_stop_on_eighth)
        # The terminal-stop flag must be False for every post-LLM stop check (line 854) on
        # turns 1-8 — otherwise run() breaks BEFORE Phase 5 and the trigger point is never
        # reached (tautological). It must become True only when Phase 5's _is_genuine_completion
        # consults it on turn 8, so the stop exclusion engages at exactly the right moment.
        # Both line 854 and Phase 5 run after LLM call N of the same iteration (line 854 first).
        # A small state machine keyed on the LLM-call count: once we've seen 8 LLM calls, the
        # FIRST _is_terminal_stop call in that iteration is line 854 (return False → reach
        # Phase 5), and the NEXT call is Phase 5's _is_genuine_completion (return True → exclude).
        _llm_seen = {'n': 0}
        _stop_state = {'latched': False}

        def _terminal_stop_gate(*a, **k):
            if _llm_seen['n'] < 8:
                return False  # turns 1-7: never a terminal stop
            # Turn 8 (or later): first call is line 854 → False; second is Phase 5 → True.
            if not _stop_state['latched']:
                _stop_state['latched'] = True
                return False  # line-854 check: let it through to Phase 5
            return True       # Phase 5's _is_genuine_completion: terminal stop active

        engine._is_terminal_stop = MagicMock(side_effect=_terminal_stop_gate)
        # Count real LLM turns so the gate flips at the right moment.
        _orig_llm = engine._call_llm_with_injection

        def _counting_llm(*a, **k):
            _llm_seen['n'] += 1
            return _orig_llm(*a, **k)

        engine._call_llm_with_injection = MagicMock(side_effect=_counting_llm)
        # Spy: assert the trigger is never reached for a stopped agent.
        spy = MagicMock(side_effect=engine._try_auto_skill_extension)
        engine._try_auto_skill_extension = spy
        _run()
        assert not getattr(inst, '_auto_skill_proposed', False), 'terminal stop must NOT trigger'
        # 7 completed turns + the stopping turn 8 = 8 LLM calls; NO extension (no EXTRA tail).
        assert engine._call_llm_with_injection.call_count == 8
        # The mechanism: the trigger was never even called (the _is_genuine_completion gate
        # short-circuited before it). This is what would fail if the stop exclusion regressed.
        spy.assert_not_called()

    def test_pure_thinking_stall_does_not_trigger(self, fresh_manager, tmp_path):
        """A pure-thinking stall exit must NOT trigger the extension — even AFTER more than
        AUTO_SKILL_MIN_TURNS turns have run and Phase 5 is reached (guards the
        _is_genuine_completion pure-thinking exclusion).

        The old version was tautological: it stalled on turn 1, which the min-turns gate
        would block anyway — so the test passed even if the stall exclusion were removed.
        This version completes 7 turns (> min_turns=2), then a pure-thinking stall fires on
        turn 8. On turn 8 _post_turn_checks returns False via the STALL path (line 2295);
        run() reaches `if not completed:`, and _is_genuine_completion must return False so the
        trigger is skipped. We spy on _try_auto_skill_extension to assert it was NEVER called —
        this would FAIL if the stall exclusion regressed."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=50, min_turns=2,
                                                   extra_turns=5).__next__()
        # Drive a REAL run: complete 7 turns (natural-end mock), then on the 8th Phase-5 check
        # report a pure-thinking stall. The harness's counter driver is replaced with one that
        # returns False on check 8; combined with _detect_pure_thinking_turn=True, _post_turn_checks
        # takes the STALL path (line 2295) — NOT the natural-completion path.
        _ptc_calls = {'n': 0}

        def _stall_on_eighth(*a, **k):
            _ptc_calls['n'] += 1
            return _ptc_calls['n'] != 8  # False on check 8 → stall break

        engine._post_turn_checks = MagicMock(side_effect=_stall_on_eighth)
        # No terminal stop (so the STOP path is not taken); the pure-thinking detector fires.
        engine._is_terminal_stop = MagicMock(return_value=False)
        engine._detect_pure_thinking_turn = MagicMock(return_value=True)
        # Spy: assert the trigger is never reached for a stalled agent.
        spy = MagicMock(side_effect=engine._try_auto_skill_extension)
        engine._try_auto_skill_extension = spy
        _run()
        assert not getattr(inst, '_auto_skill_proposed', False), 'pure-thinking stall must NOT trigger'
        # 7 completed turns + the stalling turn 8 = 8 LLM calls; NO extension (no EXTRA tail).
        assert engine._call_llm_with_injection.call_count == 8
        # The mechanism: the trigger was never even called (the _is_genuine_completion gate
        # short-circuited before it). This is what would fail if the stall exclusion regressed.
        spy.assert_not_called()

    def test_min_turns_gate_blocks_short_run(self, fresh_manager, tmp_path):
        """An agent that ends in N ≤ AUTO_SKILL_MIN_TURNS must NOT trigger — the
        min-turns gate is load-bearing under natural-end triggering."""
        # min_turns=5, natural_end_at=3 → _current_turn=3 at natural end, which is not
        # strictly greater than 5, so the gate blocks the trigger. No extension fires.
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=50, min_turns=5,
                                                   extra_turns=5, natural_end_at=3).__next__()
        _run()
        assert not getattr(inst, '_auto_skill_proposed', False), \
            'short run (N <= AUTO_SKILL_MIN_TURNS) must NOT trigger'
        # No extension: only the turns up to (and including) the natural-end turn ran.
        assert engine._call_llm_with_injection.call_count == 3

    # ------------------------------------------------------------------ #
    # todo.md:149 — last-turn tool-disable vs skill-reflection extension
    # ------------------------------------------------------------------ #
    # The agent ends NATURALLY on its exact LAST turn (turns_available == 1) with all
    # cheap extension gates passing. Pre-fix, the final-turn block disabled ALL tools
    # for that LLM call (function schema [] -> KV full reprocess #1) and the extension's
    # first reflection turn re-enabled them (schema restored -> KV full reprocess #2).
    # Post-fix, _auto_skill_gates_met() lets the final-turn block skip both the warning
    # and the tool-disable, keeping the prefix stable across the trigger boundary.

    @staticmethod
    def _trace_disabled_tools(engine):
        """Wrap engine._call_llm_with_injection to record instance._generate_cfg_override's
        disabled_tools at each LLM call (the value actually sent in the request schema)."""
        orig = engine._call_llm_with_injection
        seen = []

        def _tracer(inst, msgs):
            ovr = getattr(inst, '_generate_cfg_override', None)
            seen.append(ovr.get('disabled_tools') if isinstance(ovr, dict) else None)
            return orig(inst, msgs)

        engine._call_llm_with_injection = MagicMock(side_effect=_tracer)
        return seen

    def test_last_turn_natural_end_extension_keeps_tools_enabled(self, fresh_manager, tmp_path):
        """REGRESSION (todo.md:149): natural end on the EXACT last turn with gates passing
        must NOT disable tools for the triggering LLM call. MUST fail pre-fix (tools were
        disabled -> full reprocess) and pass post-fix."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5).__next__()  # natural_end_at defaults to max_turns
        seen = self._trace_disabled_tools(engine)
        _run()
        assert inst._auto_skill_proposed is True, 'trigger should have fired'
        # Triggering turn is LLM call #3 (turns_available == 1). Pre-fix it saw all tools
        # disabled; post-fix the override was never set for that call.
        assert seen[2] is None, \
            f'triggering turn must keep tools enabled, got disabled_tools={seen[2]!r} (full reprocess)'

    def test_last_turn_no_extension_disables_tools(self, fresh_manager, tmp_path):
        """Control: with a gate failing (auto_skill_enabled=False), the last turn behaves
        exactly as before — tools ARE disabled for the final LLM call and the final-turn
        warning is injected. Guards against over-suppression by the fix."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5, auto_skill_enabled=False).__next__()
        seen = self._trace_disabled_tools(engine)
        _run()
        assert not getattr(inst, '_auto_skill_proposed', False), 'trigger must NOT fire'
        # Last (and only) turn: all template tools disabled for the final LLM call.
        assert seen[-1] == ['tool_a', 'tool_b'], \
            f'gate-failing last turn must disable all tools, got {seen[-1]!r}'
        # Final-turn warning still injected (max_turns != 1).
        contents = self._conv_contents(inst.conversation)
        assert any('[SYSTEM WARNING: Final turn' in str(c) for c in contents), \
            'final-turn warning must be injected when no extension fires'

    def test_last_turn_extension_injects_final_warning(self, fresh_manager, tmp_path):
        """FLIPPED (Change 1, todo149): with gates passing + natural end on the last turn, the
        '[SYSTEM WARNING: Final turn…]' message IS now injected for the ORIGINAL budget's
        last turn (the fix always warns on the final turn regardless of _auto_skill_will_extend).
        The warning is appended in the same iteration, before the triggering LLM call, so it
        sits immediately BEFORE 'reply 3'. (The extended tail's own final warning — harness
        exhausts EXTRA — is also present; we assert the boundary one specifically.)"""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5).__next__()
        _run()
        assert inst._auto_skill_proposed is True
        contents = [str(c) for c in self._conv_contents(inst.conversation)]
        assert 'reply 3' in contents, 'sanity: triggering turn reply must be committed'
        idx_reply = contents.index('reply 3')
        neighbours = [contents[idx_reply - 1], contents[idx_reply + 1]]
        assert any('[SYSTEM WARNING: Final turn' in c for c in neighbours), \
            f'original-budget final warning missing at the extension boundary: {neighbours!r}'

    def test_reflection_final_turn_still_disables_tools(self, fresh_manager, tmp_path):
        """The REFLECTION's own last turn must still disable tools (clean final answer):
        by then the one-shot _auto_skill_proposed flag is set, so _auto_skill_gates_met
        returns False and the normal final-turn path runs. The fix only skips the disable at
        the trigger boundary, not throughout the reflection."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5).__next__()
        seen = self._trace_disabled_tools(engine)
        _run()
        assert inst._auto_skill_proposed is True
        # Trigger fired at LLM call #3; the harness keeps the tail looping until its EXTRA
        # budget (5) exhausts, so the LAST LLM call is the reflection's real final turn.
        assert seen[-1] == ['tool_a', 'tool_b'], \
            f'reflection final turn must disable all tools, got {seen[-1]!r}'

    def test_tool_disable_prefix_stability_across_trigger(self, fresh_manager, tmp_path):
        """No function-schema toggle across the trigger boundary: the set of active
        functions (what actually goes in the request) is identical for the triggering turn
        and the first reflection turn. This directly encodes 'no double full reprocess'."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5).__next__()
        seen = self._trace_disabled_tools(engine)
        _run()
        assert inst._auto_skill_proposed is True
        # Triggering turn (#3) and first reflection turn (#4) must see the SAME function set.
        assert seen[2] == seen[3], \
            f'function schema toggled across trigger boundary: {seen[2]!r} -> {seen[3]!r}'
        # And that shared set is the FULL tool set (nothing disabled on either side).
        assert seen[2] is None and seen[3] is None, \
            f'both sides of the trigger boundary must keep tools enabled: {seen[2:4]!r}'

    # ------------------------------------------------------------------ #
    # todo149 — LAST-TURN TOOL-CALL trigger + dirty-stop return path
    # ------------------------------------------------------------------ #
    # The run's ORIGINAL budget's last turn ends on a tool call with the cheap gates
    # passing. Pre-fix, Phase 4 `continue`s and the loop exits at the top guard with NO
    # reflection ever firing. Post-fix (Change 2) the trigger fires via _try_auto_skill_extension
    # on that tool-call turn; Change 3 marks _auto_skill_dirty_stop so extract_instance_output
    # returns the LAST reflection message, not the pre-reflection snapshot.

    def test_last_turn_toolcall_fires_reflection_and_returns_last_msg(self, fresh_manager, tmp_path):
        """Change 2+3 (todo149): the ORIGINAL budget's last turn ends on a tool call with gates
        passing. Expect: (a) final-turn warning IS injected for that turn; (b) tools stay ENABLED
        for the triggering LLM call (no full reprocess); (c) the reflection extension FIRES (budget
        extended, _auto_skill_proposed set, _auto_skill_dirty_stop set); (d) the returned output is
        the LAST REFLECTION message — NOT the dangling tool call and NOT the pre-reflection snapshot."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5, tool_call_at=3, natural_end_at=99).__next__()
        seen = self._trace_disabled_tools(engine)
        _run()
        # (c) trigger fired via the tool-call path
        assert inst._auto_skill_proposed is True
        assert getattr(inst, '_auto_skill_dirty_stop', False) is True
        # (b) triggering turn (LLM call #3 = index 2) kept tools enabled
        assert seen[2] is None, f'triggering tool-call turn must keep tools enabled: {seen[2]!r}'
        # (a) final-turn warning injected for the original last turn
        contents = [str(c) for c in self._conv_contents(inst.conversation)]
        assert any('[SYSTEM WARNING: Final turn' in c for c in contents), 'final-turn warning must be injected'
        # (d) returned output = LAST reflection message, not snapshot / not the tool call
        from agent_cascade.compression.helpers import extract_instance_output
        out = extract_instance_output(list(inst.conversation), 'w', instance=inst)
        # The tail exhausted its EXTRA budget → last reply is a plain 'reply N' (+ turn-limit notice).
        assert out.startswith('reply '), f'expected last reflection reply, got: {out!r}'
        assert inst._auto_skill_task_output != out, 'dirty stop must NOT return the pre-reflection snapshot'

    def test_last_turn_natural_completion_still_returns_snapshot(self, fresh_manager, tmp_path):
        """Control for Change 3 (todo149): natural end on the exact last turn with gates passing is
        UNCHANGED — returns the pre-reflection snapshot, _auto_skill_dirty_stop stays False, and
        (Change 1) the final-turn warning is present."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5).__next__()  # natural_end_at defaults to last turn
        _run()
        assert inst._auto_skill_proposed is True
        assert getattr(inst, '_auto_skill_dirty_stop', False) is False, 'natural path must NOT mark dirty stop'
        from agent_cascade.compression.helpers import extract_instance_output
        out = extract_instance_output(list(inst.conversation), 'w', instance=inst)
        assert out == 'reply 3', f'natural path must return the pre-reflection snapshot, got: {out!r}'
        contents = [str(c) for c in self._conv_contents(inst.conversation)]
        assert any('[SYSTEM WARNING: Final turn' in c for c in contents), 'final-turn warning must be present'

    def test_mid_run_toolcall_does_not_trigger(self, fresh_manager, tmp_path):
        """Control for Change 2 (todo149): a tool call on a NON-last turn must NOT fire the new
        Phase-4 trigger. The extension still fires later via the natural-completion path (Phase 5)
        with _auto_skill_dirty_stop left False — proving no mid-run misfire.

        Harness note: tool-call turns hit Phase 4's `continue` and NEVER reach Phase 5, so turn 1
        (a tool call at turns_available 3→2, NOT the last original turn) cannot fire either path.
        The run then proceeds to turn 2 (text, turns_available 2→1) — still not last — and turn 3
        (text, turns_available 1→0, the LAST original turn). We override _post_turn_checks to
        report a genuine natural end on check 2 (turn 3), so Phase 5 fires the extension via the
        NATURAL path. The key assertion — that the turn-1 tool call did NOT set
        _auto_skill_dirty_stop and did NOT fire the Phase-4 trigger — is independent of this
        driver detail."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5, tool_call_at=1).__next__()

        def _ptc_driver(*a, **k):
            # Check 1 = turn 2 (text reply, turns_available 2→1, not last) → keep looping.
            # Check 2 = turn 3 (text reply, turns_available 1→0, LAST original turn) → report
            # a genuine natural end so Phase 5 fires the extension via the natural path.
            return inst._current_turn != 3

        engine._post_turn_checks = MagicMock(side_effect=_ptc_driver)
        _run()
        # Turn 1 was a tool call (turns_available 3→2, not last) → new Phase-4 trigger must NOT have fired.
        # The extension fires later via the natural-completion path (Phase 5) on turn 3.
        assert inst._auto_skill_proposed is True, 'extension should still fire (via natural path)'
        assert getattr(inst, '_auto_skill_dirty_stop', False) is False, \
            'mid-run tool call must NOT set dirty stop / trigger the tool-call path'

    def test_last_turn_toolcall_qualify_no_prompt_no_extension(self, fresh_manager, tmp_path):
        """Edge E4 (todo149): gates pass but auto_skill_qualifies returns NO prompt on the
        last-turn tool call. _try_auto_skill_extension writes the snapshot to
        _auto_skill_task_output THEN hits `if not prompt: return False` BEFORE setting
        _auto_skill_proposed, so: NO extension fires (_auto_skill_proposed stays False,
        _auto_skill_dirty_stop stays False), the run exits on the tool call, and
        extract_instance_output returns the pre-reflection SNAPSHOT (not the FUNCTION-result
        warning). No flag poisoning — the one-shot flag was never set."""
        engine, inst, pool, _run = self._make_pool(fresh_manager, tmp_path, max_turns=3, min_turns=2,
                                                    extra_turns=5, tool_call_at=3).__next__()
        # Force the deeper qualification to return no prompt: stub the skill manager so
        # auto_skill_qualifies returns None (the cheap gates still pass via _auto_skill_gates_met).
        pool.skill_manager.auto_skill_qualifies = MagicMock(return_value=None)
        _run()
        # No extension fired: the one-shot flag was never set and no dirty stop was marked.
        assert inst._auto_skill_proposed is False, 'no-prompt qualification must NOT set the one-shot flag'
        assert getattr(inst, '_auto_skill_dirty_stop', False) is False, \
            'failed trigger must NOT mark dirty stop'
        # The run exited on the tool call (turns_available 1→0 at the top guard): exactly 3 LLM calls.
        assert engine._call_llm_with_injection.call_count == 3, \
            f'no extension → no reflection tail, expected 3 LLM calls, got {engine._call_llm_with_injection.call_count}'
        # extract_instance_output returns the pre-reflection SNAPSHOT (last assistant text before
        # the tool call), not the dangling FUNCTION result. dirty=False so the snapshot short-circuit applies.
        from agent_cascade.compression.helpers import extract_instance_output
        out = extract_instance_output(list(inst.conversation), 'w', instance=inst)
        assert inst._auto_skill_task_output is not None, 'snapshot must be captured before the no-prompt return'
        assert out == inst._auto_skill_task_output, \
            f'dirty-stop=False must return the pre-reflection snapshot, got: {out!r}'


# ===========================================================================
# 9. Skill Rating — metrics writer, prompt, and propose_skill modes
# ===========================================================================


class TestRatingMetrics:
    """_record_rating / record_rating persistence and schema 1.1."""

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        """Point the manager's metrics file at a temp path (avoid clobbering production)."""
        self.manager = fresh_manager
        self.metrics_file = tmp_path / 'skills-metrics.json'
        _isolate_metrics(fresh_manager, tmp_path)
        yield

    def test_record_rating_shape_and_average(self, fresh_manager):
        m = self.manager
        m.record_rating('my-skill', 8.0)
        m.record_rating('my-skill', 6.0)
        entry = m.get_metrics('my-skill')
        r = entry['ratings']
        assert r['count'] == 2
        assert abs(r['sum'] - 14.0) < 1e-9
        assert r['latest'] == 6.0
        # Average computable: sum / count
        assert abs(r['sum'] / r['count'] - 7.0) < 1e-9

    def test_record_rating_flushes_to_disk_schema_1_3(self, fresh_manager):
        m = self.manager
        m.record_rating('my-skill', 5.5)
        m._flush_metrics_to_disk()
        assert self.metrics_file.exists()
        import json as _json
        data = _json.loads(self.metrics_file.read_text(encoding='utf-8'))
        # Schema bumped to 1.3 (status/last_used invalidation fields); older files are still tolerated on load.
        assert data['schema_version'] == '1.3'
        r = data['skills']['my-skill']['ratings']
        assert r['count'] == 1
        assert abs(r['sum'] - 5.5) < 1e-9
        assert r['latest'] == 5.5

    def test_record_rating_rejects_out_of_range(self, fresh_manager):
        m = self.manager
        with pytest.raises(ValueError):
            m.record_rating('my-skill', 11.0)
        with pytest.raises(ValueError):
            m.record_rating('my-skill', -0.5)

    def test_record_rating_persists_immediately_without_extra_increments(self, fresh_manager):
        """Regression: one rating must be on disk immediately (no sleep/increments).

        Bug: ratings were batched with the load-counter flush policy (5 pending or
        30s) and nothing flushed on exit, so a short session recording <=4 ratings
        lost all but threshold-crossing writes. Fix: record_rating flushes at once.
        """
        m = self.manager
        m.record_rating('my-skill', 7.5)
        assert self.metrics_file.exists(), 'metrics file not written after a single rating'
        import json as _json
        data = _json.loads(self.metrics_file.read_text(encoding='utf-8'))
        r = data['skills']['my-skill']['ratings']
        assert r['count'] == 1
        assert abs(r['sum'] - 7.5) < 1e-9
        assert r['latest'] == 7.5

    def test_record_rating_invalid_does_not_flush(self, fresh_manager):
        """The ValueError path must not write/flush anything to disk."""
        m = self.manager
        with pytest.raises(ValueError):
            m.record_rating('my-skill', 11.0)
        assert not self.metrics_file.exists()

    def test_pool_stop_triggers_final_metrics_flush(self, tmp_path):
        """Pool stopped.setter True-branch must best-effort flush skill metrics."""
        from unittest.mock import MagicMock
        pool = MagicMock(name='pool')
        pool._idle = MagicMock()
        pool._async_registry = MagicMock()
        pool.skill_manager = MagicMock()

        # Invoke the real setter on a stub (no AgentPool.__init__ needed).
        from agent_cascade.pool.core import AgentPool
        AgentPool.stopped.fset(pool, True)

        assert pool._stopped_event.is_set()
        pool.skill_manager._flush_metrics_to_disk.assert_called_once_with()

    def test_backward_compat_missing_ratings_key(self, fresh_manager):
        """A 1.0-style entry without 'ratings' is read as no ratings (no crash)."""
        import json as _json
        self.metrics_file.write_text(_json.dumps({
            'schema_version': '1.0',
            'skills': {
                'legacy-skill': {
                    'total_loads': 3,
                    'by_version': {
                        '1.0.0': 3
                    }
                }
            }
        }),
                                     encoding='utf-8')
        m = SkillManager()
        m._metrics_file = self.metrics_file
        m._load_metrics()
        entry = m.get_metrics('legacy-skill')
        assert entry['total_loads'] == 3
        # No ratings key present → treated as absent, not an error.
        assert 'ratings' not in entry

    def test_get_rating_average_rated(self, fresh_manager):
        """get_rating_average returns the rounded sum/count for a rated skill."""
        m = self.manager
        m.record_rating('my-skill', 8.0)
        m.record_rating('my-skill', 6.0)
        assert m.get_rating_average('my-skill') == 7.0

    def test_get_rating_average_unrated(self, fresh_manager):
        """A skill with no ratings entry is unrated → None."""
        m = self.manager
        assert m.get_rating_average('never-rated') is None

    def test_get_rating_average_zero_count(self, fresh_manager):
        """A ratings sub-dict with count=0 is treated as unrated → None (no ZeroDivisionError)."""
        m = self.manager
        m._metrics['weird-skill'] = {
            'total_loads': 0,
            'by_version': {},
            'ratings': {
                'count': 0,
                'sum': 0.0,
                'latest': None,
                'last_version': ''
            }
        }
        assert m.get_rating_average('weird-skill') is None

    def test_get_rating_average_rounding(self, fresh_manager):
        """Average is rounded to 2 decimal places."""
        m = self.manager
        m.record_rating('s', 7.0)
        m.record_rating('s', 7.1)
        # (7.0 + 7.1)/2 = 7.05
        assert m.get_rating_average('s') == 7.05


class TestNewSkillInitialRating:
    """Newly-registered skills start with NO rating (no synthetic initial seed).

    A fresh skill must not begin with a baseline it never earned; its metrics entry is created
    lazily on the first real rating/load. This class asserts the ABSENCE of any synthetic rating.
    """

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path)
        yield

    def test_new_skill_has_no_initial_rating(self, fresh_manager):
        m = self.manager
        name = f"test-no-initial-rating-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Skill to verify no initial rating is recorded at registration',
            triggers=['noinitial', 'rating'],
            generated_from_task='Verify no initial rating',
        )
        success, _ = m.register_skill_from_content(content, task_text='Verify no initial rating')
        assert success
        entry = m.get_metrics(name)
        # No synthetic rating recorded at registration: either the entry is absent entirely, or it
        # exists (e.g. from a load) but carries zero ratings.
        assert 'ratings' not in entry or entry['ratings'].get('count', 0) == 0


class TestReflectionPrompt:
    """The injected auto-skill prompt contains the loaded-skills list + a skill-creator
    load-on-demand pointer (BUG_0677: the body is no longer embedded)."""

    def _make_inst(self, fresh_manager):
        inst = MagicMock()
        inst.conversation = [{'role': 'user', 'content': 'task'}]
        inst._auto_skill_proposed = False
        # load_full_instructions('skill-creator') must NOT re-read the real production file:
        # that would flush the (isolated) metrics back through to the production file and
        # repopulate _metrics from disk on the next load. A body-only stub short-circuits
        # the disk fallback.
        fresh_manager._skills_registry['skill-creator'] = {
            'name': 'skill-creator',
            'file_path': 'agents/global/skills/skill-creator/SKILL.md',
            '_parsed_data': {
                'body': 'UNIQUE_CREATOR_BODY_MARKER'
            },
        }
        return inst

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def test_prompt_contains_loaded_skills_list(self, fresh_manager):
        inst = self._make_inst(fresh_manager)
        prompt = fresh_manager.auto_skill_qualifies(
            inst=inst,
            turns_effectuated=AUTO_SKILL_MIN_TURNS + 1,
            loaded_skill_names=['docker-best-practices', 'code-review'],
        )
        assert isinstance(prompt, str) and prompt
        assert '- docker-best-practices' in prompt
        assert '- code-review' in prompt
        # BUG_0677: the skill-creator body is deferred to a load-on-demand pointer — the
        # stub body must NOT be inlined, and the pointer must name skill-creator.
        assert 'UNIQUE_CREATOR_BODY_MARKER' not in prompt
        assert 'skill-creator' in prompt

    def test_prompt_shows_none_when_no_skills(self, fresh_manager):
        inst = self._make_inst(fresh_manager)
        prompt = fresh_manager.auto_skill_qualifies(
            inst=inst,
            turns_effectuated=AUTO_SKILL_MIN_TURNS + 1,
            loaded_skill_names=None,
        )
        assert isinstance(prompt, str) and prompt
        assert '(none)' in prompt

    def test_prompt_lines_show_names_only_no_rating(self, fresh_manager):
        """Loaded-skill lines show ONLY the name — ratings are omitted to avoid anchoring bias."""
        inst = self._make_inst(fresh_manager)
        # Rate one skill so a pre-existing average exists; it must NOT leak into the prompt.
        fresh_manager.record_rating('docker-best-practices', 8.0)
        fresh_manager.record_rating('docker-best-practices', 7.0)  # avg 7.5, count 2
        prompt = fresh_manager.auto_skill_qualifies(
            inst=inst,
            turns_effectuated=AUTO_SKILL_MIN_TURNS + 1,
            loaded_skill_names=['docker-best-practices', 'code-review'],
        )
        assert isinstance(prompt, str) and prompt
        # Names present, rendered as bare lines.
        assert '- docker-best-practices' in prompt
        assert '- code-review' in prompt
        # No rating/count/avg/unrated markers on the loaded-skill lines.
        assert 'avg 7.5/10' not in prompt
        assert 'rated 2×' not in prompt
        assert '(unrated)' not in prompt

    def test_prompt_does_not_promise_a_synthetic_initial_rating(self, fresh_manager):
        """BUG_0122: the reflection prompt must not seed a synthetic initial rating
        (e.g. tell the model 'new skills start at 5.0'). Negative guard only — it fails
        if a synthetic-seed claim is (re)introduced, and stays green across prompt
        restructures (no pinned positive prose; there is no independent code source for
        a specific phrase, so pinning one would be circular and brittle)."""
        inst = self._make_inst(fresh_manager)
        prompt = fresh_manager.auto_skill_qualifies(
            inst=inst,
            turns_effectuated=AUTO_SKILL_MIN_TURNS + 1,
            loaded_skill_names=None,
        )
        assert '5.0 automatically' not in prompt


class TestFrontmatterSpanLocator:
    """BUG_0119: one tolerant frontmatter locator, shared with the parser."""

    @pytest.mark.parametrize('prefix', ['', '\n', '\ufeff', '\ufeff\n', '  \r\n'])
    @pytest.mark.parametrize('newline', ['\n', '\r\n'])
    def test_span_matches_parser_for_bom_and_leading_whitespace(self, prefix, newline):
        from agent_cascade.skills.parser import frontmatter_span, parse_frontmatter
        content = prefix + newline.join([
            '---',
            'name: span-probe',
            'version: 1.2.3',
            '---',
            '',
            'Body text.',
            '',
        ])
        span = frontmatter_span(content)
        assert span is not None
        assert content[span[0]:span[1]] == newline.join(['name: span-probe', 'version: 1.2.3'])
        assert parse_frontmatter(content)[0]['name'] == 'span-probe'

    def test_span_absent_without_delimiters(self):
        from agent_cascade.skills.parser import frontmatter_span
        assert frontmatter_span('no frontmatter here') is None
        assert frontmatter_span('---\nname: unterminated\n') is None


class TestProposeSkillRatingModes:
    """propose_skill rating-only and content+rating modes."""

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        # Rating-only mode must NOT reach approval; content mode does. Auto-approve by default.
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def test_rating_only_records_and_skips_approval(self, fresh_manager):
        m = self.manager
        # Register a skill so it exists in the registry.
        name = f"test-rate-target-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Target skill for rating-only mode test',
                                      triggers=['rate', 'target'],
                                      generated_from_task='rate the target skill')
        assert m.register_skill_from_content(content, task_text='rate the target skill')[0]

        tool, pool = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'rating': 7.5}))
        assert 'Recorded rating' in result
        # Frontmatter name must have been patched to the argument (arg is authoritative).
        on_disk = Path(m.get_skill_metadata(name)['file_path']).read_text(encoding='utf-8')
        assert re.search(r'(?m)^name:\s*%s\s*$' % re.escape(name), on_disk)
        entry = m.get_metrics(name)
        # No initial seed; only the explicit 7.5 is recorded → count 1, latest 7.5.
        assert entry['ratings']['latest'] == 7.5
        assert entry['ratings']['count'] == 1
        # Rating-only must NOT request approval.
        pool.operation_manager.request_user_approval.assert_not_called()

    def test_rating_only_unknown_name_rejected(self, fresh_manager):
        tool, _ = self._make_tool(self.manager)
        import json as _json
        result = tool.call(_json.dumps({'name': 'does-not-exist-xyz', 'rating': 5}))
        assert 'unknown skill' in result.lower() or 'not in the registry' in result

    def test_rating_only_out_of_range_rejected(self, fresh_manager):
        m = self.manager
        name = f"test-rate-range-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Range-check target skill for rating',
                                      triggers=['range', 'check'],
                                      generated_from_task='range check the rating')
        assert m.register_skill_from_content(content, task_text='range check the rating')[0]
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'rating': 12}))
        assert 'Invalid rating' in result

    def test_rating_only_inactive_and_drift(self, fresh_manager):
        """BUG_0240: an on-disk-but-registry-less (inactive) skill is still rateable and reports its
        INSTALLED version. BUG_0234: when installed and registry versions drift, the reply shows BOTH."""
        import json as _json
        m = self.manager
        # (A) BUG_0240: inactive = on-disk SKILL.md NOT in registry -> accepted, reports installed version.
        name_a = f"test-rate-inactive-{_uid()}"
        prod_a = m._production_skills_dir / name_a; prod_a.mkdir(parents=True, exist_ok=True)
        (prod_a / 'SKILL.md').write_text(
            '---\n' + yaml.dump({'name': name_a, 'description': 'Inactive rating-only target for regression',
                                 'source': 'auto-generated', 'triggers': ['rate', 'inactive'],
                                 'version': '2.3.1'}, default_flow_style=False)
            + '---\n\n## Body\n\nEnough characters to be a real skill body for the parser.\n',
            encoding='utf-8')
        assert m.get_skill_metadata(name_a) is None          # not in registry
        assert m.get_installed_version(name_a) == '2.3.1'    # resolvable on disk
        tool, _ = self._make_tool(m)
        ra = tool.call(_json.dumps({'name': name_a, 'rating': 9.5}))
        assert 'Recorded rating' in ra                        # (A) accepted, not rejected
        assert '2.3.1' in ra                                  # reports INSTALLED version (load-bearing assert)
        assert 'v1.0.0' not in ra                             # registry-default-only path not taken

        # (B) BUG_0234: installed vs registry version drift -> reply shows BOTH. Seed the registry
        # entry directly (idiomatic here, cf. tests poking _skills_registry) with a version that
        # differs from the installed file. No file-content fragility.
        name_b = f"test-rate-drift-{_uid()}"
        prod_b = m._production_skills_dir / name_b; prod_b.mkdir(parents=True, exist_ok=True)
        (prod_b / 'SKILL.md').write_text(
            '---\n' + yaml.dump({'name': name_b, 'description': 'Active rating drift regression target',
                                 'source': 'auto-generated', 'triggers': ['drift', 'rate'],
                                 'version': '5.5.5'}, default_flow_style=False)
            + '---\n\n## Body\n\nEnough characters to be a real skill body for the parser.\n',
            encoding='utf-8')
        m._skills_registry[name_b] = {'version': '1.0.0'}     # registry version != installed 5.5.5
        assert m.get_skill_metadata(name_b)['version'] == '1.0.0'
        assert m.get_installed_version(name_b) == '5.5.5'
        rb = tool.call(_json.dumps({'name': name_b, 'rating': 8.0}))
        assert 'installed v5.5.5' in rb and 'registry v1.0.0' in rb   # both shown on drift
        assert m.get_metrics(name_b)['ratings']['latest'] == 8.0

    def test_missing_name_rejected(self, fresh_manager):
        """name is a required argument — missing it fails fast with a clear message."""
        tool, _ = self._make_tool(self.manager)
        import json as _json
        result = tool.call(_json.dumps({'rating': 5}))
        assert "The 'name' argument is required" in result

    def test_name_arg_overrides_frontmatter_name(self, fresh_manager):
        """The name argument is authoritative: a mismatching frontmatter name gets patched."""
        m = self.manager
        arg_name = f"test-name-override-{_uid()}"
        content = _make_skill_content(name=f'different-frontmatter-name-{_uid()}',
                                      description='Name override target skill body text',
                                      triggers=['name', 'override'],
                                      generated_from_task='name override test')
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': arg_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert m.get_skill_metadata(arg_name) is not None
        on_disk = Path(m.get_skill_metadata(arg_name)['file_path']).read_text(encoding='utf-8')
        assert re.search(r'(?m)^name:\s*%s\s*$' % re.escape(arg_name), on_disk)

    @pytest.mark.parametrize('prefix', ['\n', '\ufeff', '\ufeff\n'])
    def test_name_arg_overrides_frontmatter_name_with_bom_or_leading_whitespace(self, fresh_manager, prefix):
        """BUG_0119: content the tolerant parser accepts must still get the name patch.

        A stricter second locator used to miss the block entirely, so the frontmatter name
        won while the tool reported success for the argument name.
        """
        m = self.manager
        arg_name = f"test-name-prefixed-{_uid()}"
        fm_name = f'different-frontmatter-name-{_uid()}'
        content = prefix + _make_skill_content(name=fm_name,
                                               description='Name override target skill body text',
                                               triggers=['prefix', 'name'],
                                               generated_from_task='prefix name override test')
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': arg_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert m.get_skill_metadata(arg_name) is not None
        assert m.get_skill_metadata(fm_name) is None
        on_disk = Path(m.get_skill_metadata(arg_name)['file_path']).read_text(encoding='utf-8')
        assert re.search(r'(?m)^name:\s*%s\s*$' % re.escape(arg_name), on_disk)
        assert not re.search(r'(?m)^name:\s*%s\s*$' % re.escape(fm_name), on_disk)

    def test_version_patch_stays_in_frontmatter(self, fresh_manager):
        """Version auto-bump must not touch a body line that looks like 'version: X'."""
        m = self.manager
        name = f"test-fm-version-scope-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Frontmatter version scoping target skill',
                                      triggers=['fm', 'scope'],
                                      body='## Notes\n\nversion: 9.9.9 (body line that must survive)\n\n'
                                      'Follow these steps carefully to complete the task.\n',
                                      generated_from_task='frontmatter scope test')
        assert m.register_skill_from_content(content, task_text='frontmatter scope test')[0]

        tool, _ = self._make_tool(m)
        import json as _json
        updated = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated, 'justification': 'refine'}))
        assert 'updated' in result.lower()
        on_disk = Path(m.get_skill_metadata(name)['file_path']).read_text(encoding='utf-8')
        # Body line must be untouched; frontmatter version must have advanced past 1.0.0.
        assert 'version: 9.9.9 (body line that must survive)' in on_disk
        fm_block = re.match(r'^---\s*\n(.*?)\n---', on_disk, re.DOTALL).group(1)
        assert re.search(r'(?m)^version:\s*1\.0\.1\s*$', fm_block)

    def test_update_success_message_reports_candidate_state(self, fresh_manager):
        """BUG_0122: an update must say it is a candidate, not a completed in-place change."""
        m = self.manager
        name = f"test-update-msg-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Update message target skill body text',
                                      triggers=['update', 'message'],
                                      generated_from_task='update message test')
        assert m.register_skill_from_content(content, task_text='update message test')[0]

        tool, _ = self._make_tool(m)
        import json as _json
        updated = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated, 'justification': 'refine'}))
        assert result.lower().count('candidate') >= 1
        assert 'promoted or discarded' in result.lower()
        assert 'successfully' in result.lower()

    def test_update_bumps_instead_of_accepting_version_downgrade(self, fresh_manager):
        """BUG_0120: an explicit LOWER version is advanced past the incumbent, not honored.

        Reusing an older version string revives a historical ratings_by_version key; the
        candidate gate would then compare against (or destroy) that old evidence.
        """
        m = self.manager
        name = f"test-version-downgrade-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Version downgrade target skill body text',
                                      triggers=['downgrade', 'version'],
                                      generated_from_task='downgrade guard test'
                                      ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        assert m.register_skill_from_content(content, task_text='downgrade guard test')[0]
        assert m.get_skill_metadata(name)['version'] == '2.0.0'
        prod_version_before = Path(m.get_skill_metadata(name)['file_path']).read_text(encoding='utf-8')

        tool, _ = self._make_tool(m)
        import json as _json
        downgraded = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        downgraded = downgraded.replace('version: 2.0.0', 'version: 1.5.0')
        result = tool.call(_json.dumps({'name': name, 'skill_content': downgraded, 'justification': 'refine'}))

        assert 'v2.0.1' in result and '1.5.0' not in result
        assert m.get_skill_metadata(name)['version'] == '2.0.1', 'serving candidate must be the bumped version'
        cand_file = m._candidates_dir / name / 'SKILL.md'
        assert cand_file.exists()
        assert re.search(r'(?m)^version:\s*2\.0\.1\s*$', cand_file.read_text(encoding='utf-8'))
        prod_file = m._production_skills_dir / name / 'SKILL.md'
        assert prod_file.read_text(encoding='utf-8') == prod_version_before, 'production file must be untouched'

    def test_update_respects_explicit_higher_version(self, fresh_manager):
        """An explicit higher semver in content is kept as-is (no clobbering)."""
        m = self.manager
        name = f"test-explicit-version-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Explicit version target skill body text',
                                      triggers=['explicit', 'version'],
                                      generated_from_task='explicit version test')
        assert m.register_skill_from_content(content, task_text='explicit version test')[0]

        tool, _ = self._make_tool(m)
        import json as _json
        bumped = content.replace('---\n', '---\nversion: 2.1.0\n', 1)
        result = tool.call(_json.dumps({'name': name, 'skill_content': bumped, 'justification': 'major work'}))
        assert 'updated' in result.lower()
        assert m.get_skill_metadata(name)['version'] == '2.1.0'

    def test_rating_only_non_numeric_rejected(self, fresh_manager):
        """A non-numeric rating (list) must not crash — return a clear error."""
        m = self.manager
        name = f"test-rate-nonnum-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Non-numeric rating guard target skill',
                                      triggers=['nonnum', 'guard'],
                                      generated_from_task='non numeric guard')
        assert m.register_skill_from_content(content, task_text='non numeric guard')[0]
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'rating': ['bad']}))
        assert 'Invalid rating' in result

    def test_content_plus_rating_records_after_success(self, fresh_manager):
        m = self.manager
        name = f"test-content-rating-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Content-plus-rating target skill body',
                                      triggers=['content', 'rating'],
                                      generated_from_task='content plus rating test')
        tool, pool = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j', 'rating': 9.0}))
        assert 'registered successfully' in result
        entry = m.get_metrics(name)
        # No initial seed; only the explicit 9.0 is recorded → latest 9.0, count 1.
        assert entry['ratings']['latest'] == 9.0
        assert entry['ratings']['count'] == 1

    def test_content_for_existing_name_is_implicit_update(self, fresh_manager):
        """Content for an existing skill name is always an update (no flag needed)."""
        m = self.manager
        name = f"test-implicit-update-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Implicit update target skill body here',
                                      triggers=['implicit', 'update'],
                                      generated_from_task='implicit update test')
        assert m.register_skill_from_content(content, task_text='implicit update test')[0]
        v1 = m.get_skill_metadata(name)['version']

        tool, pool = self._make_tool(m)
        import json as _json
        updated = content.replace('Implicit update target skill body here', 'Implicit update target skill body v2 here')
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated, 'justification': 'refine'}))
        assert 'updated' in result.lower()
        assert m.get_skill_metadata(name)['version'] != v1  # patch version auto-incremented
        pool.operation_manager.request_user_approval.assert_called_once()

    def test_update_routes_through_candidate_not_production(self, fresh_manager):
        """Regression: an update (content for an existing name) must create a candidate,
        not overwrite the production SKILL.md directly.

        Before the fix, propose_skill routed updates to SkillManager.update_skill_in_place(),
        which overwrote the production file and bypassed the candidate/decision-gate flow.
        Now both new and update go through register_skill_from_content(); for an existing name
        that routes to _register_candidate_upgrade (candidate folder + evaluate_candidates gate).
        """
        m = self.manager
        # Isolated candidate/production dirs; neutralize evaluate_candidates()'s forced discovery
        # refresh (invalidate_cache / _ensure_discovered) so the immediate gate trigger inside
        # register_skill_from_content() can't re-scan/re-parse the manually staged registry mid-test.
        tmp_path = Path(m._metrics_file).parent
        m._candidates_dir = tmp_path / 'agents' / 'global' / 'candidates'
        m._production_skills_dir = tmp_path / 'agents' / 'global' / 'skills'
        m._skill_paths = []
        m.invalidate_cache = lambda *a, **k: None
        m._ensure_discovered = lambda *a, **k: None

        name = f"test-update-candidate-{_uid()}"
        _write_incumbent(m, name, '1.0.0', body_marker='INCUMBENT_BODY_MARKER')
        prod_file = (m._production_skills_dir / name / 'SKILL.md')
        original_prod = prod_file.read_text(encoding='utf-8')

        # Update content with a distinct version (2.0.0) and a marker only present in the new body.
        updated = _make_skill_content(
            name=name,
            description='Updated skill routed through candidate flow',
            triggers=['update', 'candidate'],
            generated_from_task='test update routes to candidate',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        marker = 'UPDATE_BODY_MARKER'
        updated = updated.replace('## Instructions', f'## Instructions\n\n{marker}', 1)

        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated,
                                        'justification': 'refine via candidate flow', 'rating': 9.0}))
        assert 'updated' in result.lower()

        # New content must NOT be in the production file (no direct overwrite).
        prod_now = prod_file.read_text(encoding='utf-8')
        assert marker not in prod_now, 'production SKILL.md must not be overwritten directly by an update'
        assert prod_now == original_prod, 'production file must be byte-for-byte untouched'

        # New content MUST be present under agents/global/candidates/<name>/SKILL.md.
        cand_file = (m._candidates_dir / name / 'SKILL.md')
        assert cand_file.exists(), 'update must create a candidate under candidates/<name>/'
        cand_now = cand_file.read_text(encoding='utf-8')
        assert marker in cand_now, 'candidate SKILL.md must contain the new content'
        # Registry winner is now the live-serving candidate.
        reg = m._skills_registry[name]
        assert reg['file_path'] == str(cand_file)

    def test_repropose_when_candidate_already_present(self, fresh_manager):
        """Two successive propose_skill updates on an existing name replace the candidate file.

        Guards the manager's "existing candidate file is replaced" path through the actual tool:
        a second update must overwrite candidates/<name>/SKILL.md (not append/duplicate), leave
        the production file byte-for-byte untouched, and keep exactly one registry entry at
        _PRIORITY_CANDIDATE.
        """
        m = self.manager
        # Same isolation as test_update_routes_through_candidate_not_production: isolated
        # candidate/production dirs + neutralized discovery refresh (the immediate gate trigger
        # inside register_skill_from_content() must not re-scan the staged registry mid-test).
        tmp_path = Path(m._metrics_file).parent
        m._candidates_dir = tmp_path / 'agents' / 'global' / 'candidates'
        m._production_skills_dir = tmp_path / 'agents' / 'global' / 'skills'
        m._skill_paths = []
        m.invalidate_cache = lambda *a, **k: None
        m._ensure_discovered = lambda *a, **k: None

        name = f"test-repropose-tool-{_uid()}"
        _write_incumbent(m, name, '1.0.0', body_marker='INCUMBENT_BODY_MARKER')
        prod_file = (m._production_skills_dir / name / 'SKILL.md')
        original_prod = prod_file.read_text(encoding='utf-8')

        tool, _ = self._make_tool(m)
        import json as _json

        # First update: candidate v2.0.0 with marker #1. (Description embeds the task text so
        # Tier-2 self-match validation passes, as in test_update_routes_through_candidate_not_production.)
        content1 = _make_skill_content(
            name=name,
            description='First re-proposal over an existing skill via tool',
            triggers=['repropose', 'first'],
            generated_from_task='test re-propose first via tool',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        marker1 = 'REPROPOSE_MARKER_1'
        content1 = content1.replace('## Instructions', f'## Instructions\n\n{marker1}', 1)
        result1 = tool.call(_json.dumps({'name': name, 'skill_content': content1,
                                         'justification': 'first re-proposal', 'rating': 8.0}))
        assert 'updated' in result1.lower()

        # Second update (successive): candidate v3.0.0 with marker #2 — must REPLACE the file.
        content2 = _make_skill_content(
            name=name,
            description='Second re-proposal replacing the first one via tool',
            triggers=['repropose', 'second'],
            generated_from_task='test re-propose second via tool',
        ).replace('---\n', '---\nversion: 3.0.0\n', 1)
        marker2 = 'REPROPOSE_MARKER_2'
        content2 = content2.replace('## Instructions', f'## Instructions\n\n{marker2}', 1)
        result2 = tool.call(_json.dumps({'name': name, 'skill_content': content2,
                                         'justification': 'second re-proposal', 'rating': 9.0}))
        assert 'updated' in result2.lower()

        # The candidate file holds the LATEST proposal: marker #2 present, marker #1 gone.
        cand_file = (m._candidates_dir / name / 'SKILL.md')
        assert cand_file.exists(), 'candidate must exist under candidates/<name>/'
        cand_now = cand_file.read_text(encoding='utf-8')
        assert marker2 in cand_now, 'latest proposal must be present in the candidate file'
        assert marker1 not in cand_now, 're-proposal must replace (not append/duplicate) the candidate'

        # Production is still byte-for-byte unchanged.
        assert prod_file.read_text(encoding='utf-8') == original_prod, \
            'production SKILL.md must be byte-for-byte untouched after re-proposals'

        # Exactly ONE registry entry for this name, at _PRIORITY_CANDIDATE (no duplicates).
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        entries = [e for n, e in m._skills_registry.items() if n == name]
        assert len(entries) == 1, f'expected exactly one registry entry, got {len(entries)}'
        assert entries[0]['_priority'] == _PRIORITY_CANDIDATE
        assert entries[0]['file_path'] == str(cand_file)


class TestProposeSkillYamlStrictWarning:
    """Non-blocking YAML strict-parse warning in propose_skill success string.

    When the submitted SKILL.md frontmatter fails STRICT yaml.safe_load (and is recovered
    via the lenient fallback), the tool must surface a '⚠️ YAML WARNING' advisory in its
    success return so the agent learns its YAML is malformed. Registration still proceeds —
    the warning is advisory only (soft-gate pattern). See:
    .agent_lessons/skill-frontmatter-partial-quoting-defect.md
    .agent_lessons/parse-frontmatter-unescaped-colon-defect.md
    """

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def test_valid_frontmatter_no_warning(self, fresh_manager):
        """Clean YAML frontmatter → success string must NOT contain 'YAML WARNING'."""
        m = self.manager
        name = f"test-yaml-clean-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='A clean frontmatter skill with no special chars',
                                      triggers=['yaml', 'clean'],
                                      generated_from_task='clean yaml test')
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert 'YAML WARNING' not in result

    def test_unfixable_malformed_yaml_still_warns(self, fresh_manager):
        """A defect the line-surgical fixer CANNOT repair must still surface 'YAML WARNING'.

        NOTE (behavior change): the plain mid-value-colon case is now AUTO-FIXED, not warned
        (see TestProposeSkillYamlAutoFix::test_auto_fixed_mid_value_colon). This test pins the
        OTHER half of the contract: a frontmatter whose strict failure is NOT a quotable scalar
        (here a flow-list `related: [[x]], [[y]]`) is left untouched by auto_fix_frontmatter,
        so the existing non-blocking warning path is preserved and registration still succeeds.
        """
        m = self.manager
        name = f"test-yaml-unfixable-warn-{_uid()}"
        content = (
            '---\n'
            f"name: {name}\n"
            'description: A distinctive description that registers fine via the lenient fallback here\n'
            'source: auto-generated\n'
            'triggers:\n'
            '  - yaml\n'
            '  - flow\n'
            'related: [[x]], [[y]]\n'
            'generated_by: coder\n'
            'generated_from_task: unfixable flow-list yaml test\n'
            '---\n\n'
            '## Instructions\n\n'
            'Follow these steps carefully to complete the task. This body has enough characters to pass validation.\n\n'
            '1. Step one\n2. Step two\n3. Step three\n'
        )
        # Guard: strict parse genuinely fails, and the fixer cannot repair this shape.
        import yaml as _yaml
        from agent_cascade.skills.parser import auto_fix_frontmatter
        with pytest.raises(_yaml.YAMLError):
            _yaml.safe_load(content.split('---')[1])
        assert auto_fix_frontmatter(content)[1] is False, 'flow-list defect must not be auto-fixed'

        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}))
        # Registration still succeeds (non-blocking advisory), warning path preserved.
        assert 'registered successfully' in result
        assert 'YAML WARNING' in result
        assert 'did NOT parse under strict' in result
        assert 'AUTO-FIXED' not in result, 'unfixable frontmatter must not claim to be auto-fixed'
        # The warning must include the on-disk SKILL.md path so the defect can be fixed
        # with a quick in-place edit (no full re-proposal of the whole skill).
        expected_path = m.get_skill_metadata(name)['file_path']
        assert expected_path, 'registered skill must have a non-empty on-disk file_path'
        assert expected_path in result, 'YAML warning must include the on-disk SKILL.md path'

    def test_rating_only_path_unaffected(self, fresh_manager):
        """Rating-only mode must not invoke the strict probe (no content → no warning possible)."""
        m = self.manager
        name = f"test-yaml-rate-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Rating-only path target skill body text',
                                      triggers=['rating', 'only'],
                                      generated_from_task='rating only yaml test')
        assert m.register_skill_from_content(content, task_text='rating only yaml test')[0]

        tool, pool = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'rating': 7.5}))
        assert 'Recorded rating' in result
        assert 'YAML WARNING' not in result
        # Rating-only must NOT request approval (existing behavior preserved).
        pool.operation_manager.request_user_approval.assert_not_called()

    def test_rejection_path_unaffected(self, fresh_manager):
        """A rejected proposal (similarity gate) returns REJECTED — no YAML warning appended."""
        m = self.manager
        import json as _json
        # Register a skill first so the similarity gate has something to collide with.
        base_name = f"test-yaml-reject-{_uid()}"
        content = _make_skill_content(name=base_name,
                                      description='A collision target skill for rejection testing',
                                      triggers=['collision', 'target'],
                                      generated_from_task='collision target test')
        assert m.register_skill_from_content(content, task_text='collision target test')[0]

        # Propose a near-identical skill (only last char of name differs) with malformed YAML —
        # the similarity gate should reject BEFORE the warning is ever relevant.
        bad_name = base_name[:-1] + ('a' if base_name[-1] != 'a' else 'b')
        assert bad_name != base_name
        bad_content = (
            '---\n'
            f"name: {bad_name}\n"
            'description: A collision target skill for rejection testing\n'
            'source: auto-generated\n'
            'triggers:\n'
            '  - collision\n'
            '  - target\n'
            'generated_by: coder\n'
            'generated_from_task: collision target test\n'
            '---\n\n'
            '## Instructions\n\n'
            'Follow these steps carefully to complete the task. This body has enough characters to pass validation.\n\n'
            '1. Step one\n2. Step two\n3. Step three\n'
        )
        tool, _ = self._make_tool(m)
        result = tool.call(_json.dumps({'name': bad_name, 'skill_content': bad_content, 'justification': 'j'}))
        assert 'REJECTED' in result, f"Expected proposal to be rejected by similarity gate, got: {result!r}"
        assert 'YAML WARNING' not in result, 'YAML warning should not appear in rejection response'


class TestProposeSkillYamlAutoFix:
    """Auto-fix of soft-YAML frontmatter at propose_skill time.

    When the submitted frontmatter fails STRICT yaml.safe_load but is line-surgically
    fixable (re-quote the offending value), propose_skill must AUTO-FIX it so the REGISTERED
    skill loads cleanly, and say so in the success string ('✅ YAML AUTO-FIXED'). When it
    cannot be safely fixed, fall back to the existing '⚠️ YAML WARNING'. Registration always
    proceeds. See plan: autofix-soft-yaml-plan.md and the shared parser.auto_fix_frontmatter.
    """

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    @staticmethod
    def _colon_content(name: str) -> str:
        """SKILL.md whose description has an unescaped mid-value colon (the 'Also:' case)."""
        return (
            '---\n'
            f"name: {name}\n"
            'description: This is a skill that does X. Also: never substitute Y for Z in this workflow\n'
            'source: auto-generated\n'
            'triggers:\n'
            '  - yaml\n'
            '  - colon\n'
            'generated_by: coder\n'
            'generated_from_task: unquoted colon mid-value test\n'
            '---\n\n'
            '## Instructions\n\n'
            'Follow these steps carefully to complete the task. This body has enough characters to pass validation.\n\n'
            '1. Step one\n2. Step two\n3. Step three\n'
        )

    def _registered_content(self, name: str) -> str:
        """Read the on-disk SKILL.md the manager wrote for a registered skill."""
        from pathlib import Path as _P
        return _P(self.manager.get_skill_metadata(name)['file_path']).read_text(encoding='utf-8')

    def test_auto_fixed_mid_value_colon(self, fresh_manager):
        """Mid-value colon frontmatter -> success string says 'YAML AUTO-FIXED' (not WARNING)."""
        m = self.manager
        name = f"test-yaml-autofix-{_uid()}"
        content = self._colon_content(name)
        # Guard: strict parse genuinely fails on this input (exercises the fix path).
        import yaml as _yaml
        with pytest.raises(_yaml.YAMLError):
            _yaml.safe_load(content.split('---')[1])

        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert 'YAML AUTO-FIXED' in result
        assert 'YAML WARNING' not in result, 'auto-fixed path must not also emit the warning'

    def test_registered_frontmatter_strict_valid_after_fix(self, fresh_manager):
        """The REGISTERED skill's frontmatter must now parse under STRICT yaml.safe_load."""
        m = self.manager
        name = f"test-yaml-autofix2-{_uid()}"
        content = self._colon_content(name)
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result

        from agent_cascade.skills.parser import strict_frontmatter_check
        on_disk = self._registered_content(name)
        ok, reason = strict_frontmatter_check(on_disk)
        assert ok is True, f"registered frontmatter not strict-clean: {reason}"

    def test_clean_input_untouched(self, fresh_manager):
        """Valid frontmatter -> no AUTO-FIXED, no WARNING, and content byte-identical."""
        m = self.manager
        name = f"test-yaml-clean-{_uid()}"
        content = (
            '---\n'
            f"name: {name}\n"
            'description: A perfectly clean frontmatter skill with no special characters here\n'
            'source: auto-generated\n'
            'triggers:\n'
            '  - yaml\n'
            '  - clean\n'
            'generated_by: coder\n'
            'generated_from_task: clean yaml test\n'
            '---\n\n'
            '## Instructions\n\n'
            'Follow these steps carefully to complete the task. This body has enough characters to pass validation.\n\n'
            '1. Step one\n2. Step two\n3. Step three\n'
        )
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert 'AUTO-FIXED' not in result
        assert 'YAML WARNING' not in result
        assert self._registered_content(name) == content

    def test_unfixable_falls_back_to_warning(self, fresh_manager):
        """A strict failure that is NOT a quotable scalar (malformed key with spaces) cannot be
        line-surgically fixed -> the existing 'YAML WARNING' path is kept, not AUTO-FIXED."""
        m = self.manager
        name = f"test-yaml-unfixable-{_uid()}"
        content = (
            '---\n'
            f"name: {name}\n"
            'description: A distinctive description that registers fine via the lenient fallback here\n'
            'source: auto-generated\n'
            'triggers:\n'
            '  - yaml\n'
            '  - unfixable\n'
            'bad line here: with: multiple: colons: broken\n'
            'generated_by: coder\n'
            'generated_from_task: unfixable yaml test\n'
            '---\n\n'
            '## Instructions\n\n'
            'Follow these steps carefully to complete the task. This body has enough characters to pass validation.\n\n'
            '1. Step one\n2. Step two\n3. Step three\n'
        )
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert 'YAML WARNING' in result
        assert 'AUTO-FIXED' not in result, 'unfixable frontmatter must not claim to be auto-fixed'


class TestProposeSkillSimilarityGate:
    """Hard-reject similarity gate in propose_skill (frontmatter-text dedup)."""

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        # Auto-approve by default so the NEW-skill path reaches registration when not rejected.
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def test_new_skill_rejected_when_too_similar(self, fresh_manager):
        """A NEW skill whose frontmatter is ~identical to an existing one is hard-rejected."""
        m = self.manager
        import json as _json
        base_name = f"test-dup-gate-{_uid()}"
        content = _make_skill_content(name=base_name,
                                      description='Best practices for Docker builds and images',
                                      triggers=['docker', 'compose'],
                                      generated_from_task='docker best practices')
        assert m.register_skill_from_content(content, task_text='docker best practices')[0]

        # Propose a NEW (different) name but near-identical frontmatter. Derive the dup name by
        # changing only the last char of the incumbent's uid so the frontmatter-text ratio stays
        # well above 0.95 (two independent random uids differ in too many chars to exceed it).
        dup_name = base_name[:-1] + ('a' if base_name[-1] != 'a' else 'b')
        assert dup_name != base_name
        dup_content = _make_skill_content(name=dup_name,
                                          description='Best practices for Docker builds and images',
                                          triggers=['docker', 'compose'],
                                          generated_from_task='docker best practices')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': dup_name, 'skill_content': dup_content,
                                        'justification': 'j'}))
        assert result.startswith('REJECTED:'), f'expected hard-reject, got: {result!r}'
        assert 'too similar to existing skills' in result
        # The colliding incumbent must be listed with its score.
        assert base_name in result
        assert 'similarity:' in result
        # Hard-reject means no approval request and no registration of the duplicate.
        pool.operation_manager.request_user_approval.assert_not_called()
        assert m.get_skill_metadata(dup_name) is None

    def test_update_of_own_name_not_self_rejected(self, fresh_manager):
        """An UPDATE excludes its own incumbent — a near-identical re-propose of the same name passes."""
        m = self.manager
        import json as _json
        # Isolated candidate/production dirs + neutralized discovery refresh so the update's
        # candidate-flow registration (which runs AFTER the gate) succeeds in this test.
        tmp_path = Path(m._metrics_file).parent
        m._candidates_dir = tmp_path / 'agents' / 'global' / 'candidates'
        m._production_skills_dir = tmp_path / 'agents' / 'global' / 'skills'
        m._skill_paths = []
        m.invalidate_cache = lambda *a, **k: None
        m._ensure_discovered = lambda *a, **k: None

        name = f"test-dup-gate-update-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Best practices for Docker builds and images',
                                      triggers=['docker', 'compose'],
                                      generated_from_task='docker best practices')
        assert m.register_skill_from_content(content, task_text='docker best practices')[0]

        # Update the SAME name with near-identical frontmatter (only body changes) — must NOT self-reject.
        updated = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        tool, _ = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated, 'justification': 'refine'}))
        assert not result.startswith('REJECTED:'), f'update must not self-reject, got: {result!r}'
        assert 'updated' in result.lower()

    def test_distinct_new_skill_passes_gate(self, fresh_manager):
        """A NEW skill unrelated to existing skills passes the gate and registers."""
        m = self.manager
        import json as _json
        base_name = f"test-dup-gate-base-{_uid()}"
        content = _make_skill_content(name=base_name,
                                      description='Best practices for Docker builds and images',
                                      triggers=['docker', 'compose'],
                                      generated_from_task='docker best practices')
        assert m.register_skill_from_content(content, task_text='docker best practices')[0]

        new_name = f"test-dup-gate-distinct-{_uid()}"
        distinct = _make_skill_content(name=new_name,
                                       description='Run PostgreSQL database migrations safely with rollback',
                                       triggers=['sql', 'postgres'],
                                       generated_from_task='postgres migration')
        tool, _ = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': distinct, 'justification': 'j'}))
        assert not result.startswith('REJECTED:'), f'distinct skill must pass gate, got: {result!r}'
        assert 'registered successfully' in result


class TestProposeSkillPreApprovalHealthCheck:
    """Pre-approval health check in propose_skill (validate_skill BEFORE request_user_approval)."""

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        # Auto-approve by default so the NEW-skill path reaches registration when not rejected.
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def test_invalid_skill_rejected_before_approval(self, fresh_manager):
        """A Tier-1-invalid proposal is hard-rejected BEFORE any approval request (no wasted call)."""
        m = self.manager
        import json as _json
        name = f"test-precheck-invalid-{_uid()}"
        # Empty triggers list → Tier-1 "Missing or empty 'triggers' list" failure.
        content = _make_skill_content(name=name,
                                      description='Invalid skill with an empty triggers list here',
                                      triggers=[],
                                      generated_from_task='test precheck invalid')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': content,
                                        'justification': 'j'}))
        assert result.startswith('REJECTED:'), f'expected health-check reject, got: {result!r}'
        assert 'health check' in result
        # The fix under test: the approval/security call must never have been consumed.
        pool.operation_manager.request_user_approval.assert_not_called()
        assert m.get_skill_metadata(name) is None

    def test_valid_content_still_goes_to_approval(self, fresh_manager):
        """A fully valid proposal passes the pre-check and reaches approval + registration."""
        m = self.manager
        import json as _json
        name = f"test-precheck-valid-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Valid skill that must not be over-rejected',
                                      triggers=['valid', 'precheck'],
                                      generated_from_task='test precheck valid')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': content,
                                        'justification': 'j'}))
        assert not result.startswith('REJECTED:'), f'valid skill must pass pre-check, got: {result!r}'
        pool.operation_manager.request_user_approval.assert_called_once()
        assert 'registered successfully' in result

    def test_update_of_own_name_not_rejected_by_precheck(self, fresh_manager):
        """An UPDATE of an existing name is not rejected by the pre-check's uniqueness check."""
        m = self.manager
        import json as _json
        # Same isolation as TestProposeSkillSimilarityGate.test_update_of_own_name_not_self_rejected:
        # isolated candidate/production dirs + neutralized discovery refresh so the update's
        # candidate-flow registration (which runs AFTER the pre-check) succeeds in this test.
        tmp_path = Path(m._metrics_file).parent
        m._candidates_dir = tmp_path / 'agents' / 'global' / 'candidates'
        m._production_skills_dir = tmp_path / 'agents' / 'global' / 'skills'
        m._skill_paths = []
        m.invalidate_cache = lambda *a, **k: None
        m._ensure_discovered = lambda *a, **k: None

        name = f"test-precheck-update-{_uid()}"
        content = _make_skill_content(name=name,
                                      description='Pre-check update target skill body',
                                      triggers=['precheck', 'update'],
                                      generated_from_task='test precheck update')
        assert m.register_skill_from_content(content, task_text='test precheck update')[0]

        updated = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        tool, _ = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated, 'justification': 'refine'}))
        assert not result.startswith('REJECTED:'), f'update must pass pre-check (upgrade exclusion), got: {result!r}'
        assert 'updated' in result.lower()

    def test_generated_from_task_tier2_replicated(self, fresh_manager, caplog):
        """DRIFT GUARD: the pre-check derives its Tier-2 task from generated_from_task, not ''.

        A skill whose generated_from_task has ZERO overlap with the skill's own domain
        now registers with an advisory warning (BUG_0183). If the pre-check hardcoded
        task_text='' instead of mirroring register's `task_text or frontmatter.get('generated_from_task','')`,
        Tier 2 would be skipped entirely and no self-match warning would appear in the log.
        """
        m = self.manager
        import json as _json
        name = f"test-precheck-tier2-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Unrelated topic about weather forecasting and seasonal climate patterns',
            triggers=['weather', 'forecast'],
            generated_from_task='docker kubernetes deployment',
        )
        tool, pool = self._make_tool(m)
        with caplog.at_level('INFO', logger='agent_cascade_logger'):
            result = tool.call(_json.dumps({'name': name, 'skill_content': content,
                                            'justification': 'j'}))
        # BUG_0183: zero-overlap is advisory, so the skill registers (not rejected).
        assert not result.startswith('REJECTED:'), f'tier-2 advisory skill must register, got: {result!r}'
        assert m.get_skill_metadata(name) is not None, 'skill must be registered after advisory pass'
        # Drift guard: the self-match warning must appear in the log (proves Tier-2 ran).
        assert any('shares NO vocabulary' in rec.message for rec in caplog.records), \
            f'expected zero-overlap self-match warning in log, got: {[r.message for r in caplog.records]}'


class TestProposeSkillRealTaskText:
    """BUG_0123: Tier-2 self-match uses the run's real task, not the proposal's own field."""

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    @staticmethod
    def _instance(task_text=None, conversation_task=None):
        from types import SimpleNamespace
        conversation = []
        if conversation_task is not None:
            conversation = [Message(role=USER, content=conversation_task)]
        return SimpleNamespace(conversation=conversation, _auto_skill_source_task=task_text)

    def test_source_task_uses_engine_stash_only(self):
        from agent_cascade.tools.custom.propose_skill import _source_task_text

        inst = self._instance(task_text='stashed run task', conversation_task='first task')
        inst.conversation.append(Message(role=USER, content='latest task'))
        pool = type('P', (), {'instances': {'coder': inst}})()

        assert _source_task_text(pool, 'coder') == 'stashed run task'
        # No conversation guessing: during reflection the last user message is the prompt.
        inst._auto_skill_source_task = None
        assert _source_task_text(pool, 'coder') == ''
        assert _source_task_text(pool, 'missing') == ''
        assert _source_task_text(pool, None) == ''

    def test_omitted_generated_from_task_still_screened(self, fresh_manager, caplog):
        """Omitting the frontmatter field must NOT skip Tier-2 (the original bypass).

        BUG_0183: zero-overlap is now advisory, so the skill registers with a warning
        instead of being rejected. The caplog assertion verifies Tier-2 actually ran
        (the self-match warning appears in the log)."""
        import json as _json

        m = self.manager
        name = f"test-realtask-omit-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Manage PostgreSQL connection pooling for high throughput',
            triggers=['postgres', 'pool'],
            generated_from_task='placeholder to be removed',
        )
        content = re.sub(r'(?m)^generated_from_task:.*\n', '', content)
        assert 'generated_from_task' not in content

        tool, pool = self._make_tool(m)
        pool.instances = {'coder': self._instance(
            task_text='bake sourdough bread at altitude with a dutch oven',
            conversation_task='bake sourdough bread at altitude with a dutch oven',
        )}
        with caplog.at_level('INFO', logger='agent_cascade_logger'):
            result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}),
                               agent_instance_name='coder')

        # BUG_0183: zero-overlap is advisory, so the skill registers (not rejected).
        assert not result.startswith('REJECTED:'), f'tier-2 advisory skill must register, got: {result!r}'
        assert m.get_skill_metadata(name) is not None, 'skill must be registered after advisory pass'
        # Drift guard: the self-match warning must appear in the log (proves Tier-2 ran).
        assert any('shares NO vocabulary' in rec.message for rec in caplog.records), \
            f'expected zero-overlap self-match warning in log, got: {[r.message for r in caplog.records]}'

    def test_self_reported_field_cannot_override_run_task(self, fresh_manager, caplog):
        """A matching generated_from_task does not override an unrelated real task.

        BUG_0183: the real task (sourdough) has zero overlap with the skill's domain
        (postgres/pool), so the skill now registers with an advisory warning instead
        of being rejected. The caplog assertion proves the real task (not the
        self-reported field) was used for Tier-2."""
        import json as _json

        m = self.manager
        name = f"test-realtask-lie-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Manage PostgreSQL connection pooling for high throughput',
            triggers=['postgres', 'pool'],
            generated_from_task='bake sourdough bread at altitude with a dutch oven',
        )

        tool, pool = self._make_tool(m)
        pool.instances = {'coder': self._instance(
            task_text='bake sourdough bread at altitude with a dutch oven')}
        with caplog.at_level('INFO', logger='agent_cascade_logger'):
            result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}),
                               agent_instance_name='coder')

        # BUG_0183: zero-overlap is advisory, so the skill registers (not rejected).
        assert not result.startswith('REJECTED:'), f'the real task must win (advisory), got: {result!r}'
        assert m.get_skill_metadata(name) is not None, 'skill must be registered after advisory pass'
        # Drift guard: the self-match warning must appear in the log (proves Tier-2 ran against the real task).
        assert any('shares NO vocabulary' in rec.message for rec in caplog.records), \
            f'expected zero-overlap self-match warning in log, got: {[r.message for r in caplog.records]}'

    def test_matching_run_task_registers(self, fresh_manager):
        """When the real task matches, the proposal passes even without the field."""
        import json as _json

        m = self.manager
        name = f"test-realtask-match-{_uid()}"
        task = 'fix flaky retry loop in the skill manager'
        content = _make_skill_content(
            name=name,
            description='Fix a flaky retry loop in the skill manager by resetting the attempt counter',
            triggers=['retry', 'flaky', 'loop'],
            generated_from_task='placeholder to be removed',
        )
        content = re.sub(r'(?m)^generated_from_task:.*\n', '', content)

        tool, pool = self._make_tool(m)
        pool.instances = {'coder': self._instance(task_text=task, conversation_task=task)}
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}),
                           agent_instance_name='coder')

        assert not result.startswith('REJECTED'), f'real matching task should pass, got: {result!r}'
        assert m.get_skill_metadata(name) is not None


class TestProposeSkillOverlapGate:
    """Soft keyword-overlap gate in propose_skill (top-3 FULL-list overlap notice, advisory)."""

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        # Auto-approve by default so the NEW-skill path reaches registration when not rejected.
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def _approval_description(self, pool):
        """Return the description string passed to request_user_approval (the approval prompt)."""
        call_kwargs = pool.operation_manager.request_user_approval.call_args.kwargs
        return call_kwargs.get('description', '')

    def test_new_skill_overlap_produces_top3_feedback(self, fresh_manager):
        """REVERT-PROOF: a NEW skill overlapping >=3 incumbents yields a SOFT top-3 notice.

        Pre-feature there is no overlap text in the approval description → the 'overlap:' assertion
        fails. The gate must be soft (proceeds to approval + registration), never a hard reject.
        """
        m = self.manager
        import json as _json
        base = _uid()
        # Three distinct incumbents that share a common keyword cluster with the incoming proposal.
        for i, name in enumerate([f"overlap-inc-a-{base}", f"overlap-inc-b-{base}", f"overlap-inc-c-{base}"]):
            content = _make_skill_content(
                name=name,
                description=f'Shared cluster topic {i} about docker compose orchestration workflows',
                triggers=['docker', 'compose'],
                generated_from_task='docker compose workflow')
            assert m.register_skill_from_content(content, task_text='docker compose workflow')[0]

        # Propose a NEW skill whose keywords/triggers overlap all three incumbents. The extra
        # distinct tokens ("and deployment pipelines plus observability tracing") keep the difflib
        # similarity under SKILL_DUP_SIM_THRESHOLD (0.8) so it passes the HARD gate, while the shared
        # keyword cluster still scores >= SKILL_MATCH_THRESHOLD in the soft overlap gate
        # (verified: difflib ~0.77, match-score ~0.53).
        new_name = f"overlap-new-{base}"
        new_content = _make_skill_content(
            name=new_name,
            description='Shared cluster topic about docker compose orchestration workflows and deployment pipelines plus observability tracing',
            triggers=['docker', 'compose'],
            generated_from_task='docker compose workflow')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': new_content,
                                        'justification': 'j'}))
        # SOFT (D1): not rejected; proceeds to approval and registers.
        assert not result.startswith('REJECTED:'), f'overlap gate must be soft, got: {result!r}'
        pool.operation_manager.request_user_approval.assert_called_once()
        assert 'registered successfully' in result

        desc = self._approval_description(pool)
        # The notice + all three incumbent names with overlap percentages must be present.
        assert 'Keyword-overlap notice' in desc, f'missing overlap notice in: {desc!r}'
        assert 'overlap:' in desc
        for name in [f"overlap-inc-a-{base}", f"overlap-inc-b-{base}", f"overlap-inc-c-{base}"]:
            assert name in desc, f'incumbent {name!r} missing from overlap notice: {desc!r}'

    def test_overlap_includes_inactive_skill(self, fresh_manager):
        """REVERT-PROOF (full list): a DISABLED incumbent appears in the overlap feedback.

        Proves include_inactive=True is used (FULL list), not active-only. Pre-feature / with an
        active-only match the disabled skill would be absent from the notice → assertion fails.
        """
        m = self.manager
        import json as _json
        base = _uid()
        inc_name = f"overlap-inactive-inc-{base}"
        content = _make_skill_content(
            name=inc_name,
            description='Specialized topic about kubernetes helm chart templating patterns',
            triggers=['kubernetes', 'helm'],
            generated_from_task='kubernetes helm')
        assert m.register_skill_from_content(content, task_text='kubernetes helm')[0]
        # Disable it: drops from the registry but keeps a servable on-disk file (re-surfaced by the index).
        ok, _ = m.disable_skill(inc_name)
        assert ok
        assert m.is_skill_disabled(inc_name) is True

        # The proposal shares the keyword cluster with the (disabled) incumbent but adds distinct
        # tokens so it passes the HARD similarity gate (< SKILL_DUP_SIM_THRESHOLD, 0.8); the shared
        # cluster keeps the soft overlap score >= SKILL_MATCH_THRESHOLD
        # (verified: difflib ~0.77, match-score ~0.53).
        new_name = f"overlap-inactive-new-{base}"
        new_content = _make_skill_content(
            name=new_name,
            description='Specialized topic about kubernetes helm chart templating patterns and rollout strategy plus progressive delivery observability',
            triggers=['kubernetes', 'helm'],
            generated_from_task='kubernetes helm')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': new_content,
                                        'justification': 'j'}))
        assert not result.startswith('REJECTED:'), f'overlap gate must be soft, got: {result!r}'
        desc = self._approval_description(pool)
        # The disabled incumbent MUST appear — proof the FULL list (incl. inactive) was matched.
        assert 'Keyword-overlap notice' in desc, f'missing overlap notice in: {desc!r}'
        assert inc_name in desc, f'disabled incumbent {inc_name!r} missing from FULL-list notice: {desc!r}'

    def test_update_excludes_own_incumbent_from_overlap(self, fresh_manager):
        """Self-exclusion (D3): an update's own incumbent name is NOT listed in the overlap notice."""
        m = self.manager
        import json as _json
        # Isolated candidate/production dirs + neutralized discovery refresh so the update's
        # candidate-flow registration (which runs AFTER the gate) succeeds in this test.
        tmp_path = Path(m._metrics_file).parent
        m._candidates_dir = tmp_path / 'agents' / 'global' / 'candidates'
        m._production_skills_dir = tmp_path / 'agents' / 'global' / 'skills'
        m._skill_paths = []
        m.invalidate_cache = lambda *a, **k: None
        m._ensure_discovered = lambda *a, **k: None

        base = _uid()
        # A second, overlapping incumbent so the notice is non-empty (self-exclusion is observable).
        # The two descriptions share the SAME keyword cluster (redis/caching/eviction/strategies/
        # memory/management/connection/pooling) in DIFFERENT word order. That decouples the two
        # gates: shared terms push the SOFT keyword-overlap score up (>= SKILL_MATCH_THRESHOLD),
        # while the word-order difference keeps the character-level difflib < SKILL_DUP_SIM_THRESHOLD
        # (0.8), so the re-proposal still passes the HARD duplicate gate. (A naive "append distinct
        # tokens" design fails: the distinct tokens carry higher IDF in a 2-skill corpus, which
        # dilutes the keyword score below the floor while simultaneously pushing difflib up.)
        other_name = f"overlap-other-{base}"
        other_content = _make_skill_content(
            name=other_name,
            description='redis caching eviction strategies memory management connection pooling',
            triggers=['redis', 'cache', 'eviction'],
            generated_from_task='redis cache')
        assert m.register_skill_from_content(other_content, task_text='redis cache')[0]

        name = f"overlap-self-{base}"
        content = _make_skill_content(
            name=name,
            description='connection pooling memory management eviction strategies redis caching',
            triggers=['redis', 'cache', 'eviction'],
            generated_from_task='redis cache')
        assert m.register_skill_from_content(content, task_text='redis cache')[0]

        updated = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated, 'justification': 'refine'}))
        assert not result.startswith('REJECTED:'), f'update must pass gate, got: {result!r}'
        desc = self._approval_description(pool)
        # The notice should be present (the OTHER incumbent overlaps), and the own name must NOT be
        # in the overlap LIST. Scope to the list lines (name + 'overlap:' on one line): the header
        # legitimately contains the name ("Update Existing Skill: <name>"), so a whole-desc check is wrong.
        assert 'Keyword-overlap notice' in desc, f'expected overlap notice from other incumbent: {desc!r}'
        list_lines = [ln for ln in desc.splitlines() if 'overlap:' in ln]
        assert list_lines, f'no overlap-list lines found in description: {desc!r}'
        own_in_list = any(name in ln for ln in list_lines)
        assert not own_in_list, f'own incumbent {name!r} must be excluded from overlap list: {list_lines!r}'

    def test_no_overlap_no_notice(self, fresh_manager):
        """A NEW skill with disjoint keywords produces NO overlap notice and still registers."""
        m = self.manager
        import json as _json
        base = _uid()
        inc_name = f"overlap-none-inc-{base}"
        content = _make_skill_content(
            name=inc_name,
            description='Best practices for Docker builds and images',
            triggers=['docker', 'compose'],
            generated_from_task='docker best practices')
        assert m.register_skill_from_content(content, task_text='docker best practices')[0]

        new_name = f"overlap-none-new-{base}"
        distinct = _make_skill_content(
            name=new_name,
            description='Run PostgreSQL database migrations safely with rollback',
            triggers=['sql', 'postgres'],
            generated_from_task='postgres migration')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': distinct,
                                        'justification': 'j'}))
        assert not result.startswith('REJECTED:'), f'distinct skill must pass gate, got: {result!r}'
        assert 'registered successfully' in result
        desc = self._approval_description(pool)
        assert 'Keyword-overlap notice' not in desc, f'unexpected overlap notice for disjoint skill: {desc!r}'

    def test_floor_filters_trivial_overlap(self, fresh_manager):
        """D2 floor: a proposal sharing only ~1 common token scores below SKILL_MATCH_THRESHOLD and is omitted."""
        m = self.manager
        import json as _json
        base = _uid()
        inc_name = f"overlap-floor-inc-{base}"
        # Incumbent with a distinct keyword set; the proposal shares at most one generic token.
        content = _make_skill_content(
            name=inc_name,
            description='Quantum chromodynamics lattice simulation annealing protocol',
            triggers=['lattice', 'chromodynamics'],
            generated_from_task='lattice chromodynamics')
        assert m.register_skill_from_content(content, task_text='lattice chromodynamics')[0]

        new_name = f"overlap-floor-new-{base}"
        # Shares only the generic token "protocol" with the incumbent → trivial overlap, below floor.
        distinct = _make_skill_content(
            name=new_name,
            description='Culinary pastry recipe baking protocol for laminated dough',
            triggers=['pastry', 'baking'],
            generated_from_task='pastry baking')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': distinct,
                                        'justification': 'j'}))
        assert not result.startswith('REJECTED:'), f'distinct skill must pass gate, got: {result!r}'
        desc = self._approval_description(pool)
        # The trivially-overlapping incumbent must NOT be listed (below the 0.15 floor).
        if 'Keyword-overlap notice' in desc:
            assert inc_name not in desc, f'trivial overlap {inc_name!r} should be filtered by floor: {desc!r}'


class TestProposeSkillCrossReferenceWarning:
    """BUG_0199 — propose_skill reports a NON-FATAL warning for body references that
    resolve to no registered skill (backtick names and [[wiki]] targets).

    Revert-proof: every positive test asserts the warning header is present, so
    stashing the feature makes it fail; negative tests assert the header's absence
    on paths where a false positive would be a regression.
    """

    _HEADER = 'SKILL-REFERENCE WARNING'

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        # Auto-approve by default so proposals reach registration.
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def _approval_description(self, pool):
        """Return the description string passed to request_user_approval (the approval prompt)."""
        call_kwargs = pool.operation_manager.request_user_approval.call_args.kwargs
        return call_kwargs.get('description', '')

    def _register_target(self, m, name):
        """Register a resolvable target skill so references to it resolve."""
        task = f'{name} target skill for reference resolution'
        content = _make_skill_content(
            name=name,
            description=task,
            triggers=['refres', 'target'],
            generated_from_task=task,
        )
        assert m.register_skill_from_content(content, task_text=task)[0], 'target registration failed'

    def test_resolvable_backtick_reference_no_warning(self, fresh_manager):
        """A backtick reference to a REGISTERED skill produces no warning."""
        m = self.manager
        import json as _json
        base = _uid()
        target = f"target-skill-{base}"
        self._register_target(m, target)
        new_name = f"backtick-ref-{base}"
        body = (f"## Instructions\n\nPair with `{target}` for the companion workflow. "
                'Follow the paired procedure before finishing the task.\n')
        content = _make_skill_content(
            name=new_name,
            description='Backtick cross-reference resolution scenario for reference scan',
            triggers=['backtick', 'reference'],
            body=body,
            generated_from_task='backtick cross-reference resolution scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result, f'registration failed: {result!r}'
        assert self._HEADER not in result, f'resolvable reference must not warn: {result!r}'

    def test_resolvable_wiki_reference_no_warning(self, fresh_manager):
        """A [[wiki]] reference to a REGISTERED skill produces no warning."""
        m = self.manager
        import json as _json
        base = _uid()
        target = f"target-skill-{base}"
        self._register_target(m, target)
        new_name = f"wikiref-{base}"
        body = (f"## Instructions\n\nPair with [[{target}]] for the companion workflow. "
                'Follow the paired procedure before finishing the task.\n')
        content = _make_skill_content(
            name=new_name,
            description='Wiki cross-reference resolution scenario for reference scan',
            triggers=['wikiref', 'reference'],
            body=body,
            generated_from_task='wiki cross-reference resolution scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result, f'registration failed: {result!r}'
        assert self._HEADER not in result, f'resolvable wiki reference must not warn: {result!r}'

    def test_unresolvable_reference_warns_with_suggestion(self, fresh_manager):
        """A typo'd reference (Levenshtein 1 from a registered name) warns WITH a suggestion,
        and registration still succeeds (non-fatal)."""
        m = self.manager
        import json as _json
        base = _uid()
        registered = f"cache-miss-trace-{base}"
        typo = f"cache-mass-trace-{base}"
        self._register_target(m, registered)
        new_name = f"typoref-{base}"
        body = (f"## Instructions\n\nPair with `{typo}` for the companion trace workflow. "
                'Follow the paired procedure before finishing the task.\n')
        content = _make_skill_content(
            name=new_name,
            description='Typo cross-reference suggestion scenario for reference scan',
            triggers=['typoref', 'suggestion'],
            body=body,
            generated_from_task='typo cross-reference suggestion scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result, f'warning must be non-fatal: {result!r}'
        assert self._HEADER in result, f'missing warning: {result!r}'
        assert f'did you mean "{registered}"' in result, f'missing suggestion: {result!r}'
        assert 'edit distance 1' in result, f'missing distance: {result!r}'

    def test_typo_outside_cue_position_still_flagged(self, fresh_manager):
        """The typo tier fires on a plain (non-cue) line: a near-registered name in a bullet."""
        m = self.manager
        import json as _json
        base = _uid()
        registered = f"cache-miss-trace-{base}"
        typo = f"cache-mass-trace-{base}"
        self._register_target(m, registered)
        new_name = f"typotier-{base}"
        # No cue word on the line ("is the companion approach" carries none).
        body = (f"## Instructions\n\n- `{typo}` is the companion approach for trace analysis. "
                'Apply it before finishing the task in this workflow area.\n')
        content = _make_skill_content(
            name=new_name,
            description='Typo tier non-cue position scenario for reference scan',
            triggers=['typotier', 'noncue'],
            body=body,
            generated_from_task='typo tier non-cue position scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert self._HEADER in result, f'typo tier must flag non-cue typos: {result!r}'
        assert f'did you mean "{registered}"' in result

    def test_own_name_not_self_flagged(self, fresh_manager):
        """A skill referencing its OWN name (both forms) is never flagged."""
        m = self.manager
        import json as _json
        base = _uid()
        # Register a target so the registry is non-empty (an empty registry short-circuits
        # the scan, which would make this test pass for the wrong reason).
        self._register_target(m, f"target-skill-{base}")
        new_name = f"selfref-check-{base}"  # >=3 segments so it would be cue-tier shaped
        body = (f"## Instructions\n\nPair with `{new_name}` for the follow-up step. "
                f"Also see [[{new_name}]] for the full procedure and related guidance.\n")
        content = _make_skill_content(
            name=new_name,
            description='Self reference exclusion scenario for reference scan',
            triggers=['selfref', 'exclusion'],
            body=body,
            generated_from_task='self reference exclusion scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert self._HEADER not in result, f'self-name must not be flagged: {result!r}'

    def test_code_identifier_not_flagged(self, fresh_manager):
        """Ordinary code identifiers in non-cue lines are NOT skill references (false-positive guard)."""
        m = self.manager
        import json as _json
        base = _uid()
        target = f"target-skill-{base}"
        self._register_target(m, target)
        new_name = f"coderef-{base}"
        body = ('## Instructions\n\n'
                'The helper `difflib.get_close_matches` resolves candidate names. '
                'A `mixed-line-ending` setting is a separate concern here. '
                'The value `some_local_var` stays local to the function scope.\n')
        content = _make_skill_content(
            name=new_name,
            description='Code identifier false positive guard scenario for reference scan',
            triggers=['coderef', 'identifier'],
            body=body,
            generated_from_task='code identifier false positive guard scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert self._HEADER not in result, f'code identifiers must not be flagged: {result!r}'

    def test_no_double_report(self, fresh_manager):
        """The same broken token in backtick AND wiki form is reported exactly once."""
        m = self.manager
        import json as _json
        base = _uid()
        self._register_target(m, f"target-skill-{base}")  # non-empty registry so the scan runs
        broken = f"broken-ref-{base}"
        new_name = f"dedupref-{base}"
        body = (f"## Instructions\n\nPair with `{broken}` and also [[{broken}]] for the "
                'companion workflow. Follow the paired procedure before finishing.\n')
        content = _make_skill_content(
            name=new_name,
            description='Deduplication scenario for reference scan reporting',
            triggers=['dedupref', 'report'],
            body=body,
            generated_from_task='deduplication scenario for reference scan reporting')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert self._HEADER in result
        assert result.count('unresolved skill reference') == 1, f'double report: {result!r}'

    def test_warning_appended_on_update_candidate_path(self, fresh_manager):
        """An UPDATE (candidate flow) with a broken reference warns AND reports success."""
        m = self.manager
        import json as _json
        base = _uid()
        name = f"updateref-{base}"
        target = f"cache-miss-trace-{base}"
        typo = f"cache-mass-trace-{base}"
        self._register_target(m, name)
        self._register_target(m, target)
        task = f'{name} update with broken cross reference'
        body = (f"## Instructions\n\nPair with `{typo}` for the companion trace workflow. "
                'Follow the paired procedure before finishing the task.\n')
        content = _make_skill_content(
            name=name,
            description=task,
            triggers=['updateref', 'candidate'],
            body=body,
            generated_from_task=task)
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}))
        assert 'updated successfully' in result, f'update failed: {result!r}'
        assert self._HEADER in result, f'missing warning on update path: {result!r}'

    def test_warning_never_blocks_candidate_promotion(self, fresh_manager):
        """Promotion is rating-driven and unaffected: a candidate with a broken reference is
        still promoted once it earns enough better ratings than the incumbent."""
        m = self.manager
        import json as _json
        base = _uid()
        name = f"promoteref-{base}"
        target = f"cache-miss-trace-{base}"
        typo = f"cache-mass-trace-{base}"
        _write_incumbent(m, name, '1.0.0')
        self._register_target(m, target)
        task = f'{name} promotion gate scenario with broken reference'
        body = (f"## Instructions\n\nPair with `{typo}` for the companion trace workflow. "
                'Follow the paired procedure before finishing the task.\n')
        content = _make_skill_content(
            name=name,
            description=task,
            triggers=['promoteref', 'gate'],
            body=body,
            generated_from_task=task)
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'j'}))
        assert 'updated successfully' in result, f'candidate update failed: {result!r}'
        assert self._HEADER in result, f'missing warning: {result!r}'
        cand_version = m.get_skill_metadata(name)['version']
        # Incumbent avg 5.0 (2 ratings) vs candidate avg 9.0 (CANDIDATE_MIN_RATINGS) -> promote.
        for r in (9.0,) * CANDIDATE_MIN_RATINGS:
            m.record_rating(name, r)
        with m._metrics_lock:
            m._metrics[name]['ratings_by_version']['1.0.0'] = {'count': 2, 'sum': 10.0, 'latest': 6.0}
        m.evaluate_candidates()
        from agent_cascade.skills.manager import _PRIORITY_SYSTEM
        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_SYSTEM, 'candidate with a warning must still be promotable'
        assert reg['version'] == cand_version

    def test_rating_only_path_unaffected(self, fresh_manager):
        """Rating-only mode returns before any content handling — never warns."""
        m = self.manager
        import json as _json
        base = _uid()
        name = f"ratingref-{base}"
        self._register_target(m, name)
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'rating': 8.5}))
        assert 'Recorded rating' in result, f'rating-only failed: {result!r}'
        assert self._HEADER not in result

    def test_rejection_paths_have_no_warning(self, fresh_manager):
        """Hard-gate and health-check rejections must not carry the advisory warning."""
        m = self.manager
        import json as _json
        base = _uid()
        # (a) Similarity-gate rejection: near-identical frontmatter to an existing skill.
        inc = f"similar-ref-{base}"
        inc_task = 'zebra crossing traffic signal audit protocol'
        inc_content = _make_skill_content(
            name=inc,
            description=inc_task,
            triggers=['zebra', 'crossing'],
            generated_from_task=inc_task)
        assert m.register_skill_from_content(inc_content, task_text=inc_task)[0]
        dup_name = f"similar-ref2-{base}"
        dup_content = _make_skill_content(
            name=dup_name,
            description=inc_task,
            triggers=['zebra', 'crossing'],
            generated_from_task=inc_task)
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': dup_name, 'skill_content': dup_content, 'justification': 'j'}))
        assert result.startswith('REJECTED:'), f'similarity gate should reject: {result!r}'
        assert self._HEADER not in result, f'rejection must not carry the warning: {result!r}'
        # (b) Health-check rejection: body below MIN_SKILL_BODY_LENGTH.
        short_name = f"shortref-{base}"
        short_content = _make_skill_content(
            name=short_name,
            description='Short body health check rejection scenario for reference scan',
            triggers=['shortref', 'health'],
            body='short',
            generated_from_task='short body health check rejection scenario for reference scan')
        result = tool.call(_json.dumps({'name': short_name, 'skill_content': short_content,
                                        'justification': 'j'}))
        assert result.startswith('REJECTED:'), f'health check should reject: {result!r}'
        assert self._HEADER not in result, f'rejection must not carry the warning: {result!r}'

    def test_notice_also_appears_in_approval_description(self, fresh_manager):
        """Hook B: the advisory is surfaced in the approval prompt so the pointer can be
        fixed before wasting a registration."""
        m = self.manager
        import json as _json
        base = _uid()
        self._register_target(m, f"target-skill-{base}")  # non-empty registry so the scan runs
        broken = f"broken-ref-{base}"
        new_name = f"apprref-{base}"
        body = (f"## Instructions\n\nPair with `{broken}` for the companion workflow. "
                'Follow the paired procedure before finishing the task.\n')
        content = _make_skill_content(
            name=new_name,
            description='Approval prompt notice scenario for reference scan',
            triggers=['apprref', 'notice'],
            body=body,
            generated_from_task='approval prompt notice scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        desc = self._approval_description(pool)
        assert 'Skill-reference notice' in desc, f'missing notice in approval prompt: {desc!r}'
        assert self._HEADER in desc
        assert f'"{broken}"' in desc

    def test_report_cap(self, fresh_manager):
        """At most SKILL_REF_MAX_REPORT items are listed; the overflow is summarized."""
        m = self.manager
        import json as _json
        from agent_cascade.tools.custom.propose_skill import SKILL_REF_MAX_REPORT
        base = _uid()
        self._register_target(m, f"target-skill-{base}")  # non-empty registry so the scan runs
        new_name = f"capref-{base}"
        refs = [f"broken-ref-{c}-{base}" for c in 'abcdefgh']  # 8 distinct broken refs
        body = '## Instructions\n\n' + ' '.join(f'Pair with `{r}`' for r in refs) + '.\n'
        content = _make_skill_content(
            name=new_name,
            description='Report cap scenario for reference scan',
            triggers=['capref', 'cap'],
            body=body,
            generated_from_task='report cap scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert result.count('unresolved skill reference') == SKILL_REF_MAX_REPORT, f'cap violated: {result!r}'
        assert f'+{len(refs) - SKILL_REF_MAX_REPORT} more' in result

    def test_disabled_skill_reference_is_not_flagged(self, fresh_manager):
        """A DISABLED skill that is still servable (on-disk + servable index) resolves: its
        reference must not be flagged. Mirrors the test_overlap_includes_inactive_skill setup."""
        m = self.manager
        import json as _json
        base = _uid()
        disabled = f"disabled-ref-{base}"
        _write_incumbent(m, disabled, '1.0.0')
        assert m.disable_skill(disabled)[0], 'disable failed'
        # Rebuild the servable index from the on-disk file so get_all_metadata(include_active_only=False)
        # re-surfaces the disabled name (manager.py: disabled names resolve only via _servable_index).
        m.discover(m._skill_paths)
        new_name = f"disref-{base}"
        body = (f"## Instructions\n\nPair with `{disabled}` for the companion workflow. "
                'Follow the paired procedure before finishing the task.\n')
        content = _make_skill_content(
            name=new_name,
            description='Disabled skill reference resolution scenario for reference scan',
            triggers=['disref', 'inactive'],
            body=body,
            generated_from_task='disabled skill reference resolution scenario for reference scan')
        tool, pool = self._make_tool(m)
        result = tool.call(_json.dumps({'name': new_name, 'skill_content': content, 'justification': 'j'}))
        assert 'registered successfully' in result
        assert self._HEADER not in result, f'disabled-but-servable skill must resolve: {result!r}'

    def test_scan_failure_does_not_break_registration(self, fresh_manager):
        """A raised detector must never fail the registration (whole scan is try/except-wrapped)."""
        m = self.manager
        import json as _json
        base = _uid()
        new_name = f"scanfail-{base}"
        content = _make_skill_content(
            name=new_name,
            description='Scan failure resilience scenario for reference scan',
            triggers=['scanfail', 'resilience'],
            generated_from_task='scan failure resilience scenario for reference scan')
        tool, pool = self._make_tool(m)
        with patch('agent_cascade.tools.custom.propose_skill._unresolved_skill_references',
                   side_effect=RuntimeError('boom')):
            result = tool.call(_json.dumps({'name': new_name, 'skill_content': content,
                                            'justification': 'j'}))
        assert 'registered successfully' in result, f'registration must survive a scan failure: {result!r}'
        assert self._HEADER not in result


class TestSkillReferenceScanHelper:
    """Pure helper-level tests for the BUG_0199 detector (no manager fixtures needed)."""

    def _scan(self, body, own_name='', registered=None, memory_names=None):
        from agent_cascade.tools.custom.propose_skill import _unresolved_skill_references
        return _unresolved_skill_references(
            body, own_name, registered or set(), memory_names or set())

    def test_tier_classification(self):
        reg = {'cache-miss-trace-abc'}
        # Cue tier: >=3-segment shaped tokens on a cue line, even with no close match.
        items = self._scan('Pair with `cache-mass-trace-abc` and `other-broken-name-xyz`.\n',
                           'self-skill', reg)
        assert len(items) == 2
        by_tok = {it[0].lower(): it for it in items}
        assert by_tok['cache-mass-trace-abc'][1] == 1, 'cue-position token must be tier 1'
        assert by_tok['cache-mass-trace-abc'][2] == 1, 'mass->miss is edit distance 1'
        assert by_tok['cache-mass-trace-abc'][3] == 'cache-miss-trace-abc'
        assert by_tok['other-broken-name-xyz'][1] == 1
        assert by_tok['other-broken-name-xyz'][3] is None, 'no close match -> no suggestion'
        # Typo tier: >=2-segment token on a NON-cue line, within distance 2 of a registered name.
        items = self._scan('- `cache-mass-trace-abc` is the companion approach.\n',
                           'self-skill', reg)
        assert len(items) == 1
        assert items[0][1] == 2, 'non-cue near-registered token must be tier 2'

    def test_own_name_excluded(self):
        reg = {'other-skill-name-xyz'}
        # 'brand-new-skill-abc' is NOT registered, but it is the skill's own name -> excluded.
        items = self._scan('Pair with `brand-new-skill-abc`.\n', 'brand-new-skill-abc', reg)
        assert items == []

    def test_dedup_case_insensitive(self):
        reg = {'alpha-beta-gamma'}
        body = 'Pair with `Broken-Ref-One-xyz` and `broken-ref-one-xyz` plus [[broken-ref-one-xyz]].\n'
        items = self._scan(body, 'self', reg)
        assert len(items) == 1, 'same token in mixed-case backtick + wiki form must report once'

    def test_memory_whitelist_suppresses_wiki_target(self):
        reg = {'some-registered-skill-name'}
        # [[some-memory-lesson]] matches the in-memory .agent_lessons index -> not flagged.
        items = self._scan('Related: [[some-memory-lesson]] and `some-registered-skill-name`.\n',
                           'self', reg, {'some-memory-lesson'})
        assert items == []
        # Without the whitelist the same wiki target IS flagged (proves the whitelist did the work).
        items = self._scan('Related: [[some-memory-lesson]]\n', 'self', reg, set())
        assert len(items) == 1

    def test_empty_registry_short_circuits(self):
        items = self._scan('Pair with `broken-ref-one-xyz`.\n', 'self', set(), set())
        assert items == []

    def test_scan_mode_knob(self):
        """SKILL_REF_SCAN_MODE selects a single tier ('cue'/'typo') or disables the scan ('off')."""
        import agent_cascade.tools.custom.propose_skill as ps
        reg = {'cache-miss-trace-abc'}
        cue_body = 'Pair with `other-broken-name-xyz`.\n'
        typo_body = '- `cache-mass-trace-abc` is the companion approach.\n'
        with patch.object(ps, 'SKILL_REF_SCAN_MODE', 'off'):
            assert ps._unresolved_skill_references(cue_body, 'self', reg, set()) == []
            assert ps._unresolved_skill_references(typo_body, 'self', reg, set()) == []
        with patch.object(ps, 'SKILL_REF_SCAN_MODE', 'cue'):
            items = ps._unresolved_skill_references(cue_body, 'self', reg, set())
            assert len(items) == 1 and items[0][1] == 1, 'cue mode must keep tier 1'
            assert ps._unresolved_skill_references(typo_body, 'self', reg, set()) == []
        with patch.object(ps, 'SKILL_REF_SCAN_MODE', 'typo'):
            assert ps._unresolved_skill_references(cue_body, 'self', reg, set()) == []
            items = ps._unresolved_skill_references(typo_body, 'self', reg, set())
            assert len(items) == 1 and items[0][1] == 2, 'typo mode must keep tier 2'

    def test_formatter_cap_and_suggestion(self):
        from agent_cascade.tools.custom.propose_skill import _format_skill_reference_warning
        from agent_cascade.tools.custom.propose_skill import SKILL_REF_MAX_REPORT
        # Suggestion line wording.
        text = _format_skill_reference_warning([('cache-mass-trace-abc', 1, 1, 'cache-miss-trace-abc')])
        assert 'did you mean "cache-miss-trace-abc"' in text
        assert 'edit distance 1' in text
        # No-suggestion wording.
        text = _format_skill_reference_warning([('other-broken-name-xyz', 1, 0, None)])
        assert 'no registered skill is close to it' in text
        # Cap: 8 items -> SKILL_REF_MAX_REPORT listed + overflow summary.
        items = [(f'broken-ref-{c}-xyz', 1, 0, None) for c in 'abcdefgh']
        text = _format_skill_reference_warning(items)
        assert text.count('unresolved skill reference') == SKILL_REF_MAX_REPORT
        assert f'+{8 - SKILL_REF_MAX_REPORT} more' in text
        # Empty.
        assert _format_skill_reference_warning([]) == ''


class TestProposeSkillAutoActivateInactive:
    """Req 3 — auto-activate upgraded-inactive skills via enable_skill on successful registration."""

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        # Auto-approve by default so the re-proposal reaches registration.
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def _isolate_dirs(self, m):
        """Isolated candidate/production dirs + neutralized discovery refresh so re-proposal registration succeeds."""
        tmp_path = Path(m._metrics_file).parent
        m._candidates_dir = tmp_path / 'agents' / 'global' / 'candidates'
        m._production_skills_dir = tmp_path / 'agents' / 'global' / 'skills'
        m._skill_paths = []
        m.invalidate_cache = lambda *a, **k: None
        m._ensure_discovered = lambda *a, **k: None

    def test_upgrade_of_inactive_skill_reactivates(self, fresh_manager):
        """REVERT-PROOF (inactive→active flip): re-proposing a disabled skill re-enables it.

        Pre-feature register never clears _disabled_names → the skill stays disabled → the final
        `is_skill_disabled is False` assertion fails. This is the load-bearing proof for Req 3.
        """
        m = self.manager
        import json as _json
        self._isolate_dirs(m)
        name = f"autoact-inactive-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Best practices for Docker builds and images',
            triggers=['docker', 'compose'],
            generated_from_task='docker best practices')
        assert m.register_skill_from_content(content, task_text='docker best practices')[0]

        ok, _ = m.disable_skill(name)
        assert ok
        assert m.is_skill_disabled(name) is True

        # Re-propose the SAME (now-inactive) name with updated content.
        updated = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        tool, _ = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated, 'justification': 'refine'}))
        # Success + the flip: skill is back in the registry and no longer disabled.
        assert not result.startswith('REJECTED:'), f're-proposal must succeed, got: {result!r}'
        assert 'successfully' in result
        assert m.get_skill_metadata(name) is not None
        assert m.is_skill_disabled(name) is False, 're-proposed inactive skill must be re-enabled (Req 3 flip)'

    def test_active_upgrade_not_reenabled_no_side_effect(self, fresh_manager):
        """An ACTIVE re-proposal succeeds and stays enabled (guard is a no-op path; enable not needed)."""
        m = self.manager
        import json as _json
        self._isolate_dirs(m)
        name = f"autoact-active-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Best practices for Docker builds and images',
            triggers=['docker', 'compose'],
            generated_from_task='docker best practices')
        assert m.register_skill_from_content(content, task_text='docker best practices')[0]
        assert m.is_skill_disabled(name) is False

        updated = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        tool, _ = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated, 'justification': 'refine'}))
        assert not result.startswith('REJECTED:'), f'active re-proposal must succeed, got: {result!r}'
        assert 'successfully' in result
        # Was never disabled → still enabled; the re-enable note must NOT appear.
        assert m.is_skill_disabled(name) is False
        assert 're-enabled' not in result

    def test_failed_registration_does_not_enable(self, fresh_manager):
        """If registration fails, enable_skill must NOT fire (a disabled skill stays disabled)."""
        m = self.manager
        import json as _json
        self._isolate_dirs(m)
        name = f"autoact-fail-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Best practices for Docker builds and images',
            triggers=['docker', 'compose'],
            generated_from_task='docker best practices')
        assert m.register_skill_from_content(content, task_text='docker best practices')[0]

        ok, _ = m.disable_skill(name)
        assert ok
        assert m.is_skill_disabled(name) is True

        # Force register failure: the proposal passes pre-checks but register returns (False, [...]).
        # Wrap only register_skill_from_content on the REAL manager (keep it a real SkillManager so
        # enable_skill stays callable); spy on enable_skill to prove the re-enable guard did NOT fire.
        tool, pool = self._make_tool(m)
        _orig_register = m.register_skill_from_content
        m.register_skill_from_content = MagicMock(return_value=(False, ['forced failure']))
        _enable_calls = []
        _orig_enable = m.enable_skill
        m.enable_skill = lambda *a, **k: _enable_calls.append((a, k)) or (True, 'enabled')
        try:
            result = tool.call(_json.dumps({'name': name, 'skill_content': content, 'justification': 'refine'}))
        finally:
            m.register_skill_from_content = _orig_register
            m.enable_skill = _orig_enable
        assert not 'successfully' in result or result.startswith('Failed'), f'unexpected success: {result!r}'
        # enable_skill must NOT have been called on a failed registration.
        assert _enable_calls == [], f'enable_skill must not fire on register failure, got: {_enable_calls}'
        # The disabled skill stays disabled.
        assert m.is_skill_disabled(name) is True

    def test_inactive_reproposal_cannot_downgrade_installed_version(self, fresh_manager):
        """BUG_0120: the disabled/new-skill path must not overwrite a newer production version.

        A disabled skill is absent from the registry, so `is_update` is False and the proposal
        takes the new-skill path (which writes production directly). An explicit lower version
        must still be advanced past the installed file's version.
        """
        m = self.manager
        import json as _json
        self._isolate_dirs(m)
        name = f"autoact-downgrade-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Best practices for Docker builds and images',
            triggers=['docker', 'compose'],
            generated_from_task='docker best practices'
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        assert m.register_skill_from_content(content, task_text='docker best practices')[0]
        assert m.get_skill_metadata(name)['version'] == '2.0.0'

        ok, _ = m.disable_skill(name)
        assert ok and m.is_skill_disabled(name) is True
        # discover() drops disabled skills from the registry; simulate that post-restart state
        # so the re-proposal takes the new-skill path (direct production write), as in the
        # reported repro. Without the version guard this overwrites v2.0.0 with v1.5.0.
        with m._write_lock:
            m._skills_registry.pop(name, None)
        m._rebuild_index()
        assert m.get_skill_metadata(name) is None

        downgraded = content.replace('Follow these steps carefully', 'Follow these revised steps carefully')
        downgraded = downgraded.replace('version: 2.0.0', 'version: 1.5.0')
        tool, _ = self._make_tool(m)
        result = tool.call(_json.dumps({'name': name, 'skill_content': downgraded, 'justification': 'refine'}))

        assert 'v2.0.1' in result and '1.5.0' not in result
        assert m.is_skill_disabled(name) is False
        prod_file = m._production_skills_dir / name / 'SKILL.md'
        on_disk = prod_file.read_text(encoding='utf-8')
        assert re.search(r'(?m)^version:\s*2\.0\.1\s*$', on_disk)
        assert m.get_skill_metadata(name)['version'] == '2.0.1'


# ===========================================================================
# Candidate flow — live-serving upgrade candidates (Phase 2 of skill evolution)
# ===========================================================================


def _write_incumbent(m, name: str, version: str = '1.0.0', body_marker: str = 'INCUMBENT_BODY'):
    """Write a production SKILL.md directly to the manager's production root and register it."""
    _, prod_root = m._candidate_dirs()  # returns (candidates_root, production_root)
    d = prod_root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: Incumbent skill version for candidate flow tests\n'
        f'version: {version}\ntriggers:\n  - candidate\n  - test\n---\n\n{body_marker}\n',
        encoding='utf-8')
    from agent_cascade.skills.manager import _PRIORITY_SYSTEM
    from agent_cascade.skills.parser import parse_skill_file
    parsed = parse_skill_file(d / 'SKILL.md')
    m._skills_registry[name] = {
        'name': name,
        'description': parsed.get('frontmatter', {}).get('description', ''),
        'source': 'system',
        'triggers': parsed.get('frontmatter', {}).get('triggers', []),
        'version': version,
        'file_path': str(d / 'SKILL.md'),
        '_priority': _PRIORITY_SYSTEM,
        '_parsed_data': parsed,
    }


class TestCandidateFlow:
    """Live-serving upgrade candidates: registration, serving priority, decision gate."""

    @pytest.fixture(autouse=True)
    def _candidate_env(self, fresh_manager, tmp_path):
        """Isolated metrics file + isolated candidate/production dirs (no real-tree writes).

        Neutralize evaluate_candidates()'s forced discovery refresh (invalidate_cache /
        _ensure_discovered) so the immediate gate trigger inside register_skill_from_content()
        can't re-scan/re-parse the manually staged registry mid-test.
        """
        self.manager = fresh_manager
        self.metrics_file = tmp_path / 'skills-metrics.json'
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        fresh_manager._candidates_dir = tmp_path / 'agents' / 'global' / 'candidates'
        fresh_manager._production_skills_dir = tmp_path / 'agents' / 'global' / 'skills'
        # Neutralize the forced discovery refresh inside evaluate_candidates() so the
        # manually staged registry entries survive (discover() would clear them).
        # _skill_paths=[] alone is not enough: invalidate_cache() resets the TTL and
        # _ensure_discovered() may still call discover([]) which clears the registry.
        # Point _skill_paths at the real tmp production + candidate dirs (mirroring the pool
        # tier list) so prune_stale_metrics() — now called at the end of evaluate_candidates()
        # — sees the incumbent on disk and does NOT prune it after a discard. With [] the
        # live set would be registry-only, and a just-discarded candidate's name (already
        # removed from the registry) would look stale even though its incumbent still exists.
        fresh_manager._skill_paths = [fresh_manager._production_skills_dir, fresh_manager._candidates_dir]
        fresh_manager.invalidate_cache = lambda *a, **k: None
        fresh_manager._ensure_discovered = lambda *a, **k: None
        yield

    # -- Serving priority ----------------------------------------------------

    def test_candidate_beats_incumbent_in_registry(self, fresh_manager):
        """A candidate registered with _PRIORITY_CANDIDATE=4 wins the registry over the incumbent."""
        from agent_cascade.skills.manager import _PRIORITY_AGENT, _PRIORITY_CANDIDATE, _PRIORITY_SYSTEM, _PRIORITY_USER

        # Existing tier constants untouched.
        assert (_PRIORITY_SYSTEM, _PRIORITY_AGENT, _PRIORITY_USER, _PRIORITY_CANDIDATE) == (1, 2, 3, 4)

        m = self.manager
        name = f"test-cand-priority-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        content = _make_skill_content(
            name=name,
            description='Candidate upgrade version for serving priority test',
            triggers=['candidate', 'priority'],
            generated_from_task='test candidate serving priority',
        )
        success, errors = m.register_skill_from_content(content, task_text='test candidate serving priority')
        assert success, f"upgrade registration failed: {errors}"

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_CANDIDATE
        assert 'candidates' in reg['file_path']
        # The candidate body is what gets served (winner resolution).
        assert m.load_full_instructions(name, count_load=False) == content.split('---\n', 2)[2].strip()

    def test_candidate_tier_discovered_with_highest_priority(self, fresh_manager):
        """Discovery of the candidates root registers skills at _PRIORITY_CANDIDATE."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        m = self.manager
        name = f"test-cand-discovery-{_uid()}"
        cand_root, prod_root = m._candidate_dirs()
        d = cand_root / name
        d.mkdir(parents=True)
        (d / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: Candidate tier discovery test skill body\n'
            'version: 2.0.0\ntriggers:\n  - candidate\n---\n\nCANDIDATE_DISCOVERY_BODY\n',
            encoding='utf-8')

        # Discover the full pool tier list (production + candidates), like the pool does.
        m._cache_ttl = 0.0
        m.discover([prod_root, cand_root])
        assert name in m._skills_registry
        assert m._skills_registry[name]['_priority'] == _PRIORITY_CANDIDATE
        assert m.get_candidate_names() == [name]

    # -- Upgrade → candidate file -------------------------------------------

    def test_upgrade_lands_in_candidates_dir(self, fresh_manager):
        """Re-proposing an existing name writes candidates/<name>/SKILL.md; production untouched."""
        m = self.manager
        name = f"test-cand-upgrade-{_uid()}"
        _write_incumbent(m, name, '1.0.0', body_marker='ORIGINAL_INCUMBENT')
        prod_file = (m._production_skills_dir / name / 'SKILL.md')
        original_prod = prod_file.read_text(encoding='utf-8')

        content = _make_skill_content(
            name=name,
            description='Upgrade candidate version for candidates dir test',
            triggers=['upgrade', 'candidate'],
            generated_from_task='test upgrade lands in candidates',
        )
        success, errors = m.register_skill_from_content(content, task_text='test upgrade lands in candidates')
        assert success, f"upgrade registration failed: {errors}"

        cand_file = (m._candidates_dir / name / 'SKILL.md')
        assert cand_file.exists(), 'candidate file must exist under agents/global/candidates/<name>/'
        assert prod_file.read_text(encoding='utf-8') == original_prod, 'production file must be untouched'
        reg = m._skills_registry[name]
        assert reg['file_path'] == str(cand_file)

    # -- Rating accumulation per version -------------------------------------

    def test_ratings_accrue_to_serving_candidate_version(self, fresh_manager):
        """While the candidate serves, ratings accrue to its own version key (schema 1.2)."""
        m = self.manager
        name = f"test-cand-ratings-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        content = _make_skill_content(
            name=name,
            description='Candidate version for per-version rating accumulation',
            triggers=['ratings', 'version'],
            generated_from_task='test per-version ratings',
        )
        success, _ = m.register_skill_from_content(content, task_text='test per-version ratings')
        assert success
        cand_version = m.get_skill_metadata(name)['version']

        m.record_rating(name, 8.0)
        m.record_rating(name, 9.0)
        entry = m.get_metrics(name)
        # Aggregate (backward compat) and per-version history both updated.
        assert entry['ratings']['count'] == 2
        assert abs(entry['ratings']['sum'] - 17.0) < 1e-9
        assert entry['ratings_by_version'][cand_version]['count'] == 2
        assert abs(entry['ratings_by_version'][cand_version]['sum'] - 17.0) < 1e-9

    # -- Decision gate: promote / discard ------------------------------------

    def test_promote_on_better(self, fresh_manager):
        m = self.manager
        name = f"test-cand-promote-better-{_uid()}"
        _write_incumbent(m, name, '1.0.0', body_marker='OLD_INCUMBENT')
        prod_file = (m._production_skills_dir / name / 'SKILL.md')

        # Distinct candidate version (2.0.0) so its rating history does not share the
        # incumbent's ratings_by_version['1.0.0'] key — otherwise the two versions collide
        # and the gate compares a polluted baseline against itself.
        content = _make_skill_content(
            name=name,
            description='Better candidate version for promotion test',
            triggers=['promote', 'better'],
            generated_from_task='test promote on better average',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        success, _ = m.register_skill_from_content(content, task_text='test promote on better average')
        assert success
        cand_version = m.get_skill_metadata(name)['version']

        # Incumbent avg 5.0 (2 ratings) vs candidate avg 9.2 (CANDIDATE_MIN_RATINGS ratings) → promote.
        for r in (9.0, 9.0, 9.0, 9.0, 10.0):
            m.record_rating(name, r)  # these land on the candidate version key (it serves)
        # Seed the incumbent's own history directly (pre-candidacy era).
        with m._metrics_lock:
            m._metrics[name]['ratings_by_version']['1.0.0'] = {'count': 2, 'sum': 10.0, 'latest': 6.0}

        # Candidate now has exactly CANDIDATE_MIN_RATINGS ratings on its own key → gate crossed.
        assert m._version_rating_avg(name, cand_version)[1] == CANDIDATE_MIN_RATINGS
        m.evaluate_candidates()

        from agent_cascade.skills.manager import _PRIORITY_SYSTEM
        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_SYSTEM, 'promoted candidate must be back at SYSTEM priority'
        assert reg['file_path'] == str(prod_file)
        assert reg['version'] == cand_version
        assert not (m._candidates_dir / name).exists(), 'candidate dir must be deleted on promote'
        # Metrics transfer: aggregate mirrors the winner's history; per-version intact.
        entry = m.get_metrics(name)
        assert entry['ratings']['count'] == CANDIDATE_MIN_RATINGS
        assert abs(entry['ratings']['sum'] - (9.0 * 4 + 10.0)) < 1e-9
        assert '1.0.0' in entry['ratings_by_version'] and cand_version in entry['ratings_by_version']

    def test_promote_on_equal(self, fresh_manager):
        m = self.manager
        name = f"test-cand-promote-equal-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        prod_file = (m._production_skills_dir / name / 'SKILL.md')

        # Give the candidate a distinct version (2.0.0) so its rating history does not share
        # the incumbent's ratings_by_version['1.0.0'] key — otherwise the two versions collide
        # and the gate compares a polluted baseline against itself.
        content = _make_skill_content(
            name=name,
            description='Equal-average candidate version for promotion test',
            triggers=['promote', 'equal'],
            generated_from_task='test promote on equal average',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        success, _ = m.register_skill_from_content(content, task_text='test promote on equal average')
        assert success
        cand_version = m.get_skill_metadata(name)['version']

        # Both versions avg 7.0 → "better or equal" promotes.
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 2, 'sum': 14.0, 'latest': 8.0}
        # Candidate: exactly CANDIDATE_MIN_RATINGS ratings averaging 7.0 (== incumbent avg).
        for r in (6.0, 7.0, 8.0) + (7.0,) * (CANDIDATE_MIN_RATINGS - 3):
            m.record_rating(name, r)
        m.evaluate_candidates()

        reg = m._skills_registry[name]
        assert reg['_priority'] == 1 and reg['version'] == cand_version
        assert reg['file_path'] == str(prod_file)
        assert not (m._candidates_dir / name).exists()

    def test_discard_on_worse(self, fresh_manager):
        m = self.manager
        name = f"test-cand-discard-worse-{_uid()}"
        _write_incumbent(m, name, '1.0.0', body_marker='KEEP_INCUMBENT')
        prod_file = (m._production_skills_dir / name / 'SKILL.md')

        # Distinct candidate version (2.0.0) so its rating history does not corrupt the
        # incumbent's shared 1.0.0 key — the discard must revert the aggregate exactly.
        content = _make_skill_content(
            name=name,
            description='Worse candidate version for discard test',
            triggers=['discard', 'worse'],
            generated_from_task='test discard on worse average',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        success, _ = m.register_skill_from_content(content, task_text='test discard on worse average')
        assert success
        cand_version = m.get_skill_metadata(name)['version']

        # Incumbent avg 8.0 (2) vs candidate avg 5.0 (CANDIDATE_MIN_RATINGS) → discard.
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 2, 'sum': 16.0, 'latest': 9.0}
        # Candidate: exactly CANDIDATE_MIN_RATINGS ratings averaging 5.0 (< incumbent avg).
        for r in (4.0, 5.0, 6.0) + (5.0,) * (CANDIDATE_MIN_RATINGS - 3):
            m.record_rating(name, r)
        m.evaluate_candidates()

        # Candidate gone; next discovery restores the incumbent to service.
        assert not (m._candidates_dir / name).exists(), 'candidate dir must be deleted on discard'
        # Restore via explicit discovery of both roots (mirrors the pool tier list).
        _, prod_root = m._candidate_dirs()
        m.invalidate_cache()
        m.discover([prod_root, m._candidates_dir])
        reg = m._skills_registry.get(name)
        assert reg is not None, 'incumbent must be restored to the registry on next discovery'
        assert reg['_priority'] == 1 and reg['version'] == '1.0.0'
        # Metrics: aggregate reverted to incumbent history; candidate entry kept as evidence.
        entry = m.get_metrics(name)
        assert entry['ratings']['count'] == 2
        assert abs(entry['ratings']['sum'] - 16.0) < 1e-9
        assert cand_version in entry['ratings_by_version'], 'candidate per-version history must be kept'

    def test_gate_waits_for_min_ratings(self, fresh_manager):
        """Below CANDIDATE_MIN_RATINGS the candidate stays pending (no decision)."""
        m = self.manager
        name = f"test-cand-gate-wait-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        # Distinct candidate version (2.0.0) so its rating count is tracked separately from
        # the incumbent's 1.0.0 key — otherwise the shared key reaches the gate threshold early.
        content = _make_skill_content(
            name=name,
            description='Pending candidate version for min-ratings gate test',
            triggers=['gate', 'wait'],
            generated_from_task='test gate waits for min ratings',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        success, _ = m.register_skill_from_content(content, task_text='test gate waits for min ratings')
        assert success

        # Only CANDIDATE_MIN_RATINGS - 1 ratings (below the gate) — even a worse candidate survives.
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 1, 'sum': 10.0, 'latest': 10.0}
        for r in (1.0, 2.0) + (1.0,) * (CANDIDATE_MIN_RATINGS - 3):
            m.record_rating(name, r)
        m.evaluate_candidates()

        assert m.get_candidate_names() == [name], 'candidate must remain pending below the rating gate'

    def test_metrics_transfer_keeps_total_loads(self, fresh_manager):
        """On promote, total_loads (cumulative across versions) is kept as-is."""
        m = self.manager
        name = f"test-cand-loads-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        # Distinct candidate version (2.0.0) so its rating history is separable from the
        # incumbent's shared 1.0.0 key (the gate mirrors the winner's per-version history).
        content = _make_skill_content(
            name=name,
            description='Candidate version for total_loads preservation test',
            triggers=['loads', 'transfer'],
            generated_from_task='test total loads kept on gate',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        success, _ = m.register_skill_from_content(content, task_text='test total loads kept on gate')
        assert success

        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry['total_loads'] = 42
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 1, 'sum': 5.0, 'latest': 5.0}
        # Candidate: exactly CANDIDATE_MIN_RATINGS ratings (all 9.0) → gate crossed, promotes.
        for r in (9.0,) * CANDIDATE_MIN_RATINGS:
            m.record_rating(name, r)
        m.evaluate_candidates()

        entry = m.get_metrics(name)
        assert entry['total_loads'] == 42, 'total_loads must be kept across the gate'
        assert entry['ratings']['count'] == CANDIDATE_MIN_RATINGS and abs(entry['ratings']['sum'] - 9.0 * CANDIDATE_MIN_RATINGS) < 1e-9

    # -- Legacy (schema 1.1) incumbent handling --------------------------------

    def test_legacy_incumbent_backfill(self, fresh_manager):
        """A 1.1 metrics entry gets ratings_by_version[prod_version] seeded at candidate creation."""
        m = self.manager
        name = f"test-cand-legacy-backfill-{_uid()}"
        _write_incumbent(m, name, '1.2.3')

        # Simulate a schema-1.1 incumbent: aggregate ratings, no ratings_by_version.
        with m._metrics_lock:
            m._metrics[name] = {
                'total_loads': 7,
                'by_version': {
                    '1.2.3': 7
                },
                'ratings': {
                    'count': 2,
                    'sum': 15.0,
                    'latest': 8.0,
                    'last_version': '1.2.3'
                },
            }

        content = _make_skill_content(
            name=name,
            description='Candidate over a legacy schema-1.1 incumbent skill',
            triggers=['legacy', 'backfill'],
            generated_from_task='test legacy incumbent backfill',
        )
        success, _ = m.register_skill_from_content(content, task_text='test legacy incumbent backfill')
        assert success

        entry = m.get_metrics(name)
        assert entry['ratings_by_version']['1.2.3'] == {'count': 2, 'sum': 15.0, 'latest': 8.0}, \
            'legacy aggregate must be seeded into ratings_by_version[<incumbent version>]'

    def test_legacy_discard_revert_exactness(self, fresh_manager):
        """Discarding a candidate over a legacy incumbent reverts the aggregate exactly."""
        m = self.manager
        name = f"test-cand-legacy-discard-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        with m._metrics_lock:
            m._metrics[name] = {
                'total_loads': 5,
                'by_version': {
                    '1.0.0': 5
                },
                'ratings': {
                    'count': 2,
                    'sum': 14.0,
                    'latest': 9.0,
                    'last_version': '1.0.0'
                },
            }

        # Distinct candidate version (2.0.0) so its ratings don't corrupt the backfilled
        # incumbent 1.0.0 key — the discard must revert the aggregate exactly to count 2.
        content = _make_skill_content(
            name=name,
            description='Candidate discarded over a legacy incumbent skill',
            triggers=['legacy', 'discard'],
            generated_from_task='test legacy discard revert exactness',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        success, _ = m.register_skill_from_content(content, task_text='test legacy discard revert exactness')
        assert success

        # Candidate is worse (avg 4.0 × CANDIDATE_MIN_RATINGS) than incumbent (avg 7.0×2) → discard.
        for r in (3.0, 4.0, 5.0) + (4.0,) * (CANDIDATE_MIN_RATINGS - 3):
            m.record_rating(name, r)
        m.evaluate_candidates()

        entry = m.get_metrics(name)
        assert entry['ratings']['count'] == 2 and abs(entry['ratings']['sum'] - 14.0) < 1e-9, \
            'aggregate must revert exactly to the incumbent history'
        assert entry['total_loads'] == 5

    # -- Version resolution ----------------------------------------------------

    def test_incumbent_version_parsed_from_file(self, fresh_manager):
        """prod_version comes from the incumbent FILE frontmatter, not the registry."""
        m = self.manager
        name = f"test-cand-file-version-{_uid()}"
        _write_incumbent(m, name, '3.1.4', body_marker='FILE_VERSION_INCUMBENT')

        # Seed a minimal legacy aggregate so the backfill path has something to seed from;
        # an unrated incumbent (no ratings block) is not backfilled, which would skip the key.
        with m._metrics_lock:
            m._metrics[name] = {
                'total_loads': 1,
                'by_version': {
                    '3.1.4': 1
                },
                'ratings': {
                    'count': 1,
                    'sum': 7.0,
                    'latest': 7.0,
                    'last_version': '3.1.4'
                },
            }

        content = _make_skill_content(
            name=name,
            description='Candidate over a file-versioned incumbent skill here',
            triggers=['file', 'version'],
            generated_from_task='test incumbent version from file',
        )
        success, _ = m.register_skill_from_content(content, task_text='test incumbent version from file')
        assert success

        # Backfill must have used the FILE version (3.1.4) as the key.
        entry = m.get_metrics(name)
        assert '3.1.4' in entry['ratings_by_version']

    # -- Decision baseline / metrics seeding (BUG_0121) -----------------------

    def test_unrated_incumbent_gets_explicit_empty_baseline(self, fresh_manager):
        """BUG_0121: an unrated incumbent must get its OWN empty per-version key.

        Without it, the incumbent's baseline is read from the aggregate — which later holds
        the candidate's own ratings, i.e. the gate compares the candidate with itself.
        """
        m = self.manager
        name = f"test-cand-unrated-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        assert 'ratings_by_version' not in m.get_metrics(name), 'precondition: no metrics entry'

        content = _make_skill_content(
            name=name,
            description='Candidate over a never-rated incumbent skill here',
            triggers=['unrated', 'baseline'],
            generated_from_task='test unrated incumbent baseline',
        ).replace('---\n', '---\nversion: 1.0.1\n', 1)
        success, _ = m.register_skill_from_content(content, task_text='test unrated incumbent baseline')
        assert success
        cand_version = m.get_skill_metadata(name)['version']
        assert cand_version == '1.0.1'

        entry = m.get_metrics(name)
        assert entry['ratings_by_version']['1.0.0'] == {'count': 0, 'sum': 0.0, 'latest': None}
        assert entry['ratings_by_version'][cand_version] == {'count': 0, 'sum': 0.0, 'latest': None}
        # No fabricated aggregate rating (a neutral 5.0-style seed would bias the gate).
        assert not (entry.get('ratings') or {}).get('count')

        assert m._version_rating_avg(name, '1.0.0') == (None, 0)

    def test_missing_prod_version_key_does_not_borrow_aggregate(self, fresh_manager):
        """BUG_0121: a missing key for the incumbent version reads as unrated, not aggregate.

        Old behavior: the aggregate (old-version ratings, avg 7.0) became avg_prod, so a
        candidate rated 3.0 was discarded. The documented gate branch is 'unrated incumbent
        -> any rated candidate promotes'.
        """
        from agent_cascade.skills.manager import _PRIORITY_SYSTEM

        m = self.manager
        name = f"test-cand-stale-agg-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        with m._metrics_lock:
            m._metrics[name] = {
                'total_loads': 0,
                'by_version': {},
                'ratings': {'count': 12, 'sum': 84.0, 'latest': 7.0, 'last_version': '0.9.0'},
                'ratings_by_version': {'0.9.0': {'count': 12, 'sum': 84.0, 'latest': 7.0}},
            }

        content = _make_skill_content(
            name=name,
            description='Candidate over a skill with stale aggregate history',
            triggers=['stale', 'aggregate'],
            generated_from_task='test stale aggregate baseline',
        ).replace('---\n', '---\nversion: 1.0.1\n', 1)
        success, _ = m.register_skill_from_content(content, task_text='test stale aggregate baseline')
        assert success
        cand_version = m.get_skill_metadata(name)['version']

        for _ in range(CANDIDATE_MIN_RATINGS):
            m.record_rating(name, 3.0)

        # The incumbent version has no history: unrated, NOT the 7.0 aggregate.
        assert m._version_rating_avg(name, '1.0.0') == (None, 0)
        m.evaluate_candidates()

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_SYSTEM, 'unrated incumbent -> promote'
        assert reg['version'] == cand_version
        assert not (m._candidates_dir / name / 'SKILL.md').exists()
        entry = m.get_metrics(name)
        assert entry['ratings']['count'] == CANDIDATE_MIN_RATINGS
        assert abs(entry['ratings']['sum'] - 3.0 * CANDIDATE_MIN_RATINGS) < 1e-9

    def test_legacy_entry_without_version_map_keeps_aggregate_fallback(self, fresh_manager):
        """BUG_0121: schema 1.0/1.1 entries (no ratings_by_version at all) still read the aggregate."""
        m = self.manager
        name = f"test-cand-legacy-fallback-{_uid()}"
        with m._metrics_lock:
            m._metrics[name] = {
                'total_loads': 0,
                'by_version': {},
                'ratings': {'count': 2, 'sum': 15.0, 'latest': 8.0, 'last_version': '1.0.0'},
            }
        assert m._version_rating_avg(name, '1.0.0') == (7.5, 2)

    # -- Swap correctness / backlog drain (BUG_0118) --------------------------

    def test_promotion_swaps_production_file_and_clears_candidate(self, fresh_manager):
        """Promotion must move the candidate file into production and leave one clean entry."""
        from agent_cascade.skills.manager import _PRIORITY_SYSTEM

        m = self.manager
        name = f"test-cand-swap-{_uid()}"
        _write_incumbent(m, name, '1.0.0', body_marker='INCUMBENT_SWAP_BODY')
        candidate_body = '## Candidate body\n\nCANDIDATE_SWAP_BODY ' + 'x' * 120 + '\n'
        content = _make_skill_content(
            name=name,
            description='Promoted candidate skill description text here',
            triggers=['swap', 'promote'],
            body=candidate_body,
            generated_from_task='promotion swap test',
        ).replace('---\n', '---\nversion: 1.0.1\n', 1)
        assert m.register_skill_from_content(content, task_text='promotion swap test')[0]

        with m._metrics_lock:
            entry = m._metrics[name]
            entry['total_loads'] = 7
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {
                'count': 5, 'sum': 25.0, 'latest': 5.0}
        for _ in range(CANDIDATE_MIN_RATINGS):
            m.record_rating(name, 8.0)

        prod_file = m._production_skills_dir / name / 'SKILL.md'
        cand_dir = m._candidates_dir / name
        assert cand_dir.exists()

        m.evaluate_candidates()

        assert not cand_dir.exists(), 'candidate dir must be removed on promotion'
        on_disk = prod_file.read_text(encoding='utf-8')
        assert 'CANDIDATE_SWAP_BODY' in on_disk and 'INCUMBENT_SWAP_BODY' not in on_disk
        assert re.search(r'(?m)^version:\s*1\.0\.1\s*$', on_disk)

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_SYSTEM
        assert reg['version'] == '1.0.1'
        assert Path(reg['file_path']) == prod_file
        assert reg['description'].startswith('Promoted candidate skill')

        entry = m.get_metrics(name)
        assert entry['total_loads'] == 7, 'load history must survive the swap'
        assert entry['ratings']['count'] == CANDIDATE_MIN_RATINGS
        assert abs(entry['ratings']['sum'] - 8.0 * CANDIDATE_MIN_RATINGS) < 1e-9
        assert entry['ratings']['last_version'] == '1.0.1'
        assert set(entry['ratings_by_version']) >= {'1.0.0', '1.0.1'}, 'both version histories stay'

        # Idempotent: a second pass must not disturb the swapped state.
        m.evaluate_candidates()
        assert m._skills_registry[name]['_priority'] == _PRIORITY_SYSTEM
        assert m._skills_registry[name]['version'] == '1.0.1'

    def test_discard_restores_incumbent_immediately(self, fresh_manager):
        """A discard must leave the incumbent registered and servable right away."""
        from agent_cascade.skills.manager import _PRIORITY_SYSTEM

        m = self.manager
        name = f"test-cand-revert-{_uid()}"
        _write_incumbent(m, name, '1.0.0', body_marker='INCUMBENT_REVERT_BODY')
        loser_body = '## Candidate body\n\nCANDIDATE_LOSER_BODY ' + 'y' * 120 + '\n'
        content = _make_skill_content(
            name=name,
            description='Candidate that loses the rating comparison',
            triggers=['revert', 'discard'],
            body=loser_body,
            generated_from_task='discard revert test',
        ).replace('---\n', '---\nversion: 1.0.1\n', 1)
        assert m.register_skill_from_content(content, task_text='discard revert test')[0]

        with m._metrics_lock:
            entry = m._metrics[name]
            entry['total_loads'] = 4
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {
                'count': 5, 'sum': 40.0, 'latest': 8.0}
        for _ in range(CANDIDATE_MIN_RATINGS):
            m.record_rating(name, 3.0)

        prod_file = m._production_skills_dir / name / 'SKILL.md'
        incumbent_before = prod_file.read_text(encoding='utf-8')

        m.evaluate_candidates()

        assert not (m._candidates_dir / name).exists()
        assert prod_file.read_text(encoding='utf-8') == incumbent_before, 'production must be untouched'

        # Restored immediately (not left to the next discovery).
        reg = m._skills_registry.get(name)
        assert reg is not None, 'incumbent must be back in the registry right after discard'
        assert reg['_priority'] == _PRIORITY_SYSTEM
        assert reg['version'] == '1.0.0'
        assert Path(reg['file_path']) == prod_file

        entry = m.get_metrics(name)
        assert entry['total_loads'] == 4
        assert entry['ratings']['count'] == 5
        assert abs(entry['ratings']['sum'] - 40.0) < 1e-9
        assert entry['ratings']['last_version'] == '1.0.0'

    def test_aged_out_unrated_candidate_is_finalized(self, fresh_manager):
        """BUG_0118: a candidate that never gathers ratings must not hang forever."""
        from agent_cascade.skills.manager import _PRIORITY_SYSTEM

        m = self.manager
        name = f"test-cand-aged-{_uid()}"
        _write_incumbent(m, name, '1.0.0', body_marker='INCUMBENT_AGED_BODY')
        aged_body = '## Candidate body\n\nCANDIDATE_AGED_BODY ' + 'z' * 120 + '\n'
        content = _make_skill_content(
            name=name,
            description='Unrated candidate that outlives the pending deadline',
            triggers=['aged', 'deadline'],
            body=aged_body,
            generated_from_task='aged out test',
        ).replace('---\n', '---\nversion: 1.0.1\n', 1)
        assert m.register_skill_from_content(content, task_text='aged out test')[0]

        cand_file = m._candidates_dir / name / 'SKILL.md'
        old = time.time() - 15 * 86400
        os.utime(cand_file, (old, old))
        assert m.get_metrics(name)['ratings_by_version']['1.0.1']['count'] == 0

        m.evaluate_candidates()

        assert not (m._candidates_dir / name).exists(), 'aged-out candidate must be resolved'
        on_disk = (m._production_skills_dir / name / 'SKILL.md').read_text(encoding='utf-8')
        assert 'CANDIDATE_AGED_BODY' in on_disk
        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_SYSTEM
        assert reg['version'] == '1.0.1'

    def test_aged_out_candidate_still_held_when_incumbent_disabled(self, fresh_manager):
        """The deadline must not override the disabled-incumbent hold (Q7)."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE

        m = self.manager
        name = f"test-cand-aged-disabled-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        content = _make_skill_content(
            name=name,
            description='Aged candidate over a disabled incumbent skill',
            triggers=['aged', 'disabled'],
            generated_from_task='aged disabled test',
        ).replace('---\n', '---\nversion: 1.0.1\n', 1)
        assert m.register_skill_from_content(content, task_text='aged disabled test')[0]

        cand_file = m._candidates_dir / name / 'SKILL.md'
        old = time.time() - 30 * 86400
        os.utime(cand_file, (old, old))
        assert m.disable_skill(name)[0]

        m.evaluate_candidates()

        assert (m._candidates_dir / name / 'SKILL.md').exists(), 'candidate must stay pending'
        assert m._skills_registry[name]['_priority'] == _PRIORITY_CANDIDATE

    def test_pending_deadline_can_be_disabled(self, fresh_manager, monkeypatch):
        """CANDIDATE_MAX_PENDING_DAYS=0 keeps the old rating-only behavior."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE

        monkeypatch.setattr('agent_cascade.skills.manager.CANDIDATE_MAX_PENDING_DAYS', 0)
        m = self.manager
        name = f"test-cand-nodeadline-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        content = _make_skill_content(
            name=name,
            description='Very old unrated candidate with the deadline disabled',
            triggers=['nodeadline', 'aged'],
            generated_from_task='no deadline test',
        ).replace('---\n', '---\nversion: 1.0.1\n', 1)
        assert m.register_skill_from_content(content, task_text='no deadline test')[0]

        cand_file = m._candidates_dir / name / 'SKILL.md'
        old = time.time() - 365 * 86400
        os.utime(cand_file, (old, old))

        m.evaluate_candidates()

        assert (m._candidates_dir / name / 'SKILL.md').exists(), 'deadline disabled -> still pending'
        assert m._skills_registry[name]['_priority'] == _PRIORITY_CANDIDATE

    def test_candidate_registration_does_not_force_a_disk_rescan(self, fresh_manager):
        """BUG_0124: seating a second candidate resolves O-vs-A with refresh=False.

        The caller holds _write_lock; a disk rescan there would block every skill reader
        for the duration of a full SKILL.md parse.
        """
        m = self.manager
        name = f"test-cand-noscan-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        content = _make_skill_content(
            name=name,
            description='Candidate whose registration must not trigger a rescan',
            triggers=['noscan', 'candidate'],
            generated_from_task='test no rescan on registration',
        )
        assert m.register_skill_from_content(
            content.replace('---\n', '---\nversion: 1.0.1\n', 1),
            task_text='test no rescan on registration')[0]

        calls = []
        m.evaluate_candidates = lambda *a, **k: calls.append(k)
        assert m.register_skill_from_content(
            content.replace('---\n', '---\nversion: 1.0.2\n', 1),
            task_text='test no rescan on registration')[0]
        assert calls == [{'refresh': False}], f'expected a no-refresh gate call, got: {calls}'

    def test_evaluate_candidates_refresh_uses_scan_signature(self, fresh_manager):
        """BUG_0124: the default refresh must not invalidate the cache (no forced full rescan)."""
        m = self.manager

        def _boom():
            raise AssertionError('evaluate_candidates must not call invalidate_cache()')

        m.invalidate_cache = _boom
        calls = []
        m._ensure_discovered = lambda *a, **k: calls.append(1)

        m.evaluate_candidates()
        assert calls == [1], 'default refresh should consult discovery (signature-checked)'

        calls.clear()
        m.evaluate_candidates(refresh=False)
        assert calls == [], 'refresh=False must not touch discovery'

    # -- Orphan handling ---------------------------------------------------------

    def test_orphan_candidate_discarded(self, fresh_manager):
        """Incumbent file deleted → candidate is orphaned and discarded immediately."""
        m = self.manager
        name = f"test-cand-orphan-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        content = _make_skill_content(
            name=name,
            description='Candidate whose incumbent gets deleted (orphan test)',
            triggers=['orphan', 'incumbent'],
            generated_from_task='test orphan candidate discard',
        )
        success, _ = m.register_skill_from_content(content, task_text='test orphan candidate discard')
        assert success

        # Manually delete the incumbent file (simulates out-of-band removal).
        prod_file = (m._production_skills_dir / name / 'SKILL.md')
        prod_file.unlink()
        m.evaluate_candidates()

        assert not (m._candidates_dir / name).exists(), 'orphaned candidate dir must be deleted'
        assert name not in m.get_candidate_names()

    def test_disabled_incumbent_keeps_candidate_pending(self, fresh_manager):
        """A disabled incumbent is still an incumbent: the candidate stays pending, not orphaned."""
        m = self.manager
        name = f"test-cand-disabled-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        content = _make_skill_content(
            name=name,
            description='Candidate over a disabled incumbent skill here',
            triggers=['disabled', 'incumbent'],
            generated_from_task='test disabled incumbent pending',
        )
        success, _ = m.register_skill_from_content(content, task_text='test disabled incumbent pending')
        assert success

        # Only CANDIDATE_MIN_RATINGS - 1 ratings (below the gate) + disabled incumbent → must survive.
        for r in (9.0, 9.0) + (9.0,) * (CANDIDATE_MIN_RATINGS - 3):
            m.record_rating(name, r)
        m._disabled_names.add(name)  # simulate AGENT_CASCADE_SKILLS_DISABLED membership
        m.evaluate_candidates()

        assert (m._candidates_dir / name).exists(), 'candidate over a disabled incumbent must stay pending'
        assert m.get_candidate_names() == [name]

    # -- Re-proposal over an existing candidate -----------------------------------

    def test_reproposal_over_existing_candidate(self, fresh_manager):
        """A new proposal while a candidate exists replaces the file and re-triggers eval."""
        m = self.manager
        name = f"test-cand-repropose-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        # Each proposal carries an explicit, distinct version so a re-proposal is observable
        # (v2 != v1) and the first candidate's per-version rating history stays separable.
        content1 = _make_skill_content(
            name=name,
            description='First candidate version for re-proposal test here',
            triggers=['repropose', 'first'],
            generated_from_task='test re-proposal first candidate',
        ).replace('---\n', '---\nversion: 2.0.0\n', 1)
        success1, _ = m.register_skill_from_content(content1, task_text='test re-proposal first candidate')
        assert success1
        v1 = m.get_skill_metadata(name)['version']

        # Seed ratings on the first candidate version so its history exists.
        for r in (8.0, 9.0):
            m.record_rating(name, r)

        content2 = _make_skill_content(
            name=name,
            description='Second candidate version replacing the first one',
            triggers=['repropose', 'second'],
            generated_from_task='test re-proposal second candidate',
        ).replace('---\n', '---\nversion: 3.0.0\n', 1)
        success2, _ = m.register_skill_from_content(content2, task_text='test re-proposal second candidate')
        assert success2

        cand_file = (m._candidates_dir / name / 'SKILL.md')
        assert cand_file.exists()
        on_disk = cand_file.read_text(encoding='utf-8')
        assert 'Second candidate version replacing the first one' in on_disk, \
            'candidate file must be replaced by the newest proposal'
        v2 = m.get_skill_metadata(name)['version']
        assert v2 != v1
        # Old per-version history kept as evidence.
        entry = m.get_metrics(name)
        assert v1 in entry['ratings_by_version'] and entry['ratings_by_version'][v1]['count'] == 2
        # Under the fix, seating B runs an O-vs-A evaluate_candidates() FIRST (a no-op here: A has
        # only 2 < CANDIDATE_MIN_RATINGS ratings) and then seats B FRESH — its per-version key is
        # explicitly empty (D-2), not inherited from A.
        assert entry['ratings_by_version'][v2] == {'count': 0, 'sum': 0.0, 'latest': None}

    # -- Idempotency ---------------------------------------------------------------

    def test_double_trigger_cannot_double_promote(self, fresh_manager):
        """Calling evaluate_candidates() twice (registration trigger + timer) is idempotent."""
        m = self.manager
        name = f"test-cand-idempotent-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        content = _make_skill_content(
            name=name,
            description='Candidate for double-trigger idempotency test here',
            triggers=['idempotent', 'double'],
            generated_from_task='test double trigger idempotency',
        )
        success, _ = m.register_skill_from_content(content, task_text='test double trigger idempotency')
        assert success  # registration already triggered one eval (below gate: not enough ratings)

        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 1, 'sum': 5.0, 'latest': 5.0}
        # Candidate: exactly CANDIDATE_MIN_RATINGS ratings (all 9.0 > incumbent 5.0) → first eval promotes.
        for r in (9.0,) * CANDIDATE_MIN_RATINGS:
            m.record_rating(name, r)

        m.evaluate_candidates()
        reg_after_first = dict(m._skills_registry[name])
        m.evaluate_candidates()  # second trigger — must be a no-op now that it is promoted
        assert m._skills_registry[name] == reg_after_first
        assert not (m._candidates_dir / name).exists()

    def test_double_trigger_cannot_double_discard(self, fresh_manager):
        m = self.manager
        name = f"test-cand-idempotent-discard-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        content = _make_skill_content(
            name=name,
            description='Candidate for double-trigger discard idempotency test',
            triggers=['idempotent', 'discard'],
            generated_from_task='test double trigger discard idempotency',
        )
        success, _ = m.register_skill_from_content(content, task_text='test double trigger discard idempotency')
        assert success

        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 1, 'sum': 10.0, 'latest': 10.0}
        # Candidate: exactly CANDIDATE_MIN_RATINGS ratings averaging 2.0 (< incumbent 10.0) → first eval discards.
        for r in (1.0, 2.0, 3.0) + (2.0,) * (CANDIDATE_MIN_RATINGS - 3):
            m.record_rating(name, r)

        m.evaluate_candidates()
        assert not (m._candidates_dir / name).exists()
        state_after_first = m.get_metrics(name)
        m.evaluate_candidates()  # second trigger — candidate already gone; must not crash or re-revert
        assert m.get_metrics(name)['ratings'] == state_after_first['ratings']

    # -- New-skill path unchanged ----------------------------------------------------

    def test_new_skill_path_unchanged(self, fresh_manager):
        """A brand-new name still registers straight to production (no candidate flow)."""
        m = self.manager
        name = f"test-cand-newskill-{_uid()}"
        content = _make_skill_content(
            name=name,
            description='Brand new skill that must bypass the candidate flow',
            triggers=['newskill', 'bypass'],
            generated_from_task='test new skill path unchanged',
        )
        success, errors = m.register_skill_from_content(content, task_text='test new skill path unchanged')
        assert success, f"new-skill registration failed: {errors}"

        reg = m._skills_registry[name]
        assert 'candidates' not in reg['file_path']
        assert (m._production_skills_dir / name / 'SKILL.md').exists(), \
            'new skills must still be promoted straight to production'
        assert m.get_candidate_names() == []

    # -- scan_skills visibility ------------------------------------------------------

    def test_scan_skills_marks_candidate_lines(self, fresh_manager):
        """No-query scan_skills listing marks the candidate line with its incumbent version."""
        from agent_cascade.tools.custom.scan_skills import ScanSkills
        m = self.manager
        name = f"test-cand-scan-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        content = _make_skill_content(
            name=name,
            description='Candidate visible in scan_skills listing test here',
            triggers=['scan', 'candidate'],
            generated_from_task='test scan skills candidate marker',
        )
        success, _ = m.register_skill_from_content(content, task_text='test scan skills candidate marker')
        assert success

        pool = MagicMock()
        pool.skill_manager = m
        tool = ScanSkills(agent_pool=pool)
        import json as _json
        listing = tool.call(_json.dumps({'query': ''}))
        line = next(l for l in listing.splitlines() if f'**{name}**' in l)
        assert '(candidate, pending decision vs v1.0.0)' in line

    # -- Metrics schema -----------------------------------------------------------------

    def test_flush_bumps_schema_to_1_3(self, fresh_manager):
        """A 1.1 metrics file is tolerated on load and bumped to 1.3 on flush."""
        import json as _json
        m = self.manager
        self.metrics_file.write_text(_json.dumps({
            'schema_version': '1.1',
            'skills': {
                'legacy-skill': {
                    'total_loads': 3,
                    'by_version': {
                        '1.0.0': 3
                    },
                    'ratings': {
                        'count': 1,
                        'sum': 8.0,
                        'latest': 8.0,
                        'last_version': '1.0.0'
                    }
                }
            }
        }),
                                     encoding='utf-8')
        m._load_metrics()
        assert m.get_metrics('legacy-skill')['total_loads'] == 3

        m.record_rating('legacy-skill', 7.0)
        data = _json.loads(self.metrics_file.read_text(encoding='utf-8'))
        assert data['schema_version'] == '1.3'

    # -- Registration-flow fix: judge O-vs-A first, seat B fresh (no default rating) ------
    # Scenarios 1-7 of the approved plan (§8). All use distinct versions so per-version keys
    # never collide; each asserts B is seated with an explicit empty per-version entry (D-2).

    def _register_candidate(self, m, name, version, body_marker):
        """Register an upgrade proposal for ``name`` at the given explicit version.

        The generated-from-task / task_text deliberately overlaps the description so Tier-2
        self-match (threshold 0.3) passes — otherwise registration is rejected before we ever
        reach the candidate flow under test.
        """
        task = f'{body_marker} candidate version for registration-flow test'
        content = _make_skill_content(
            name=name,
            description=task,
            triggers=['regflow', 'candidate'],
            generated_from_task=task,
        ).replace('---\n', f'---\nversion: {version}\n', 1)
        success, errors = m.register_skill_from_content(content, task_text=task)
        assert success, f'candidate registration failed for {version}: {errors}'

    def test_a_wins_promoted_b_seated_fresh(self, fresh_manager):
        """Scenario 1: A wins → promoted; B seated fresh with an empty per-version key."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE, _PRIORITY_SYSTEM
        m = self.manager
        name = f"test-regflow-awin-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        # A (v2.0.0) pending; seed O's baseline + A with >= CANDIDATE_MIN_RATINGS ratings above O.
        self._register_candidate(m, name, '2.0.0', 'A-win')
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 2, 'sum': 10.0, 'latest': 6.0}
        for r in (9.0,) * CANDIDATE_MIN_RATINGS:
            m.record_rating(name, r)  # lands on A's serving key (2.0.0), avg 9.0 > O avg 5.0

        # B (v3.0.0) arrives → O-vs-A resolved first (A promoted), then B seated fresh.
        self._register_candidate(m, name, '3.0.0', 'B-fresh')

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_CANDIDATE, 'B must now be the pending candidate'
        assert reg['version'] == '3.0.0'
        # Candidate file on disk is B's content (A was promoted away).
        on_disk = (m._candidates_dir / name / 'SKILL.md').read_text(encoding='utf-8')
        assert 'B-fresh candidate version for registration-flow test' in on_disk
        # A's ratings carried to production: aggregate mirrors A's winner history.
        entry = m.get_metrics(name)
        assert entry['ratings']['count'] == CANDIDATE_MIN_RATINGS
        assert abs(entry['ratings']['sum'] - 9.0 * CANDIDATE_MIN_RATINGS) < 1e-9
        # B is seated fresh: explicit empty per-version key (D-2).
        assert entry['ratings_by_version']['3.0.0'] == {'count': 0, 'sum': 0.0, 'latest': None}

    def test_a_loses_discarded_b_seated_fresh(self, fresh_manager):
        """Scenario 2: A loses → discarded; B seated fresh."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        m = self.manager
        name = f"test-regflow-alose-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        # A (v2.0.0) pending; O baseline high, A rated below it → A discarded when B arrives.
        self._register_candidate(m, name, '2.0.0', 'A-lose')
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 2, 'sum': 16.0, 'latest': 9.0}
        for r in (4.0,) * CANDIDATE_MIN_RATINGS:
            m.record_rating(name, r)  # A avg 4.0 < O avg 8.0 → discard

        self._register_candidate(m, name, '3.0.0', 'B-fresh-lose')

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_CANDIDATE and reg['version'] == '3.0.0'
        on_disk = (m._candidates_dir / name / 'SKILL.md').read_text(encoding='utf-8')
        assert 'B-fresh-lose candidate version for registration-flow test' in on_disk
        entry = m.get_metrics(name)
        # A's per-version history retained as evidence; B fresh; aggregate reverted to O.
        assert entry['ratings_by_version']['2.0.0']['count'] == CANDIDATE_MIN_RATINGS
        assert entry['ratings_by_version']['3.0.0'] == {'count': 0, 'sum': 0.0, 'latest': None}
        assert entry['ratings']['count'] == 2 and abs(entry['ratings']['sum'] - 16.0) < 1e-9

    def test_canonical_log_scenario_b_becomes_candidate(self, fresh_manager):
        """Scenario 3: canonical v1.0.3/v1.0.2 log → 'B becomes candidate', NOT 'B discarded'."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        m = self.manager
        name = f"test-regflow-canonical-{_uid()}"
        # Production O = v1.0.2 with 2 ratings (avg 7.5), mirroring the real log baseline.
        _write_incumbent(m, name, '1.0.2')
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.2'] = {'count': 2, 'sum': 15.0, 'latest': 8.0}

        # A (v1.0.1) pending against O; unrated/under-minimum so O-vs-A is NOT decided.
        self._register_candidate(m, name, '1.0.1', 'A-pending')
        # B = v1.0.3 arrives. Under the OLD flow this was judged B-vs-O and discarded; under the
        # fix it is seated fresh as the new pending candidate (no discard of v1.0.3 at registration).
        self._register_candidate(m, name, '1.0.3', 'B-canonical')

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_CANDIDATE, 'v1.0.3 must become the candidate, not be discarded'
        assert reg['version'] == '1.0.3'
        entry = m.get_metrics(name)
        # B not judged against O: its per-version key is empty (no inherited sample).
        assert entry['ratings_by_version']['1.0.3'] == {'count': 0, 'sum': 0.0, 'latest': None}

    def test_a_ratings_carried_and_total_loads_unchanged(self, fresh_manager):
        """Scenario 4: A's ratings carried to production on win; total_loads unchanged."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        m = self.manager
        name = f"test-regflow-loads-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        # Seed a nonzero global total_loads (cumulative across versions) before any transition.
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry['total_loads'] = 42
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 2, 'sum': 10.0, 'latest': 6.0}

        self._register_candidate(m, name, '2.0.0', 'A-win-loads')
        for r in (9.0,) * CANDIDATE_MIN_RATINGS:
            m.record_rating(name, r)
        self._register_candidate(m, name, '3.0.0', 'B-fresh-loads')

        entry = m.get_metrics(name)
        assert entry['total_loads'] == 42, 'total_loads must stay global/untouched across the transition'
        # Production aggregate mirrors A's winner history (A promoted).
        assert entry['ratings']['count'] == CANDIDATE_MIN_RATINGS
        assert abs(entry['ratings']['sum'] - 9.0 * CANDIDATE_MIN_RATINGS) < 1e-9
        assert m._skills_registry[name]['_priority'] == _PRIORITY_CANDIDATE

    def test_unrated_a_replaced_by_b(self, fresh_manager):
        """Scenario 5 (D-4): an unrated/under-minimum A is replaced by B unconditionally."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        m = self.manager
        name = f"test-regflow-unrated-{_uid()}"
        _write_incumbent(m, name, '1.0.0')
        # Seed O's baseline so the metrics entry exists (the real flow always has one); this is
        # what lets B's freshly-seated empty per-version key be observable (D-2).
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 2, 'sum': 10.0, 'latest': 6.0}

        # A (v2.0.0) registered with 0 ratings; B (v3.0.0) arrives and takes the slot.
        self._register_candidate(m, name, '2.0.0', 'A-unrated')
        self._register_candidate(m, name, '3.0.0', 'B-replace')

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_CANDIDATE and reg['version'] == '3.0.0'
        on_disk = (m._candidates_dir / name / 'SKILL.md').read_text(encoding='utf-8')
        assert 'B-replace candidate version for registration-flow test' in on_disk
        entry = m.get_metrics(name)
        assert entry['ratings_by_version']['3.0.0'] == {'count': 0, 'sum': 0.0, 'latest': None}

    def test_disabled_incumbent_hold_preserved(self, fresh_manager):
        """Scenario 6: disabled-incumbent hold preserved — A held while O inactive; B then pending."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        m = self.manager
        name = f"test-regflow-disabled-{_uid()}"
        _write_incumbent(m, name, '1.0.0')

        # A (v2.0.0) pending with enough ratings to promote over O — but O is disabled → held.
        self._register_candidate(m, name, '2.0.0', 'A-disabled')
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['1.0.0'] = {'count': 2, 'sum': 10.0, 'latest': 6.0}
        for r in (9.0,) * CANDIDATE_MIN_RATINGS:
            m.record_rating(name, r)

        ok, _ = m.disable_skill(name)
        assert ok
        # B (v3.0.0) arrives: O-vs-A pre-seat honors the disabled hold (A NOT promoted), then B seated.
        self._register_candidate(m, name, '3.0.0', 'B-disabled')

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_CANDIDATE and reg['version'] == '3.0.0'
        # A was held (not promoted) while O disabled: O's file still on disk, no promotion happened.
        assert (m._production_skills_dir / name / 'SKILL.md').exists()
        entry = m.get_metrics(name)
        assert entry['ratings_by_version']['3.0.0'] == {'count': 0, 'sum': 0.0, 'latest': None}

    def test_version_collision_guard_skips_reset(self, fresh_manager):
        """Scenario 7 (D-3): B-version == O-version → collision guard skips the reset."""
        from agent_cascade.skills.manager import _PRIORITY_CANDIDATE
        m = self.manager
        name = f"test-regflow-collide-{_uid()}"
        # O at v2.0.0 with a baseline on that key (avg 7.5 × 2).
        _write_incumbent(m, name, '2.0.0')
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {'total_loads': 0, 'by_version': {}})
            entry.setdefault('ratings_by_version', {})['2.0.0'] = {'count': 2, 'sum': 15.0, 'latest': 8.0}

        # B reuses O's version (2.0.0). The collision guard must NOT clobber O's baseline key.
        self._register_candidate(m, name, '2.0.0', 'B-collide')

        reg = m._skills_registry[name]
        assert reg['_priority'] == _PRIORITY_CANDIDATE and reg['version'] == '2.0.0'
        entry = m.get_metrics(name)
        # D-3: the reset was skipped, so O's baseline key is intact (NOT reset to count 0).
        assert entry['ratings_by_version']['2.0.0'] == {'count': 2, 'sum': 15.0, 'latest': 8.0}, (
            'collision guard must not clobber the incumbent baseline key')


# ===========================================================================
# Skill-metrics pruning: prune_stale_metrics + evaluate_candidates wiring
# ===========================================================================


def _platform_excluded_list():
    """Return a platforms frontmatter list that excludes the CURRENT OS (cross-platform).

    ``_skill_matches_platform`` maps macos→darwin, linux→linux, windows→win32 and matches
    when ``sys.platform.startswith(mapped)``. To make a skill incompatible we must exclude
    the current platform's MAPPED value (so its startswith check fails). We list the other
    two mapped values as harmless extras — they never match the current OS. Excluding all
    three would NOT work: on Windows, 'win32'.startswith('win32') still matches.
    """
    import sys as _sys
    from agent_cascade.skills.manager import _PLATFORM_MAP
    cur = _sys.platform
    # The mapped value for the current OS is the one that must be excluded.
    all_mapped = {'darwin', 'linux', 'win32'}
    for friendly, mapped in _PLATFORM_MAP.items():
        if cur.startswith(mapped):
            return sorted(all_mapped - {mapped})  # exclude only the current platform's value
    # Unknown platform: exclude everything (safe default — skill is incompatible).
    return sorted(all_mapped)


def _seed_metrics(m, name):
    """Insert a minimal metrics entry for ``name`` (mimics an old on-disk record)."""
    with m._metrics_lock:
        m._metrics[name] = {'total_loads': 1, 'by_version': {'1.0.0': 1}}


def _write_skill_md(path: Path, name: str, platforms=None):
    """Write a minimal SKILL.md at ``path`` (frontmatter name + optional platforms)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = f'---\nname: {name}\ndescription: Prune test skill with enough characters here\n'
    if platforms is not None:
        fm += 'platforms:\n' + ''.join(f'  - {p}\n' for p in platforms)
    fm += 'triggers:\n  - prune\n---\n\nPRUNE_BODY\n'
    path.write_text(fm, encoding='utf-8')


class TestPruneStaleMetrics:
    """prune_stale_metrics() + its evaluate_candidates() wiring.

    The autouse ``fresh_manager`` fixture already redirects ``_metrics_file`` to a temp path,
    so no test here can clobber the real production agents/global/skills-metrics.json. The
    class-level ``_prune_env`` fixture additionally resets the in-memory ``_metrics`` dict so
    each test starts from a clean slate (fresh_manager only redirects the file, it does not
    clear loaded state).
    """

    @pytest.fixture(autouse=True)
    def _prune_env(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        self.metrics_file = tmp_path / 'skills-metrics.json'
        # Reset the in-memory metrics dict so each test starts clean (file path is already
        # redirected to a temp location by fresh_manager).
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    def test_pruned_when_deleted(self, fresh_manager):
        """A skill with a metrics entry but no SKILL.md anywhere is pruned."""
        m = self.manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'alive' / 'SKILL.md', 'alive')
        m.discover([root])
        assert set(m._skills_registry) == {'alive'}

        with m._metrics_lock:
            m._metrics = {'alive': {'total_loads': 1, 'by_version': {'1.0.0': 1}},
                          'deleted-skill': {'total_loads': 3, 'by_version': {'1.0.0': 3}}}

        m.evaluate_candidates()

        assert 'deleted-skill' not in m._metrics, 'deleted skill metrics must be pruned'
        assert 'alive' in m._metrics, 'live skill metrics must be kept'
        import json as _json
        data = _json.loads(self.metrics_file.read_text(encoding='utf-8'))
        assert 'deleted-skill' not in data['skills']
        assert 'alive' in data['skills']

    def test_inactive_subfolder_kept(self, fresh_manager):
        """SKILL.md under <root>/INACTIVE/foo/ is NOT in the registry (discover is 1-level)
        but the recursive prune walk finds it → metrics KEPT."""
        m = self.manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'INACTIVE' / 'foo' / 'SKILL.md', 'foo')
        m.discover([root])
        assert 'foo' not in m._skills_registry, 'discover() is one level deep — INACTIVE not registered'

        _seed_metrics(m, 'foo')
        m.evaluate_candidates()

        assert 'foo' in m._metrics, 'INACTIVE-subfolder skill metrics must be KEPT (artifact on disk)'

    def test_disabled_kept(self, fresh_manager):
        """A disabled skill (on disk but excluded from the registry) keeps its metrics."""
        m = self.manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'disabled-skill' / 'SKILL.md', 'disabled-skill')
        m._disabled_names.add('disabled-skill')
        m.discover([root])
        assert 'disabled-skill' not in m._skills_registry, 'disabled skill must be skipped by discover()'

        _seed_metrics(m, 'disabled-skill')
        m.evaluate_candidates()

        assert 'disabled-skill' in m._metrics, 'disabled skill metrics must be KEPT (artifact on disk)'

    def test_platform_incompatible_kept(self, fresh_manager):
        """A SKILL.md whose platforms exclude the current OS is skipped by discover() but
        still on disk → metrics KEPT."""
        m = self.manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'plat-skill' / 'SKILL.md', 'plat-skill', platforms=_platform_excluded_list())
        m.discover([root])
        assert 'plat-skill' not in m._skills_registry, 'platform-incompatible skill must be skipped by discover()'

        _seed_metrics(m, 'plat-skill')
        m.evaluate_candidates()

        assert 'plat-skill' in m._metrics, 'platform-incompatible skill metrics must be KEPT (artifact on disk)'

    def test_name_mismatch_kept_both_keys(self, fresh_manager):
        """Dir name differs from frontmatter name; metrics keyed by BOTH are kept."""
        m = self.manager
        root = Path(m._metrics_file).parent / 'skills'
        # dir 'dirname-skill', frontmatter name 'realname-skill'.
        _write_skill_md(root / 'dirname-skill' / 'SKILL.md', 'realname-skill')
        m.discover([root])
        assert 'realname-skill' in m._skills_registry

        _seed_metrics(m, 'dirname-skill')   # keyed by dir name
        _seed_metrics(m, 'realname-skill')  # keyed by frontmatter name
        m.evaluate_candidates()

        assert 'dirname-skill' in m._metrics, 'dir-name key must be KEPT (walk adds the containing dir)'
        assert 'realname-skill' in m._metrics, 'frontmatter-name key must be KEPT (walk adds the fm name)'

    def test_case_insensitive_retention(self, fresh_manager):
        """Metrics keyed by mixed-case 'MySkill' while disk has 'myskill' → KEPT."""
        m = self.manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'myskill' / 'SKILL.md', 'myskill')
        m.discover([root])

        _seed_metrics(m, 'MySkill')  # mixed-case key, lowercases to the live 'myskill'
        m.evaluate_candidates()

        assert 'MySkill' in m._metrics, 'mixed-case metrics key must be KEPT (case-insensitive match)'

    def test_failed_scan_aborts_no_pruning(self, fresh_manager):
        """A scan error on an EXISTING root aborts the prune: nothing deleted, warning logged."""
        m = self.manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'alive' / 'SKILL.md', 'alive')
        m.discover([root])

        _seed_metrics(m, 'stale-entry')  # would be pruned on a normal scan
        _seed_metrics(m, 'alive')

        import agent_cascade.skills.manager as mgr_mod
        with patch.object(Path, 'rglob', side_effect=OSError('simulated I/O error')):
            with patch.object(mgr_mod.logger, 'warning') as mock_warn:
                m.evaluate_candidates()

        assert 'stale-entry' in m._metrics, 'prune must be aborted on scan error (nothing deleted)'
        assert 'alive' in m._metrics
        # A warning about the aborted prune must have been logged.
        assert any('Metrics prune aborted' in str(c.args[0]) for c in mock_warn.call_args_list), \
            'expected an abort warning to be logged on scan error'

    def test_candidate_not_pruned_pre_decision(self, fresh_manager):
        """A pending candidate (below CANDIDATE_MIN_RATINGS) still exists on disk after the
        gate → its metrics are KEPT (prune runs after the gate)."""
        m = self.manager
        # The candidate root must sit under an `agents/` ancestor so _priority_for_root()
        # classifies it as the CANDIDATE tier (4); a bare tmp/.../candidates is SYSTEM (1).
        cand_root = Path(m._metrics_file).parent / 'agents' / 'global' / 'candidates'
        prod_root = Path(m._metrics_file).parent / 'agents' / 'global' / 'skills'
        # An incumbent production file so the candidate is NOT orphaned (the orphan check
        # runs before the rating gate and would otherwise discard it); with zero ratings the
        # candidate stays PENDING (below CANDIDATE_MIN_RATINGS) and survives on disk.
        _write_skill_md(prod_root / 'pend-cand' / 'SKILL.md', 'pend-cand')
        # Candidate dir under the candidates root (discover registers it at CANDIDATE priority).
        _write_skill_md(cand_root / 'pend-cand' / 'SKILL.md', 'pend-cand')
        m.discover([prod_root, cand_root])
        assert 'pend-cand' in m._skills_registry
        assert m.get_candidate_names() == ['pend-cand']

        _seed_metrics(m, 'pend-cand')
        # No ratings → below CANDIDATE_MIN_RATINGS → the gate never promotes or discards it,
        # so its dir stays on disk. (In this isolated env evaluate_candidates()'s forced
        # discovery refresh may clear the in-memory registry, but the on-disk candidate file
        # — which is what prune sees — is unchanged.)
        m.evaluate_candidates()

        assert (cand_root / 'pend-cand' / 'SKILL.md').exists(), \
            'pending candidate dir must still exist on disk after the gate (not discarded)'
        assert 'pend-cand' in m._metrics, 'pending candidate metrics must be KEPT (still on disk)'

    def test_idempotent_noop_does_not_rewrite(self, fresh_manager):
        """Running prune with nothing stale is a no-op: second run removes nothing and does
        NOT rewrite the metrics file."""
        import json as _json
        m = self.manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'alive' / 'SKILL.md', 'alive')
        m.discover([root])

        _seed_metrics(m, 'alive')
        # First run: nothing stale → no flush. Write the file once so we can compare.
        m._flush_metrics_to_disk()
        first_content = self.metrics_file.read_text(encoding='utf-8')
        first_mtime = self.metrics_file.stat().st_mtime_ns

        with patch.object(m, '_flush_metrics_to_disk') as mock_flush:
            m.prune_stale_metrics()  # second run — nothing stale

        assert mock_flush.call_count == 0, 'no-op prune must NOT flush/rewrite the file'
        assert self.metrics_file.read_text(encoding='utf-8') == first_content, 'file content must be unchanged'
        assert self.metrics_file.stat().st_mtime_ns == first_mtime, 'file mtime must be unchanged (no rewrite)'
        assert _json.loads(first_content)['skills'].keys() == {'alive'}


class TestRemovedLegacySkillSettings:
    """BUG_0125: settings with zero readers must not linger as fictional policy."""

    @pytest.mark.parametrize('const_name', [
        'AUTO_SKILL_MIN_TOOL_CALLS',      # superseded by AUTO_SKILL_MIN_TURNS (already unread)
        'MAX_SKILL_INJECTION_TOKENS',     # never read anywhere
        'MAX_SKILLS_PER_CALL',            # described a proposal cap that was never enforced
    ])
    def test_constant_removed(self, const_name):
        import agent_cascade.settings as skill_settings
        assert not hasattr(skill_settings, const_name), (
            f'{const_name} has no readers — wire it up or leave it deleted (BUG_0125)')


class TestRegisterSingleDoesNotFilter:
    """BUG_0125: _register_single must NOT apply platform/disabled filtering — that filter is
    owned by discover(), which parses these files (and indexes them in servable_index so they
    stay resolvable) but filters them out before they ever reach the registrar. The dead `if parsed
    is not None: pass / else: <checks>` branch in _register_single was removed; this test pins that
    the registrar itself does no filtering, so a future edit cannot re-introduce a second filter there.

    The complementary half — that discover() DOES filter platform-incompatible/disabled files
    out of the registry — is already locked by test_disabled_kept and test_platform_incompatible_kept
    (see those, do not duplicate them here). Asserts on the concrete registry data structure
    (_skills_registry), not internal flags or hasattr.
    """

    def test_register_single_does_not_filter_platform(self, fresh_manager):
        """_register_single on a platform-incompatible SKILL.md registers it (no filter here)."""
        m = fresh_manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'foreign-os' / 'SKILL.md', 'foreign-os',
                       platforms=_platform_excluded_list())
        m._register_single(root / 'foreign-os' / 'SKILL.md')
        assert 'foreign-os' in m._skills_registry, \
            '_register_single must NOT re-introduce platform filtering (discover() owns it)'

    def test_register_single_does_not_filter_disabled(self, fresh_manager):
        """_register_single on a disabled SKILL.md registers it (does not consult _disabled_names)."""
        m = fresh_manager
        root = Path(m._metrics_file).parent / 'skills'
        _write_skill_md(root / 'turned-off' / 'SKILL.md', 'turned-off')
        m._disabled_names.add('turned-off')
        m._register_single(root / 'turned-off' / 'SKILL.md')
        assert 'turned-off' in m._skills_registry, \
            '_register_single must NOT consult _disabled_names (discover() owns the filter)'


class TestProposeSkillFrontmatterMerge:
    """BUG_0053: a body-only update of an existing skill merges the registered frontmatter.

    ``load_skill`` strips the YAML frontmatter (token-saving), so an agent that only ever
    saw a skill via ``load_skill`` supplies a body-only SKILL.md when updating it. The
    ``propose_skill`` update path must rebuild the header from the already-registered
    frontmatter instead of rejecting with "No valid YAML frontmatter found".

    Rules under test:
      - existing name + body-only content -> succeeds, registered description/triggers
        preserved, version auto-bumped (NEW behavior).
      - existing name + full frontmatter+body -> succeeds with the SUPPLIED frontmatter
        (no regression).
      - NEW name + body-only content -> still rejected (a new skill must declare its own
        frontmatter).
    """

    def _make_tool(self, fresh_manager):
        from agent_cascade.tools.custom.propose_skill import ProposeSkill
        pool = MagicMock()
        pool.skill_manager = fresh_manager
        # Content mode reaches approval; auto-approve by default.
        pool.operation_manager.request_user_approval.return_value = (True, '')
        return ProposeSkill(agent_pool=pool), pool

    @pytest.fixture(autouse=True)
    def _isolated_metrics(self, fresh_manager, tmp_path):
        self.manager = fresh_manager
        _isolate_metrics(fresh_manager, tmp_path, reset=True)
        yield

    @staticmethod
    def _body_only(full_content):
        """Strip the frontmatter block from a full SKILL.md, leaving body-only content.

        ``_make_skill_content`` emits ``---\n<yaml>---\\n\\n<body>``; splitting on the
        block-close delimiter isolates the body exactly as ``load_skill`` would inject it.
        """
        return full_content.split('---\n\n', 1)[1]

    def test_body_only_update_preserves_registered_frontmatter(self, fresh_manager):
        """Existing name + body-only content -> merges registered frontmatter, version bumps."""
        m = self.manager
        name = f"test-fm-merge-{_uid()}"
        desc = 'Body-only merge target skill description text'
        trig = ['merge', 'frontmatter']
        full = _make_skill_content(name=name, description=desc, triggers=trig,
                                  generated_from_task='frontmatter merge test')
        assert m.register_skill_from_content(full, task_text='frontmatter merge test')[0]
        assert m.get_skill_metadata(name)['version'] == '1.0.0'

        body_only = self._body_only(full)
        assert '---' not in body_only  # sanity: this really is body-only (no frontmatter)
        body_only = body_only.replace('Follow these steps carefully',
                                      'Follow these revised steps carefully')

        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': body_only,
                                        'justification': 'update body only'}))
        assert 'updated' in result.lower(), result
        # The registered frontmatter must be preserved on the merged update.
        meta = m.get_skill_metadata(name)
        assert meta['description'] == desc
        assert meta['triggers'] == trig
        # Version must have auto-bumped past the incumbent.
        assert meta['version'] == '1.0.1'

    def test_full_frontmatter_update_uses_supplied_frontmatter(self, fresh_manager):
        """Existing name + full frontmatter+body -> the SUPPLIED frontmatter wins (no regression)."""
        m = self.manager
        name = f"test-fm-full-{_uid()}"
        full = _make_skill_content(name=name,
                                   description='Full frontmatter update target skill text',
                                   triggers=['full', 'fm'],
                                   generated_from_task='full frontmatter update test')
        assert m.register_skill_from_content(full, task_text='full frontmatter update test')[0]

        # A DIFFERENT description proves the supplied frontmatter wins over the registered one.
        updated = full.replace('Follow these steps carefully',
                               'Follow these revised steps carefully')
        updated = updated.replace('Full frontmatter update target skill text',
                                  'Brand new description that must win over the registered one')
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': updated,
                                        'justification': 'refine with new description'}))
        assert 'updated' in result.lower(), result
        meta = m.get_skill_metadata(name)
        assert meta['description'].startswith('Brand new description')
        assert meta['version'] == '1.0.1'

    def test_body_only_new_skill_still_rejected(self, fresh_manager):
        """NEW name + body-only content -> still rejected (a new skill must declare frontmatter)."""
        m = self.manager
        name = f"test-fm-new-{_uid()}"
        full = _make_skill_content(name=name,
                                   description='New body-only skill description text here',
                                   triggers=['new', 'body'],
                                   generated_from_task='new body-only skill test')
        body_only = self._body_only(full)
        tool, _ = self._make_tool(m)
        import json as _json
        result = tool.call(_json.dumps({'name': name, 'skill_content': body_only,
                                        'justification': 'create new skill'}))
        # Must be rejected (not registered): a new skill must declare its own frontmatter.
        assert 'REJECTED' in result or 'frontmatter' in result.lower(), result
        assert m.get_skill_metadata(name) is None
