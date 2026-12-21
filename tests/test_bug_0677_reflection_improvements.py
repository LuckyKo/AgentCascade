"""BUG_0677 — auto-skill reflection prompt: rubric pin + deferral/meta guards.

These assertions render the reflection prompt through the REAL public entry point
(`SkillManager.auto_skill_qualifies`) rather than reading the DNA constant or
re-transcribing it, so a template rewording still has to carry the rating signal and
the BUG_0677 edits into the injected message. Each assertion is probe-sensitive: it
names text UNIQUE to the behavior under test, not a token that also appears in the
fixture's own loaded-skill list or in unrelated prompt steps.

Coverage split (do not duplicate elsewhere):
  - `tests/test_bug_0651_calibrated_ratings_and_scoring.py` pins the rubric on the raw
    DNA constant (`AUTO_SKILL_REFLECTION_PROMPT`).
  - `tests/test_skill_generation.py::TestReflectionPrompt` drives the deferral/loaded-list
    plumbing through `auto_skill_qualifies` with a stub body.
  - This file is the ONLY place that pins the four anchored outcomes (each with its
    numeric anchor) on the RENDERED prompt, plus the BUG_0677 meta-skill skip line and
    the skill-creator body deferral, via the public path.
"""

import threading

import pytest

from agent_cascade.settings import AUTO_SKILL_MIN_TURNS
from agent_cascade.skills.manager import SkillManager

# Sentinel planted as the stubbed skill-creator body. It must NEVER appear in the
# rendered prompt (the body is deferred to a load-on-demand pointer, BUG_0677 item 1).
_CREATOR_BODY_SENTINEL = 'BUG0677_UNINLINED_CREATOR_BODY_SENTINEL'

# (outcome keyword, anchored rubric form). The backtick-prefixed forms pin the
# outcome->anchor PAIRING (and each numeral), not just the bare numbers.
_ANCHORED_OUTCOMES = [
    ('helped', '`helped` (8.0'),
    ('redundant', '`redundant` (4.0'),
    ('stale', '`stale` (3.0'),
    ('harmful', '`harmful` (1.0'),
]


class _StubInst:
    """Minimal instance satisfying auto_skill_qualifies' flag + lock reads."""

    def __init__(self):
        self._auto_skill_proposed = False
        self._compression_lock = threading.RLock()


def _render(loaded_skill_names):
    """Render the reflection prompt via the real public entry point.

    A skill-creator registry entry is injected with a body sentinel so the loadability
    gate passes without touching the production SKILL.md. `count_load=False` is used by
    the qualifier, so no metrics files are read or written.
    """
    mgr = SkillManager()
    mgr._skills_registry['skill-creator'] = {
        'name': 'skill-creator',
        'file_path': 'agents/global/skills/skill-creator/SKILL.md',
        '_parsed_data': {'body': _CREATOR_BODY_SENTINEL},
    }
    inst = _StubInst()
    prompt = mgr.auto_skill_qualifies(
        inst=inst,
        turns_effectuated=AUTO_SKILL_MIN_TURNS + 1,
        loaded_skill_names=loaded_skill_names,
    )
    assert prompt is not None, 'qualifier should pass with stubbed skill-creator'
    return prompt


@pytest.fixture()
def rendered_prompt():
    # Includes the meta skill so the list is realistic; the skip-line test below
    # discriminates on the skip instruction text, not on the name (which is fed in here).
    return _render(['docker-best-practices', 'code-review', 'skill-self-augmentation'])


@pytest.mark.parametrize('keyword,anchored', _ANCHORED_OUTCOMES)
def test_rendered_prompt_carries_anchored_outcome(rendered_prompt, keyword, anchored):
    """The rendered prompt names each outcome together with its rubric anchor (numeral)."""
    assert keyword in rendered_prompt
    assert anchored in rendered_prompt, f"anchor form {anchored!r} missing from rendered prompt"


def test_meta_skill_skip_line_present(rendered_prompt):
    """BUG_0677 item 3: step 1 carries an explicit skip instruction naming the meta skill.

    Discriminates on the instruction prose (unique to the BUG_0677 line), NOT on the
    skill name — the loaded-skill list already contains that name, so a name-only assert
    would stay green if the skip line were deleted.
    """
    assert 'is the meta protocol skill itself' in rendered_prompt
    assert 'never rate it' in rendered_prompt


def test_skill_creator_body_deferred_not_inlined(rendered_prompt):
    """BUG_0677 item 1: the body is deferred — neither the placeholder nor the body string
    may appear, and the load-on-demand pointer phrase must be present.

    `preview="skill-creator"` is unique to the deferred-pointer text (step 2's existing
    `preview="<name>"` uses a generic name), so this proves the pointer landed rather than
    matching a pre-existing `scan_skills` mention.
    """
    assert _CREATOR_BODY_SENTINEL not in rendered_prompt
    assert '{skill_creator_body}' not in rendered_prompt
    assert 'preview="skill-creator"' in rendered_prompt
