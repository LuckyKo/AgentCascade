"""Auto effort mode: estimate a delegated task's difficulty and pick its effort notch.

Reaches a single seam: ``lifecycle_manager.propagate_settings`` calls
:func:`apply_auto_effort` on a fresh ``call_agent`` child (and only when the
``auto_effort_enabled`` pool toggle is ON). The estimator resolves a 0..1 difficulty
score two ways — a bounded single-endpoint decision-model call (``classifier``, the
default preference) with a zero-cost deterministic ``heuristic`` fallback — then maps
that score to a notch via the shared thresholds in :mod:`agent_cascade.settings` and
writes the result onto the child as ``effort_level_override``. The four notch readers
all consult ``settings.effective_effort_level``, which prefers this override.

When the master switch is OFF the estimator is never invoked, so the whole feature is
inert. Every public entry point degrades gracefully: with the ``heuristic`` estimator the
deterministic score always works; with ``classifier`` a missing endpoint, timeout,
abstention, or unknown answer selects the configurable safe notch
``settings.AUTO_EFFORT_FALLBACK_NOTCH`` (default ``high``) instead of pretending the task
is trivial. The manual dial remains a ceiling in every path, and any unexpected exception
leaves the override unset (the run keeps the pool dial), so estimation can never break a
dispatch.
"""

from __future__ import annotations

import re

from agent_cascade.log import logger

# ── Heuristic implementation constants (not user knobs — tuning lives in settings) ──
# Each feature is normalized to 0..1 by dividing its raw signal by the "full" divisor
# below, then the four are combined by a single equal weight and clamped to 0..1.
AUTO_EFFORT_HEURISTIC_FULL_CHARS = 1500     # task+context chars that saturate the length feature
AUTO_EFFORT_HEURISTIC_FULL_STEPS = 6        # step signals that saturate the multi_step feature
AUTO_EFFORT_HEURISTIC_FULL_HITS = 6         # scope / blast-radius token hits that saturate each
_FEATURE_WEIGHT = 0.25                       # equal weight for the four heuristic features
# Oversight agents (reviewer/security) do bounded read-mostly work; small negative prior
# keeps them from being over-estimated. One constant so it is trivial to remove.
AUTO_EFFORT_HEURISTIC_READONLY_PRIOR = 0.10

# Phrases that indicate an explicit multi-step sequence (lowercased substring matches).
_STEP_PHRASES = (';', ' and then ', ' then ', ' after that ')
# A numbered or bulleted list line ("\1. foo", "- foo", "* foo", "1) foo").
_BULLET_RE = re.compile(r'^\s*(?:\d+[.)]|[-*\u2022])\s+\S', re.MULTILINE)
# Common source/config file extensions — a scope signal (many files / paths in play).
_EXTENSION_RE = re.compile(
    r'\.(?:py|js|ts|tsx|jsx|md|json|ya?ml|toml|ini|csv|go|java|rs|cpp|cc|h|hpp|c|rb|sh|sql|html|css)\b')
# Tokens implying multi-file / cross-cutting reach.
_SCOPE_TOKENS = ('multiple files', 'all ', 'every ', 'refactor', 'migrate', 'across', 'rename')
# Tokens implying high blast radius / irreversibility.
_BLAST_TOKENS = ('delete', 'drop', 'schema', 'migration', 'production', 'deploy', 'security',
                 'auth', 'database', 'api contract', 'rollback')

# Classifier choice -> difficulty score. Coarse on purpose: 'ultra' is reserved for a
# genuinely huge heuristic score, so the classifier intentionally never emits it.
_CLASSIFIER_SCORE_BY_CHOICE = {'trivial': 0.20, 'standard': 0.50, 'hard': 0.85}


def _heuristic_score(task, context, agent_class='') -> float:
    """Deterministic, zero-cost difficulty estimate in [0, 1]. Never raises.

    Four equal-weight features: prompt length, explicit step count, scope breadth, and
    blast radius, minus a small prior for read-mostly oversight classes. Deterministic:
    identical input always yields an identical score (no randomness, no clock).
    """
    text = f"{task or ''} {context or ''}"
    lower = text.lower()

    length = min(len(text) / AUTO_EFFORT_HEURISTIC_FULL_CHARS, 1.0)
    step_hits = sum(lower.count(p) for p in _STEP_PHRASES) + len(_BULLET_RE.findall(text))
    multi_step = min(step_hits / AUTO_EFFORT_HEURISTIC_FULL_STEPS, 1.0)
    scope_hits = sum(lower.count(p) for p in _SCOPE_TOKENS) + len(_EXTENSION_RE.findall(lower))
    scope = min(scope_hits / AUTO_EFFORT_HEURISTIC_FULL_HITS, 1.0)
    blast_hits = sum(lower.count(p) for p in _BLAST_TOKENS)
    blast = min(blast_hits / AUTO_EFFORT_HEURISTIC_FULL_HITS, 1.0)

    score = _FEATURE_WEIGHT * (length + multi_step + scope + blast)
    if str(agent_class).strip().lower() in ('reviewer', 'security'):
        score -= AUTO_EFFORT_HEURISTIC_READONLY_PRIOR
    return max(0.0, min(score, 1.0))


