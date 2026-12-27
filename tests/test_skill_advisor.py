"""Unit tests for the AUTO Skill Helper (Advanced mode) — Skill Advisor.

Covers:
- Output parsing (valid markers, malformed, missing verdict, case variations)
- Prompt construction (self-augmentation excluded, empty registry)
- Recommended skill names validated against the registry (unknowns filtered)
- Deny path returns proper error string, no instance created
- Fallback on timeout / error (ambiguous → basic keyword match)
- Zero skills registered → advisor skipped

The heavy LLM/engine path is exercised with lightweight mocks; no real LLM calls.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure the project root is on sys.path so imports resolve correctly
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from agent_cascade.settings import SKILL_ADVISOR_MAX_CANDIDATES  # POLISH rev122 #5: named cap constant
from agent_cascade.skills.advisor import (SkillAdvisorResult, build_skill_advisor_prompt, format_denial_message,
                                          parse_advisor_output, run_skill_advisor)


@pytest.fixture(autouse=True)
def _hermetic_real_skill_managers(tmp_path):
    """Isolate every REAL SkillManager built in this file from production state.

    Most tests here use MockSkillManager (write-safe). But TestBuildSkillAdvisorPromptFreshness
    builds a real ``SkillManager()`` and calls discover()/invalidate_cache(). Those are read-only
    today, but any future flush (record_rating / register / rebalance) would clobber the REAL
    production metrics file — the classic construction-before-redirect leak. This autouse fixture
    redirects every real manager's write roots to a per-test tmp tree and resets the __init__-loaded
    fields, so no current or future flush can reach production. See [[constructor-loads-state-before-redirect-leak]]
    and plans/test_isolation_AUDIT_PLAN.md §3.2 (Tier 1).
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


# ── Test doubles ──────────────────────────────────────────────────────────────


class MockSkillManager:
    """Minimal stand-in for SkillManager covering the advisor's surface."""

    def __init__(self, names):
        self._names = list(names)

    def get_skill_names(self):
        return list(self._names)

    def get_advisor_candidate_names(self):
        # BUG_0408: the advisor's cache-revivable surface. This mock has no disabled
        # skills, so the surface is the full name set.
        return set(self._names)

    def get_all_metadata(self, include_active_only=False):
        # Mock has no disabled skills, so the flag is a no-op; accepted to match the real signature.
        return [{'name': n, 'description': f"desc for {n}"} for n in self._names]

    def get_rating_average(self, name):
        """No ratings by default — every skill is unrated."""
        return None

    def load_full_instructions(self, name):
        # Case-insensitive match, mirrors the real manager.
        for n in self._names:
            if n.lower() == str(name).lower():
                return f"# {n}\ninstructions for {n}"
        return None


class FilteringMockSkillManager(MockSkillManager):
    """MockSkillManager + a deterministic match_skills() for pre-filter tests.

    ``matches`` maps skill name -> score; match_skills() returns them sorted by
    score desc (mirrors SkillMatcher.match()). Names not in ``matches`` score 0.
    """

    def __init__(self, names, matches=None):
        super().__init__(names)
        self._matches = dict(matches or {})

    def _ensure_discovered(self):
        pass  # no-op; advisor wraps this in try/except anyway

    def match_skills(self, query, include_inactive=False, cap=None):
        scored = [(n, s) for n, s in self._matches.items() if s > 0]
        scored.sort(key=lambda x: (-x[1], x[0]))
        if cap is not None and cap >= 0:
            scored = scored[:cap]
        return scored


def _make_pool(**overrides):
    pool = MagicMock()
    pool.stopped = False
    pool.get_template.return_value = None  # minimal config path
    pool._telemetry.return_value = None
    for k, v in overrides.items():
        setattr(pool, k, v)
    return pool


# ===========================================================================
# 1. Output parsing — agent_cascade.skills.advisor.parse_advisor_output
# ===========================================================================


class TestParseAdvisorOutput:

    def test_valid_approve_with_skills_and_notes(self):
        sm = MockSkillManager(['docker-best-practices', 'httpx-connection-pooling'])
        out = ('{"verdict": "approve", "reason": "needs both skills", '
               '"recommended_skills": ["docker-best-practices", "httpx-connection-pooling"], '
               '"task_notes": "Use --rm flag and pin image tags."}')
        r = parse_advisor_output(out, sm)
        assert r.verdict == 'approve'
        assert r.recommended_skills == ['docker-best-practices', 'httpx-connection-pooling']
        assert r.task_notes == 'Use --rm flag and pin image tags.'
        assert r.reason == 'needs both skills'

    def test_deny_returns_reason_and_no_skills(self):
        sm = MockSkillManager(['a', 'b'])
        out = '{"verdict": "deny", "reason": "trivial single-file read", "recommended_skills": [], "task_notes": ""}'
        r = parse_advisor_output(out, sm)
        assert r.verdict == 'deny'
        assert r.recommended_skills == []
        assert r.reason == 'trivial single-file read'

    def test_missing_verdict_is_ambiguous(self):
        sm = MockSkillManager(['a'])
        r = parse_advisor_output('{"recommended_skills": ["a"]}', sm)  # no verdict field
        assert r.verdict == 'ambiguous'

    def test_empty_output_is_ambiguous(self):
        sm = MockSkillManager(['a'])
        r = parse_advisor_output('', sm)
        assert r.verdict == 'ambiguous'

    def test_case_insensitive_names(self):
        sm = MockSkillManager(['docker-best-practices'])
        out = '{"verdict": "APPROVE", "reason": "looks fine", "recommended_skills": ["Docker-Best-Practices"], "task_notes": ""}'
        r = parse_advisor_output(out, sm)
        assert r.verdict == 'approve'
        assert r.recommended_skills == ['docker-best-practices']
        assert r.task_notes == ''

    def test_unknown_skills_filtered_out(self):
        sm = MockSkillManager(['real-skill'])
        out = '{"verdict": "approve", "reason": "ok", "recommended_skills": ["real-skill", "not-a-real-skill"]}'
        r = parse_advisor_output(out, sm)
        assert r.recommended_skills == ['real-skill']

    def test_self_augmentation_never_recommended(self):
        sm = MockSkillManager(['self-augmentation', 'docker-best-practices'])
        out = '{"verdict": "approve", "reason": "ok", "recommended_skills": ["self-augmentation", "docker-best-practices"]}'
        r = parse_advisor_output(out, sm)
        assert 'self-augmentation' not in r.recommended_skills
        assert r.recommended_skills == ['docker-best-practices']

    def test_unrecognized_verdict_line_is_ambiguous(self):
        sm = MockSkillManager(['a'])
        out = '{"verdict": "maybe", "reason": "not sure", "recommended_skills": ["a"]}'
        r = parse_advisor_output(out, sm)
        assert r.verdict == 'ambiguous'

    def test_duplicate_skills_deduplicated(self):
        sm = MockSkillManager(['a', 'b'])
        out = '{"verdict": "approve", "reason": "ok", "recommended_skills": ["a", "b", "a"]}'
        r = parse_advisor_output(out, sm)
        assert r.recommended_skills == ['a', 'b']

    def test_deny_reason_field(self):
        sm = MockSkillManager(['a'])
        out = '{"verdict": "deny", "reason": "parent could do this itself", "recommended_skills": []}'
        r = parse_advisor_output(out, sm)
        assert r.verdict == 'deny'
        assert r.reason == 'parent could do this itself'


