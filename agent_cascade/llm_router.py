"""BUG_0503 — Tiered model routing (FrugalGPT-style cascade), v1 heuristic router.

A single pure decision function chooses, once per turn, whether the LLM call should
run on the cheap "weak" model or the strong model. Easy turns route weak to save cost;
rejection signals (tool-arg parse failure, an in-turn LLM retry, an explicit user
"try again") escalate the session to strong and **stick** there until compression
(reset at the compression boundary) or lifecycle reuse clears the sticky flag.

The router is intentionally dependency-light: it imports only ``settings`` and logging,
never the engine, so it is unit-testable without an LLM, a pool, or the network. All
reads of pool/instance/endpoint state are best-effort (``getattr``) so partial doubles
behave as inert defaults.

Feature is OFF by default (``tiered_routing_enabled=False``); at default every call
returns ``strong`` with ``reason='disabled'`` and ``model_override``/``endpoint_id``
unset, so the call path is byte-identical to the non-routed behavior.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

logger = logging.getLogger(__name__)

WEAK = 'weak'
STRONG = 'strong'

# Notch -> difficulty, used for the effort component of the score. Mirrors
# settings.EFFORT_LEVELS ordering (low < medium < high < ultra).
_NOTCH_DIFFICULTY = {'low': 0.1, 'medium': 0.4, 'high': 0.7, 'ultra': 1.0}

# Component weights (sum to 1.0). Each component is 0..1; the weighted sum is the
# turn-difficulty score compared against ``tier_threshold`` (weak iff score < threshold).
_W_EFFORT = 0.45
_W_TURN = 0.20
_W_CLASS = 0.15
_W_HISTORY = 0.20

# Char-length buckets for the turn component (rough proxy for context size).
_TURN_SHORT_CHARS = 6000

# User "try again" phrases matched (case-insensitive) against the newest user message.
# Deliberately a small, high-precision table to avoid false escalations.
_RETRY_PATTERNS = [
    r'\btry (it )?again\b',
    r'\bredo\b',
    r'\bthat(\'s| is) (wrong|incorrect)\b',
    r'\bfix (it|this)\b',
    r'\byou broke it\b',
    r'\bkeep going\b',
    r'\bdo it again\b',
    r'\bstart over\b',
    r'\bn\s*o\b[.,!?]*\s*try',  # "no, try ..."
    r'\bdidn\'?t work\b',
]
_RETRY_RE = re.compile('|'.join(f'(?:{p})' for p in _RETRY_PATTERNS), re.IGNORECASE)


@dataclass
class TierDecision:
    """The router's per-turn routing verdict.

    ``tier`` is ``'weak'`` or ``'strong'``. ``reason`` is an informational code
    ('disabled', 'sticky', 'user_retry', 'vision', 'config_missing', 'token_fit',
    'score') surfaced in telemetry as ``"<tier>:<reason>"``. ``score`` is the 0..1
    turn-difficulty (informational; 1.0 for hard-gated strong decisions).
    ``model_override`` swaps the model on the SAME endpoint (consumed by the same-endpoint
    model swap in oai.py's request builder); ``endpoint_id`` selects a DIFFERENT endpoint
    (prepended to the fallback chain by ``call_with_fallback(preferred_endpoint_id=...)``).
    """
    tier: str
    reason: str
    score: float
    model_override: Optional[str] = None
    endpoint_id: Optional[str] = None


def _has_vision_content(messages: List[Any]) -> bool:
    """True if any message carries inline image content (vision modality).

    Mirrors the content-shape probe in tool_execution._has_media, restricted to images.
    """
    for msg in messages or []:
        content = _msg_field(msg, 'content', msg)  # msg default preserves the fall-back probe
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict):
                val = item.get('image') or item.get('image_url')
            else:
                val = getattr(item, 'image', None) or getattr(item, 'image_url', None)
            if val:
                return True
    return False


def _msg_field(obj: Any, field: str, default: Any = None) -> Any:
    """Read a field from a dict- or object-shaped message (dict -> .get, else -> getattr)."""
    return obj.get(field, default) if isinstance(obj, dict) else getattr(obj, field, default)


def _newest_user_text(messages: List[Any]) -> str:
    """Return the text of the newest user-role message ('' if none).

    Handles both ContentItem lists and plain strings; concatenated for multi-part text.
    """
    for msg in reversed(messages or []):
        role = msg.get('role') if isinstance(msg, dict) else getattr(msg, 'role', '')
        if role != 'user':
            continue
        content = _msg_field(msg, 'content', '')
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                txt = _msg_field(item, 'text', None)
                if txt:
                    parts.append(txt)
            return '\n'.join(parts)
        return str(content or '')
    return ''


def _is_retry_signal(messages: List[Any]) -> bool:
    """True if the newest user message looks like an explicit "try again" request."""
    text = _newest_user_text(messages)
    return bool(text) and bool(_RETRY_RE.search(text))


def _estimate_input_tokens(messages: List[Any]) -> int:
    """Rough char-based token estimate of the message payload (matches llm_call.py pattern)."""
    total = 0
    for msg in messages or []:
        content = _msg_field(msg, 'content', '')
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for item in content:
                txt = _msg_field(item, 'text', None)
                if txt:
                    total += len(txt)
    # SSOT: divide by the shared char/token divisor (settings.py) so the estimate tracks
    # the engine's telemetry rather than duplicating a magic divisor here.
    from agent_cascade.settings import TOKEN_ESTIMATE_CHAR_DIVISOR
    return int(total // TOKEN_ESTIMATE_CHAR_DIVISOR)


def _char_len(msg: Any) -> int:
    """Character length of a message's content (handles dict- and object-shaped messages).

    str content → len(content); anything else (list / None) → repr length, so turn-size
    buckets never depend on content shape.
    """
    content = _msg_field(msg, 'content', '')
    if isinstance(content, str):
        return len(content)
    return len(str(content or ''))


def _turn_component(messages: List[Any]) -> float:
    chars = sum(_char_len(m) for m in (messages or []))
    if chars < _TURN_SHORT_CHARS:
        return 0.1
    if chars < _TURN_SHORT_CHARS * 4:
        return 0.4
    return 0.8


def _effort_component(instance: Any, pool: Any) -> float:
    """Effort notch difficulty; auto_effort_score (0..1) overrides when present."""
    score = getattr(instance, 'auto_effort_score', None)
    if isinstance(score, (int, float)) and 0.0 <= float(score) <= 1.0:
        return float(score)
    from agent_cascade.settings import effective_effort_level
    notch = effective_effort_level(getattr(pool.settings, 'effort_level', 'medium'), instance=instance)
    return _NOTCH_DIFFICULTY.get(notch, 0.4)


def _class_component(instance: Any, pool: Any) -> float:
    """Look up this agent_class's difficulty weight from tier_class_weights (''→0.5)."""
    raw = getattr(pool.settings, 'tier_class_weights', '') or ''
    table = _parse_class_weights(raw)
    cls = getattr(instance, 'agent_class', '') or ''
    return table.get(cls.lower(), 0.5)


def _parse_class_weights(raw: str) -> dict:
    """Parse 'Coder:0.65,Researcher:0.5' into a {lower_name: float} table (clamped 0..1)."""
    out: dict = {}
    for pair in (raw or '').split(','):
        pair = pair.strip()
        if not pair or ':' not in pair:
            continue
        name, _, val = pair.partition(':')
        try:
            weight = float(val)
        except ValueError:
            continue
        out[name.strip().lower()] = max(0.0, min(1.0, weight))
    return out


def _history_component(messages: List[Any]) -> float:
    """Heuristic on the recent conversation tail.

    Only the newest tool result is inspected: its output starts with 'ERROR:' → 0.9.
    Else more than 3 tool-calls in the last 2 turns (turn = user boundary) → 0.7.
    Else 0.2. The ERROR scan is deliberately bounded to the single newest tool result
    (not the whole history) so an old error cannot pin the score strong until
    compression — the sticky flag (not scoring) is what makes repeat failures escalate.
    """
    msgs = messages or []

    def _role(m: Any) -> str:
        return m.get('role') if isinstance(m, dict) else getattr(m, 'role', '')

    def _call_count(m: Any) -> int:
        tc = _msg_field(m, 'tool_calls', None)
        return len(tc) if isinstance(tc, (list, tuple)) else 0

    # 1) Newest tool-result only decides the ERROR signal (bounded — not whole history).
    for m in reversed(msgs):
        if _role(m) == 'tool':
            content = _msg_field(m, 'content', '')
            if isinstance(content, str) and content.startswith('ERROR:'):
                return 0.9
            break

    # 2) Tool-call density across the last two turns (turn = user message boundary).
    user_idx = [i for i, m in enumerate(msgs) if _role(m) == 'user']
    start = user_idx[-2] if len(user_idx) >= 2 else 0
    if sum(_call_count(m) for m in msgs[start:]) > 3:
        return 0.7

    return 0.2


def _weak_endpoint(pool: Any, endpoint_id: str) -> Optional[Any]:
    """Resolve an enabled APIEndpoint for routing checks (None if absent/disabled)."""
    router = getattr(pool, 'api_router', None)
    if not router or not hasattr(router, 'get_endpoint'):
        return None
    try:
        ep = router.get_endpoint(endpoint_id)
    except Exception:
        logger.debug('llm_router: endpoint lookup failed for %r', endpoint_id, exc_info=True)
        return None
    if ep is None or not getattr(ep, 'enabled', True):
        return None
    return ep


def _endpoint_target_usable(pool: Any, endpoint_id: str) -> bool:
    """True when an endpoint target can be validated and is enabled.

    When the router exposes no lookup (bare test doubles), preserve the existing
    contract and treat the target as usable.
    """
    router = getattr(pool, 'api_router', None)
    if not router or not hasattr(router, 'get_endpoint'):
        return True
    return _weak_endpoint(pool, endpoint_id) is not None


def _resolve_strong_targets(pool: Any, settings: Any) -> Tuple[Optional[str], Optional[str]]:
    """Resolve strong-tier targets, degrading a disabled/missing strong endpoint.

    A configured but unusable strong endpoint falls back to the strong model swap
    (if any) or the normal chain (no endpoint override).
    """
    model_override, endpoint_id = _resolve_targets(pool, settings, STRONG)
    if endpoint_id and not _endpoint_target_usable(pool, endpoint_id):
        endpoint_id = None
        model_override = getattr(settings, 'strong_model', '') or None
    return model_override, endpoint_id


def _resolve_targets(pool: Any, settings: Any, tier: str) -> Tuple[Optional[str], Optional[str]]:
    """Return (model_override, endpoint_id) for a chosen tier.

    Endpoint-level wins: when the tier's ``*_endpoint_id`` is set, that endpoint carries
    its own model, so ``model_override`` is None and the ``*_model`` field is ignored —
    matching the per-tier contract documented on the PoolSettings fields. Otherwise the
    decision is a model-only swap on the shared serving endpoint (endpoint_id None).
    """
    if tier == WEAK:
        endpoint_id = settings.weak_endpoint_id or None
    else:
        endpoint_id = settings.strong_endpoint_id or None
    if endpoint_id:
        return None, endpoint_id
    model = (settings.weak_model if tier == WEAK else settings.strong_model) or None
    return model, None


def decide(instance: Any, messages: List[Any], pool: Any) -> TierDecision:
    """Choose the routing tier for this turn (called once per LLM call).

    Order: disable gate → sticky → hard gates (vision / retry / endpoint fit) → score.
    Escalation decisions ('user_retry') arm the sticky flag; score-derived strong does
    NOT (a single hard turn should not make the whole session permanently strong).
    """
    settings = getattr(pool, 'settings', None)
    if settings is None:
        return TierDecision(STRONG, 'disabled', 1.0)

    enabled = bool(getattr(settings, 'tiered_routing_enabled', False))
    weak_model = getattr(settings, 'weak_model', '') or ''
    weak_endpoint_id = getattr(settings, 'weak_endpoint_id', None) or None
    if not enabled or (not weak_model and not weak_endpoint_id):
        return TierDecision(STRONG, 'disabled', 1.0)

    # Sticky: once escalated to strong, stay strong until compression / lifecycle reset.
    if getattr(instance, 'routed_tier', None) == STRONG:
        model_override, endpoint_id = _resolve_strong_targets(pool, settings)
        return TierDecision(STRONG, 'sticky', 1.0, model_override=model_override, endpoint_id=endpoint_id)

    # Hard gates — any forces strong (correctness before savings).
    if _has_vision_content(messages):
        ep = _weak_endpoint(pool, weak_endpoint_id) if weak_endpoint_id else None
        if ep is not None and not getattr(ep, 'vision_enabled', True):
            return TierDecision(STRONG, 'vision', 1.0)

    if _is_retry_signal(messages):
        instance.routed_tier = STRONG  # arm sticky so subsequent turns stay strong
        model_override, endpoint_id = _resolve_strong_targets(pool, settings)
        return TierDecision(STRONG, 'user_retry', 1.0, model_override=model_override, endpoint_id=endpoint_id)

    score = (
        _W_EFFORT * _effort_component(instance, pool)
        + _W_TURN * _turn_component(messages)
        + _W_CLASS * _class_component(instance, pool)
        + _W_HISTORY * _history_component(messages)
    )
    score = max(0.0, min(1.0, score))
    threshold = float(getattr(settings, 'tier_threshold', 0.55))
    tier = WEAK if score < threshold else STRONG

    # Endpoint-level weak routing must fit the payload and resolve; degrade to strong
    # (fail-safe) otherwise. Model-only weak shares the serving endpoint, so fit is the
    # same endpoint's concern (handled by breaker/fallback) and is not gated here.
    if tier == WEAK and weak_endpoint_id:
        ep = _weak_endpoint(pool, weak_endpoint_id)
        if ep is None:
            return TierDecision(STRONG, 'config_missing', score)
        max_in = getattr(ep, 'max_input_tokens', 0) or 0
        if max_in > 0 and _estimate_input_tokens(messages) > max_in:
            return TierDecision(STRONG, 'token_fit', score)

    if tier == STRONG:
        model_override, endpoint_id = _resolve_strong_targets(pool, settings)
    else:
        model_override, endpoint_id = _resolve_targets(pool, settings, tier)
    return TierDecision(tier, 'score', round(score, 4), model_override=model_override, endpoint_id=endpoint_id)
