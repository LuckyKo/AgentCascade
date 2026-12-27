"""Skill Advisor — AUTO Skill Helper (Advanced mode).

When ``call_agent`` is invoked with ``load_skill="AUTO"`` in **Advanced** mode, this
module runs a lightweight Security agent (via :func:`advisor_runner.run_lightweight_advisor`)
that:

1. Recommends ADDITIONAL skills (semantic matching, not keyword overlap)
2. Improves the task prompt with notes/context
3. Validates the delegation — denying trivial/unnecessary calls

Self-Augmentation is ALWAYS injected separately by the engine, so it is excluded from
the advisor's available-skills list and must never appear in its recommendations.

On timeout/error the advisor returns ``verdict="ambiguous"`` so the caller falls back
to basic keyword matching. Malformed output (no valid VERDICT) defaults to APPROVE with
empty skills/notes — the advisor is an optimization, not a gate.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import List, Optional

from agent_cascade.settings import SKILL_ADVISOR_MAX_CANDIDATES


# BUG_0739: advisor output is JSON-only (SkillAdvisorOutput); no flag, no marker fallback.


@dataclass
class SkillAdvisorResult:
    """Parsed result from the Skill Advisor."""

    verdict: str = 'ambiguous'  # "approve" | "deny" | "ambiguous"
    reason: str = ''  # Advisor's justification
    recommended_skills: List[str] = field(default_factory=list)  # Validated skill names
    task_notes: str = ''  # Improved task notes (empty if none)
    latency_ms: float = 0.0  # Wall-clock time for the advisor LLM call
    # BUG_0058: machine-actionable next step on DENY. `suggestion_action` is a canonical
    # token (see SUGGESTION_ACTIONS) or 'unspecified' when the advisor's token was absent/
    # unrecognized; `retry_task` is a self-contained task that WOULD be accepted, if any.
    suggestion_action: str = ''
    suggestion_hint: str = ''
    retry_task: str = ''

    @property
    def is_usable(self) -> bool:
        """True when the result came from a clean, parseable advisor response."""
        return self.verdict in ('approve', 'deny')


# BUG_0058: the fixed vocabulary a DENY may carry. Free-form prose remains available in
# `suggestion_hint`; the action token is the part callers can branch on deterministically.
SUGGESTION_ACTIONS = ('handle_directly', 'rephrase', 'add_context', 'split_task', 'none')

# What the caller should DO for each action, appended to the denial payload.
_ACTION_NEXT_STEP = {
    'handle_directly': 'Handle this task yourself — no delegation needed.',
    'rephrase': 'Retry call_agent with a more specific, non-trivial task.',
    'add_context': 'Retry call_agent with the missing context included.',
    'split_task': 'Split the work: handle the trivial part yourself, delegate only the substantial part.',
    'none': 'Do not retry this delegation.',
}

# Fallback used when the advisor gave no usable suggestion (old wording preserved).
_DEFAULT_NEXT_STEP = 'Consider handling this task yourself or rephrasing with more specific context.'

# BUG_0739: marker regexes removed — advisor output is JSON only.
_SELF_AUGMENTATION = 'self-augmentation'

# Pre-filter focus threshold: a match set smaller than this FRACTION of the corpus is
# treated as "focused" (relevant subset → show it); at/above it the scorer is matching
# too broadly to be useful, so we fall back to a deterministic first-N-by-name slice.
# Kept module-local (not settings): it is an internal tuning ratio, not user config —
# SKILL_ADVISOR_MAX_CANDIDATES (the absolute cap) lives in settings.py per house style.
_PREFILTER_FOCUS_THRESHOLD = 0.5


def _name_slice_fallback(entries, n):
    """Deterministic first-N-by-name slice (POLISH rev122 #3).

    Used both by the broad-match branch and the post-try cap guard so the
    token-budget invariant holds on EVERY path with identical semantics.
    """
    return sorted(entries, key=lambda e: e[1])[:n]


def build_skill_advisor_prompt(
    skill_manager,
    task_text: str,
    context_text: str,
    agent_class: str,
    caller_name: str,
) -> str:
    """Build the advisor prompt with available-skills metadata.

    Excludes ``self-augmentation`` from the skills list (it is always present).
    Skills are ordered by average quality rating (desc; unrated last, name asc tiebreak) and
    formatted as ``- {name} (rating 7.5/10): {description}`` or ``- {name} (unrated): {description}``.
    """
    from agent_cascade.log import logger
    from agent_cascade.prompts.dna import SKILL_ADVISOR_PROMPT
    from agent_cascade.skills.manager import rating_sort_key

    # Acquire a fresh list at run time (cache-respecting, like scan_skills/load_skill).
    try:
        skill_manager._ensure_discovered()
    except Exception as e:  # noqa: BLE001 — never block the advisor over a discovery hiccup
        logger.warning('[SKILL-ADVISOR] _ensure_discovered failed (using cached list): %s', e)

    # BUG_0408: widen to the cache-revivable candidate surface — active + cache-evicted
    # (REASON_CACHE) inactive skills that are still servable on disk — instead of the
    # active-only registry. get_advisor_candidate_names() is the single source of truth,
    # shared with the validation gate in parse_advisor_output, and already excludes
    # env-disabled, operator/manual-disabled, and CLASS_BAD skills. Picks served from this
    # surface go through load_full_instructions' soft-eviction fallback (serve-only).
    candidate_keys = {str(n).lower() for n in skill_manager.get_advisor_candidate_names()}
    entries = []
    for meta in skill_manager.get_all_metadata(include_active_only=False):
        name = (meta.get('name') or '').strip()
        if not name or name.lower() == _SELF_AUGMENTATION:
            continue
        if name.lower() not in candidate_keys:
            continue  # env/operator-disabled or known-bad: keep off the advisor surface
        description = (meta.get('description') or '').strip().replace('\n', ' ')
        rating = skill_manager.get_rating_average(name)
        if rating is None:
            rating_tag = '(unrated)'
        else:
            rating_tag = f'(rating {rating}/10)'
        sort_key = rating_sort_key(name, rating)
        line = f"- {name} {rating_tag}: {description}" if description else f"- {name} {rating_tag}"
        entries.append((sort_key, name, line))

    entries.sort(key=lambda e: e[0])

    # ── Loose keyword pre-filter (coarse rank-and-truncate, NOT a gate) ────────────
    # Trims to top-N by score when the scorer returns a focused subset (<50% of corpus);
    # otherwise falls back to a deterministic first-N-by-name slice so the prompt is
    # NEVER flooded with the full catalog (token-budget guard, todo 122+123 plan §5).
    overflow_note = ''
    try:
        query_text = f"{task_text or ''} {context_text or ''}"
        # The G+C3 scorer truncates to its top-10 by default, which would make any
        # fixed-count guard unsatisfiable. Ask for an uncapped ranking and let the
        # advisor decide how many candidates to show based on match focus.
        # include_inactive=True so the scorer also ranks cache-revivable inactive skills; the
        # result is then filtered to candidate_keys below so the focus-ratio numerator
        # (matched_names) is exactly the vetted surface the denominator total=len(entries)
        # counts. Without include_inactive it would see only active skills; without the
        # candidate_keys filter it would also return env/operator/known-bad skills that aren't
        # on the surface — either way the ratio would be skewed and could drop the
        # cache-revivable surface this change exists to expose (BUG_0408).
        kw_fn = getattr(skill_manager, '_keyword_match', None)
        if callable(kw_fn):
            matches = kw_fn(query_text, include_inactive=True, cap=None)
        else:
            matches = skill_manager.match_skills(query_text, include_inactive=True, cap=None)  # [(name, score)] sorted desc; score > 0 only
        # self-augmentation is always injected by the engine — it must never occupy a candidate slot.
        # Restrict to the candidate surface so numerator and denominator rank the same set.
        matched_names = [n for n, _ in matches
                         if n.lower() != _SELF_AUGMENTATION and str(n).lower() in candidate_keys]
        total = len(entries)  # candidate-surface skills (active + cache-revivable inactive)
        if total > SKILL_ADVISOR_MAX_CANDIDATES and matched_names and len(matched_names) < total * _PREFILTER_FOCUS_THRESHOLD:
            # Focused match: the scorer found a relevant subset — use it.
            shown_set = set(matched_names[:SKILL_ADVISOR_MAX_CANDIDATES])
            entries = [e for e in entries if e[1] in shown_set]
            entries.sort(key=lambda e: e[0])  # keep rating order within the filtered subset
            overflow_note = (
                f"Note: {total - len(entries)} additional skills exist but were filtered "
                f"for relevance. If none of the above seem applicable, use an empty recommended_skills list.\n"
            )
        elif total > SKILL_ADVISOR_MAX_CANDIDATES:
            # Broad match (or no matches): fall back to a deterministic first-N-by-name
            # slice so the prompt stays bounded regardless of scorer behavior.
            entries = _name_slice_fallback(entries, SKILL_ADVISOR_MAX_CANDIDATES)
            overflow_note = (
                f"Note: {total - len(entries)} additional skills exist but were filtered "
                f"for relevance. If none of the above seem applicable, use an empty recommended_skills list.\n"
            )
    except Exception as e:  # noqa: BLE001 — filter is an optimization; never block the advisor
        logger.warning('[SKILL-ADVISOR] skill pre-filter failed (using name-slice fallback): %s', e)

    # Token-budget invariant (todo 122+123 plan §5): EVERY path — focused, broad, or
    # exception — must leave the prompt bounded to SKILL_ADVISOR_MAX_CANDIDATES. The
    # except handler above may leave `entries` untouched (e.g. match_skills raised),
    # so enforce the cap here unconditionally; it is a no-op when a branch already
    # truncated, and applies the deterministic first-N-by-name slice otherwise.
    if len(entries) > SKILL_ADVISOR_MAX_CANDIDATES:
        entries = _name_slice_fallback(entries, SKILL_ADVISOR_MAX_CANDIDATES)

    metadata_lines = [line for _, _, line in entries]
    skills_metadata = '\n'.join(metadata_lines) if metadata_lines else '(none)'

    # Escape braces in user-provided content to prevent .format() injection.
    # Task text like "Create {filename}.py" would otherwise raise KeyError.
    # Note: pre-existing doubled braces ({{x}}) become tripled ({{{x}}}) but
    # still render as literal {x} after .format() — safe, just visually odd.
    def _esc(text: str) -> str:
        return text.replace('{', '{{').replace('}', '}}')

    _prompt = SKILL_ADVISOR_PROMPT.format(
        skills_metadata=skills_metadata,
        overflow_note=overflow_note,
        task_text=_esc(task_text or '(no task text provided)'),
        context_text=_esc(context_text or '(no additional context)'),
        agent_class=agent_class,
        caller_name=caller_name or 'unknown',
    )
    return _prompt


def parse_advisor_output(
    output_text: str,
    skill_manager,
) -> SkillAdvisorResult:
    """Parse the advisor's JSON output (BUG_0739, JSON only).

    Validates ``{"verdict", "reason", "recommended_skills", "task_notes",
    "suggestion_action", "suggestion_hint", "retry_task"}`` against
    ``SkillAdvisorOutput``. Unparseable / unknown verdict → ``ambiguous``
    (caller falls back to keyword matching). Skill names are validated
    against the advisor surface (unknowns skipped, case-insensitive
    canonical). Suggestion fields are DENY-only.
    """
    if not output_text:
        return SkillAdvisorResult(verdict='ambiguous', reason='empty advisor output')
    from agent_cascade.tools.contracts import SkillAdvisorOutput, validate_response
    _valid, _err, _data = validate_response(output_text, SkillAdvisorOutput)
    if not _valid:
        return SkillAdvisorResult(verdict='ambiguous', reason=f'invalid JSON advisor output: {_err}')
    verdict = str(_data.verdict).strip().lower()
    if verdict not in ('approve', 'deny', 'ambiguous'):
        verdict = 'ambiguous'
    known_names = set(skill_manager.get_advisor_candidate_names()) if skill_manager else set()
    recommended: List[str] = []
    for _s in (_data.recommended_skills or []):
        name = str(_s).strip().strip('`"\'')
        if not name or name.lower() == _SELF_AUGMENTATION:
            continue
        canonical = _resolve_known_skill(name, known_names)
        if canonical is not None and canonical not in recommended:
            recommended.append(canonical)
    is_deny = verdict == 'deny'
    return SkillAdvisorResult(
        verdict=verdict,
        reason=_data.reason or '',
        recommended_skills=recommended,
        task_notes=_data.task_notes or '',
        suggestion_action=(_normalize_suggestion_action(_data.suggestion_action)
                           if is_deny and _data.suggestion_action else ''),
        suggestion_hint=(_data.suggestion_hint or '') if is_deny else '',
        retry_task=(_data.retry_task or '') if is_deny else '',
    )
def _normalize_suggestion_action(raw: str) -> str:
    """Map the advisor's action token onto SUGGESTION_ACTIONS (else 'unspecified').

    Tolerant of backticks/quotes, casing, and hyphen-vs-underscore spelling. Anything we
    cannot map deterministically becomes 'unspecified' — the hint still reaches the caller,
    so an unknown token degrades to prose rather than being silently dropped.
    """
    token = raw.strip().strip('`"\'*').lower().replace('-', '_')
    return token if token in SUGGESTION_ACTIONS else 'unspecified'


def format_denial_message(result: SkillAdvisorResult) -> str:
    """Render a DENY result as the caller-facing tool response (BUG_0058).

    Shape (stable, machine-readable tokens first):

        [SKILL-ADVISOR DENIED] <reason>
        [SKILL-ADVISOR SUGGESTION] action=<token>
        hint: <prose>            (omitted when absent)
        retry_task: <task>       (omitted when absent)
        <next step for that action>

    ``[SKILL-ADVISOR DENIED]`` stays the leading token (callers/tests match on it) and the
    text never begins with '[SYSTEM ERROR' (child_runner treats that as a failed child).
    """
    action = result.suggestion_action or 'unspecified'
    lines = [f'[SKILL-ADVISOR DENIED] {result.reason}'.rstrip(),
             f'[SKILL-ADVISOR SUGGESTION] action={action}']
    if result.suggestion_hint:
        lines.append(f'hint: {result.suggestion_hint}')
    if result.retry_task:
        lines.append(f'retry_task: {result.retry_task}')
    lines.append(_ACTION_NEXT_STEP.get(action, _DEFAULT_NEXT_STEP))
    return '\n'.join(lines)


def _resolve_known_skill(name: str, known_names: set) -> Optional[str]:
    """Return the canonical registered name for ``name`` (case-insensitive), or None."""
    if not known_names:
        return None
    if name in known_names:
        return name
    lowered = name.lower()
    for key in known_names:
        if key.lower() == lowered:
            return key
    return None


def run_skill_advisor(
    pool,
    skill_manager,
    task_text: str,
    context_text: str,
    agent_class: str,
    caller_name: str,
) -> SkillAdvisorResult:
    """Run the Skill Advisor and return a parsed result.

    Follows the SAME rules as the Security advisor (security_handler.py):
    - Agent class ``'Security'`` (same template, same soul/prompt base)
    - Turn limit ``SKILL_ADVISOR_MAX_TURNS`` (explicit; reuses only the Security template/tool-restriction base, not its budget)
    - Tool restrictions from UI config (seeded by the one-time class-defaults migration)
    - Instance naming ``f'Security_op_{uuid4().hex[:8]}'``

    On timeout/error: returns ``verdict="ambiguous"`` so the caller falls back to
    basic keyword matching. Never raises.
    """
    from agent_cascade.advisor_runner import run_lightweight_advisor
    from agent_cascade.log import logger
    from agent_cascade.settings import SKILL_ADVISOR_MAX_TURNS

    instance_name = f'Security_op_{uuid.uuid4().hex[:8]}'

    try:
        prompt = build_skill_advisor_prompt(skill_manager, task_text, context_text, agent_class, caller_name)
    except Exception as e:  # noqa: BLE001 — prompt building must not crash the caller
        logger.error('[SKILL-ADVISOR] Failed to build advisor prompt: %s', e)
        return SkillAdvisorResult(verdict='ambiguous', reason=f"prompt build error: {e}")

    try:
        result = run_lightweight_advisor(
            pool=pool,
            agent_class='Security',
            instance_name=instance_name,
            task=prompt,
            caller=caller_name or 'unknown',
            max_turns=
            SKILL_ADVISOR_MAX_TURNS,  # Decoupled budget: Skill Advisor uses its own turn limit (not SECURITY_AGENT_MAX_TURNS)
        )
    except Exception as e:  # noqa: BLE001 — runner already catches, but be defensive
        logger.error("[SKILL-ADVISOR] run_lightweight_advisor raised for '%s': %s", instance_name, e)
        return SkillAdvisorResult(verdict='ambiguous', reason=f"runner error: {e}")

    if result.was_timeout:
        logger.warning(
            '[SKILL-ADVISOR] First-yield timeout (%.0f ms elapsed) — falling back to basic match.',
            result.latency_ms,
        )
        return SkillAdvisorResult(verdict='ambiguous', reason='first-yield timeout', latency_ms=result.latency_ms)

    if result.was_error:
        logger.error(
            "[SKILL-ADVISOR] Advisor error for '%s': %s — falling back to basic match.",
            instance_name,
            result.error_msg,
        )
        return SkillAdvisorResult(verdict='ambiguous',
                                  reason=f"advisor error: {result.error_msg}",
                                  latency_ms=result.latency_ms)

    parsed = parse_advisor_output(result.output_text, skill_manager)
    parsed.latency_ms = result.latency_ms
    logger.info(
        '[SKILL-ADVISOR] verdict=%s skills=%d notes=%d latency=%.0fms (%s)',
        parsed.verdict,
        len(parsed.recommended_skills),
        len(parsed.task_notes),
        result.latency_ms,
        instance_name,
    )
    return parsed