# ===========================================================================
# 2. Prompt construction — build_skill_advisor_prompt
# ===========================================================================


class TestBuildSkillAdvisorPrompt:

    def test_excludes_self_augmentation_from_skills_list(self):
        sm = MockSkillManager(['self-augmentation', 'docker-best-practices'])
        prompt = build_skill_advisor_prompt(sm, 'Set up docker', 'ctx', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        assert any('docker-best-practices' in l for l in skill_lines)
        assert not any('self-augmentation' in l for l in skill_lines)

    def test_includes_task_context_agent_and_caller(self):
        sm = MockSkillManager(['a'])
        prompt = build_skill_advisor_prompt(sm, 'MY_TASK', 'MY_CTX', 'coder', 'Maine')
        assert 'MY_TASK' in prompt
        assert 'MY_CTX' in prompt
        assert 'coder' in prompt
        assert 'Maine' in prompt

    def test_empty_registry_shows_none(self):
        sm = MockSkillManager([])
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        assert '(none)' in prompt

    def test_braces_in_task_text_do_not_crash(self):
        """Regression: task text with {braces} must not raise KeyError from .format()."""
        sm = MockSkillManager(['a'])
        prompt = build_skill_advisor_prompt(sm, 'Create {filename}.py with {config}', 'use {var} here', 'coder',
                                            'Maine')
        assert '{filename}' in prompt
        assert '{config}' in prompt
        assert '{var}' in prompt

    def test_braces_in_context_text_do_not_crash(self):
        sm = MockSkillManager(['a'])
        prompt = build_skill_advisor_prompt(sm, 'task', 'Context with {placeholder} and }braces{', 'coder', 'Maine')
        assert '{placeholder}' in prompt

    def test_skills_list_orders_by_rating_desc_unrated_last(self):
        """Advisor skill list is sorted by average rating desc; unrated last, name asc tiebreak."""

        class RatingManager(MockSkillManager):
            _ratings = {'zeta': 9.0, 'alpha': 6.5, 'beta': 6.5}

            def get_rating_average(self, name):
                return self._ratings.get(name)

        sm = RatingManager(['delta', 'zeta', 'alpha', 'beta'])
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        names = [l[2:].split(' ')[0] for l in skill_lines]
        # zeta (9.0) first; alpha/beta tie at 6.5 → name asc; delta unrated last.
        assert names == ['zeta', 'alpha', 'beta', 'delta']

    def test_skills_list_line_format(self):
        """Rated lines carry '(rating X/10)'; unrated lines carry '(unrated)'."""

        class RatingManager(MockSkillManager):
            _ratings = {'zeta': 9.0}

            def get_rating_average(self, name):
                return self._ratings.get(name)

        sm = RatingManager(['zeta', 'delta'])
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        assert '- zeta (rating 9.0/10): desc for zeta' in prompt
        assert '- delta (unrated): desc for delta' in prompt

    def test_prompt_notes_rating_is_advisory(self):
        """The template notes the list is ordered by rating and ratings are advisory."""
        sm = MockSkillManager(['a'])
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        assert 'ordered by quality rating' in prompt
        assert 'advisory' in prompt


# ===========================================================================
# 2a-filter. Loose keyword pre-filter — top-N by score, fallback-to-all otherwise
# ===========================================================================


class TestBuildSkillAdvisorPromptFiltering:
    """Loose keyword pre-filter: top-N by score, rating order preserved,
    overflow note only when the list was actually trimmed; fallback-to-all otherwise."""

    def _names(self, n):
        return [f"skill-{i:02d}" for i in range(n)]

    def test_no_filter_when_corpus_under_cap(self):
        """total (10) <= N (20) → all skills shown, no overflow note."""
        names = self._names(10)
        sm = FilteringMockSkillManager(names, matches={n: 1.0 for n in names})
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        assert len(skill_lines) == 10
        assert 'additional skills exist but were filtered' not in prompt

    def test_fallback_to_deterministic_slice_when_matches_sparse(self):
        """total (30) > N=20 but only 5 match (< 50% of corpus) → focused subset shown.

        Under the fraction-of-corpus rule (todo 122+123 plan §5), a small match set is
        treated as FOCUSED, so the advisor shows those 5 matched skills plus an overflow
        note. The prompt is bounded to ≤N candidates in all paths.
        """
        names = self._names(30)
        matches = {f"skill-{i:02d}": 1.0 for i in range(5)}  # only 5 confident matches
        sm = FilteringMockSkillManager(names, matches=matches)
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        assert len(skill_lines) == 5  # focused subset, not the full catalog
        assert 'additional skills exist but were filtered' in prompt

    def test_fallback_to_deterministic_slice_when_zero_matches(self):
        """total (30) > N and zero matches → deterministic first-N-by-name slice."""
        names = self._names(30)
        sm = FilteringMockSkillManager(names, matches={})  # empty → zero scores
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        assert len(skill_lines) == SKILL_ADVISOR_MAX_CANDIDATES  # bounded to N, not the full catalog
        assert 'additional skills exist but were filtered' in prompt

    def test_filters_to_top_n_by_score(self):
        """total (30) > N and 14 match (< 50% of corpus) → show min(14, N) (focused, capped)."""
        names = self._names(30)
        matches = {f"skill-{i:02d}": (i + 1) / 14.0 for i in range(14)}
        sm = FilteringMockSkillManager(names, matches=matches)
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        shown = {l[2:].split(' ')[0] for l in skill_lines}
        assert len(shown) == min(14, SKILL_ADVISOR_MAX_CANDIDATES)

    def test_broad_match_falls_back_to_name_slice(self):
        """total (30) > N and 25 match (≥ 50% of corpus) → deterministic first-N-by-name."""
        names = self._names(30)
        matches = {f"skill-{i:02d}": (i + 1) / 25.0 for i in range(25)}
        sm = FilteringMockSkillManager(names, matches=matches)
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        shown = {l[2:].split(' ')[0] for l in skill_lines}
        assert len(shown) == SKILL_ADVISOR_MAX_CANDIDATES  # bounded to N via name-slice fallback
        # The name-slice picks the first N alphabetically.
        for i in range(SKILL_ADVISOR_MAX_CANDIDATES):
            assert f"skill-{i:02d}" in shown
        for i in range(SKILL_ADVISOR_MAX_CANDIDATES, 30):
            assert f"skill-{i:02d}" not in shown

    def test_overflow_note_count_is_correct(self):
        """total=30, 14 match (focused) → note reports total - min(14, N) filtered."""
        names = self._names(30)
        matches = {f"skill-{i:02d}": 1.0 for i in range(14)}
        sm = FilteringMockSkillManager(names, matches=matches)
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        expected_filtered = 30 - min(14, SKILL_ADVISOR_MAX_CANDIDATES)
        assert f'Note: {expected_filtered} additional skills exist but were filtered' in prompt
        assert 'recommended_skills' in prompt  # the note's escape-hatch hint

    def test_rating_order_preserved_within_filtered_subset(self):
        """Among the focused subset, the list is still ordered by rating desc (unrated last)."""

        class RatedFilteringMock(FilteringMockSkillManager):
            _ratings = {'skill-01': 9.0, 'skill-02': 6.5}  # two rated skills in the matched set

            def get_rating_average(self, name):
                return self._ratings.get(name)

        names = self._names(30)
        matches = {f"skill-{i:02d}": 1.0 for i in range(14)}  # all 14 tied on score (< 50%)
        sm = RatedFilteringMock(names, matches=matches)
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        ordered_names = [l[2:].split(' ')[0] for l in skill_lines]
        # Rated skills must come before any unrated one; highest rating first.
        assert ordered_names.index('skill-01') < ordered_names.index('skill-02')
        assert ordered_names.index('skill-02') < ordered_names.index('skill-03')  # skill-03 is unrated

    def test_self_augmentation_never_occupies_candidate_slot(self):
        """self-augmentation may match but must not consume a top-N slot or appear in the list."""
        names = ['self-augmentation'] + self._names(30)
        # 14 real skills match (< 50% of 31 corpus) → focused subset.
        matches = {'self-augmentation': 1.0}
        matches.update({f"skill-{i:02d}": (i + 1) / 14.0 for i in range(14)})
        sm = FilteringMockSkillManager(names, matches=matches)
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        shown = {l[2:].split(' ')[0] for l in skill_lines}
        assert 'self-augmentation' not in shown
        # 14 real skills matched, self-aug stripped → min(14, N) real candidates.
        assert len(shown) == min(14, SKILL_ADVISOR_MAX_CANDIDATES)

    def test_fallback_when_match_skills_missing(self):
        """A manager without match_skills (e.g. base MockSkillManager) → exception path;
        the post-try cap guard still bounds the prompt to N candidates (token-budget
        invariant, todo 122+123 plan §5)."""
        names = self._names(30)
        sm = MockSkillManager(names)  # no match_skills attr
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        assert len(skill_lines) == SKILL_ADVISOR_MAX_CANDIDATES  # exception → name-slice fallback

    def test_fallback_when_match_skills_raises(self):
        """A raising match_skills must not break prompt building AND the prompt must stay
        bounded to N candidates (regression: the except path used to pass ALL skills)."""
        names = self._names(30)

        class Broken(FilteringMockSkillManager):
            def match_skills(self, query):
                raise RuntimeError('boom')

        sm = Broken(names, matches={n: 1.0 for n in names})
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        assert len(skill_lines) == SKILL_ADVISOR_MAX_CANDIDATES  # exception → name-slice fallback

    def test_n_boundary_exact(self):
        """total == N exactly → NOT filtered (condition is total > N), no note."""
        names = self._names(SKILL_ADVISOR_MAX_CANDIDATES)
        sm = FilteringMockSkillManager(names, matches={n: 1.0 for n in names})
        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')
        skill_lines = [l for l in prompt.splitlines() if l.startswith('- ') and ('(unrated)' in l or '(rating ' in l)]
        assert len(skill_lines) == SKILL_ADVISOR_MAX_CANDIDATES
        assert 'additional skills exist but were filtered' not in prompt

    # ── Regression: advisor pre-filter firing rate (plan §1.5b / todo 122+123) ──

    _POSITIVE_QUERIES = [
        # Trimmed from benchmarks/skillmatch/eval_harness.py DATASET (positive queries only).
        # Each query is expected to produce a focused match (< 50% of corpus) on the real
        # 184-skill corpus, so the pre-filter fires and the prompt stays bounded.
        ('how do I discover which skills are available before delegating to an agent?', ['self-augmentation']),
        ('create a new reusable skill from the work I just finished', ['skill-creator', 'self-augmentation']),
        ('write documentation for what I learned in the .agent_lessons folder', ['project-memory-writing']),
        ('my benchmark showed a 9x speedup but the cache was already warm', ['benchmark-global-cache-warming-contamination']),
        ('caching the stable prefix and re-serializing only the growing tail', ['cache-prefix-reuse-optimization']),
        ('reader and writer build cache keys of different arity so the cache is dead', ['cache-key-arity-mismatch-dead-cache']),
        ('profile a python service with py-spy and rank the hottest functions', ['parse-pyspy-flamegraph-svg-self-time']),
        ('a pytest test fails only sometimes, is it a flake or my regression?', ['flake-vs-regression-triage-before-commit']),
        ('caplog assertions do not capture records when a shared module logger is used', ['caplog-assertions-shared-module-logger']),
        ('xdist worker crashes with a native access violation on Windows', ['native-crash-dump-pytest-xdist']),
        ('make retry backoff timing tests deterministic without sleeping', ['deterministic-delay-recording-tests']),
        ('drain fire-and-forget asyncio tasks the code under test spawned', ['async-fire-and-forget-test-drain']),
        ('prove a new regression test genuinely fails on pre-fix code', ['regression-test-revert-proof']),
        ('test a FastAPI endpoint hermetically without calling an LLM', ['fastapi-endpoint-hermetic-test-no-llm']),
        ('tests are contaminated by module-level global state across runs', ['module-level-state-test-isolation']),
        ('run pytest reliably in this repo when the addopts force xdist', ['pytest-ini-addopts-xdist-serial-run']),
        ('a monkeypatched closure variable inside a FastAPI route does not take effect', ['fastapi-closure-var-monkeypatch-in-tests']),
        ('my production feature never fires even though its unit tests pass', ['feature-not-firing-in-production']),
        ('a background daemon silently stops working after a lifecycle transition', ['background-worker-killed-by-lifecycle-transition']),
        ('restart leaves orphaned duplicate child processes behind', ['os-exit-skips-shutdown-cleanup-orphan']),
        ('the user received the same message three times from the telegram bridge', ['cross-run-delivery-dedup-and-send-observability']),
        ('delivery silently stopped and there is no success log to prove it', ['silent-drop-forensics-absence-of-success-log']),
        ('a run-scoped field was never reset so stale data replays on the next run', ['run-scoped-field-reset-only-on-one-entry-path']),
        ('turns are not appearing in the live UI while the response streams', ['investigate-streaming-gaps']),
        ('a config setting change does not take effect at runtime', ['runtime-live-config-verification']),
        ('an off-by-one failure in a test that drives the real engine loop', ['engine-loop-test-offbyone-diagnosis']),
        ('the streaming consumer names the wrong run-scoped accumulator variable', ['run-accumulator-vs-partial-identifier-bug-class']),
        ('a bare MagicMock made a production flag read as truthy', ['magicmock-autoattr-truthy-guard']),
        ('independently verify an implementation plan against the real source before building', ['adversarial-plan-audit-before-build']),
        ('critique a proposed fix before anyone writes the code', ['review-fix-plan-critical-analysis']),
        ("triage an independent reviewer's findings before acting on them", ['reviewer-finding-adjudication']),
        ('verify every file:line anchor in a plan against the live tree', ['plan-anchor-verification']),
        ('review committed changes for robustness and bloat', ['code-refinement-audit']),
        ('audit for over-engineering across the whole repository rather than a diff', ['code-refinement-audit']),
        ('verify that a supposedly behavior-preserving refactor really is', ['differential-equality-verify-refactor']),
        ('the 3-phase research build polish delegation workflow for codebase tasks', ['orchestrator-dig-build-polish-workflow']),
        ('a sub-agent ran out of turns and delivered something incomplete', ['subagent-turn-budget-honest-delivery']),
        ("verify a sub-agent's deliverable before shipping it", ['subagent-deliverable-verification']),
        ('a design change invalidated several earlier fixes', ['reconcile-superseded-lessons-after-design-change']),
        ("stage only one hunk of a file that also has another task's uncommitted change", ['partial-hunk-stage-crlf-dirty-tree']),
        ('pre-commit hooks keep rewriting my staged files', ['precommit-hook-commit-retry']),
        ("a UI action does nothing because a render function's early exit leaves stale state", ['frontend-early-exit-guard-stale-bookkeeping']),
        ('add a read-only threshold preview endpoint and UI status', ['read-only-threshold-preview-endpoint']),
        ('a bug report already states a root cause, verify it empirically first', ['empirically-refute-bug-hypothesis-and-execute-own-pseudocode']),
        ('calibrate a magic similarity threshold in a TF-IDF ranking system', ['retrieval-gate-calibration']),
        ('design a popularity or usefulness scoring function', ['usefulness-scoring-function-design']),
        ('critique a reproduction test and benchmark harness for a perf investigation', ['streaming-burst-investigation-review']),
        ('evidence-based debugging before proposing a fix', ['systematic-debugging']),
        ('static analysis of a python codebase with AST', ['python-codebase-static-analysis']),
        ('debug variable shadowing where a parameter is reassigned to a new object', ['python-object-identity-shadowing-debug']),
        ('ComfyUI model load fails with a shape mismatch', ['comfyui-model-error-triage']),
        ('the delete_file tool coerces a JSON array of paths into one string', ['delete-file-tool-array-coercion-gotcha']),
        ('run python-telegram-bot 22.x polling in a daemon thread of an existing loop', ['ptb-22x-inprocess-thread-shutdown']),
        ('end-to-end encrypted handshake rest client hermetic test', ['hermetic-e2e-crypto-rest-client-test']),
        ('browsing and debugging a page with devtools', ['chrome-devtools']),
        ('test isolation when a production state file is volatile', ['verify-test-isolation-volatile-production-file']),
        ('lock ordering and snapshot consistency under concurrent index rebuilds', ['lock-ordering-snapshot-consistency']),
    ]

    def test_advisor_prefilter_fires_for_majority_of_positive_queries(self):
        """Regression (plan §1.5b / todo 122+123): on the real skill corpus, the advisor
        pre-filter must fire (i.e. NOT fall back to the full catalog) for ≥90% of positive
        eval queries. This guards against the G+C3 top-10 cap silently disabling the
        pre-filter and dumping all ~184 skills into the advisor prompt.

        Uses a trimmed subset of the eval dataset (60 queries) with the REAL SkillManager
        so the scorer runs end-to-end. Deterministic: no network, no LLM calls.
        """
        from agent_cascade.skills.manager import SkillManager
        from pathlib import Path as _Path

        # Locate the real skills directory (same path other tests in this file use).
        repo_root = _Path(__file__).resolve().parent.parent
        skills_dir = repo_root / 'agents' / 'global' / 'skills'
        if not skills_dir.is_dir():
            pytest.skip('real skills directory not found')

        sm = SkillManager()
        sm.discover([skills_dir])
        total = len(sm.get_all_metadata(include_active_only=True))
        if total <= 20:
            pytest.skip(f'corpus too small ({total} skills) for pre-filter test')

        fired = 0
        n_queries = len(self._POSITIVE_QUERIES)
        for query, _rels in self._POSITIVE_QUERIES:
            matches = sm.match_skills(query, cap=None)
            matched_names = [n for n, _ in matches if n.lower() != 'self-augmentation']
            # Pre-filter fires when the match set is focused (< 50% of corpus).
            if matched_names and len(matched_names) < total * 0.5:
                fired += 1

        rate = fired / n_queries
        assert rate >= 0.90, (
            f'advisor pre-filter fired on only {fired}/{n_queries} positive queries '
            f'({rate:.1%}); target ≥90%. The fallback would dump all {total} skills '
            f'into the advisor prompt (token-budget regression).'
        )


# ===========================================================================
# 2b. Prompt freshness — build_skill_advisor_prompt acquires a fresh list at run time
# ===========================================================================


class TestBuildSkillAdvisorPromptFreshness:
    """build_skill_advisor_prompt must call skill_manager._ensure_discovered() (a
    cache-respecting discovery) before reading metadata, so the advisor's Security
    agent recommends from a FRESH list — not just the startup snapshot. Uses the
    REAL SkillManager so _ensure_discovered()/discover()/invalidate_cache() are real."""

    def test_freshness_new_skill_on_disk_appears(self, tmp_path):
        """Seed registry with skill A; add skill B's SKILL.md on disk; invalidate cache.
        After build_skill_advisor_prompt(), skill B is present (proves _ensure_discovered ran)."""
        from agent_cascade.skills.manager import SkillManager

        # Scan a dedicated subdirectory (not tmp_path itself) so pytest's marker file
        # never enters the scanned tree — keeps the scan signature deterministic.
        skills_root = tmp_path / 'skills'

        # Skill A: on disk so the real discover() re-scans and keeps it in the registry.
        a_dir = skills_root / 'skill-a'
        a_dir.mkdir(parents=True)
        (a_dir / 'SKILL.md').write_text('---\nname: skill-a\ndescription: first skill\n---\nbody A\n', encoding='utf-8')

        sm = SkillManager()
        sm.discover([skills_root])  # warm cache → registry has {skill-a}
        assert set(sm.get_skill_names()) == {'skill-a'}

        # Skill B: added to disk AFTER the initial scan, then invalidate so a re-scan is forced.
        b_dir = skills_root / 'skill-b'
        b_dir.mkdir()
        (b_dir / 'SKILL.md').write_text('---\nname: skill-b\ndescription: second skill\n---\nbody B\n',
                                        encoding='utf-8')
        sm.invalidate_cache()

        prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')

        # The fresh discovery picked up skill B from disk.
        assert 'skill-b' in prompt
        assert 'skill-a' in prompt

    def test_no_forced_rescan_when_cache_warm(self, tmp_path):
        """With a warm cache (TTL not expired, signature unchanged), the advisor must NOT
        force a full re-scan — the TTL is respected.

        Note: ``_ensure_discovered()`` ALWAYS calls ``discover()`` (the TTL gate lives
        INSIDE ``discover``), so spying on ``discover`` would always show one call and could
        never prove "no re-scan". The real signal that a scan happened is the scan body
        executing — i.e. ``parse_skill_file`` being invoked (manager.py only calls it in the
        scan loop). A warm cache short-circuits before any parsing, so we assert 0 parse calls."""
        import agent_cascade.skills.manager as mgr_mod
        from agent_cascade.skills.manager import SkillManager

        # Scan a dedicated subdirectory so pytest's tmp_path marker file (.pytest_tmpdir,
        # created when the fixture is set up) never enters the scanned tree — otherwise it
        # changes the scan signature between the warm scan and the advisor call and forces
        # a legitimate re-scan, defeating what this test is trying to prove.
        skills_root = tmp_path / 'skills'
        a_dir = skills_root / 'skill-a'
        a_dir.mkdir(parents=True)
        (a_dir / 'SKILL.md').write_text('---\nname: skill-a\ndescription: first skill\n---\nbody A\n', encoding='utf-8')

        sm = SkillManager()
        sm.discover([skills_root])  # warm cache; _skill_paths set; TTL clock started

        with patch.object(mgr_mod, 'parse_skill_file') as mock_parse:
            prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')

        # Warm cache → no re-scan (the scan body never runs).
        mock_parse.assert_not_called()
        # The cached list is still served correctly.
        assert 'skill-a' in prompt

    def test_ensure_discovered_failure_isolated(self, tmp_path):
        """If _ensure_discovered() raises, build_skill_advisor_prompt must still return a
        valid prompt from the cached list — no exception propagates."""
        from agent_cascade.skills.manager import SkillManager

        a_dir = tmp_path / 'skill-a'
        a_dir.mkdir()
        (a_dir / 'SKILL.md').write_text('---\nname: skill-a\ndescription: first skill\n---\nbody A\n', encoding='utf-8')

        sm = SkillManager()
        sm.discover([tmp_path])  # warm cache with skill-a in the registry

        def _boom():
            raise RuntimeError('discovery blew up')

        with patch.object(sm, '_ensure_discovered', side_effect=_boom):
            prompt = build_skill_advisor_prompt(sm, 'task', '', 'coder', 'Maine')

        # No exception propagated; cached skill-a still present in the prompt.
        assert 'skill-a' in prompt

    def test_get_skill_names_is_lock_protected(self, tmp_path):
        """Regression: get_skill_names() must read under the write lock so a concurrent
        re-scan (discover clear/rebuild) cannot make it observe an empty/partial registry.

        We prove the method takes _write_lock by replacing it with a spy that records
        acquisitions and asserting at least one happens per call. Without the fix,
        get_skill_names() reads self._skills_registry directly with no lock → 0 acquires
        → test fails."""
        from agent_cascade.skills.manager import SkillManager

        skills_root = tmp_path / 'skills'
        a_dir = skills_root / 'skill-a'
        a_dir.mkdir(parents=True)
        (a_dir / 'SKILL.md').write_text('---\nname: skill-a\ndescription: first skill\n---\nbody A\n', encoding='utf-8')

        sm = SkillManager()
        sm.discover([skills_root])
        assert set(sm.get_skill_names()) == {'skill-a'}

        # Replace _write_lock with a spy that records acquisitions. We cannot patch acquire()
        # on the real lock — _thread.RLock.acquire is a read-only C attribute, so we wrap it.
        # `with self._write_lock:` resolves __enter__/__exit__ via type(lock); since _SpyLock
        # is a distinct type (not an RLock subclass) it must implement the protocol itself.
        # __enter__/__exit__ delegate through acquire()/release() so the count reflects real
        # acquisitions and the lock stays fully functional.
        acquires = []
        real_lock = sm._write_lock

        class _SpyLock:

            def acquire(self, *a, **k):
                acquires.append(1)
                return real_lock.acquire(*a, **k)

            def release(self, *a, **k):
                return real_lock.release(*a, **k)

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *a):
                self.release()

        with patch.object(sm, '_write_lock', _SpyLock()):
            sm.get_skill_names()

        assert len(acquires) >= 1, 'get_skill_names() must read the registry under _write_lock'