def _classifier_score(pool, task, context) -> None | float:
    """Single-endpoint decision-model difficulty estimate, or ``None`` (no opinion).

    Reuses the skill selector's endpoint list and the shared decision-model HTTP helper
    (no second HTTP client). Never raises: no endpoint, timeout, abstention, or a bad
    answer all return ``None`` so the caller falls back to the heuristic.
    """
    try:
        from agent_cascade import settings as _ac_settings
        from agent_cascade.prompts.dna import (AUTO_EFFORT_CLASSIFIER_CRITERIA,
                                               AUTO_EFFORT_CLASSIFIER_INSTRUCTIONS)
        from agent_cascade.skills.selector import (DEFAULT_SKILL_SELECTOR_MODEL,
                                                    ask_decision_model, resolve_endpoints)

        endpoints = resolve_endpoints(pool, 'skill_selector', log_prefix='AUTO-EFFORT')
        if not endpoints:
            return None
        endpoint = endpoints[0]  # single attempt = bounded dispatch latency
        model = getattr(endpoint, 'model', '') or DEFAULT_SKILL_SELECTOR_MODEL
        state = f"Task:\n{task or ''}\n\nContext:\n{context or ''}"
        state = state[:_ac_settings.AUTO_EFFORT_CLASSIFIER_MAX_CHARS]
        choice = ask_decision_model(
            endpoint, model, state, 'difficulty',
            AUTO_EFFORT_CLASSIFIER_INSTRUCTIONS, AUTO_EFFORT_CLASSIFIER_CRITERIA,
            timeout=_ac_settings.AUTO_EFFORT_CLASSIFIER_TIMEOUT_SECONDS,
            log_prefix='AUTO-EFFORT',
        )
        return _CLASSIFIER_SCORE_BY_CHOICE.get(choice)
    except Exception as e:  # noqa: BLE001 — any classifier failure → fall back to heuristic
        logger.debug('[AUTO-EFFORT] classifier unavailable; falling back to heuristic: %s', e)
        return None


def estimate_task_difficulty(pool, task, context, agent_class='') -> float:
    """Diagnostic difficulty score in [0, 1]. Always returns a float (never None/raises).

    Prefers the configured estimator (``classifier`` default); a classifier abstention or
    failure falls through to the deterministic heuristic. NOTE: the dispatch notch is NOT
    derived from this score on a classifier failure — :func:`apply_auto_effort` selects
    ``settings.AUTO_EFFORT_FALLBACK_NOTCH`` there, because a failed classifier is not
    evidence that the task is trivial.
    """
    score, _source = _estimate_with_source(pool, task, context, agent_class)
    return score


def _estimate_with_source(pool, task, context, agent_class='') -> tuple[float, str]:
    """Return ``(score, source)`` where ``source`` is 'classifier' or 'heuristic'.

    Public :func:`estimate_task_difficulty` exposes just the score; the source is kept
    internal so apply_auto_effort can log which path produced the notch.
    """
    from agent_cascade import settings as _ac_settings
    try:
        mode = str(getattr(getattr(pool, 'settings', None), 'auto_effort_estimator',
                           _ac_settings.AUTO_EFFORT_ESTIMATOR)).strip().lower()
    except Exception:  # noqa: BLE001 — a hostile pool double must not break the dispatch
        mode = _ac_settings.AUTO_EFFORT_ESTIMATOR

    if mode != 'heuristic':  # 'classifier' or unknown -> try classifier first
        score = _classifier_score(pool, task, context)
        if score is not None:
            return score, 'classifier'
    return _heuristic_score(task, context, agent_class), 'heuristic'


def _clamp_to_ceiling(notch: str, ceiling=None) -> str:
    """Clamp ``notch`` to the manual dial when ``AUTO_EFFORT_RESPECT_MANUAL_CEILING`` is ON.

    ``ceiling`` is the manual pool dial; notch order is low < medium < high < ultra, so a
    clamp only ever lowers the notch. Read live from ``settings`` so tests can monkeypatch.
    """
    from agent_cascade import settings as _ac_settings
    if not _ac_settings.AUTO_EFFORT_RESPECT_MANUAL_CEILING or ceiling is None:
        return notch
    order = _ac_settings.EFFORT_LEVELS
    ceiling_norm = _ac_settings.normalize_effort_level(ceiling)
    if order.index(notch) > order.index(ceiling_norm):
        return ceiling_norm
    return notch