# ===========================================================================
# 3. Registry validation — recommended skill names checked against registry
# ===========================================================================


class TestRegistryValidation:

    def test_run_skill_advisor_validates_names(self):
        sm = MockSkillManager(['docker-best-practices', 'httpx-connection-pooling'])
        pool = _make_pool(skill_manager=sm)

        advisor_output = ('{"verdict": "approve", "reason": "good", '
                          '"recommended_skills": ["docker-best-practices", "bogus-skill"], '
                          '"task_notes": "pin tags"}')
        fake_result = MagicMock()
        fake_result.was_timeout = False
        fake_result.was_error = False
        fake_result.output_text = advisor_output
        fake_result.latency_ms = 12.0

        with patch('agent_cascade.advisor_runner.run_lightweight_advisor', return_value=fake_result):
            r = run_skill_advisor(pool, sm, 'task', 'ctx', 'coder', 'Maine')

        assert r.verdict == 'approve'
        assert r.recommended_skills == ['docker-best-practices']  # bogus filtered

    def test_passes_dedicated_turn_budget(self):
        """run_skill_advisor must pass SKILL_ADVISOR_MAX_TURNS explicitly (decoupled from SECURITY_AGENT_MAX_TURNS)."""
        sm = MockSkillManager(['a'])
        pool = _make_pool(skill_manager=sm)
        fake_result = MagicMock()
        fake_result.was_timeout = False
        fake_result.was_error = False
        fake_result.output_text = ''
        fake_result.latency_ms = 1.0

        with patch('agent_cascade.advisor_runner.run_lightweight_advisor', return_value=fake_result) as m:
            run_skill_advisor(pool, sm, 'task', 'ctx', 'coder', 'Maine')

        from agent_cascade.settings import SKILL_ADVISOR_MAX_TURNS
        assert m.call_args.kwargs.get('max_turns') == SKILL_ADVISOR_MAX_TURNS


# ===========================================================================
# 3b. Advisor candidate surface — cache-revivable, not registry-only (BUG_0408)
# ===========================================================================


class TestAdvisorCandidateSurface:
    """Real-SkillManager proof that the advisor sees cache-evicted (REASON_CACHE) skills
    but still honors operator-disabled (REASON_MANUAL) ones. Corpus is 6 skills (well
    under SKILL_ADVISOR_MAX_CANDIDATES=20) so the focus pre-filter can never truncate the
    widened surface — any exclusion observed here is the surface predicate, not the cap."""

    @staticmethod
    def _write_skill(root, name):
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: {name} fixture skill\n'
            'version: "1.0.0"\n---\n# Body\n', encoding='utf-8')

    @staticmethod
    def _cache_evict(m, name):
        """Reproduce the cache_evict_tick commit state: disabled + inactive + REASON_CACHE,
        then refresh so discover() drops it from the registry while it stays servable."""
        from agent_cascade.skills.manager import REASON_CACHE
        with m._write_lock:
            m._disabled_names.add(name.lower())
        with m._metrics_lock:
            entry = m._metrics.setdefault(name, {})
            entry['status'] = 'inactive'
            entry['inactive_reason'] = REASON_CACHE
        m.invalidate_cache()
        m._cache_ttl = 0.0
        m._ensure_discovered()

    @pytest.fixture
    def manager(self, tmp_path):
        from agent_cascade.skills.manager import SkillManager
        root = tmp_path / 'skills'
        active = ['alpha-skill', 'beta-skill', 'gamma-skill']
        cache_evicted = ['cache-evicted-one', 'cache-evicted-two']
        for name in active + cache_evicted + ['operator-disabled']:
            self._write_skill(root, name)
        m = SkillManager()
        m.discover([root])
        assert len(m.get_skill_names()) == 6
        for name in cache_evicted:
            self._cache_evict(m, name)
        ok, _ = m.disable_skill('operator-disabled')  # -> REASON_MANUAL
        assert ok
        m._cache_ttl = 0.0
        m.discover([root])  # drop the operator-disabled skill from the registry too
        return m

    def test_cache_evicted_is_on_surface_operator_disabled_is_not(self, manager):
        candidates = {str(n).lower() for n in manager.get_advisor_candidate_names()}
        # Active skills stay on the surface.
        for name in ('alpha-skill', 'beta-skill', 'gamma-skill'):
            assert name in candidates
        # The whole point of BUG_0408: cache-evicted skills are revivable → on the surface.
        for name in ('cache-evicted-one', 'cache-evicted-two'):
            assert name in candidates
        # Operator-disabled (REASON_MANUAL) honors the human turn-off → NOT on the surface.
        assert 'operator-disabled' not in candidates
        # Serve-only: the active registry did NOT grow.
        assert len(manager.get_skill_names()) == 3

    def test_advisor_prompt_offers_cache_evicted_but_not_operator_disabled(self, manager):
        prompt = build_skill_advisor_prompt(manager, 'task', '', 'coder', 'Maine')
        assert 'cache-evicted-one' in prompt
        assert 'cache-evicted-two' in prompt
        assert 'alpha-skill' in prompt
        assert 'operator-disabled' not in prompt

    def test_pick_of_cache_evicted_validates_operator_disabled_rejected(self, manager):
        out = ('{"verdict": "approve", "reason": "cache-evicted skill is relevant", '
               '"recommended_skills": ["cache-evicted-one", "operator-disabled", "not-a-skill"]}')  # noqa: E501
        sm = manager
        r = parse_advisor_output(out, skill_manager=sm)
        assert r.verdict == 'approve'
        # cache-evicted pick accepted (it is on the candidate surface) ...
        assert 'cache-evicted-one' in r.recommended_skills
        # ... but operator-disabled (and unknown) names are dropped.
        assert 'operator-disabled' not in r.recommended_skills
        assert 'not-a-skill' not in r.recommended_skills

    def test_class_bad_cache_evicted_skill_is_dropped_from_surface(self, manager):
        """The CLASS_BAD hard veto applies to cache-revivable inactive candidates
        (mirrors prefetch_for_task): a known-bad evicted skill must NOT be surfaced,
        while its unproven cache-evicted sibling stays — proving the drop is the
        classifier veto, not the eviction itself."""
        with manager._metrics_lock:
            # avg=1.0 over n=20 -> qhat ~ (20*1.0 + 5*5)/(20+5) = 1.8 <= 4.5 and n>=5
            # -> skill_classify returns CLASS_BAD (scoring.py:74).
            manager._metrics['cache-evicted-one']['ratings'] = {'count': 20, 'sum': 20}
        candidates = {str(n).lower() for n in manager.get_advisor_candidate_names()}
        assert 'cache-evicted-one' not in candidates  # vetoed as known-bad
        assert 'cache-evicted-two' in candidates      # sibling cache-evicted (unproven) survives
        assert 'alpha-skill' in candidates            # active set unaffected by the veto