def _fallback_notch(ceiling=None) -> str:
    """Safe notch when the classifier has no opinion (down / timeout / abstention).

    ``settings.AUTO_EFFORT_FALLBACK_NOTCH`` (default ``high``) keeps a degraded estimate
    from silently down-shifting every task to ``low``; the manual dial still clamps it.
    An invalid configured value degrades to ``high`` rather than the dial's ``ultra``
    default, which would be reckless on a failure path.
    """
    from agent_cascade import settings as _ac_settings
    notch = _ac_settings.AUTO_EFFORT_FALLBACK_NOTCH
    if notch not in _ac_settings.EFFORT_LEVELS:
        notch = 'high'
    return _clamp_to_ceiling(notch, ceiling)


def map_difficulty_to_notch(score: float, ceiling=None) -> str:
    """Map a 0..1 difficulty score to a notch, clamped by the manual ``ceiling`` notch.

    Thresholds and the respect-ceiling flag are read live from ``settings`` so tests can
    monkeypatch them.
    """
    from agent_cascade import settings as _ac_settings
    try:
        score = float(score)
    except (TypeError, ValueError):
        score = 0.0

    if score < _ac_settings.AUTO_EFFORT_LOW_MAX:
        notch = 'low'
    elif score < _ac_settings.AUTO_EFFORT_MEDIUM_MAX:
        notch = 'medium'
    elif score < _ac_settings.AUTO_EFFORT_HIGH_MAX:
        notch = 'high'
    else:
        notch = 'ultra'

    return _clamp_to_ceiling(notch, ceiling)


def _resolve_notch(pool, task, context, agent_class='', ceiling=None) -> tuple[str, float | None, str]:
    """Resolve ``(notch, score, source)`` for one dispatch.

    ``source`` is ``heuristic`` (explicit mode), ``classifier`` (model answered), or
    ``fallback`` (classifier had no opinion → ``AUTO_EFFORT_FALLBACK_NOTCH``; ``score`` is
    ``None`` because no difficulty was actually estimated). The ceiling is applied to all
    three paths so the manual dial can never be exceeded.
    """
    from agent_cascade import settings as _ac_settings
    try:
        mode = str(getattr(getattr(pool, 'settings', None), 'auto_effort_estimator',
                           _ac_settings.AUTO_EFFORT_ESTIMATOR)).strip().lower()
    except Exception:  # noqa: BLE001 — a hostile pool double must not break the dispatch
        mode = _ac_settings.AUTO_EFFORT_ESTIMATOR

    if mode == 'heuristic':  # explicit zero-cost mode: the heuristic IS the estimate
        score = _heuristic_score(task, context, agent_class)
        return map_difficulty_to_notch(score, ceiling), score, 'heuristic'

    score = _classifier_score(pool, task, context)  # 'classifier' or unknown mode
    if score is not None:
        return map_difficulty_to_notch(score, ceiling), score, 'classifier'
    return _fallback_notch(ceiling), None, 'fallback'


def apply_auto_effort(pool, instance, task, context, agent_class='') -> None | str:
    """Estimate difficulty and set the child's effort notch for this dispatch.

    Never raises. On any unexpected error it leaves ``instance.effort_level_override``
    unset, so :func:`settings.effective_effort_level` falls back to the pool dial — i.e.
    the run behaves exactly as it would without auto-effort. Returns the chosen notch,
    or ``None`` if the feature was inert for this call.
    """
    try:
        pool_notch = getattr(getattr(pool, 'settings', None), 'effort_level',
                             _default_notch())
        ceiling = pool_notch
        notch, score, source = _resolve_notch(pool, task, context, agent_class,
                                              ceiling=ceiling)

        instance.effort_level_override = notch
        instance.auto_effort_score = score

        logger.info(
            '[AUTO-EFFORT] instance=%s class=%s estimator=%s score=%s notch=%s pool=%s '
            'ceiling=%s',
            getattr(instance, 'instance_name', '?'), agent_class, source,
            'n/a' if score is None else f'{score:.2f}', notch, pool_notch, ceiling)
        return notch
    except Exception as e:  # noqa: BLE001 — estimation must never break a dispatch
        logger.warning('[AUTO-EFFORT] estimation failed for %s, keeping pool notch: %s',
                       getattr(instance, 'instance_name', '?'), e)
        return None


def _default_notch() -> str:
    from agent_cascade import settings as _ac_settings
    return _ac_settings.EFFORT_LEVEL_DEFAULT