# ===========================================================================
# 4. Fallback on timeout / error → ambiguous (caller uses basic keyword match)
# ===========================================================================


class TestFallbackBehavior:

    def test_timeout_returns_ambiguous(self):
        sm = MockSkillManager(['a'])
        pool = _make_pool(skill_manager=sm)
        fake_result = MagicMock()
        fake_result.was_timeout = True
        fake_result.was_error = False
        fake_result.output_text = ''
        fake_result.latency_ms = 30000.0

        with patch('agent_cascade.advisor_runner.run_lightweight_advisor', return_value=fake_result):
            r = run_skill_advisor(pool, sm, 'task', 'ctx', 'coder', 'Maine')

        assert r.verdict == 'ambiguous'
        assert not r.is_usable

    def test_error_returns_ambiguous(self):
        sm = MockSkillManager(['a'])
        pool = _make_pool(skill_manager=sm)
        fake_result = MagicMock()
        fake_result.was_timeout = False
        fake_result.was_error = True
        fake_result.error_msg = 'boom'
        fake_result.output_text = ''
        fake_result.latency_ms = 5.0

        with patch('agent_cascade.advisor_runner.run_lightweight_advisor', return_value=fake_result):
            r = run_skill_advisor(pool, sm, 'task', 'ctx', 'coder', 'Maine')

        assert r.verdict == 'ambiguous'
        assert not r.is_usable

    def test_runner_raises_returns_ambiguous(self):
        sm = MockSkillManager(['a'])
        pool = _make_pool(skill_manager=sm)
        with patch('agent_cascade.advisor_runner.run_lightweight_advisor', side_effect=RuntimeError('x')):
            r = run_skill_advisor(pool, sm, 'task', 'ctx', 'coder', 'Maine')
        assert r.verdict == 'ambiguous'


# ===========================================================================
# 5. Deny path — engine returns error string, no child instance created
# ===========================================================================


class TestDenyPath:

    def test_deny_payload_is_an_assistant_message_with_no_instance(self):
        """The DENY contract: (None, [Message(ASSISTANT, format_denial_message(result))]).

        ASSISTANT, not FUNCTION — ``extract_instance_output()`` skips a FUNCTION message, which
        would make child_runner surface an empty rejection. Built through the real formatter so
        this pin cannot drift from the engine again (BUG_0058).
        """
        from agent_cascade.llm.schema import ASSISTANT, Message

        advisor_result = SkillAdvisorResult(
            verdict='deny',
            reason='trivial single-file read',
            recommended_skills=[],
            task_notes='',
        )

        result_tuple = (None, [Message(role=ASSISTANT, content=format_denial_message(advisor_result))])

        inst, conv = result_tuple
        assert inst is None  # no child instance allocated
        assert len(conv) == 1
        assert conv[0].role == ASSISTANT
        assert conv[0].content.startswith('[SKILL-ADVISOR DENIED] ')
        assert advisor_result.reason in conv[0].content

    def test_deny_error_is_not_a_system_error(self):
        """The deny message must NOT start with '[SYSTEM ERROR' (child_runner raises on that)."""
        content = format_denial_message(SkillAdvisorResult(verdict='deny', reason='trivial'))
        assert not content.strip().startswith('[SYSTEM ERROR')

    @pytest.mark.parametrize('verdict,expected', [
        ('approve', True),
        ('deny', True),
        ('ambiguous', False),
    ])
    def test_is_usable_property(self, verdict, expected):
        """is_usable drives the fallback mechanism in engine/core.py."""
        assert SkillAdvisorResult(verdict=verdict).is_usable is expected


# ===========================================================================
# 6. Advisor gate condition (should_run_advisor)
# ===========================================================================


class TestAdvisorGateCondition:
    """Replicates the exact should_run_advisor expression from engine/core.py."""

    @pytest.mark.parametrize(
        'load_skill_mode,auto_skill_mode,force_fresh,log_file,n_skills,expected',
        [
            ('AUTO', 'advanced', False, None, 0, False),  # zero skills → skip
            ('AUTO', 'advanced', False, None, 1, True),  # all conditions met
            ('AUTO', 'basic', False, None, 1, False),  # basic mode never runs advisor
            ('AUTO', 'none', False, None, 1, False),  # none mode never runs advisor
            ('NONE', 'advanced', False, None, 1, False),  # not AUTO mode
            ('AUTO', 'advanced', True, None, 1, False),  # force_fresh → skip
            ('AUTO', 'advanced', False, 'x.jsonl', 1, False),  # external load → skip
        ],
    )
    def test_should_run_advisor(self, load_skill_mode, auto_skill_mode, force_fresh, log_file, n_skills, expected):
        sm = MockSkillManager([f"s{i}" for i in range(n_skills)])
        should_run_advisor = (load_skill_mode == 'AUTO' and auto_skill_mode == 'advanced' and not force_fresh and
                              log_file is None and sm is not None and len(sm.get_skill_names()) > 0)
        assert should_run_advisor is expected


# ===========================================================================
# 7. Advisor runner — timeout / error capture (mocked engine, no real LLM)
# ===========================================================================


class TestAdvisorRunner:

    def _patch_engine(self, run_generator):
        """Patch ExecutionEngine + extract_instance_output to avoid a real LLM call."""
        fake_inst = MagicMock()
        fake_inst.conversation = []
        fake_engine = MagicMock()
        fake_engine._create_system_agent.return_value = fake_inst
        fake_engine.run.side_effect = lambda inst: iter(run_generator)
        fake_engine._telemetry.return_value = None

        import agent_cascade.compression.helpers as ch_mod
        import agent_cascade.execution_engine as ee_mod
        return (
            patch.object(ee_mod, 'ExecutionEngine', return_value=fake_engine),
            patch.object(ch_mod, 'extract_instance_output', return_value='OUTPUT'),
            fake_inst,
        )

    def test_error_capture_when_create_raises(self):
        import agent_cascade.execution_engine as ee_mod
        from agent_cascade.advisor_runner import run_lightweight_advisor

        pool = _make_pool()
        with patch.object(ee_mod, 'ExecutionEngine', side_effect=RuntimeError('engine boom')):
            result = run_lightweight_advisor(pool, 'Security', 'Security_op_test1234', 'task', 'caller')
        assert result.was_error is True
        assert 'engine boom' in result.error_msg
        assert not result.ok

    def test_success_path_returns_output(self):
        from agent_cascade.advisor_runner import run_lightweight_advisor

        pool = _make_pool()
        p1, p2, fake_inst = self._patch_engine([['turn1']])
        with p1, p2:
            result = run_lightweight_advisor(pool, 'Security', 'Security_op_test5678', 'task', 'caller')
        assert result.was_error is False
        assert result.was_timeout is False
        assert result.output_text == 'OUTPUT'
        assert result.ok is True

    def test_early_exit_on_verdict(self):
        """Engine loop must stop as soon as [VERDICT] appears in the last
        assistant message, even if more yields are available."""
        from agent_cascade.advisor_runner import run_lightweight_advisor
        from agent_cascade.llm.schema import ASSISTANT, Message

        pool = _make_pool()
        # Generator that would yield 3 turns if not stopped early.
        # After the first turn, the conversation contains a verdict message.
        call_count = {'n': 0}

        def _gen(inst):
            # Turn 1: assistant produces verdict + (hypothetical) tool calls
            inst.conversation.append(
                Message(role=ASSISTANT, content='{"verdict": "approve", "reason": "fine", "recommended_skills": [], "task_notes": "ok"}'))
            call_count['n'] += 1
            yield [['turn1']]
            # Turns 2-3: should NEVER be reached if early-exit works
            inst.conversation.append(Message(role=ASSISTANT, content='continuing work...'))
            call_count['n'] += 1
            yield [['turn2']]
            call_count['n'] += 1
            yield [['turn3']]

        fake_inst = MagicMock()
        fake_inst.conversation = []
        fake_engine = MagicMock()
        fake_engine._create_system_agent.return_value = fake_inst
        fake_engine.run.side_effect = _gen
        fake_engine._telemetry.return_value = None

        import agent_cascade.compression.helpers as ch_mod
        import agent_cascade.execution_engine as ee_mod
        with patch.object(ee_mod, 'ExecutionEngine', return_value=fake_engine), \
             patch.object(ch_mod, 'extract_instance_output', return_value='VERDICT OUTPUT'):
            result = run_lightweight_advisor(pool, 'Security', 'Security_op_early01', 'task', 'caller')
        # Only 1 turn should have been consumed (early exit on verdict)
        assert call_count['n'] == 1, f"Expected 1 turn, got {call_count['n']}"
        assert result.was_error is False
        assert result.ok is True
